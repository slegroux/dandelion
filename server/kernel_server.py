"""A lightweight, self-hostable SolveIt-compatible kernel server.

This is NOT Answer.AI's proprietary SolveIt server — it's a minimal stand-in you
can actually run on your laptop or H100 so the Dandelion interface has a *real*
backend: it executes Python code in a persistent per-dialog namespace and returns
output, just like a notebook kernel. Prompts get a routed (stubbed, or real if an
API key is present) AI reply.

Auth: on loopback with no --token the server is open (local dev). Off-loopback
it refuses to start without --token, and then every request must carry a matching
`_solveit` cookie — because /exec runs arbitrary code.

Endpoints (simple JSON):
    GET  /test_route            -> "here"          (what doctor/solveit_client probe)
    GET  /health                -> {ok, dialogs}
    POST /exec     {dialog,code}                    -> {output, rich}
    POST /exec_start {dialog,code}                  -> {run_id, busy}    (async)
    GET  /exec_poll?dialog=&run_id=                 -> {output,done,rich,error,interrupted}
    POST /exec_stop  {dialog,run_id}                -> {ok, done}        (KeyboardInterrupt)
    POST /complete {dialog,code,line,col}           -> {completions}
    POST /prompt   {dialog,content,model,context}   -> {output, model}
    POST /eval     {dialog,content}                 -> {content, warnings}
    POST /reset    {dialog}                 -> {ok}

Run:  python -m server.kernel_server --port 5001        # laptop ('local' target)
      python -m server.kernel_server --port 5001        # on the H100, then tunnel
Stdlib only — no dependencies.
"""
from __future__ import annotations

import argparse
import ast
import codecs
import collections
import contextvars
import ctypes
import functools
import hmac
import io
import itertools
import json
import linecache
import os
import re
import contextlib
import shutil
import signal
import subprocess
import sys
import threading
import time
import traceback
import warnings
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from dandelion.models import API_MODELS, api_model
from dandelion import claude_cli   # CLI (subscription) Claude + shared notebook preamble
from dandelion import codex_cli    # installed Codex CLI path (current local auth/config)

# Request auth. main() sets _AUTH_TOKEN: when it's not None, every request must
# carry a matching `_solveit` cookie (this is what makes binding off-loopback
# safe — /exec runs arbitrary code). On loopback with no token it stays open.
_AUTH_TOKEN: str | None = None


def _dbg(msg) -> None:
    """Print a diagnostic to stderr, but only when DANDELION_DEBUG is truthy.

    The kernel deliberately swallows errors around exec/capture so a bad cell
    can't take the server down; that makes failures invisible. Set DANDELION_DEBUG
    to surface them. With the flag unset this is a no-op — default output is
    byte-for-byte unchanged."""
    if os.environ.get("DANDELION_DEBUG"):
        import sys
        print(f"[dandelion-kernel] {msg}", file=sys.stderr)


def _is_loopback(host: str) -> bool:
    return host in ("127.0.0.1", "localhost", "::1", "")


def _token_from_cookie(cookie_header: str) -> str:
    c = SimpleCookie()
    try:
        c.load(cookie_header or "")
    except Exception:  # noqa: BLE001 — a malformed cookie is just no token
        return ""
    m = c.get("_solveit")
    return m.value if m else ""


def _check_auth(expected: str | None, cookie_header: str) -> bool:
    if expected is None:
        return True                                  # open (loopback dev, no token)
    return hmac.compare_digest(_token_from_cookie(cookie_header), expected)

# Per-dialog execution namespaces — this is the "kernel" state.
KERNELS: dict[str, dict] = {}

# Serialize work per dialog. The server is a ThreadingHTTPServer, so two requests
# for the SAME dialog (two /exec, or /exec racing /complete or /reset) would run
# against one shared namespace dict simultaneously — interleaved exec corrupts
# state, and iterating the namespace (completion, the var list in run_prompt) while
# another thread mutates it raises RuntimeError. Each dialog gets its own lock;
# _LOCKS_GUARD guards only the registry lookup in _lock_for and is released before
# any per-dialog lock is held (never nested), so no lock-ordering cycle exists.
# _dialog_locks sorts+dedups its dialogs so concurrent multi-dialog ops (/rename
# a↔b) acquire in the same order and can't deadlock.
_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


class DialogBusy(RuntimeError):
    """The dialog's cell is still running."""


def _lock_for(dialog: str) -> threading.Lock:
    with _LOCKS_GUARD:
        lk = _LOCKS.get(dialog)
        if lk is None:
            lk = threading.Lock()
            _LOCKS[dialog] = lk
        return lk


@contextlib.contextmanager
def _dialog_locks(*dialogs: str, timeout: float = -1):
    """Hold the per-dialog lock(s) for `dialogs`. Deduped and sorted so two
    concurrent multi-dialog ops (e.g. /rename a↔b) acquire in the same order and
    never deadlock. With a `timeout` (seconds), raises DialogBusy past it."""
    held = []
    try:
        for d in sorted(set(dialogs)):
            lk = _lock_for(d)
            if not lk.acquire(timeout=timeout):
                raise DialogBusy(d)
            held.append(lk)
        yield
    finally:
        for lk in reversed(held):
            lk.release()


def _modname(dialog: str) -> str:
    """The sys.modules key backing a dialog's namespace (see _ns). Deterministic so
    /reset can drop the exact module it created."""
    slug = "".join(c if c.isalnum() else "_" for c in dialog).strip("_") or "default"
    return f"__solveit_{slug}__"


def _ns(dialog: str) -> dict:
    ns = KERNELS.get(dialog)
    if ns is None:
        # Back the namespace with a REAL module registered in sys.modules, the way
        # IPython/Jupyter do. User code then runs under __name__ = this module's
        # name, so anything that resolves sys.modules[cls.__module__] — dataclasses,
        # typing.get_type_hints, pickle, attrs — finds a live module with a real
        # __dict__. Without this, @dataclass eventually raises "'NoneType' object
        # has no attribute '__dict__'" because the import machinery leaves a None
        # at that key, and dataclasses does sys.modules[cls.__module__].__dict__.
        # The per-dialog module name also keeps dialogs from sharing globals.
        import sys, types
        modname = _modname(dialog)
        mod = types.ModuleType(modname)
        sys.modules[modname] = mod
        ns = mod.__dict__
        KERNELS[dialog] = ns
    return ns


def _b64(data: bytes) -> str:
    import base64
    return base64.b64encode(data).decode()


def _capture_figs() -> list:
    """Grab any open matplotlib figures as PNGs, then clear them (inline-plot
    behavior). Returns [] when matplotlib isn't even imported, so there's no cost
    for non-plotting code.

    KNOWN LIMITATION (not fixed by the per-dialog exec lock): pyplot's figure
    registry is process-global, so two dialogs plotting concurrently can cross
    figures — this reads whatever figures are open process-wide, not just this
    dialog's. The per-dialog lock in run_code serializes same-dialog execs but
    cannot isolate the global pyplot state across different dialogs. Fixing it
    needs per-dialog figure isolation, out of scope for the lock change."""
    import sys
    plt = sys.modules.get("matplotlib.pyplot")
    if plt is None:
        return []
    out = []
    for num in plt.get_fignums():
        bio = io.BytesIO()
        try:
            plt.figure(num).savefig(bio, format="png", bbox_inches="tight")
            out.append({"type": "image/png", "data": _b64(bio.getvalue())})
        except Exception as e:  # noqa: BLE001 — a bad figure shouldn't break the cell
            _dbg(f"_capture_figs: figure {num} failed: {type(e).__name__}: {e}")
    plt.close("all")
    return out


def _animation(val) -> dict | None:
    """A matplotlib animation as a video, or as a GIF where ffmpeg isn't installed.
    Its figure is closed, so the first frame doesn't show as a plot as well."""
    import sys
    import tempfile
    ma = sys.modules.get("matplotlib.animation")
    if ma is None or not isinstance(val, ma.Animation):
        return None
    ext, mime, writer = (("mp4", "video/mp4", "ffmpeg") if ma.writers.is_available("ffmpeg")
                         else ("gif", "image/gif", "pillow"))
    try:
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, f"animation.{ext}")
            val.save(path, writer=writer)
            with open(path, "rb") as f:
                data = _b64(f.read())
        sys.modules["matplotlib.pyplot"].close(val._fig)
    except Exception as e:  # noqa: BLE001 — shown as before: its repr and its first frame
        print(f"The animation could not be drawn: {type(e).__name__}: {e}")
        return None
    return {"type": mime, "data": data}


def _kiln_windows() -> list:
    """The live windows Kiln has open (kiln.launch), of every dialog: it keeps one list."""
    import sys
    return list(getattr(sys.modules.get("kiln.notebook"), "_windows", None) or [])


def _close_window(w) -> None:
    try:
        w.stop()
    except Exception as e:  # noqa: BLE001 — closed meanwhile, or its process is gone
        _dbg(f"_close_window: {type(e).__name__}: {e}")


def _rich_repr(val) -> dict | None:
    """Map a value to a rich output via the IPython display protocol.

    Covers DataFrames (_repr_html_), PIL/other images (_repr_png_/_repr_jpeg_).
    matplotlib Figures are handled by _capture_figs, so skip them here.
    """
    if anim := _animation(val):
        return anim
    # A class (`pd.DataFrame`) has the same methods, unbound: it shows as its repr.
    if isinstance(val, type) or type(val).__module__.startswith("matplotlib"):
        return None

    def show(meth):
        """What the display method gives, or None: an object that fails to draw itself,
        or answers to any name (a Mock), falls back to its repr."""
        fn = getattr(val, meth, None)
        if not callable(fn):
            return None
        try:
            out = fn()
        except Exception as e:  # noqa: BLE001
            _dbg(f"_rich_repr: {meth} failed: {type(e).__name__}: {e}")
            return None
        return out if isinstance(out, (str, bytes)) and out else None
    # Audio first: a carrier from dandelion.audio.play() advertises a WAV via
    # _repr_audio_wav_, returning a complete base64-encoded WAV file (the kernel
    # side of the audio contract). Checked before the image/html branches.
    for meth, mime in (("_repr_audio_wav_", "audio/wav"), ("_repr_png_", "image/png"),
                       ("_repr_jpeg_", "image/jpeg")):
        if data := show(meth):
            return {"type": mime, "data": data if isinstance(data, str) else _b64(data)}
    # SVG before HTML: an object offering both (e.g. a vector figure) is sharper
    # as inline SVG than as an <img>. svg markup is text, so it's passed through.
    for meth, mime in (("_repr_svg_", "image/svg+xml"), ("_repr_html_", "text/html")):
        if text := show(meth):
            return {"type": mime, "data": text if isinstance(text, str)
                    else text.decode(errors="replace")}
    return None


def complete_code(dialog: str, code: str, line: int, col: int) -> list:
    """Jupyter-style completions for `code` at (line, col), against the dialog's
    live namespace. jedi introspects the actual objects in the kernel — so after
    you run `import numpy as np`, `np.ar` offers `arange`; `df.` offers columns —
    without executing the code being typed. `line` is 1-based, `col` 0-based
    (jedi's convention). Returns [] if jedi isn't installed or anything goes wrong
    (completion is best-effort; never break typing)."""
    try:
        with _dialog_locks(dialog, timeout=0.3):   # a cell is running: no completions
            import jedi                            # after the wait: slow beside a busy cell
            script = jedi.Interpreter(code, namespaces=[_ns(dialog)])
            comps = script.complete(line, col)
    except Exception:  # noqa: BLE001 — no jedi, or it raised on odd partial source
        return []
    out = []
    for c in comps[:50]:                     # cap: a dropdown needs only so many
        out.append({"name": c.name, "type": c.type})
    return out


def _split_last_expr(code: str, tree: ast.Module):
    """A trailing ';' suppresses the last expression's value, Jupyter-style. The
    statement still runs (side effects, plots) — only its repr is hidden. Returns
    the last-expression AST to eval for its repr, or None. Mutates `tree` (pops the
    trailing Expr) so the exec body no longer double-evaluates it."""
    suppress = code.rstrip().endswith(";")
    if not suppress and tree.body and isinstance(tree.body[-1], ast.Expr):
        return ast.Expression(tree.body.pop().value)
    return None


# Where the cell running on this thread prints. sys.stdout is one per process, and cells
# of different dialogs run at the same time, so it is replaced by a stream that looks up
# the run it is written from. Threads a cell starts have no value here: they print to the
# run that started last.
_OUT: "contextvars.ContextVar[io.StringIO | None]" = contextvars.ContextVar("out", default=None)
_OUT_GUARD = threading.Lock()
_OUT_ACTIVE: list = []                 # the buffers of the runs going on, oldest first
_OUT_SAVED: list = []                  # the process's own (stdout, stderr) meanwhile


class _RunStream(io.TextIOBase):
    encoding = "utf-8"

    def __init__(self, own):
        self._own = own                # the terminal: for prints outside any run

    def writable(self) -> bool:
        return True

    def write(self, s: str) -> int:
        out = _OUT.get()
        if out is None:
            active = _OUT_ACTIVE[-1:]
            out = active[0] if active else self._own
        return out.write(s) if out is not None else len(s)

    def flush(self) -> None:
        if self._own is not None and not _OUT_ACTIVE:
            self._own.flush()


@contextlib.contextmanager
def _capture_output(buf: io.StringIO):
    """Send what this thread prints to `buf` until the block ends."""
    import sys
    with _OUT_GUARD:
        if not _OUT_ACTIVE:
            _OUT_SAVED[:] = [sys.stdout, sys.stderr]
            sys.stdout, sys.stderr = _RunStream(sys.stdout), _RunStream(sys.stderr)
        _OUT_ACTIVE.append(buf)
    token = _OUT.set(buf)
    try:
        yield
    finally:
        _OUT.reset(token)
        with _OUT_GUARD:
            for i, b in enumerate(_OUT_ACTIVE):
                if b is buf:           # by identity
                    del _OUT_ACTIVE[i]
                    break
            if not _OUT_ACTIVE:
                sys.stdout, sys.stderr = _OUT_SAVED


_CELL_RUNS = itertools.count(1)


def _cell_filename(code: str) -> str:
    """A filename of its own for one run's code, with the text kept in linecache, the
    way IPython does. `inspect.getsource` then finds the functions and methods a cell
    defined (libraries that compile a function from its source, such as Kiln's agents,
    need it), and a traceback the user prints shows the cell's lines. mtime None keeps
    `linecache.checkcache` from evicting it: there is no file to compare against. Lines
    are split as the compiler counts them (\n, \r\n, \r), not by str.splitlines,
    which also breaks on U+2028 and form feeds inside strings."""
    name = f"<dialog-cell-{next(_CELL_RUNS)}>"
    lines = io.StringIO(code, newline=None).readlines()
    linecache.cache[name] = (len(code), None, lines, name)
    return name


_BANG_ASSIGN = re.compile(r"^(\s*)([A-Za-z_]\w*)\s*=\s*!(.*)$")
_BANG_LINE = re.compile(r"^(\s*)!(?!=)(.*)$")


def _bang_rewrite(code: str) -> str | None:
    """Rewrite `!cmd` / `x = !cmd` lines into `__dandelion_sh__(...)` calls, one line
    in and one line out so line numbers do not move. None when there is no such line."""
    out, found = [], False
    for line in code.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        m = _BANG_ASSIGN.match(line)
        if m:
            line = f"{m[1]}{m[2]} = __dandelion_sh__({m[3]!r}, capture=True)"
            found = True
        else:
            m = _BANG_LINE.match(line)
            if m:
                line = f"{m[1]}__dandelion_sh__({m[2]!r})"
                found = True
        out.append(line)
    return "\n".join(out) if found else None


def _sh_env() -> dict:
    """Environment for a `!` child: the kernel's own python/pip first on PATH."""
    env = dict(os.environ)
    env["PATH"] = os.path.dirname(sys.executable) + os.pathsep + env.get("PATH", "")
    if sys.prefix != sys.base_prefix:
        env["VIRTUAL_ENV"] = sys.prefix
    env.update(PYTHONUNBUFFERED="1", NO_COLOR="1", TERM="dumb")
    return env


def _kill_group(pgid: int) -> None:
    """SIGTERM the whole process group, wait up to 2 s for it to empty, then SIGKILL
    whatever is left (a child that ignores SIGTERM). Shielded against a second Stop."""
    def alive() -> bool:
        try:
            os.killpg(pgid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return
    deadline = time.monotonic() + 2.0
    try:
        while alive() and time.monotonic() < deadline:
            time.sleep(0.02)
    except BaseException:  # noqa: BLE001 — a second Stop must not skip the SIGKILL
        pass
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _sh(cmd: str, capture: bool = False):
    """Run `cmd` through bash, streaming its output into the cell's stdout (or
    returning it as a list of lines when `capture`). The wait loop polls so the
    async /exec_stop (KeyboardInterrupt) can land; the child's process group is
    then killed."""
    ns = sys._getframe(1).f_globals     # the cell's namespace (no self-referencing ref)
    out = sys.stdout
    chunks: list[str] = []
    sink = chunks.append if capture else out.write
    proc = subprocess.Popen(
        [shutil.which("bash") or "/bin/sh", "-c", cmd],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
        start_new_session=True, env=_sh_env())

    def _read() -> None:
        dec = codecs.getincrementaldecoder("utf-8")(errors="replace")
        while True:
            data = proc.stdout.read1(4096)
            if not data:
                break
            sink(dec.decode(data))
        tail = dec.decode(b"", final=True)
        if tail:
            sink(tail)

    # In this run's context: a bare thread would print to whichever run started last.
    reader = threading.Thread(target=contextvars.copy_context().run, args=(_read,),
                              daemon=True)
    reader.start()
    try:
        while proc.poll() is None:
            time.sleep(0.05)
        # A backgrounded child (`cmd &`) can hold the pipe open after bash exits;
        # give the output a moment to drain, then let the cell finish.
        deadline = time.monotonic() + 1.0
        while reader.is_alive() and time.monotonic() < deadline:
            reader.join(0.05)
    except BaseException:
        _kill_group(proc.pid)
        proc.wait()
        reader.join(timeout=2)
        raise
    if ns is not None:
        ns["_exit_code"] = proc.returncode
    if proc.returncode:
        out.write(f"[exit {proc.returncode}]\n")
    if capture:
        return "".join(chunks).splitlines()
    return None


_CELL_FILE = re.compile(r"<dialog-cell-\d+>")
_LIB_DIR = re.compile(r"^.*/(?:site-packages|lib/python3\.\d+)/")     # numpy/linalg/_linalg.py is enough
_FRAME = re.compile(r'^( *)File "(This cell|An earlier cell)", (line \d+)(?:, in <module>)?', re.M)
_SKIPPED = re.compile(r'^( *)File "<skipped>", line (\d+), in steps$', re.M)


def _error_line(e: BaseException) -> str:
    try:
        return f"{type(e).__name__}: {e}"
    except Exception:  # noqa: BLE001 — a cell's own class whose __str__ fails
        return f"{type(e).__name__}: <exception str() failed>"


def _error_text(e: BaseException, filename: str, code: str, modname: str) -> str:
    """The error as the cell shows it: which line failed, how the code got there, and
    last the error itself. This server's own frames are left out, cells are named instead
    of their made-up file names, and a long way through a library keeps its last steps."""
    def label(f: str | None) -> str | None:
        if f == filename:
            return "This cell"
        return "An earlier cell" if _CELL_FILE.fullmatch(f or "") else _LIB_DIR.sub("", f or "")

    def tidy(te, seen: set) -> None:
        if te is None or id(te) in seen:
            return
        seen.add(id(te))
        frames, library = [], []

        def flush() -> None:
            if len(library) > 3:
                n = len(library) - 2
                frames.append(traceback.FrameSummary("<skipped>", n, "steps", line="", lookup_line=False))
                del library[:n]
            frames.extend(library)
            library.clear()
        for f in te.stack or ():
            f.line                               # read the text while the file name is real
            if f.filename == _execute.__code__.co_filename:
                continue
            if _CELL_FILE.fullmatch(f.filename):
                flush()
                f.filename = label(f.filename)
                frames.append(f)
            else:
                f.filename = label(f.filename)
                library.append(f)
        flush()
        te.stack = traceback.StackSummary.from_list(frames) if frames else None
        if getattr(te, "filename", None):        # a SyntaxError names its file itself
            te.filename = label(te.filename)
            if "__dandelion_sh__" in (te.text or ""):        # show the `!` line as typed
                lines = code.splitlines()
                n = int(te.lineno or 0)
                te.text, te.offset = (lines[n - 1] if 0 < n <= len(lines) else ""), None
        tidy(te.__cause__, seen)
        tidy(te.__context__, seen)
        for sub in getattr(te, "exceptions", None) or ():
            tidy(sub, seen)

    try:
        te = traceback.TracebackException.from_exception(e)
        tidy(te, set())
        text = "".join(te.format()).rstrip("\n")
    except Exception as e2:  # noqa: BLE001 — never lose the error to its own formatting
        _dbg(f"_error_text: {_error_line(e2)}")
        return _error_line(e)
    text = _FRAME.sub(r"\1\2, \3", text)
    text = _SKIPPED.sub(r"\1… \2 more steps inside libraries", text)
    return re.sub(rf"^{re.escape(modname)}\.", "", text, flags=re.M)    # a class defined in a cell


def _execute(dialog: str, code: str, buf: io.StringIO, rich_out: list) -> str | None:
    """Core execution shared by the sync (`run_code`) and async (`exec_start`)
    paths. Parses `code`, execs it into the dialog namespace, evals a trailing
    expression for its repr, and captures matplotlib figures — writing text output
    incrementally into `buf` (so a poller can see partial output) and rich outputs
    into `rich_out`.

    MUST be called while holding `_dialog_locks(dialog)`. Returns an error string
    (or None on success). A KeyboardInterrupt (the async /exec_stop path) is NOT
    caught here — it propagates to the caller so the async worker can mark the run
    interrupted; this matches the original run_code, which never caught it either.
    """
    run_code_src = code
    try:
        tree = ast.parse(code, mode="exec")
    except SyntaxError as e:
        tree, problem = None, e
        rewritten = _bang_rewrite(code)
        if rewritten is not None:
            try:
                tree = ast.parse(rewritten, mode="exec")
                run_code_src = rewritten
            except SyntaxError as e2:
                problem = e2    # the rewrite keeps line numbers: report the real error
        if tree is None:
            problem.filename = "This cell"
            problem.__traceback__ = problem.__context__ = None     # only our own parsing
            buf.write(_error_text(problem, "This cell", code, _modname(dialog)))
            return f"{type(problem).__name__}: {problem}"
    last_expr = _split_last_expr(run_code_src, tree)
    filename = _cell_filename(code)       # the ORIGINAL source: tracebacks show `!ls`
    ns = _ns(dialog)
    ns["__dandelion_sh__"] = _sh
    err = None
    # The windows this cell opens belong to its dialog: a kernel restart closes them. (Two
    # dialogs opening one at the same moment can swap theirs: Kiln doesn't say who asked.)
    others = {id(w) for w in _kiln_windows()}
    try:
        with _capture_output(buf):
            # plt.show() is a no-op under the headless Agg backend, but matplotlib
            # still warns "FigureCanvasAgg is non-interactive…" to stderr — pure
            # noise here, since _capture_figs() renders the figure inline anyway.
            # Set for the whole process: catch_warnings is not safe across threads.
            warnings.filterwarnings("ignore", message="FigureCanvasAgg is non-interactive")
            # dont_inherit: cells must not get this file's `annotations` future import
            exec(compile(tree, filename, "exec", dont_inherit=True), ns)
            if last_expr is not None:
                val = eval(compile(last_expr, filename, "eval", dont_inherit=True), ns)
                if val is not None:
                    r = _rich_repr(val)
                    if r:
                        rich_out.append(r)
                    else:
                        print(repr(val), file=buf)
    except (Exception, SystemExit) as e:  # noqa: BLE001 — surface kernel errors as output
        if buf.getvalue() and not buf.getvalue().endswith("\n"):
            buf.write("\n")
        err = _error_line(e)
        print(err if isinstance(e, SystemExit) else _error_text(e, filename, code, _modname(dialog)),
              file=buf)
        _dbg(f"_execute: exec/eval raised: {err}")
    finally:                                # also when stopped
        opened = _kiln_windows()
        ns["__dandelion_windows__"] = [w for w in opened if id(w) not in others
                                       or w in ns.get("__dandelion_windows__", ())]
    rich_out[:0] = _capture_figs()         # plots created during the cell, newest cell-state
    return err


def run_code(dialog: str, code: str) -> tuple[str, list]:
    """Execute code in the dialog's namespace (synchronous, blocking).

    Returns (text, rich) where text is stdout/stderr plus the last expression's
    repr, and rich is a list of MIME-typed outputs (plots, images, dataframes).
    """
    buf = io.StringIO()
    rich: list = []
    with _dialog_locks(dialog):        # serialize exec/complete against this namespace
        _execute(dialog, code, buf, rich)
    return buf.getvalue().rstrip("\n"), rich


# ---- Async / interruptible execution ----------------------------------------
# The synchronous /exec above is one blocking HTTP call: a long-running cell (a
# training loop on the H100) shows NOTHING until it finishes — tqdm is useless and
# there's no way to stop it. The async path fixes both: /exec_start spawns a worker
# thread that streams stdout/stderr into a per-run buffer, /exec_poll snapshots it
# ~live, and /exec_stop raises KeyboardInterrupt in the worker.
RUNS: dict[str, "RunState"] = {}
# Finished runs replaced by a newer one in their dialog, kept a little so a page that
# polls late still gets its own cell's output.
_FINISHED: "collections.deque[RunState]" = collections.deque(maxlen=8)
_RUNS_GUARD = threading.Lock()


class RunState:
    """One async run for a dialog. The worker thread writes output into `buf`
    incrementally; pollers read a snapshot. `_lock` guards the done/error/rich
    flags for a consistent cross-thread read (the StringIO itself is fine to read
    under the GIL)."""

    def __init__(self, dialog: str, code: str):
        import uuid
        self.run_id = uuid.uuid4().hex[:12]
        self.dialog = dialog
        self.code = code
        self.buf = io.StringIO()
        self.rich: list = []
        self.done = False
        self.error: str | None = None
        self.interrupted = False
        self.thread: threading.Thread | None = None
        self.thread_id: int | None = None
        self._lock = threading.Lock()

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "output": self.buf.getvalue().rstrip("\n"),
                "done": self.done,
                # rich (plots/images) is only complete once the run finishes.
                "rich": list(self.rich) if self.done else [],
                "error": self.error,
                "interrupted": self.interrupted,
            }


def _run_worker(run: "RunState") -> None:
    """Worker-thread body: acquire the dialog lock (cooperating with the sync
    /exec, /complete, /reset paths) and run the code, streaming output into the
    RunState buffer. A KeyboardInterrupt injected by /exec_stop marks the run
    interrupted."""
    run.thread_id = threading.get_ident()
    try:
        with _dialog_locks(run.dialog):
            err = _execute(run.dialog, run.code, run.buf, run.rich)
        with run._lock:
            run.error = err
    except KeyboardInterrupt:                  # said in the output: it is not all there
        text = run.buf.getvalue()
        run.buf.write("KeyboardInterrupt" if not text or text.endswith("\n") else "\nKeyboardInterrupt")
        with run._lock:
            run.interrupted = True
            run.error = "KeyboardInterrupt"
    except BaseException as e:  # noqa: BLE001 — a worker must never die silently
        run.buf.write(f"{type(e).__name__}: {e}")
        with run._lock:
            run.error = f"{type(e).__name__}: {e}"
        _dbg(f"_run_worker: {type(e).__name__}: {e}")
    finally:
        with run._lock:
            run.done = True


def exec_start(dialog: str, code: str) -> str | None:
    """Start an async run of `code` in `dialog`. Returns its run_id, or None when a
    run is still active there: `code` was NOT started. (Handing back the active run's
    id would make the caller show, and save, that run's output as this code's.)"""
    with _RUNS_GUARD:
        existing = RUNS.get(dialog)
        if existing is not None and not existing.done:
            return None                       # busy
        if existing is not None:              # its result may not have been fetched yet
            _FINISHED.append(existing)
        run = RunState(dialog, code)
        RUNS[dialog] = run
    t = threading.Thread(target=_run_worker, args=(run,), daemon=True)
    run.thread = t
    t.start()
    return run.run_id


def _find_run(dialog: str, run_id: str) -> "RunState | None":
    """The run with this id, wherever it is now: replaced by a newer run, or started
    before its dialog was renamed."""
    with _RUNS_GUARD:
        runs = [RUNS.get(dialog), *RUNS.values(), *_FINISHED]
    return next((r for r in runs if r is not None and r.run_id == run_id), None)


def exec_poll(dialog: str, run_id: str) -> dict:
    """Non-blocking snapshot of a run's buffer: {output, done, rich, error,
    interrupted}. rich is only populated once done. Unknown run → done+error."""
    run = _find_run(dialog, run_id)
    if run is None:
        return {"output": "", "done": True, "rich": [],
                "error": "unknown run", "interrupted": False}
    return run.snapshot()


def _async_raise(thread_id: int, exctype) -> bool:
    """Raise `exctype` asynchronously in the thread with id `thread_id` via CPython's
    C API.

    KNOWN LIMITATION: PyThreadState_SetAsyncExc only delivers the exception at a
    Python *bytecode boundary*. A thread blocked inside a C extension call (a
    numpy/torch matmul, time.sleep, a blocking socket read) will NOT be interrupted
    until control returns to the Python interpreter loop. Pure-Python loops (the
    common `while True`/training-loop case) interrupt promptly."""
    res = ctypes.pythonapi.PyThreadState_SetAsyncExc(
        ctypes.c_long(thread_id), ctypes.py_object(exctype))
    if res > 1:
        # We hit more than one thread (shouldn't happen for a real tid) — undo it so
        # we don't leave a pending exception in an unrelated thread.
        ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_long(thread_id), None)
    return res == 1


def exec_stop(dialog: str, run_id: str) -> dict:
    """Interrupt an active run by raising KeyboardInterrupt in its worker thread.
    Returns {ok, done}. A no-op (ok=True) if the run is unknown or already done."""
    run = _find_run(dialog, run_id)
    if run is None:
        return {"ok": False, "error": "unknown run"}
    if run.done:
        return {"ok": True, "done": True}
    tid = run.thread_id
    delivered = _async_raise(tid, KeyboardInterrupt) if tid is not None else False
    return {"ok": True, "done": False, "delivered": delivered}


RESET_WAIT_S = 2.0              # how long a restart waits for the running cell to stop


def reset_kernel(dialog: str) -> None:
    """Restart a dialog's kernel: stop its running cell and drop its namespace.

    A cell stuck inside a C call can't be interrupted (see _async_raise). It is left
    behind instead of waited for: it keeps the old namespace and the old lock, and the
    dialog gets new ones, so the restart always works."""
    with _RUNS_GUARD:
        run = RUNS.get(dialog)
    if run is not None and not run.done:
        exec_stop(dialog, run.run_id)
        if run.thread is not None:
            run.thread.join(RESET_WAIT_S)
    try:
        with _dialog_locks(dialog, timeout=0.5):
            _drop_kernel(dialog)
    except DialogBusy:
        _drop_kernel(dialog)
    with _LOCKS_GUARD:                       # recreated on next use
        _LOCKS.pop(dialog, None)
    with _RUNS_GUARD:
        if run is not None and RUNS.get(dialog) is run:
            _FINISHED.append(RUNS.pop(dialog))         # a page may still poll it
    if run is not None and not run.done:
        run.buf.write("[kernel restarted while this cell was running]")
        with run._lock:
            run.interrupted, run.error, run.done = True, "kernel restarted", True


def _drop_kernel(dialog: str) -> None:
    import sys
    ns = KERNELS.pop(dialog, None)
    for w in (ns or {}).get("__dandelion_windows__", ()):     # closing one can take seconds
        threading.Thread(target=_close_window, args=(w,), daemon=True).start()
    CLI_SESSIONS.pop(dialog, None)
    CODEX_SESSIONS.pop(dialog, None)
    # The backing module still references the whole namespace via sys.modules: drop it
    # too, or a restart frees nothing. Only this dialog's: names can share a slug.
    mod = sys.modules.get(_modname(dialog))
    if mod is not None and (ns is None or mod.__dict__ is ns):
        sys.modules.pop(_modname(dialog), None)


# Variable/expression injection: $`expr` in a prompt is evaluated against the
# dialog's live namespace and replaced with the value, fresh each send — SolveIt's
# way of putting real kernel values in front of the AI ($`df.shape`, $`len(rows)`).
_INJECT_RE = re.compile(r"\$`([^`]+)`")
_INJECT_LIMIT = 4000            # cap a single injected value so one big object
                               # (a whole DataFrame) can't blow the prompt open.


def _inject_str(val) -> str:
    """Render an injected value as text. str() gives the f-string-like form the
    user expects ($`name` reads like {name}); oversized values are truncated."""
    s = str(val)
    if len(s) <= _INJECT_LIMIT:
        return s
    return s[:_INJECT_LIMIT] + f"… [+{len(s) - _INJECT_LIMIT} chars truncated]"


def inject_vars(dialog: str, content: str) -> tuple[str, list]:
    """Replace every $`expr` in `content` with its value from the dialog's kernel
    namespace. Returns (resolved, warnings). Each expression is eval'd fresh (so
    it reflects current state); a failing one is left as a visible marker and its
    error collected, mirroring SolveIt (it never aborts the prompt)."""
    if "$`" not in content:
        return content, []
    warnings_: list = []

    def repl(m, ns):
        expr = m.group(1).strip()
        try:
            val = eval(compile(expr, "<inject>", "eval", dont_inherit=True), ns)   # noqa: S307 — user's own prompt
            return _inject_str(val)     # str(val) can itself raise (broken __str__) — guard it too
        except Exception as e:  # noqa: BLE001 — surface, don't crash the prompt
            warnings_.append(f"{expr}: {type(e).__name__}: {e}")
            _dbg(f"inject_vars: `{expr}` failed: {type(e).__name__}: {e}")
            return f"[unresolved `{expr}`: {type(e).__name__}]"

    try:
        with _dialog_locks(dialog, timeout=5):   # a stable namespace, not one mid-exec
            ns = _ns(dialog)
            return _INJECT_RE.sub(lambda m: repl(m, ns), content), warnings_
    except DialogBusy:
        return (_INJECT_RE.sub(lambda m: f"[unresolved `{m.group(1).strip()}`: a cell is running]",
                               content), ["a cell is still running"])


# Default API model per provider; override with env (e.g. OPENAI_MODEL=gpt-4.1).
MODEL_NAMES = {
    **API_MODELS,                              # Claude: dandelion/models.py
    "codex": os.environ.get("OPENAI_MODEL", "gpt-6-luna"),
    "glm": os.environ.get("ZHIPU_MODEL", "glm-4"),
}


# Per answer, thinking included: current models think before they write, and with a small
# cap the thinking can use it all and leave no answer.
MAX_TOKENS = 16_000

# Subscription-backed Claude (the `claude` CLI), installed Codex CLI, and the
# shared notebook-context preamble live in dandelion.*_cli modules, so the web
# app's streaming path and this server's blocking path share the same prompt
# contract.
CLI_MODELS = claude_cli.CLI_MODELS
CODEX_CLI_MODELS = codex_cli.CLI_MODELS
CLI_SESSIONS = claude_cli.CLI_SESSIONS     # same dict the app's SSE path advances
CODEX_SESSIONS = codex_cli.CODEX_SESSIONS
_system = claude_cli.system                # preamble + context, used by the API callers
_wants_diagram = claude_cli._wants_diagram # just-in-time diagram conventions — the CLI
_DIAGRAM_GUIDANCE = claude_cli._DIAGRAM_GUIDANCE  # path attaches these in _build_cmd


def _is_claude_cli_model(model: str | None) -> bool:
    return claude_cli.is_cli_model(model)     # not claude-api-*: an API key, not the CLI


def _is_codex_cli_model(model: str | None) -> bool:
    return codex_cli.is_cli_model(model)


def _call_claude(key: str, content: str, context: str = "", mode: str | None = None,
                 model: str = "claude") -> str:
    import anthropic
    client = anthropic.Anthropic(api_key=key)
    kw = {"model": MODEL_NAMES.get(model) or api_model(model), "max_tokens": MAX_TOKENS,
          "messages": [{"role": "user", "content": content}]}
    sysmsg = _system(context, mode)
    if sysmsg:
        kw["system"] = sysmsg
    r = client.messages.create(**kw)
    # Not content[0]: models that think (ANTHROPIC_MODEL can pick one) put a thinking
    # block first.
    text = "".join(b.text for b in r.content if b.type == "text")
    return text or f"[no answer: the model stopped with {r.stop_reason!r}]"


def _call_openai(key: str, content: str, context: str = "", mode: str | None = None) -> str:
    from openai import OpenAI
    client = OpenAI(api_key=key)
    msgs = [{"role": "user", "content": content}]
    sysmsg = _system(context, mode)
    if sysmsg:
        msgs.insert(0, {"role": "system", "content": sysmsg})
    # max_completion_tokens: the reasoning-tier models (o*/gpt-5*) reject the
    # legacy max_tokens param; the newer name works across all current models.
    r = client.chat.completions.create(
        model=MODEL_NAMES["codex"], max_completion_tokens=MAX_TOKENS, messages=msgs,
    )
    return r.choices[0].message.content


def _call_zhipu(key: str, content: str, context: str = "", mode: str | None = None) -> str:
    from zai import ZhipuAiClient          # the open.bigmodel.cn endpoint, as before
    client = ZhipuAiClient(api_key=key)
    msgs = [{"role": "user", "content": content}]
    sysmsg = _system(context, mode)
    if sysmsg:
        msgs.insert(0, {"role": "system", "content": sysmsg})
    r = client.chat.completions.create(model=MODEL_NAMES["glm"], messages=msgs)
    return r.choices[0].message.content


CALLERS = {"claude": _call_claude, "codex": _call_openai, "glm": _call_zhipu,
           "claude-api-opus": functools.partial(_call_claude, model="claude-api-opus"),
           "claude-api-fable": functools.partial(_call_claude, model="claude-api-fable")}
SDK_MODULE = {"claude": "anthropic", "claude-api-opus": "anthropic",
              "claude-api-fable": "anthropic", "codex": "openai", "glm": "zai"}


def run_prompt(dialog: str, content: str, model: str, context: str = "",
               mode: str | None = None) -> str:
    """Route a prompt to its provider using the key from the shared secrets store
    (Settings page or env). `context` is the serialized notebook (cells above the
    prompt); it's passed to the model as a system preamble. `mode` selects the AI
    persona (learning/concise/standard). All three providers make real calls when
    keyed."""
    import importlib

    if _is_claude_cli_model(model):       # subscription-backed Claude (no API key)
        return claude_cli.call(dialog, content, context, model=model, mode=mode)
    if _is_codex_cli_model(model):        # installed Codex CLI (no Dandelion API key)
        return codex_cli.call(dialog, content, context, model=model, mode=mode)

    if _wants_diagram(content):           # mirror the CLI path: attach the diagram
        content += _DIAGRAM_GUIDANCE      # conventions to the turn that asks for one

    try:
        from dandelion.secrets_store import key_for_model, PROVIDERS
        api_key = key_for_model(model)
        label = PROVIDERS.get(model, (model, ""))[0]
    except Exception:  # noqa: BLE001 — never let key lookup break execution
        api_key, label = None, model

    caller = CALLERS.get(model)
    if caller is None and api_model(model):   # another model the Anthropic key can use
        label, caller = "Anthropic", functools.partial(_call_claude, model=model)
    if api_key and caller:
        sdk = SDK_MODULE.get(model, "anthropic")
        try:                                  # is the SDK actually installed?
            importlib.import_module(sdk)
        except ImportError:
            return (f"[{label}] {sdk} SDK not installed — run `uv sync` and restart the "
                    f"kernel server to enable live {label} calls.")
        try:                                  # real provider call
            return caller(api_key, content, context, mode)
        except Exception as e:  # noqa: BLE001 — surface provider/runtime errors in the UI
            return f"[{label} error: {e}]"

    # list() is atomic: no need to wait for a running cell
    known = [k for k in list(_ns(dialog)) if not k.startswith("__")]
    bits = [f"notebook context: {len(context)} chars"] if context else []
    if known:
        bits.append(f"kernel vars: {', '.join(known)}")
    detail = f" ({'; '.join(bits)})" if bits else ""
    return f"[{label}] no API key — add one in Settings to enable live replies.{detail}"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):  # quiet
        pass

    def _send(self, code: int, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else (
            json.dumps(body).encode() if ctype == "application/json" else body.encode()
        )
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _authorized(self) -> bool:
        return _check_auth(_AUTH_TOKEN, self.headers.get("Cookie", ""))

    def _host_ok(self):
        raw = (self.headers.get("Host", "") or "").strip()
        if raw.startswith("["):                       # [::1] or [::1]:5001
            host = raw[1:raw.index("]")] if "]" in raw else raw
        elif raw.count(":") == 1:                     # host:port
            host = raw.rsplit(":", 1)[0]
        else:
            host = raw                                 # bare host, or bare IPv6
        return host in {"127.0.0.1", "localhost", "::1"}

    def _same_site(self) -> bool:
        """False for a request a web page on another site made the browser send. The
        Host check can't catch those (the page really does address localhost), and a
        text/plain POST needs no CORS preflight, so without this any page you visit
        could reach /exec. Same rule as the web UI's _LocalGuard: non-browser clients
        (the UI's own backend, scripts) send neither header and pass."""
        sfs = self.headers.get("Sec-Fetch-Site")
        if sfs and sfs not in ("same-origin", "none"):
            return False
        origin = self.headers.get("Origin")
        if not origin:
            return True
        try:
            return urlsplit(origin).netloc == self.headers.get("Host", "")
        except ValueError:                            # malformed Origin: refuse
            return False

    def do_GET(self):
        if not self._host_ok():
            return self._send(403, {"error": "forbidden host"})
        if not self._same_site():
            return self._send(403, {"error": "forbidden: cross-site request"})
        if not self._authorized():
            return self._send(403, {"error": "unauthorized — bad or missing _solveit token"})
        if self.path.rstrip("/") == "/test_route":
            return self._send(200, "here", ctype="text/plain")
        if self.path.rstrip("/") == "/health":
            return self._send(200, {"ok": True, "dialogs": list(KERNELS)})
        if self.path.split("?", 1)[0].rstrip("/") == "/exec_poll":
            from urllib.parse import urlparse, parse_qs
            q = parse_qs(urlparse(self.path).query)
            dialog = q.get("dialog", ["default"])[0]
            run_id = q.get("run_id", [""])[0]
            return self._send(200, exec_poll(dialog, run_id))
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self._host_ok():
            return self._send(403, {"error": "forbidden host"})
        if not self._same_site():
            return self._send(403, {"error": "forbidden: cross-site request"})
        if not self._authorized():
            return self._send(403, {"error": "unauthorized — bad or missing _solveit token"})
        n = int(self.headers.get("Content-Length", 0))
        try:
            payload = json.loads(self.rfile.read(n) or b"{}")
        except json.JSONDecodeError:
            return self._send(400, {"error": "bad json"})
        path = self.path.rstrip("/")
        if path == "/exec":
            out, rich = run_code(payload.get("dialog", "default"), payload.get("code", ""))
            return self._send(200, {"output": out, "rich": rich})
        if path == "/exec_start":
            run_id = exec_start(payload.get("dialog", "default"), payload.get("code", ""))
            return self._send(200, {"run_id": run_id, "busy": run_id is None})
        if path == "/exec_stop":
            r = exec_stop(payload.get("dialog", "default"), payload.get("run_id", ""))
            return self._send(200, r)
        if path == "/complete":
            comps = complete_code(payload.get("dialog", "default"), payload.get("code", ""),
                                  int(payload.get("line", 1)), int(payload.get("col", 0)))
            return self._send(200, {"completions": comps})
        if path == "/prompt":
            dlg = payload.get("dialog", "default")
            content, _warns = inject_vars(dlg, payload.get("content", ""))
            out = run_prompt(dlg, content, payload.get("model", "claude"),
                             payload.get("context", ""), payload.get("mode"))
            return self._send(200, {"output": out, "model": payload.get("model", "claude")})
        if path == "/eval":
            content, warns = inject_vars(payload.get("dialog", "default"),
                                         payload.get("content", ""))
            return self._send(200, {"content": content, "warnings": warns})
        if path == "/syspath":
            # Make a built library importable in the kernel: put its dir on
            # sys.path (process-global, so it's importable from every dialog).
            import sys
            p = (payload.get("path") or "").strip()
            added = bool(p) and p not in sys.path
            if added:
                sys.path.insert(0, p)
            return self._send(200, {"ok": bool(p), "added": added, "path": p})
        if path == "/reset":
            reset_kernel(payload.get("dialog", ""))
            return self._send(200, {"ok": True})
        if path == "/rename":
            old, new = payload.get("old", ""), payload.get("new", "")
            with _dialog_locks(old, new):     # hold both ends across the move
                if old in KERNELS and new:
                    KERNELS[new] = KERNELS.pop(old)
                if old in CLI_SESSIONS and new:  # carry the session to the new name
                    CLI_SESSIONS[new] = CLI_SESSIONS.pop(old)
                if old in CODEX_SESSIONS and new:
                    CODEX_SESSIONS[new] = CODEX_SESSIONS.pop(old)
            return self._send(200, {"ok": True})
        return self._send(404, {"error": "not found"})


def main():
    # Headless-safe plotting: a server has no display, so default matplotlib to
    # the Agg backend. User code can still save figures with plt.savefig(...).
    os.environ.setdefault("MPLBACKEND", "Agg")
    global _AUTH_TOKEN
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=5001)
    ap.add_argument("--token", default=os.environ.get("DANDELION_KERNEL_TOKEN"),
                    help="require this _solveit cookie on every request "
                         "(mandatory when binding off-loopback)")
    args = ap.parse_args()

    if args.token:
        _AUTH_TOKEN = args.token
    elif not _is_loopback(args.host):
        # /exec runs arbitrary code; refuse to expose it unauthenticated.
        ap.error(f"refusing to bind {args.host} without --token — that would expose "
                 f"unauthenticated code execution. Pass --token (or set "
                 f"DANDELION_KERNEL_TOKEN), or bind 127.0.0.1.")

    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    auth = "token required" if _AUTH_TOKEN else "open (loopback only)"
    print(f"SolveIt kernel server on http://{args.host}:{args.port}  [{auth}]  (Ctrl-C to stop)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")


if __name__ == "__main__":
    main()
