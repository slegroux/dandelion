"""Dandelion — a clean, Claude-desktop-style interface for SolveIt.

Run:
    DANDELION_TARGET=kernel uv run python -m dandelion.cli serve   # then open http://localhost:8000

The whole point: the target switcher in the top-right flips between your laptop
('local') and the H100 ('h100'). Everything else stays identical.
"""
from __future__ import annotations

import base64
import contextvars
import functools
import hmac
import html
import ipaddress
import itertools
import json
import logging
import os
import re
import secrets
import shlex
import threading
import time
from datetime import date
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote

import anyio.to_thread
from fasthtml.common import *
from starlette.datastructures import UploadFile

from .targets import (get_target, list_targets, list_models, target_label,
                      effective_default_model, save_default_model)
from .client import (connect, save_failure, build_context, collect_images, count_image_outputs,
                     est_tokens, _InMemoryBackend, MockBackend, HttpKernelBackend, KernelBusy)
from .claude_cli import (stream as stream_claude, call as call_claude,
                         cost_for, AI_MODES, DEFAULT_MODE)
from .codex_cli import stream as stream_codex, RETIRED_LABELS
from . import secrets_store, export, libraries, nbdev_export, scaffold, datadir
from . import claude_cli, client as clientlib, codex_cli, models as modelslib
from . import groups as groupslib
from . import paper as paperlib
# Shared allowlist sanitizer (drops <script>, event handlers, javascript: URLs
# while keeping tables/plots) — the same one the blog publisher uses. Rich cell
# outputs are untrusted (dialogs move between installs via backup/restore), so the live
# view sanitizes too, not just published posts.
from .blog import _sanitize as _sanitize_rich


def _dbg(msg):
    """Log to stderr only when DANDELION_DEBUG is truthy, so the broad
    `except ... # noqa: BLE001` handlers that silently degrade become
    diagnosable without changing default (flag-unset) behavior."""
    if os.environ.get("DANDELION_DEBUG"):
        import sys
        print(f"[dandelion] {msg}", file=sys.stderr)


# ---- code highlighting (server-side; works offline, no CDN) -----------------
try:
    from pygments import highlight as _pyg_highlight
    from pygments.lexers import get_lexer_by_name, PythonLexer
    from pygments.formatters import HtmlFormatter
    from pygments.util import ClassNotFound
    from pygments.lexer import inherit as _inherit
    from pygments.token import Comment as _Comment

    class _ShellPythonLexer(PythonLexer):
        """Python, plus `!cmd` shell lines (run by the kernel) as one command token."""
        tokens = {"root": [(r"^[ \t]*!(?!=).*\n?", _Comment.Preproc), _inherit]}  # noqa: RUF012

    # Token.Error maps to "" in both themes below: a lexer emits Error for any
    # char it can't tokenise (box-drawing, math, arrows), which is what ASCII-art
    # diagrams in an answer are made of, and the default red box looks broken.
    from pygments.style import Style as _PygStyle
    from pygments import token as _T

    class _DarkCodeStyle(_PygStyle):
        """Dark code theme: One Dark hues on the CDS dark surface (#1A1A19). Mirrored for CodeMirror in app.css (.cm-s-monokai
        overrides), so a cell looks the same rendered and while editing."""
        background_color = "#1A1A19"
        highlight_color = "#2A2A28"
        styles = {
            _T.Token: "#E6E4DC", _T.Text: "#E6E4DC", _T.Error: "",
            _T.Comment: "italic #8B8A84", _T.Comment.Preproc: "#8B8A84",
            _T.Keyword: "#C678DD", _T.Keyword.Constant: "#E5C07B", _T.Keyword.Type: "#E5C07B",
            _T.Operator: "#C9C6BC", _T.Operator.Word: "#C678DD", _T.Punctuation: "#A9A69C",
            _T.Name: "#E6E4DC", _T.Name.Builtin: "#56B6C2", _T.Name.Builtin.Pseudo: "#E06C75",
            _T.Name.Function: "#61AFEF", _T.Name.Function.Magic: "#61AFEF",
            _T.Name.Class: "bold #E5C07B", _T.Name.Decorator: "#56B6C2",
            _T.Name.Exception: "#E06C75", _T.Name.Namespace: "#E6E4DC",
            _T.Name.Attribute: "#E6E4DC", _T.Name.Variable.Magic: "#E06C75",
            _T.String: "#98C379", _T.String.Doc: "italic #98C379", _T.String.Escape: "#56B6C2",
            _T.String.Interpol: "#56B6C2", _T.String.Affix: "#C678DD",
            _T.Number: "#D19A66",
            _T.Generic.Emph: "italic", _T.Generic.Strong: "bold",
            _T.Generic.Deleted: "#E06C75", _T.Generic.Inserted: "#98C379",
        }

    class _LightCodeStyle(_PygStyle):
        """Illustrative code in answers/notes: the Claude desktop code palette (sampled
        from the app) on the page white, like cells;
        all at AA contrast. Keep background_color in sync
        with --md-code-bg in app.css."""
        background_color = "#FEFDFD"
        styles = {
            _T.Token: "#14181E", _T.Text: "#14181E", _T.Error: "",
            _T.Comment: "italic #737373", _T.Comment.Preproc: "#737373",
            _T.Keyword: "#8032C2", _T.Keyword.Constant: "#8032C2", _T.Keyword.Type: "#B34A00",
            _T.Operator: "#14181E", _T.Operator.Word: "#8032C2", _T.Punctuation: "#14181E",
            _T.Name: "#14181E", _T.Name.Builtin: "#0051C1", _T.Name.Builtin.Pseudo: "#2C313A",
            _T.Name.Function: "#0051C1", _T.Name.Function.Magic: "#0051C1",
            _T.Name.Class: "#B34A00", _T.Name.Decorator: "#0051C1",
            _T.Name.Exception: "#B34A00", _T.Name.Variable.Magic: "#0051C1",
            _T.String: "#017F00", _T.String.Doc: "#017F00", _T.String.Escape: "#008080",
            _T.String.Interpol: "#0051C1", _T.String.Affix: "#8032C2",
            _T.Number: "#008080",
            _T.Generic.Emph: "italic", _T.Generic.Strong: "bold",
            _T.Generic.Deleted: "#B34A00", _T.Generic.Inserted: "#017F00",
        }

    _pyg_fmt_light = HtmlFormatter(noclasses=True, style=_LightCodeStyle)

    class _LightRunStyle(_LightCodeStyle):
        """Runnable cells in light mode: the same palette on white (--code-bg)."""
        background_color = "#FEFDFD"
        highlight_color = "#F2F2F0"

    # Runnable code cells follow the theme: token *classes* (not inline colours),
    # styled by two generated stylesheets, light by default and dark under
    # prefers-color-scheme. What marks a cell as runnable is its frame (see
    # .code-view in app.css), not an inverted background. Illustrative code in an
    # answer/note stays inline-styled and flat (_pyg_fmt_light).
    _pyg_fmt = HtmlFormatter(style=_LightRunStyle)

    def _scoped_defs(fmt, scope: str) -> str:
        # get_style_defs also emits unscoped `pre {…}` / linenos rules; keep only ours
        return "\n".join(ln for ln in fmt.get_style_defs(scope).splitlines() if ln.startswith(scope))

    _PYG_RUN_CSS = (_scoped_defs(_pyg_fmt, ".code-view .highlight")
                    + "\n@media (prefers-color-scheme: dark){\n"
                    + _scoped_defs(HtmlFormatter(style=_DarkCodeStyle), ".code-view .highlight")
                    + "\n}")

    def _highlight(src: str, lang: str = "", fmt=None) -> str:
        """Highlight `src` with Pygments. No language → Python (this is a Python
        notebook); an unknown language → plain text. `fmt` selects the palette,
        defaulting to the class-based, theme-following style of runnable cells."""
        try:
            lexer = get_lexer_by_name(lang) if lang not in ("", "python") else _ShellPythonLexer()
        except ClassNotFound:
            lexer = get_lexer_by_name("text")
        return _pyg_highlight(src or "", lexer, fmt or _pyg_fmt)

    def render_code(src: str):
        return NotStr(_highlight(src, "python"))

    def _highlight_md(src: str, lang: str = "") -> str:
        """Highlight a markdown-embedded (non-runnable) code block on the light
        palette, so it's visually distinct from a runnable code cell. An untagged
        fence (``` with no language) is treated as plain text rather than Python —
        it's usually ASCII art or console output, not code to tokenise."""
        return _highlight(src, lang or "text", _pyg_fmt_light)
except Exception as e:  # noqa: BLE001 — degrade to a plain code block if pygments is missing
    _dbg(f"pygments unavailable; plain code blocks: {e}")
    _PYG_RUN_CSS = ""

    def _highlight(src: str, lang: str = "", fmt=None) -> str | None:
        return None

    def _highlight_md(src: str, lang: str = "") -> str | None:
        return None

    def render_code(src: str):
        return Pre(src or "", cls="code")


# A bare `direction TD` statement only ever appears *inside* a subgraph (the
# top-level uses `flowchart TD`). mermaid's subgraph grammar accepts TB/BT/LR/RL
# but NOT the `TD` alias, so an AI-drawn diagram that writes `direction TD` in a
# subgraph fails to parse and renders the "Syntax error" bomb. TB is the exact
# equivalent, so normalise it — this heals both already-cached dialogs and future
# AI output regardless of whether the model follows the diagram guidance.
_MERMAID_SUBGRAPH_TD = re.compile(r"(?im)^([ \t]*direction[ \t]+)TD([ \t]*)$")


def _normalize_mermaid(src: str) -> str:
    # Decode any HTML entities the model emitted in the source (some models write
    # `--&gt;` or `-&gt;` in a mermaid block, thinking markdown needs it escaped).
    # Left as-is, the later mistune.util.escape re-escapes the `&` to `&amp;gt;`,
    # so the browser's textContent decodes it back to the literal `&gt;` and
    # mermaid draws that text verbatim instead of an arrow. Unescaping first means
    # the single downstream escape round-trips cleanly to a real `>`.
    src = html.unescape(src)
    return _MERMAID_SUBGRAPH_TD.sub(r"\1TB\2", src)


# ---- markdown (server-side; works offline, no CDN) --------------------------
try:
    import mistune

    class _MdRenderer(mistune.HTMLRenderer):
        """Markdown HTML renderer that syntax-highlights fenced code blocks
        (```python …```) via Pygments — on the light palette, so illustrative code
        in an answer/note reads differently from a runnable code cell.
        A ```mermaid fence is emitted as a raw <pre class="mermaid"> that mermaid.js
        turns into a diagram client-side (see renderMermaid in the page JS)."""
        def block_code(self, code, info=None):
            lang = (info or "").strip().split(None, 1)[0] if (info or "").strip() else ""
            if lang == "mermaid":
                # mermaid reads the element's textContent, so escape the source
                # rather than highlighting it; the browser decodes it back.
                return f'<pre class="mermaid">{mistune.util.escape(_normalize_mermaid(code or ""))}</pre>'
            html = _highlight_md(code, lang)
            return html if html else super().block_code(code, info)

    # escape=True neutralises raw HTML in the source, so rendering a note or an
    # AI answer can't inject <script> — markdown syntax still renders.
    # 'math' extracts $…$ / $$…$$ before markdown can mangle underscores etc.,
    # emitting \(…\) (inline) and $$…$$ (block) for KaTeX to render client-side.
    _md = mistune.create_markdown(renderer=_MdRenderer(escape=True),
                                  plugins=["strikethrough", "table", "math"])
except Exception as e:  # noqa: BLE001 — degrade to plain text if mistune is missing
    _dbg(f"mistune unavailable; plain-text markdown: {e}")
    _md = None


# Message-ID links (SolveIt's #_msgid). A cell id is "_" + 8 hex chars, so
# `#_deadbeef` links to a cell in THIS dialog and `#folder/dialog/_deadbeef`
# links across dialogs. We autolink these in rendered notes and AI answers.
_MSGID_RE = re.compile(r"#(?:(?P<dlg>[\w][\w./-]*)/)?(?P<mid>_[0-9a-f]{6,})\b")
# Split out <pre>/<code> so we never linkify inside a code block, and split tags
# so we never rewrite inside an attribute (e.g. an existing href="#_…").
_CODE_SPLIT_RE = re.compile(r"(<pre\b.*?</pre>|<code\b.*?</code>)", re.DOTALL | re.IGNORECASE)
_TAG_SPLIT_RE = re.compile(r"(<[^>]+>)")


def _msgid_anchor(m) -> str:
    dlg, mid, label = m.group("dlg"), m.group("mid"), m.group(0)
    if dlg:                                   # cross-dialog: open that dialog, then scroll
        return (f'<a class="msglink xdlg" href="/open?dialog={quote(dlg)}#{mid}" '
                f'title="Open {dlg} at this cell">{label}</a>')
    # same-dialog: intercepted by JS to scroll (no navigation), href is a fallback
    return (f'<a class="msglink" href="#cell-{mid}" data-mid="{mid}" '
            f'title="Jump to this cell">{label}</a>')


# A standard markdown link whose target is a msgid anchor — `[label](#_id)` or
# `[label](#folder/dlg/_id)` — renders as a plain <a href="#…">. Upgrade those to
# our msglink so they get the same scroll/flash/no-edit behavior, keeping the
# author's own label. This lets people use ordinary markdown links, not just the
# bare `#_id` autolink.
_MSGID_HREF_RE = re.compile(
    r'<a href="#(?:(?P<dlg>[\w][\w./-]*)/)?(?P<mid>_[0-9a-f]{6,})"(?P<rest>[^>]*)>')


def _upgrade_anchor(m) -> str:
    dlg, mid, rest = m.group("dlg"), m.group("mid"), m.group("rest")
    if dlg:
        return f'<a class="msglink xdlg" href="/open?dialog={quote(dlg)}#{mid}"{rest}>'
    return f'<a class="msglink" href="#cell-{mid}" data-mid="{mid}"{rest}>'


def _upgrade_msgid_anchors(html: str) -> str:
    """Rewrite markdown-rendered `<a href="#_id">` links into msglinks (add the
    class + data-mid, and the /open href for cross-dialog ones)."""
    if '"#' not in html:
        return html
    return _MSGID_HREF_RE.sub(_upgrade_anchor, html)


def _linkify_msgids(html: str) -> str:
    """Turn bare `#_msgid` / `#dialog/_msgid` references in rendered HTML into
    links, skipping code blocks and tag attributes so only visible text is
    rewritten. (Markdown `[label](#_id)` links are handled by _upgrade_msgid_anchors.)"""
    if "#" not in html:                       # no anchor syntax at all → cheap exit
        return html
    out = []
    for i, block in enumerate(_CODE_SPLIT_RE.split(html)):
        if i % 2:                             # odd => a <pre>/<code> block: leave as-is
            out.append(block)
            continue
        out.append("".join(
            piece if j % 2 else _MSGID_RE.sub(_msgid_anchor, piece)   # odd => an HTML tag
            for j, piece in enumerate(_TAG_SPLIT_RE.split(block))))
    return "".join(out)


def render_md(text: str):
    """Render markdown to safe HTML, or fall back to escaped plain text."""
    text = text or ""
    if not _md:
        return text
    # markdown links [label](#_id) first, then bare #_id text references.
    return NotStr(_linkify_msgids(_upgrade_msgid_anchors(_md(text))))


def _initial_target() -> str:
    """Honor DANDELION_TARGET / config default, falling back to the first target."""
    t = get_target()  # resolves DANDELION_TARGET env, then config 'default'
    return t.name

# ---- app state (single-user prototype: module-level is fine) ----------------
STATE = {
    "target_name": None,
    "backend": None,
    "warning": None,
    "dialog": "demo/welcome",
    "model": effective_default_model(),   # codex default, but Opus high if codex isn't installed
    "ai_mode": DEFAULT_MODE,   # AI persona for Ask AI: learning/concise/standard
    "msg_type": "prompt",
    "pending_stream": None,   # (dialog, msg_id) whose answer is being streamed live
    "pending_run": {},        # {(dialog, msg_id): run_id} code cells whose exec is streaming
    "editing": None,          # cell id to render in edit mode once (just-inserted cell)
    "focus_start": None,      # cell id whose editor should focus at the beginning once
    "scroll_to": None,        # cell id to scroll into view once (e.g. after a composer send)
    "cells_dirty": False,     # set when the AI's MCP tools edit cells mid-stream → reload
}

# The paper or web page open beside each dialog: {(target, dialog): {name, status, md,
# engine, source, dialog, step}}. One imported into a dialog of its own is open beside both
# (the same dict, so they share its place); ✕ closes it beside one of them.
PAPERS: dict[tuple, dict] = {}

# STATE is process-global (single-user prototype). The one genuinely concurrent
# access is the AI's MCP tools flipping `cells_dirty` from the internal-route
# thread WHILE the SSE generator streams an answer on another thread — a plain
# bool read-modify-write that can lose the "a cell was edited" signal. This lock
# guards those cross-thread transitions (cells_dirty set/consume, pending_stream
# set/clear, dialog switch). It is deliberately NOT a full session-scoping of
# STATE — that larger refactor is out of scope here.
_STATE_LOCK = threading.Lock()

# ---- per-tab (session-scoped) UI state --------------------------------------
# Two browser tabs used to clobber each other because ALL of STATE is process-
# global. A handful of keys are genuinely PER-TAB (which notebook this tab is
# viewing, and its one-shot render transients); the rest are genuinely shared
# (the backend connection, target, warning banner, user model/mode prefs, and
# the AI/kernel streaming coordination flags written from cookie-less threads).
#
# The per-tab keys get an additive session overlay: each browser session (keyed
# by an `sk_sid` cookie, see _SessionScope below) has its own dict in SESSIONS,
# and `cur/set_cur/pop_cur` read/write that overlay WHEN a session is in scope,
# else fall back to the module-global STATE. That fallback is what keeps the
# existing suite working unchanged: tests call handlers directly (no request →
# no session in scope) and keep seeing/setting global STATE exactly as before.
PER_TAB = ("dialog", "editing", "focus_start", "scroll_to", "flash", "renamed_from")
SESSIONS: dict[str, dict] = {}
# The current request's session id, or None when no request is in scope (import
# time, background threads, direct test calls). Set by _SessionScope per request.
_CUR_SID: contextvars.ContextVar[str | None] = contextvars.ContextVar("sk_sid", default=None)


# The dialog of the page this request came from ({"dialog": name}), when the browser says
# which it is. The cookie is one per browser, so with two tabs open it names the dialog
# opened last, which may not be the one clicked in.
_TAB: contextvars.ContextVar[dict | None] = contextvars.ContextVar("tab", default=None)
# Where a dialog went: old name -> new name, or None when it was deleted.
_MOVED: dict[str, str | None] = {}


def _live_name(name: str) -> str | None:
    """`name`, or what it was renamed to; None if there is no such dialog (any more).
    A page can outlive its dialog: deleted, renamed before a restart, or on the target
    used before. Taking its name as it is would make a new dialog under it, and a
    local-only one would then be saved, name and text, where dialogs may sync."""
    backend = STATE["backend"]
    if name not in _MOVED and not isinstance(backend, _InMemoryBackend):
        return name                              # SolveIt can't list its dialogs
    names, seen = set(backend.list_dialogs() or []), set()
    while name in _MOVED and name not in names and name not in seen:
        seen.add(name)
        name = _MOVED[name]
    if name is None or name in names or not isinstance(backend, _InMemoryBackend):
        return name
    return name if name == "demo/welcome" else None      # the start page may not exist yet


def _missing(name: str) -> str:
    return f"“{name}” was deleted" if name in _MOVED else \
        f"“{name}” is not among the dialogs of “{STATE['target_name']}”"


def _overlay() -> dict | None:
    """The current session's per-tab overlay dict, or None when no session is in
    scope (→ callers fall back to the shared global STATE)."""
    sid = _CUR_SID.get()
    if sid is None:
        return None
    return SESSIONS.setdefault(sid, {})


def cur(key: str, default=None):
    """Read a per-tab key: the session overlay if it holds this key, else the
    shared global STATE (which is also the no-session/back-compat path)."""
    if key == "dialog" and (tab := _TAB.get()):
        return tab["dialog"]
    ov = _overlay()
    if ov is not None and key in ov:
        return ov[key]
    return STATE.get(key, default)


def set_cur(key: str, value) -> None:
    """Write a per-tab key into the current session overlay; with no session in
    scope, write the shared global STATE (back-compat for direct calls)."""
    if key == "dialog" and (tab := _TAB.get()):
        tab["dialog"] = value
    ov = _overlay()
    with _STATE_LOCK:
        if ov is not None:
            ov[key] = value
        else:
            STATE[key] = value


def pop_cur(key: str, default=None):
    """Read-and-clear a one-shot per-tab transient. In a session, pop only from
    that session's overlay (never the global — so a transient set in one tab
    can't leak into another). With no session, pop the global STATE."""
    ov = _overlay()
    with _STATE_LOCK:
        if ov is not None:
            return ov.pop(key, default)
        return STATE.pop(key, default)


def _paper(dialog: str | None = None) -> dict | None:
    """The paper open beside `dialog` (default: this tab's)."""
    return PAPERS.get((STATE["target_name"], dialog or cur("dialog")))


def _set_paper(p: dict | None, dialog: str | None = None) -> None:
    """Open `p` beside `dialog` (default: this tab's), or close what is open there."""
    key = (STATE["target_name"], dialog or cur("dialog"))
    with _STATE_LOCK:
        if p is None:
            PAPERS.pop(key, None)
        else:
            PAPERS[key] = p


def _finish_paper(job: dict, new: dict) -> None:
    """A conversion ended (daemon thread): show `new` where `job` was still waiting. It
    is nowhere if it was closed, or another paper was opened there meanwhile."""
    with _STATE_LOCK:
        if job.get("dialog") and "source" in new:      # its dialog may have been renamed
            new["dialog"] = job["dialog"]
        for held in (PAPERS, *(d["papers"] for d in _DELETED)):
            for k in [k for k, p in held.items() if p is job]:
                held[k] = new


def _mark_cells_dirty() -> None:
    """Record that the AI edited a cell (called from the internal-route thread while
    a prompt streams elsewhere)."""
    with _STATE_LOCK:
        STATE["cells_dirty"] = True


def _reset_cells_dirty() -> None:
    with _STATE_LOCK:
        STATE["cells_dirty"] = False


def _consume_cells_dirty() -> bool:
    """Atomically read-and-clear cells_dirty — the stream generator's end-of-turn
    check, so a concurrent _mark_cells_dirty isn't lost between read and reset."""
    with _STATE_LOCK:
        was = STATE.get("cells_dirty", False)
        STATE["cells_dirty"] = False
        return was


def _set_pending_stream(dialog: str, mid: str) -> None:
    with _STATE_LOCK:
        STATE["pending_stream"] = (dialog, mid)
        _AI_EDITED.pop(mid, None)               # a fresh answer replaces the edit


class _Answer:
    """One AI answer being generated by its own thread (_generate_answer), so it is
    finished and saved whether or not a page is still listening. /stream connections
    only follow it: `text` is what has arrived so far, `cond` announces changes."""

    def __init__(self, source: tuple):
        self.source = source             # (question, model): a re-ask that changes them replaces this
        self.text = ""
        self.edited = False              # the AI's tools changed cells during the turn
        self.done = False
        self.cancelled = False
        self.stopped = False             # the user pressed Stop: keep what has arrived
        self.proc = None                 # the CLI writing it
        self.cond = threading.Condition()

    def started(self, proc) -> None:
        with self.cond:
            self.proc = proc
            stopped = self.stopped
        if stopped:                      # Stop came before the CLI was up
            claude_cli.end(proc)

    def stop(self) -> None:
        with self.cond:
            self.stopped, proc = True, self.proc
        if proc is not None:             # it may be silent for minutes: don't wait for a word
            claude_cli.end(proc)

    def push(self, text: str) -> None:
        with self.cond:
            self.text = text
            self.cond.notify_all()


# {(dialog, msg_id): the answer being generated now}, guarded by _STATE_LOCK
_ANSWERS: dict[tuple[str, str], _Answer] = {}


def _answer_pending(dialog: str, mid: str) -> bool:
    """Asked and not finished: about to be streamed, or being generated."""
    with _STATE_LOCK:
        return STATE.get("pending_stream") == (dialog, mid) or (dialog, mid) in _ANSWERS


# Answers the AI rewrote in place through the cell tools (`field="output"`): cell id ->
# the text it wrote. Shown with an "edited by AI" badge while that is still the answer, so
# a re-ask, a new cell type or the user's own edit ends it, and a rename doesn't. Held in
# memory only: it marks a recent silent change, not a permanent provenance record.
_AI_EDITED: dict[str, str] = {}


def _ai_edited(m) -> bool:
    return bool(m.output) and _AI_EDITED.get(m.id) == m.output


def _set_pending_run(dialog: str, mid: str, run_id: str) -> None:
    with _STATE_LOCK:
        STATE["pending_run"][(dialog, mid)] = run_id


def _pending_run_id(dialog: str, mid: str) -> str | None:
    with _STATE_LOCK:
        return STATE["pending_run"].get((dialog, mid))


def _clear_pending_run(dialog: str, mid: str, run_id: str | None = None) -> None:
    """Forget the cell's pending run, or `run_id` wherever it is listed now."""
    with _STATE_LOCK:
        runs = STATE["pending_run"]
        for k in [(dialog, mid)] if run_id is None else [k for k, r in runs.items() if r == run_id]:
            runs.pop(k, None)


# {run_id: the source it was started with}: a cell edited while it runs must not
# get the old source's output saved under the new one
_RUN_CODE: dict[str, str] = {}


def _exec_streams(backend) -> bool:
    """Stream a code cell's execution (exec_start → poll → done) only for the real
    kernel backend. The in-process mock runs synchronously, so it keeps the plain
    blocking path (its exec_start would just complete in one poll anyway)."""
    return isinstance(backend, HttpKernelBackend) and hasattr(backend, "exec_start")


# Per dialog, the cells waiting for the one that runs: {(store, dialog): _Queue}. A dialog's
# kernel does one thing at a time. An error or Stop drops what still waits, like Jupyter.
_QUEUES: dict[tuple[str, str], "_Queue"] = {}
_RUN_STORE: dict[str, str] = {}          # {run_id: the store (target) it belongs to}
_RUN_NOTES: dict[tuple[str, str], str] = {}      # why a queue ended early; shown once
_STOPPING: set[str] = set()              # run ids whose Stop was pressed
# Held while a run is started or finished: "is something running?" and the start that
# follows are one step, and so are a result's save and the next cell's start.
_RUN_LOCK = threading.RLock()


class _Queue:
    def __init__(self, ids: list[str], every: bool = False):
        self.ids = ids
        self.every = every               # Run all: its progress is shown
        self.total = len(ids)


def _qkey(backend, dialog: str) -> tuple[str, str]:
    return getattr(backend, "_store_key", None) or "", dialog


def _running_in(backend, dialog: str) -> tuple[str, str] | None:
    """(cell id, run id) of the dialog's running cell."""
    store = _qkey(backend, dialog)[0]
    with _STATE_LOCK:
        return next(((mid, r) for (d, mid), r in STATE["pending_run"].items()
                     if d == dialog and _RUN_STORE.get(r, store) == store), None)


def _drop_queue(key: tuple[str, str], why: str = "") -> None:
    """Forget the cells still waiting; `why` starts the message that says so."""
    with _RUN_LOCK:
        q = _QUEUES.pop(key, None)
        if q is not None and q.ids and why:
            n = len(q.ids)
            _RUN_NOTES[key] = f"{why} {n} waiting cell{'' if n == 1 else 's'} not run."


def _launch(backend, dialog: str, mid: str) -> str:
    """Start the cell on the kernel: "ok", "busy" (with a run this page knows nothing
    about) or "down". A thread follows the run, so its result is saved and the next cell
    starts with no page open."""
    m = _msg_by_id(backend, dialog, mid)
    code = m.content if m is not None else ""
    try:
        run_id = backend.exec_start(dialog, mid)
    except KernelBusy:
        return "busy"
    if not run_id:
        return "down"
    with _STATE_LOCK:
        if run_id in _RUN_CODE:               # a kernel server from before `busy`: the id is
            return "busy"                     # the active run's, and this cell didn't start
        _RUN_CODE[run_id] = code
        _RUN_STORE[run_id] = _qkey(backend, dialog)[0]
    _set_pending_run(dialog, mid, run_id)
    threading.Thread(target=_watch_run, args=(backend, dialog, mid, run_id), daemon=True).start()
    return "ok"


def _watch_run(backend, dialog: str, mid: str, run_id: str) -> None:
    try:
        for _ in _follow_run(backend, dialog, mid, run_id, slowest=1.0):
            pass
    except Exception as e:  # noqa: BLE001 — a page may still be following it
        _dbg(f"watching a run failed: {type(e).__name__}: {e}")


def _start_streamed_exec(backend, dialog: str, mid: str) -> None:
    """Run the cell now, or after the one that is running. If the kernel is unreachable,
    fall back to the blocking exec path so the cell still shows a readable error."""
    set_cur("scroll_to", mid)
    with _RUN_LOCK:
        now = _running_in(backend, dialog)
        if now is not None:
            m = _msg_by_id(backend, dialog, mid)
            same = now[0] == mid and m is not None and _RUN_CODE.get(now[1]) == m.content
            q = _QUEUES.setdefault(_qkey(backend, dialog), _Queue([]))
            if not same and mid not in q.ids:     # a double press doesn't run it twice
                q.ids.append(mid)
                q.total += 1
            return
        _RUN_NOTES.pop(_qkey(backend, dialog), None)      # about an earlier run
        state = _launch(backend, dialog, mid)
    if state == "busy":
        set_cur("flash", "Not run: a cell in this dialog is still running. "
                         "Stop it or wait for it to finish, then run this one again.")
    elif state == "down":
        backend.exec(dialog, mid)


def _run_next(key: tuple[str, str], backend) -> None:
    """Start the next waiting cell that is still there and still code."""
    with _RUN_LOCK:
        while (q := _QUEUES.get(key)) is not None and q.ids:
            m = _msg_by_id(backend, key[1], q.ids[0])
            if m is None or m.msg_type != "code":
                q.ids.pop(0)
                q.total -= 1
                continue
            state = _launch(backend, key[1], m.id)
            if state != "ok":
                _drop_queue(key, "The kernel is busy with another run." if state == "busy"
                            else "The kernel did not answer.")
                return
            q.ids.pop(0)
            return
        _QUEUES.pop(key, None)


def _finish_run(backend, dialog: str, mid: str, run_id: str, out: str, snap: dict) -> None:
    """Save a run that ended and start the next waiting cell. The first of the run's
    followers does it; the others wait here until it is done."""
    with _RUN_LOCK:
        with _STATE_LOCK:
            code = _RUN_CODE.pop(run_id, None)
            store = _RUN_STORE.pop(run_id, _qkey(backend, dialog)[0])
            # where its cell is listed by now: the dialog may have been renamed
            at = next((d for (d, _), r in STATE["pending_run"].items() if r == run_id), None)
            _STOPPING.discard(run_id)
        lost = snap.get("error") == "unknown run"        # the kernel restarted
        if lost:
            out = "[output lost: the kernel no longer has this run]"
        m = _msg_by_id(backend, dialog, mid)
        try:
            if code is not None and not (lost and m is not None and m.output):
                backend.store_result(dialog, mid, code, out, snap.get("rich") or [])
            if code is not None and at is not None:      # else saved already, or its dialog is gone
                latest = clientlib._LATEST.get(store, backend)
                if snap.get("error"):
                    n = _cell_number(latest, at, mid)
                    _drop_queue((store, at), f"Stopped at cell {n}." if n else "Stopped.")
                else:
                    _run_next((store, at), latest)
        finally:                 # last: a page drawn in between two cells must see one running
            _clear_pending_run(dialog, mid, run_id)


def _follow_run(backend, dialog: str, mid: str, run_id: str, slowest: float = 0.25):
    """Poll a run until it ends, then have it saved. Yields its output so far whenever that
    changed, and None now and then in between. A kernel that stops answering is asked for a
    while longer: a tunnel that dropped comes back and the run is still going."""
    last, last_beat, lost_at, pause = None, time.monotonic(), None, 0.02
    remote = getattr(getattr(backend, "target", None), "is_remote", False)
    while True:
        snap = backend.exec_poll(dialog, run_id)
        if snap.get("unreachable"):
            lost_at = lost_at or time.monotonic()
            if time.monotonic() - lost_at < (POLL_GRACE_S if remote else POLL_GRACE_S / 10):
                yield None
                time.sleep(0.5)
                continue
            snap["output"] = f"{last}\n{snap['output']}" if last else snap["output"]
        else:
            lost_at = None
        out = snap.get("output", "")
        if out != last:                                  # push only when it changed
            yield out
            last, last_beat = out, time.monotonic()
        if snap.get("done"):
            _finish_run(backend, dialog, mid, run_id, out, snap)
            return
        # A cell that prints nothing would otherwise never yield, so a closed page would
        # go unnoticed and its connection's worker thread would stay taken.
        if time.monotonic() - last_beat > 15:
            yield None
            last_beat = time.monotonic()
        time.sleep(pause)
        pause = min(pause * 1.5, slowest)                # quick cells are seen to end quickly


def _set_dialog(name: str) -> None:
    set_cur("dialog", name)


def _init_cell_tools() -> None:
    """Publish a loopback URL + one-shot token so the `claude -p` path can spawn an
    MCP server that edits the live notebook (see claude_cli + server/mcp_cells).
    Loopback only, single-user: the token just stops other local procs poking in."""
    import secrets
    os.environ.setdefault("DANDELION_MCP_TOKEN", secrets.token_hex(16))
    port = os.environ.get("DANDELION_PORT", "8000")
    os.environ.setdefault("DANDELION_APP_URL", f"http://127.0.0.1:{port}")
    STATE["mcp_token"] = os.environ["DANDELION_MCP_TOKEN"]


_init_cell_tools()


def _can_stream(backend, model) -> bool:
    """Stream local CLI-backed prompt answers on in-process backends."""
    return _is_subscription_model(model) and isinstance(backend, _InMemoryBackend)


def _apply_selected_model(backend, dialog, m) -> None:
    """Make the AI-model picker authoritative for an explicit run: stamp the
    currently selected model onto the prompt cell being run, overriding whatever
    it recorded before.

    A prompt cell carries the model that last answered it (or None). Filling only
    a blank isn't enough — a cell stamped once (e.g. from the default model before
    the user switched the picker) would freeze on that stale value, so selecting
    Opus and re-running would still route to the old provider and error if its CLI
    isn't installed. Overriding on every run means the visible picker always wins,
    exactly as a composer-sent cell uses it. No-op on backends with no set_model
    (the live SolveIt server picks the model itself)."""
    if m is not None and m.msg_type == "prompt" and hasattr(backend, "set_model") \
            and m.model != STATE["model"]:
        backend.set_model(dialog, m.id, STATE["model"])


def _dialog_names() -> tuple[set[str], set[str]]:
    """(local-only names of every target, the open target's other names)."""
    from . import client as _client
    private = set().union(*(_client._read_private_dialogs(k) for k in _client.store_keys()))
    return private, set(STATE["backend"].list_dialogs()) - private


groupslib.dialog_names = _dialog_names


def use_target(name: str):
    t = get_target(name)
    backend, warning = connect(t)
    STATE.update(target_name=name, backend=backend, warning=warning)
    try:
        groupslib.refresh()
    except OSError as e:
        _dbg(f"sidebar arrangement not refreshed: {e}")
    if isinstance(backend, _InMemoryBackend):
        # No session keeps the name of a dialog that isn't here: it would be made anew.
        names = backend.list_dialogs()
        first = names[0] if names else "demo/welcome"
        with _STATE_LOCK:
            for held in (STATE, *SESSIONS.values()):
                if held.get("dialog") is not None and held["dialog"] not in names:
                    held["dialog"] = first
        if cur("dialog") not in names:
            _set_dialog(first)


def _ensure_target() -> None:
    """Resolve the configured target for real (config read + network probe),
    once. Deferred out of import so `import dandelion.app` does no network I/O and
    doesn't require targets.yaml; run on app startup (see the startup hook below)."""
    if STATE.get("_target_ready"):
        return
    STATE["_target_ready"] = True
    datadir.freeze_root()                    # the data folder is fixed until restart
    datadir.acquire_lease()                  # done already by serve, except in a reload worker
    use_target(_initial_target())


# Import-time default: a working in-memory backend so the module imports with no
# network call and no targets.yaml. The real target is resolved on startup (or by
# the first server request) via _ensure_target(); until then this mock keeps the
# UI and the (non-served) test suite functional.
STATE["backend"] = MockBackend()
try:
    STATE["target_name"] = _initial_target()   # config-only (no network); best-effort
except Exception:  # noqa: BLE001 — no config yet; resolved for real on startup
    _dbg("initial target unresolved at import; deferring to startup")

# ---- bundled static assets (JS/CSS) ----------------------------------------
# Large front-end JS/CSS blocks live as files under dandelion/static and are
# served from /static (see the /static route). Their text is loaded back into
# the module-level constants so they stay importable (tests) and so the file
# served over HTTP is byte-identical to what the page references.
_STATIC_DIR = Path(__file__).parent / "static"


def _static_text(rel: str) -> str:
    """Read a bundled static asset's text (keeps the JS/CSS constants in sync
    with the files served at /static)."""
    return (_STATIC_DIR / rel).read_text(encoding="utf-8")


# ---- styling: Claude desktop look ------------------------------------------
CSS = _static_text("css/app.css")


# ---- view helpers -----------------------------------------------------------
# Inline SVG line icons (24px grid, stroke = currentColor), so the chrome is one
# consistent set instead of mixed emoji, and stays offline (no icon font / CDN).
_ICON_PATHS = {
    "panel": '<rect x="3" y="3" width="18" height="18" rx="2"/><path d="M9 3v18"/>',
    "book": '<path d="M2 4h6a4 4 0 0 1 4 4v13a3 3 0 0 0-3-3H2z"/>'
            '<path d="M22 4h-6a4 4 0 0 0-4 4v13a3 3 0 0 1 3-3h7z"/>',
    "toc": '<path d="M9 6h12M9 12h12M9 18h12M4 6h.01M4 12h.01M4 18h.01"/>',
    "source": '<path d="M14 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9z"/>'
              '<path d="M14 3v6h6M12 18v-6M9 15h6"/>',
    "download": '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4M7 10l5 5 5-5M12 15V3"/>',
    "runall": '<path d="M5 5l7 7-7 7zM13 5l7 7-7 7z"/>',
    "restart": '<path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5"/>',
    "package": '<path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 '
               '1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z"/><path d="M3.3 7 12 12l8.7-5M12 22V12"/>',
    "settings": '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 '
                '1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 '
                '0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 '
                '1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1'
                'a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 '
                '1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9'
                'a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z"/>',
    "plus": '<path d="M12 5v14M5 12h14"/>',
    "folder": '<path d="M20 20a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 1-1.7-.9l-.8-1.2A2 2 0 0 0 7.9 3H4'
              'a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2z"/>',
    "chevron": '<path d="m9 6 6 6-6 6"/>',
    "newfolder": '<path d="M20 20a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 1-1.7-.9l-.8-1.2A2 2 0 0 0 7.9 3H4'
                 'a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2z"/><path d="M12 10v6M9 13h6"/>',
    "search": '<circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/>',
    "send": '<path d="M12 19V5M5 12l7-7 7 7"/>',
    "sparkle": '<path d="M12 3l1.9 5.1L19 10l-5.1 1.9L12 17l-1.9-5.1L5 10l5.1-1.9z"/>',
    "code": '<path d="m16 18 6-6-6-6M8 6l-6 6 6 6"/>',
    "note": '<path d="M4 6h16M4 12h16M4 18h10"/>',
    "link": '<path d="M10 13a5 5 0 0 0 7.5.5l3-3a5 5 0 0 0-7-7l-1.7 1.7"/>'
            '<path d="M14 11a5 5 0 0 0-7.5-.5l-3 3a5 5 0 0 0 7 7l1.7-1.7"/>',
    "swap": '<path d="M7 4 3 8l4 4M3 8h14M17 20l4-4-4-4M21 16H7"/>',
    "copy": '<rect x="9" y="9" width="12" height="12" rx="2"/><path d="M5 15H4a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1h10a1 1 0 0 1 1 1v1"/>',
}


def _icon(name, size=18):
    return NotStr(f'<svg class="ico" width="{size}" height="{size}" viewBox="0 0 24 24" '
                  'fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" '
                  f'stroke-linejoin="round" aria-hidden="true">{_ICON_PATHS[name]}</svg>')


def TargetSwitcher():
    opts = [
        Option(target_label(n), value=n, selected=(n == STATE["target_name"]))
        for n in list_targets()
    ]
    live = getattr(STATE["backend"], "live", False)
    return Div(
        Span(cls=f"led {'live' if live else 'mock'}", role="img",
             aria_label="live: connected" if live else "mock: no server reachable",
             title="live: connected to the kernel" if live else "mock: no server reachable"),
        Form(
            Select(*opts, name="target", cls="tsel",
                   title="Where your code runs",
                   onchange="this.form.submit()"),
            method="post", action="/switch",
        ),
        cls="target",
    )


def _dialog_tree(names):
    """Nest names on '/' into {'folders': {seg: node}, 'leaves': [(label, full)]}."""
    root = {"folders": {}, "leaves": []}
    for n in names:
        parts = [seg for seg in n.split("/") if seg]   # drop empties: "/a", "a//b", "a/"
        if not parts:
            continue                                   # a name that is only slashes
        node = root
        for seg in parts[:-1]:
            node = node["folders"].setdefault(seg, {"folders": {}, "leaves": []})
        node["leaves"].append((parts[-1], n))
    return root


def _dialog_leaf(label, full, active, where=""):
    """A dialog row: the open link (with its folder's name, `where`, if given) + a ⋯ menu."""
    backend = STATE["backend"]
    private = bool(getattr(backend, "is_private", lambda _d: False)(full))
    # Only meaningful when the store is on disk (has an is_private that can be True/
    # False and a store to move between); hidden for ephemeral/live backends.
    sync_item = None
    if hasattr(backend, "set_private") and getattr(backend, "_store_key", None):
        priv_label = "Sync this dialog" if private else "Keep local only"
        priv_title = ("Currently local-only — click to keep it with the "
                      "other dialogs in the data folder" if private
                      else "Kept in the data folder — click to keep it on this machine only "
                      "(outside a synced data folder)")
        sync_item = Form(Input(type="hidden", name="dialog", value=full),
                         Button(priv_label, type="submit", cls="conv-priv",
                                title=priv_title),
                         method="post", action="/dialog/private", style="margin:0")
    return Div(
        A(label, Span(where, cls="conv-in") if where else None, title=full,
          href=f"/open?dialog={quote(full)}", cls=f"conv{' active' if full == active else ''}"),
        Span("🔒", cls="conv-priv-dot", title="Local only — not synced") if private else None,
        Details(
            Summary("⋯", cls="conv-dots", title="Dialog actions", aria_label=f"Actions for {label}"),
            Div(Button("Rename", type="button", cls="conv-rename", **{"data-dialog": full}),
                Button("Move to folder…", type="button", cls="conv-move", **{"data-dialog": full}),
                Button("Select several", type="button", cls="conv-select", **{"data-dialog": full},
                       title="Then click the others to move or delete them together"),
                Hr(),
                Form(Input(type="hidden", name="dialog", value=full),
                     Button("Duplicate", type="submit", cls="conv-dup",
                            title="Copy all cells into a new '<name> copy' dialog"),
                     method="post", action="/dialog/duplicate", style="margin:0"),
                A("Export .ipynb", href=f"/dialog/export/ipynb?dialog={quote(full)}",
                  cls="conv-dup", title="Download this dialog as a Jupyter notebook"),
                sync_item,
                Hr(),
                Button("Delete", type="button", cls="conv-del", **{"data-dialog": full},
                       title="⌘⌫ (Ctrl+⌫) deletes the highlighted dialog"),
                cls="conv-menu"),
            cls="conv-actions"),
        cls="conv-row", **{"data-dialog": full, "data-leaf": label})


def _render_dialog_nodes(node, active, path="", layout=None):
    """Recursively render a dialog-tree node in the user's arrangement (groups.json):
    placed children first in their saved order, the rest sub-groups then dialogs,
    alphabetically. Groups are folded unless the user expanded them, except the
    groups holding the open dialog (shown open, not saved). Each carries a ⋯
    menu; its children sit in a .folder-body that drag-and-drop targets."""
    layout = layout if layout is not None else groupslib.load()
    leaves: dict[str, list[str]] = {}
    for label, full in node["leaves"]:          # `a/b` and `a//b` share a label; keep both
        leaves.setdefault(label, []).append(full)
    items = [("f", seg) for seg in node["folders"]] + [("d", label) for label in leaves]
    out = []
    for kind, seg in groupslib.sort_children(path, items, layout):
        if kind == "d":
            out.extend(_dialog_leaf(seg, full, active) for full in sorted(leaves[seg]))
            continue
        sub = f"{path}/{seg}" if path else seg
        out.append(
            Details(
                Summary(_icon("chevron", 12), _icon("folder", 15), Span(seg, cls="folder-name", title=sub),
                        Button(_icon("plus", 14), type="button", cls="grp-add",
                               title="New dialog in this folder", aria_label=f"New dialog in {seg}"),
                        Button("⋯", type="button", cls="grp-dots", title="Folder actions",
                               aria_label=f"Actions for folder {seg}",
                               **{"data-group": sub, "aria-haspopup": "menu", "aria-expanded": "false"}),
                        cls="folder-label"),
                Div(*_render_dialog_nodes(node["folders"][seg], active, sub, layout),
                    cls="folder-body", **{"data-parent": sub}),
                cls="folder",
                open=sub in layout["expanded"] or (active or "").startswith(sub + "/"),
                **{"data-path": sub, "data-seg": seg},
            )
        )
    return out


def _group_paths(names) -> list[str]:
    """Every group path in the tree (for the Move-to suggestions)."""
    out = set()
    for n in names:
        parts = [s for s in n.split("/") if s][:-1]
        for i in range(1, len(parts) + 1):
            out.add("/".join(parts[:i]))
    return sorted(out, key=str.lower)


# Shift/⌘-click to multi-select dialog rows, then move or delete them. Plain click still
# opens a dialog (and the full-page nav resets the ephemeral selection).
SIDEBAR_JS = _static_text("js/sidebar.js")


def Sidebar():
    backend = STATE["backend"]
    names = backend.list_dialogs() or [cur("dialog")]
    tree = _dialog_tree(names)
    sel_bar = Div(
        Span("0 selected", id="selCount", cls="sel-count"),
        Button("Move…", type="button", cls="sel-move", title="Move to a folder"),
        Button("Delete", type="button", cls="sel-del", title="Delete them (⌘⌫ or Ctrl+⌫)",
               onclick="window.__deleteDialogSel()"),
        Button("✕", type="button", cls="sel-clear", title="Clear the selection (Esc)",
               aria_label="Clear the selection", onclick="window.__clearDialogSel()"),
        id="selBar", cls="sel-bar", style="display:none")
    # A small "Recent" section on top of the (alphabetical) tree: the most
    # dialogs changed last, so active work stays one click away. A tie (a backend that
    # saves nothing) goes to the newest: list_dialogs() is in store order.
    changed = getattr(backend, "last_changed", lambda _d: 0)
    recent = sorted(reversed(names), key=changed, reverse=True)[:5]
    recent_section = (
        [Div("Recent", cls="seclabel"),
         *[_dialog_leaf(r.rsplit("/", 1)[-1], r, cur("dialog"),
                        where="/".join(r.split("/")[-2:-1])) for r in recent]]
        if len(names) > 1 else [])
    return Div(
        A(_icon("plus", 16), "New dialog", href="/new", cls="newbtn"),
        Label(_icon("search", 15),
              Input(type="search", id="sideFilter", placeholder="Filter dialogs",
                    autocomplete="off", oninput="window.__filterDialogs(this.value)"),
              cls="side-filter") if len(names) > 6 else None,
        Div(*recent_section, cls="recent"),
        Div(Span("Dialogs", title="Shift/⌘-click to select several, then move or delete them"),
            Button(_icon("newfolder", 17), type="button", cls="grp-new", title="New folder",
                   aria_label="New folder"),
            cls="seclabel seclabel-row"),
        sel_bar,
        Div(*_render_dialog_nodes(tree, cur("dialog")), cls="tree-root", **{"data-parent": ""}),
        Datalist(*[Option(value=g) for g in _group_paths(names)], id="groupList"),
        Div("No dialogs match", cls="side-nomatch", id="sideNoMatch", style="display:none"),
        Script(src="/static/js/sidebar.js"),
        cls="side",
    )


def _cell_textarea(m, code=False, fresh=False):
    """The editable source of a cell. One line tall by default; JS auto-grows it."""
    attrs = {"name": "content", "id": f"ta-{m.id}", "rows": "1",
             "cls": "cell-edit code-edit" if code else "cell-edit"}
    if code:
        attrs["spellcheck"] = "false"
    if fresh:
        attrs["data-fresh"] = "1"         # opened by this render: it takes the cursor
    return Textarea(m.content, **attrs)


_PRIMARY = {"note": "Save", "code": "Run", "prompt": "Ask"}
_TAG = {"note": "note", "code": "code", "prompt": "Ask AI"}


def _stream_btn(label, post, *, cls="cell-btn", vals=None, title=None, confirm=None,
                onclick=None):
    """A cell-action button: POST `post` and swap the whole #stream (the shape every
    Type/Insert/Export/Mute/Pin/Delete/Run button shares)."""
    a = {"type": "button", "cls": cls, "hx_post": post,
         "hx_target": "#stream", "hx_swap": "outerHTML"}
    if vals:
        a["hx_vals"] = json.dumps(vals)
    if title:
        a["title"] = title
    if confirm:
        a["hx_confirm"] = confirm
    if onclick:
        a["onclick"] = onclick                # client-side feedback before the swap lands
    return Button(label, **a)


def _dropdown(summary, *children, title=None, menu_cls="ins-menu"):
    """A hover-toolbar dropdown: a `.cell-btn` summary over an absolute-positioned
    menu. Shared by the ＋ insert, ⇆ type, and paper Import… menus."""
    icon = not isinstance(summary, str)
    return Details(Summary(summary, cls="cell-btn" + (" icon" if icon else ""), title=title),
                   Div(*children, cls=menu_cls), cls="ins")


def _insert_item(mid, msg_type, where, label):
    return _stream_btn(label, "/cell/insert", cls="ins-item",
                       vals={"id": mid, "msg_type": msg_type, "where": where})


def _insert_menu(mid):
    """＋ dropdown: insert Code/Note/Ask above or below this cell (a / b shortcuts)."""
    col = lambda where, head: Div(
        Span(head, cls="ins-col-head"),
        _insert_item(mid, "code", where, "Code"),
        _insert_item(mid, "note", where, "Note"),
        _insert_item(mid, "prompt", where, "Ask AI"),
        cls="ins-col")
    return _dropdown(_icon("plus", 15), col("above", "↑ Above"), col("below", "↓ Below"),
                     title="Insert a cell  ·  a = above, b = below")


def _type_items(m):
    """Convert this cell to Code / Note / Ask AI (y / m / i shortcuts)."""
    return Div(*[_stream_btn(label, "/cell/type", cls="ins-item" + (" cur" if t == m.msg_type else ""),
                             vals={"id": m.id, "msg_type": t}, title=f"Turn this cell into {label}  ·  {key}")
                 for t, label, key in (("code", "Code", "y"), ("note", "Note", "m"), ("prompt", "Ask AI", "i"))],
               cls="more-types")


def _copy_menu(mid):
    """Submenu: copy this cell into another dialog (appended at its end). Lists
    every other dialog; hidden entirely when there's nowhere to copy to."""
    backend = STATE["backend"]
    others = [d for d in (backend.list_dialogs() or []) if d != cur("dialog")]
    if not others or not hasattr(backend, "copy_cell"):
        return None
    # The list is fetched when the menu opens: every dialog in every cell's menu made up
    # most of the page (4 MB with 120 cells and 150 dialogs).
    return _dropdown("Copy to dialog ▸",
                     Div(hx_get=f"/cell/copy-menu?id={mid}", hx_swap="outerHTML",
                         hx_trigger="toggle once from:closest details"),
                     title="Copy this cell into another dialog", menu_cls="type-menu copy-menu")


def _copy_items(mid):
    return [_stream_btn(d, "/cell/copy", cls="ins-item", vals={"id": mid, "target": d})
            for d in (STATE["backend"].list_dialogs() or []) if d != cur("dialog")]


def _current_export_target(content: str) -> tuple[str | None, str]:
    """The (lib, module) a code cell's `#| export lib:module` points at, if any."""
    for name, arg in export._directives(content)[0]:
        if name == "export":
            return nbdev_export.parse_lib_target(arg)
    return None, "core"


def _lib_menu(m):
    """Per-cell dropdown to tag a code cell into a registered library:module.
    Hidden when no libraries exist yet (create one on the Libraries page)."""
    libs = libraries.load()
    if not libs:
        return None
    cur_lib, cur_mod = _current_export_target(m.content)
    opts = [Option(lib["name"], value=lib["name"], selected=(lib["name"] == cur_lib))
            for lib in libs]
    form = Form(
        Span("Export to library", cls="ins-col-head"),
        Select(*opts, name="lib", cls="msel"),
        Input(name="module", value=(cur_mod if cur_lib else "core"),
              placeholder="module", cls="keyinput", style="width:120px"),
        Input(type="hidden", name="id", value=m.id),
        Button("Tag", cls="cell-btn run", type="submit"),
        hx_post="/cell/export-to", hx_target="#stream", hx_swap="outerHTML",
        cls="lib-form")
    label = f"In library {cur_lib} ▸" if cur_lib else "Add to a library ▸"
    return _dropdown(label, form, title="Tag this cell into a library", menu_cls="ins-menu")


def _more_menu(m, num=None, editing=False):
    """⋯ dropdown: everything a cell can do besides run and insert, in plain words.
    The states it sets (hidden from the AI, always included, in the package) show in the cell's header."""
    mid = m.id
    item = lambda label, post, cls="", **kw: _stream_btn(
        label, post, cls=f"ins-item {cls}".strip(), **kw)
    head = lambda text: Span(text, cls="ins-col-head")
    code = []
    if m.msg_type == "code":
        if not editing and not _is_exercise(m.content):
            code.append(item("Make an exercise from it", "/cell/fade", "fade", vals={"id": mid, "level": 1},
                             title="Add a fill-in-the-blank version of this code below"))
        exported = export.has_export(m.content)
        code.append(item("Remove from exported package" if exported else "Add to exported package",
                         "/cell/export", "exp" + (" on" if exported else ""), vals={"id": mid},
                         title="Python package (.zip) export takes the cells marked #| export"))
        code.append(_lib_menu(m))
    above = []
    if num is not None and num > 1 and hasattr(STATE["backend"], "set_muted_above"):
        above = [item("Hide all cells above", "/cell/mute-above", vals={"id": mid, "muted": "1"},
                      title="Start fresh here: the AI no longer sees the cells above (always-included cells stay)"),
                 item("Show all cells above", "/cell/mute-above", vals={"id": mid, "muted": "0"},
                      title="The AI sees every cell above again, including ones you hid yourself")]
    return _dropdown(
        "⋯", head("Turn into"), _type_items(m),
        head("What the AI sees"),
        item("Show to AI" if m.muted else "Hide from AI", "/cell/mute",
             "ctx" + (" off" if m.muted else ""), vals={"id": mid},
             title="Whether this cell is sent along with your questions"),
        item("Stop always including" if m.pinned else "Always include", "/cell/pin",
             "pin" + (" on" if m.pinned else ""), vals={"id": mid},
             title="Keep sending this cell even when older cells are left out to save room"),
        *above,
        head("Cell"), _link_btn(m), _copy_menu(mid), *code,
        item("Delete", "/cell/delete", "del", vals={"id": mid}, confirm="Delete this cell?"),
        title="More actions", menu_cls="type-menu more-menu")


def _cell_state(m):
    """What the ⋯ menu has set on this cell, in words. Always there, so drafts.js can
    refresh it in an open editor's header."""
    return Span(" · ".join(filter(None, (
        "hidden from AI" if m.muted else "", "always included" if m.pinned else "",
        "in package" if m.msg_type == "code" and export.has_export(m.content) else ""))),
        cls="cell-state")


def _model_label(mid: str | None, default: str | None = None) -> str:
    """Friendly label for a model id. Model-less answers use the configured default."""
    if not mid:
        if default is not None:
            return default
        try:
            mid = effective_default_model()
        except Exception:  # noqa: BLE001
            return "Codex · default model, high"
    try:
        for m in list_models():
            if m["id"] == mid:
                return m["label"]
    except Exception as e:  # noqa: BLE001 — config issue: show the id rather than crash
        _dbg(f"_model_label({mid!r}) fell back to raw id: {e}")
    return RETIRED_LABELS.get(mid) or modelslib.label(mid) or default or mid


# Outputs too big, or too lively, to be part of the page: it links to them (/cell/output).
_LINKED = ("audio/wav", "video/mp4", "image/gif")


def _runs_scripts(item) -> bool:
    return (item.get("type") == "text/html" and isinstance(item.get("data"), str)
            and re.search(r"<script\b", item["data"], re.I) is not None)


def _rich_view(item, mid: str | None = None, n: int = 0):
    """Render one rich kernel output (plot/image/dataframe): the n-th of cell `mid`."""
    t, data = item.get("type", ""), item.get("data", "")
    if mid and isinstance(data, str) and (t in _LINKED or _runs_scripts(item)):
        v = f"{hash(data) & 0xffffffffffffffff:x}"          # Python keeps a string's hash
        url = f"/cell/output?dialog={quote(cur('dialog'))}&id={quote(mid)}&n={n}&v={v}"
        key = {"data-media": f"{mid}:{n}:{v}"}              # media.js keeps it playing
        if t == "audio/wav":
            return Audio(controls=True, preload="metadata", src=url, cls="cell-audio", **key)
        if t == "video/mp4":
            return Video(controls=True, loop=True, autoplay=True, muted=True, playsinline=True,
                         src=url, cls="cell-img", **key)
        if t == "image/gif":
            return Img(src=url, cls="cell-img")
        # A page with scripts (an animation's player, an interactive chart) runs in a frame
        # that can reach neither this page nor the network.
        return Iframe(src=url, cls="cell-frame", sandbox="allow-scripts", title="Cell output")
    if t in ("image/png", "image/jpeg"):
        return Img(src=f"data:{t};base64,{data}", cls="cell-img")
    if t == "image/svg+xml":
        # Inline the SVG markup directly so it stays crisp/scalable (vector
        # diagrams from conv_arch, plots saved as SVG, etc.). Sanitize first: cached
        # outputs are persisted and can be restored from a backup, so a crafted
        # dialog is untrusted input — strip <script>/event-handlers before NotStr.
        return Div(NotStr(_sanitize_rich(data)), cls="cell-svg")
    if t == "text/html":
        return Div(NotStr(_sanitize_rich(data)), cls="cell-html")
    if t == "audio/wav":
        # Kernel-emitted audio (e.g. IPython.display.Audio) — an inline player.
        return Audio(controls=True, src=f"data:audio/wav;base64,{data}", cls="cell-audio")
    return Div(data, cls="out")


def _tok_badge(m):
    return Span(f"~{est_tokens(m.content) + est_tokens(m.output)}t",
                cls="muted small tok", title="estimated tokens this cell adds to AI context")


def _rowcls(m):
    return (f"row {m.msg_type}" + (" muted" if m.muted else "")
            + (" pinned" if m.pinned else ""))


def _heading_level(content: str) -> int:
    """The markdown heading level a note STARTS with (1–6), or 0 if it doesn't begin
    with a heading. A note that starts with a heading is a collapsible section."""
    for line in (content or "").lstrip().splitlines():
        s = line.strip()
        if not s:
            continue
        mt = re.match(r"(#{1,6})\s", s)
        return len(mt.group(1)) if mt else 0
    return 0


def _head(m, primary, num=None, show_actions=False):
    bits = []
    if num is not None:                           # the cell's 1-based number (matches AI context)
        bits.append(Span(str(num), cls="cell-num", title=f"Cell {num}"))
    lvl = _heading_level(m.content) if m.msg_type == "note" else 0
    if lvl:                                       # a section header → collapse caret + count pill
        bits.append(Span("▾", cls="sec-caret", title="Collapse / expand this section",
                         **{"data-sec": m.id, "data-sec-level": str(lvl)}))
        bits.append(Span("", cls="sec-count", style="display:none"))
    bits += [Span("⠿", cls="drag-handle", title="Drag to reorder"),
             Span(_TAG[m.msg_type], cls="tag")]
    bits += [_cell_state(m), _tok_badge(m)]
    bits.append(Div(*primary, _insert_menu(m.id), _more_menu(m, num, editing=show_actions),
                    cls="cell-actions" + (" show" if show_actions else "")))
    return Div(*bits, cls="who")


def _link_btn(m):
    """🔗 Copy a #reference to this cell — SolveIt's `#_msgid` anchor. It's the exact
    string you paste into a note or prompt (same dialog) to render a clickable link
    here; prefix a dialog path (`#folder/dlg/_id`) to reference it from elsewhere."""
    return Button("Copy link", type="button", cls="ins-item link", title="Copy a #link to this cell",
                  onclick="_copyMsgLink(this)", **{"data-anchor": f"#{m.id}"})


def _stop_btn(m, title: str, label: str = "■ Stop", **kw):
    return Button(label, type="button", cls="cell-btn del", title=title,
                  hx_post="/cell/stop", hx_vals=json.dumps({"id": m.id}),
                  **(kw or {"hx_swap": "none"}))


def _exec_url(mid: str, run_id: str) -> str:
    return f"/exec_stream?dialog={quote(cur('dialog'))}&id={mid}&run_id={quote(run_id)}"


def _run_bar():
    """Over the cells: how far Run all is, with a Stop, or why it ended early. And, hidden,
    a listener for a run whose cell was deleted, so the page sees the next one start."""
    backend = STATE["backend"]
    key, now = _qkey(backend, cur("dialog")), _running_in(backend, cur("dialog"))
    q = _QUEUES.get(key)                  # the note stays until the run it is about has ended
    note = _RUN_NOTES.get(key) if now is not None else _RUN_NOTES.pop(key, None)
    bits = []
    if q is not None and q.every and now is not None:
        go = f"var c=document.getElementById('cell-{now[0]}');if(c)c.scrollIntoView({{block:'nearest'}})"
        done = q.total - len(q.ids)
        bits.append(Div(
            Span(cls="spinner"),
            Button(f"Running cell {done} of {q.total}" if done else "Waiting for the running cell",
                   type="button", cls="run-where", title="Show the running cell", onclick=go),
            Button("■ Stop", type="button", cls="cell-btn del",
                   title="Stop this cell and don't run the rest",
                   hx_post="/run/stop", hx_target="#stream", hx_swap="outerHTML"),
            cls="run-bar", id="runBar"))
    elif note:
        bits.append(Div(note, cls="run-bar", id="runNote", role="status"))
    if now is not None and _msg_by_id(backend, cur("dialog"), now[0]) is None:
        bits.append(Pre("", hidden=True, **{"data-exec-url": _exec_url(*now), "data-seq": "0"}))
    return bits


def _output_views(m):
    """Code output + plots/images, or the rendered AI answer for a prompt."""
    out = []
    if m.msg_type == "code":
        run_id = _pending_run_id(cur("dialog"), m.id)
        if run_id:
            # A live exec: a vanilla EventSource (see STREAM_JS) connects to
            # /exec_stream and replaces this <pre>'s content as stdout arrives, with
            # a Stop button to interrupt a runaway loop. On done it reloads #stream
            # so the finished cell (rich plots, normal Run button) renders.
            url = _exec_url(m.id, run_id)
            swap = {"hx_target": "#stream", "hx_swap": "outerHTML"}
            stopping = run_id in _STOPPING
            stop = _stop_btn(m, "Interrupt this running cell", **swap) if not stopping else Span(
                "Stops at the next Python step. If it doesn't, use ⋯ → Restart Python.", cls="muted")
            out.append(Div(
                Div(Span(Span(cls="spinner"), "Stopping…" if stopping else "Running…", cls="thinking"),
                    stop, cls="who"),
                Pre(m.output or "", cls="out", id=f"exec-{m.id}",
                    **{"data-exec-url": url, "data-seq": str(list(STATE["pending_run"]).index(
                       (cur("dialog"), m.id)) if (cur("dialog"), m.id) in STATE["pending_run"] else 0)}),
                cls="exec-live"))
            return out
        q = _QUEUES.get(_qkey(STATE["backend"], cur("dialog")))
        if q is not None and m.id in q.ids:
            out.append(Div(Span("Waiting to run", cls="thinking"),
                           _stop_btn(m, "Take this cell out of the queue", "✕ Don't run",
                                     hx_target="#stream", hx_swap="outerHTML"),
                           cls="who queued"))
        if m.output:
            out.append(Div(m.output, cls="out"))
        out += [_rich_view(it, m.id, n) for n, it in enumerate(m.rich)]
    elif m.msg_type == "prompt":
        if _answer_pending(cur("dialog"), m.id):
            # Live answer: a vanilla EventSource (see STREAM_JS) connects to /stream
            # and replaces this bubble's innerHTML as tokens arrive. We show this
            # whenever the cell is pending — including a re-ask, where m.output still
            # holds the previous answer; the spinner replaces it until fresh tokens
            # arrive, otherwise a mid-notebook re-run looks like nothing happened.
            who = _model_label(m.model)
            out.append(Div(
                Div(Span(who, cls="tag"), _stop_btn(m, "Stop this answer; what has arrived stays"),
                    cls="who"),
                Div(Span(Span(cls="spinner"), "Thinking…", cls="thinking"),
                    cls="bubble md", id=f"ans-{m.id}",
                    **{"data-stream-url": f"/stream?dialog={quote(cur('dialog'))}&id={m.id}"}),
                cls="answer"))
        elif m.output:
            out.append(_answer_view(m))
    return out


def _can_edit_answer() -> bool:
    """In-process backends (mock/kernel) can edit a prompt's answer in place; the
    remote SolveIt LiveBackend has no such hook, so its answers stay read-only."""
    return hasattr(STATE["backend"], "update_output")


def _answer_view(m):
    """A prompt's AI answer, rendered read-only with click-to-edit (editing the
    output in place — SolveIt's editable AI response). The stable `answer-<id>`
    wrapper is the swap target for the edit/cancel/save round-trip."""
    who = _model_label(m.model, default="AI")
    has = (m.output or "").strip()
    inner = render_md(m.output) if has else Span("Empty answer — click to edit", cls="muted")
    if _can_edit_answer():
        edit = dict(hx_get=f"/cell/answer/edit?id={m.id}", hx_target=f"#answer-{m.id}",
                    hx_swap="outerHTML", title="click to edit the AI's answer")
        bubble = Div(inner, cls="bubble md clickedit", **edit)
    else:
        bubble = Div(inner, cls="bubble md")
    badge = (Span("edited by AI", cls="tag ai-edited",
                  title="the AI rewrote this answer at your request; edit or re-ask to clear")
             if _ai_edited(m) else "")
    return Div(Div(Span(who, cls="tag"), badge, cls="who"), bubble,
               cls="answer", id=f"answer-{m.id}", **{"data-rev": _text_rev(m.output)})


def _answer_edit(m):
    """The prompt answer switched into edit mode: a textarea over `m.output` with
    Save/Cancel. Save writes the output back without touching the question or
    re-asking the AI; Cancel restores the rendered answer."""
    mid = m.id
    ta = Textarea(m.output, name="output", id=f"ta-ans-{mid}", rows="1", cls="cell-edit")
    save = Button("Save", type="button", cls="cell-btn run",
                  hx_post="/cell/answer/save", hx_include=f"#ta-ans-{mid}",
                  hx_vals=json.dumps({"id": mid}),
                  hx_target=f"#answer-{mid}", hx_swap="outerHTML")
    cancel = Button("Cancel", type="button", cls="cell-btn",
                    hx_get=f"/cell/answer/view?id={mid}",
                    hx_target=f"#answer-{mid}", hx_swap="outerHTML")
    js = _focus_js(f"ans-{mid}")
    return Div(Div(Span("Edit answer", cls="tag"), save, cancel, cls="who"),
               ta, Script(js), cls="answer", id=f"answer-{mid}", **{"data-rev": _text_rev(m.output)})


def _rendered_content(m):
    """Read-only, click-to-edit rendering of a cell's source: markdown for notes,
    syntax-highlighted code for code cells, plain text for prompts."""
    edit = dict(hx_get=f"/cell/edit?id={m.id}", hx_target=f"#cell-{m.id}",
                hx_swap="outerHTML", title="click to edit")
    has = (m.content or "").strip()
    if m.msg_type == "note":
        inner = render_md(m.content) if has else Span("Empty note — click to edit", cls="muted")
        return Div(inner, cls="note-view md clickedit", **edit)
    if m.msg_type == "code":
        inner = render_code(m.content) if has else Span("Empty cell — click to edit", cls="muted")
        return Div(inner, cls="code-view clickedit", **edit)
    inner = m.content if has else Span("Empty prompt — click to edit", cls="muted")
    return Div(inner, cls="prompt-view clickedit", **edit)


def _answer_code_blocks(md: str) -> list[tuple[str, str]]:
    """Fenced code blocks from an AI answer as (lang, code) pairs, in order — the
    source for "split to code" (SolveIt's `W`). The language tag decides where a
    block lands on split: python/unlabeled become runnable code cells, while
    `mermaid` becomes a note (which renders the fence as a diagram)."""
    blocks, cur, fence, lang = [], None, None, ""
    for line in (md or "").splitlines():
        s = line.lstrip()
        if fence is None:
            mt = re.match(r"(`{3,}|~{3,})\s*([\w+-]*)", s)   # opening fence + lang
            if mt:
                fence, lang, cur = s[0], (mt.group(2) or "").lower(), []
        elif re.match(r"(`{3,}|~{3,})\s*$", s) and s[0] == fence:
            blocks.append((lang, "\n".join(cur)))            # closing fence (same char)
            fence, cur, lang = None, None, ""
        else:
            cur.append(line)
    return [(lg, b) for lg, b in blocks if b.strip()]


def MsgRow(m, num=None):
    """A cell in its default rendered (read-only, click-to-edit) state."""
    primary = [] if m.msg_type == "note" else [
        _stream_btn(_PRIMARY[m.msg_type], "/cell/exec", cls="cell-btn run",
                    vals={"id": m.id}, title="Re-run this cell",
                    onclick=(f"_showCellSpinner('{m.id}')" if m.msg_type == "prompt" else None))]
    if m.msg_type == "prompt" and _answer_code_blocks(m.output):
        primary.append(_stream_btn(
            "Add code as cells", "/cell/split", vals={"id": m.id},
            title="Extract the answer's code blocks into runnable code cells below"))
    if m.msg_type == "code":
        primary += _fade_buttons(m)
    return Div(_head(m, primary, num=num), _rendered_content(m), *_output_views(m),
               cls=_rowcls(m), id=f"cell-{m.id}", **{"data-rev": _rev(m)})


def _rev(m) -> str:
    """Changes with the cell's source: an open editor is only put back over the same text."""
    return _text_rev(m.content)


def _text_rev(text: str | None) -> str:
    import zlib
    return f"{zlib.crc32((text or '').encode('utf-8', 'surrogatepass')):x}"


def _fade_buttons(m):
    """Faded-scaffolding (F6) cell-toolbar affordance, mirroring "Add code as cells".

    A worked code cell gets "Make an exercise from it" in its ⋯ menu. A cell
    that is already a faded exercise gets a fade stepper (Show worked / Fill-in /
    From scratch) plus "Ask AI to check" — all re-run `/cell/fade` (or `/cell/check`)."""
    if _is_exercise(m.content):
        lvl = lambda label, n, title: _stream_btn(
            label, "/cell/fade", cls="cell-btn fade", vals={"id": m.id, "level": n}, title=title)
        return [
            lvl("Show worked", 0, "Reveal the full worked solution (level 0)"),
            lvl("Fill-in", 1, "Blank the load-bearing lines to complete (level 1)"),
            lvl("From scratch", 2, "Collapse to a goal + stub; write it yourself (level 2)"),
            _stream_btn("Ask AI to check", "/cell/check", cls="cell-btn", vals={"id": m.id},
                        title="Ask the AI to compare your attempt to the worked solution and hint"),
        ]
    return []


def _cell_edit(m, num=None, focus_start: bool = False, fresh: bool = False):
    """A cell switched into edit mode: a raw editor + Save/Run/Ask + Cancel."""
    mid = m.id
    path = "/cell/save" if m.msg_type == "note" else "/cell/run"
    run_attrs = dict(type="button", cls="cell-btn run",
                     hx_post=path, hx_include=f"#ta-{mid}", hx_vals=json.dumps({"id": mid}),
                     hx_target="#stream", hx_swap="outerHTML")
    if m.msg_type == "prompt":
        run_attrs["onclick"] = f"_showCellSpinner('{mid}')"   # instant wheel before the swap
    primary = [Button(_PRIMARY[m.msg_type], **run_attrs)]
    if m.msg_type != "note":
        # The touch equivalent of Esc. Esc drops a code/prompt cell out of the
        # editor keeping the text and WITHOUT executing (see the Escape handler
        # in STREAM_JS); a phone has no Esc, and the only other exits are
        # Run/Ask (executes — and for a prompt, spends an AI call) or Cancel
        # (discards). /cell/save is already "save without executing", so this
        # needs no new route. CSS hides it wherever a real pointer exists,
        # since Esc already covers it there. A note's primary IS Save, so it
        # doesn't need one.
        primary.append(Button("Done", type="button", cls="cell-btn done",
                              title="Stop editing, keep the text, don't run",
                              hx_post="/cell/save", hx_include=f"#ta-{mid}",
                              hx_vals=json.dumps({"id": mid}),
                              hx_target="#stream", hx_swap="outerHTML"))
    primary.append(
        Button("Cancel", type="button", cls="cell-btn",
               hx_get=f"/cell/view?id={mid}", hx_target=f"#cell-{mid}", hx_swap="outerHTML"))
    # Code cells get CodeMirror (highlight-while-editing); notes/prompts just focus.
    js = (_code_editor_js(mid, focus_start)
          if m.msg_type == "code" else _focus_js(mid, focus_start))
    return Div(_head(m, primary, num=num, show_actions=True),
               _cell_textarea(m, code=(m.msg_type == "code"), fresh=fresh),
               *_output_views(m), Script(js),
               cls=_rowcls(m) + " editing", id=f"cell-{mid}", **{"data-rev": _rev(m)})


# Editor init for an edit-mode cell. CodeMirror highlights Python as you type and
# keeps the underlying textarea synced (so htmx hx-include still posts the source);
# if CodeMirror didn't load, fall back to focusing the plain textarea.
_CODE_EDITOR_JS = """
(function(){
  var ta = document.getElementById('ta-__MID__');
  if(!ta) return;
  var focusStart = __FOCUS_START__;
  function runCell(){
    var row = ta.closest('.row');
    var btn = row && row.querySelector('.cell-btn.run');
    if(btn) btn.click();
  }
  if(window.CodeMirror){
    var cm = CodeMirror.fromTextArea(ta, {
      mode: 'python', theme: 'monokai', lineNumbers: false,
      viewportMargin: Infinity, indentUnit: 4, lineWrapping: true,
      extraKeys: { 'Cmd-Enter': function(){ cm.save(); runCell(); },
                   'Ctrl-Enter': function(){ cm.save(); runCell(); },
                   'Shift-Enter': function(){ cm.save(); runCell(); },   // Jupyter convention
                   'Cmd-/': function(){ window.__toggleComment(cm); },   // Jupyter convention
                   'Ctrl-/': function(){ window.__toggleComment(cm); },
                   'Ctrl-Space': function(){ if(window.__showCompletions) window.__showCompletions(cm); } }
    });
    cm.on('change', function(){ cm.save(); });   // keep textarea current for hx-include
    if(window.__autocompleteOnType) window.__autocompleteOnType(cm);   // dynamic completion
    setTimeout(function(){
      cm.refresh(); cm.focus();
      cm.setCursor(focusStart ? 0 : cm.lineCount(), 0);
    }, 0);
  } else {
    setTimeout(function(){
      ta.focus({preventScroll:true});   // let scroll_to own the scroll, not focus
      var n = focusStart ? 0 : ta.value.length;
      ta.setSelectionRange(n, n);
    }, 0);
  }
})();
"""

_FOCUS_JS = """
(function(){
  var t = document.getElementById('ta-__MID__');
  var focusStart = __FOCUS_START__;
  if(t) setTimeout(function(){
    // preventScroll: the browser's own focus-scroll otherwise races the scroll_to
    // scrollIntoView (setTimeout vs rAF ordering), landing the cell in a slightly
    // different spot each time. Let scroll_to be the single source of truth so the
    // beginning of a freshly inserted Ask-AI/note cell lands consistently.
    t.focus({preventScroll:true});
    var n = focusStart ? 0 : t.value.length;
    t.setSelectionRange(n, n);
  }, 0);
})();
"""


def _with_focus_options(js: str, mid: str, focus_start: bool = False) -> str:
    return js.replace("__MID__", mid).replace(
        "__FOCUS_START__", "true" if focus_start else "false")


def _focus_js(mid: str, focus_start: bool = False) -> str:
    return _with_focus_options(_FOCUS_JS, mid, focus_start)


def _code_editor_js(mid: str, focus_start: bool = False) -> str:
    return _with_focus_options(_CODE_EDITOR_JS, mid, focus_start)

# Cmd/Ctrl+/ toggles Python line comments on the selected lines, the way Jupyter
# (and most editors) do. Self-contained — we don't vendor CodeMirror's comment
# addon. Comments at the shallowest indentation of the block; if every non-blank
# line is already commented, it uncomments instead. Defined once; the cell and
# composer editors bind it in their extraKeys.
COMMENT_JS = _static_text("js/comment.js")

# Ctrl+Space completion: an async CodeMirror hint that asks /complete (which
# introspects the kernel's live namespace via jedi). Defined once on the page;
# the cell editor's extraKeys calls it. Best-effort — any failure shows nothing.
COMPLETE_JS = _static_text("js/complete.js")


STREAM_JS = """
(function(){
  // Running/editing a cell swaps all of #stream — the scroll container itself —
  // which would snap the view back to the top. Restore the position saved just
  // before the swap (see the htmx:beforeSwap handler) so you stay at the cell
  // you acted on. A pending AI answer still scrolls to follow its stream below.
  (function(){
    var s = document.getElementById('stream');
    if(s && window.__streamScroll != null) s.scrollTop = window.__streamScroll;
  })();

  // CSS field-sizing auto-grows textareas natively; only run the JS fallback
  // (measured after layout settles) where it isn't supported.
  var hasFieldSizing = window.CSS && CSS.supports && CSS.supports('field-sizing','content');
  function autosize(el){ el.style.height='auto'; el.style.height=el.scrollHeight+'px'; }
  function sizeAll(){ document.querySelectorAll('.cell-edit').forEach(autosize); }
  if(!hasFieldSizing) requestAnimationFrame(sizeAll);           // wait for final width

  // KaTeX: render LaTeX in an element (no-op offline / before KaTeX loads).
  // mistune emits \\(…\\) inline and $$…$$ block, so a single $ is left alone.
  function renderMath(el){
    if(!el || !window.renderMathInElement) return;
    try { renderMathInElement(el, { throwOnError:false, delimiters:[
      {left:'$$', right:'$$', display:true},
      {left:'\\\\[', right:'\\\\]', display:true},
      {left:'\\\\(', right:'\\\\)', display:false}
    ]}); } catch(e){}
  }

  // Mermaid: turn <pre class="mermaid"> (from ```mermaid fences) into diagrams.
  // The library (~3.2MB) is lazy-loaded on first use: ensureMermaid() injects the
  // vendored script only when a diagram is actually present, so sessions that never
  // draw one pay nothing. renderMermaid() is the entry point; it bails cheaply when
  // there's no <pre.mermaid> to draw and otherwise loads-then-renders.
  function ensureMermaid(){
    if(window.mermaid) return Promise.resolve(window.mermaid);
    if(window.__mermaidLoading) return window.__mermaidLoading;
    window.__mermaidLoading = new Promise(function(resolve, reject){
      var s = document.createElement('script');
      s.src = '/vendor/mermaid.min.js';
      s.onload = function(){ resolve(window.mermaid); };
      s.onerror = function(){ window.__mermaidLoading = null; reject(new Error('mermaid load failed')); };
      document.head.appendChild(s);
    });
    return window.__mermaidLoading;
  }
  function mermaidScope(el){
    return document.getElementById('stream') || el;
  }
  function renderMermaid(el){
    if(!el) return;
    // Cheap guard: only fetch the library when there's an unprocessed diagram.
    var scope = mermaidScope(el);
    if(!scope || !scope.querySelector('pre.mermaid:not([data-processed])')) return;
    window.__dandelionMermaidRenderQueued = true;
    ensureMermaid().then(function(){ queueMermaidRender(scope); }).catch(function(err){
      window.__dandelionMermaidRenderQueued = false;
      if(window.console && console.warn) console.warn('Dandelion Mermaid load failed', err);
    });
  }
  var MERMAID_MAX_TRIES = 3;
  function mermaidWarn(err){
    if(window.console && console.warn) console.warn('Dandelion Mermaid render failed', err);
  }
  // A node with no layout box (display:none ancestor / detached) can't be measured,
  // so mermaid collapses it — but that's not a real failure: every #stream swap
  // re-renders, so it gets another shot once it's visible. Don't judge/churn on it.
  function mermaidNodeHidden(n){
    return !(n.offsetWidth || n.offsetHeight || (n.getClientRects && n.getClientRects().length));
  }
  // Did this node actually render, or did it collapse? A diagram measured while its
  // container was unmeasurable stacks every node onto one point — the tell is a
  // ~zero-size svg. mermaid records the intrinsic size in the svg's viewBox
  // (visibility-independent, unlike getBoundingClientRect), so read that. Treating a
  // collapsed-but-present svg as success is exactly what made corrupted diagrams
  // stick until a manual re-run; failing it here lets scheduleMermaidRetry recover.
  function mermaidRenderOk(n){
    var svg = n.querySelector('svg');
    if(!svg) return false;
    if(mermaidNodeHidden(n)) return true;    // can't fairly judge a hidden node
    var vb = svg.getAttribute('viewBox');
    if(vb){
      var p = vb.split(/[ ,]+/);
      var w = parseFloat(p[2]), h = parseFloat(p[3]);
      if(isFinite(w) && isFinite(h) && (w < 4 || h < 4)) return false;
    }
    return true;
  }
  function releaseMermaidFailures(nodes, err){
    if(err) mermaidWarn(err);
    nodes.forEach(function(n){
      if(mermaidRenderOk(n)) return;
      if(n.__dandelionMermaidSource) n.textContent = n.__dandelionMermaidSource;
      if((n.__dandelionMermaidTries || 0) < MERMAID_MAX_TRIES){
        n.removeAttribute('data-processed');
      } else {
        n.setAttribute('data-mermaid-error', 'true');
      }
    });
  }
  function scheduleMermaidRetry(el){
    setTimeout(function(){
      if(!el || el.isConnected === false) return;
      Array.prototype.forEach.call(el.querySelectorAll('pre.mermaid[data-processed]'), function(n){
        if(mermaidRenderOk(n)) return;
        // A collapsed render left its (bad) svg in place; drop it back to source so
        // the re-render below starts clean rather than nesting svg-in-svg.
        if((n.__dandelionMermaidTries || 0) < MERMAID_MAX_TRIES){
          if(n.__dandelionMermaidSource) n.textContent = n.__dandelionMermaidSource;
          n.removeAttribute('data-processed');
        }
      });
      if(el.querySelector('pre.mermaid:not([data-processed])')) renderMermaid(el);
    }, 120);
  }
  function mermaidNodeId(n){
    var row = n.closest && n.closest('.row[id]');
    var base = row ? row.id : 'stream';
    var all = row ? row.querySelectorAll('pre.mermaid') : document.querySelectorAll('#stream pre.mermaid');
    var idx = Array.prototype.indexOf.call(all, n);
    if(idx < 0) idx = window.__dandelionMermaidAnonId = (window.__dandelionMermaidAnonId || 0) + 1;
    return ('dandelion-mermaid-' + base + '-' + idx).replace(/[^A-Za-z0-9_-]/g, '-');
  }
  function renderMermaidNode(n){
    if(!n || !window.mermaid) return Promise.resolve();
    var src = n.__dandelionMermaidSource || n.textContent || '';
    n.__dandelionMermaidSource = src;
    n.__dandelionMermaidTries = (n.__dandelionMermaidTries || 0) + 1;
    n.setAttribute('data-processed', 'true');
    n.setAttribute('data-mermaid-id', mermaidNodeId(n));
    try {
      return window.mermaid.render(n.getAttribute('data-mermaid-id'), src, n).then(function(result){
        n.innerHTML = result.svg;
        if(result.bindFunctions) result.bindFunctions(n);
      }).catch(function(err){
        n.textContent = src;
        releaseMermaidFailures([n], err);
      });
    } catch(err){
      n.textContent = src;
      releaseMermaidFailures([n], err);
      return Promise.resolve();
    }
  }
  function queueMermaidRender(el){
    window.__dandelionMermaidRenderScope = mermaidScope(el);
    if(window.__dandelionMermaidRenderActive) return;
    window.__dandelionMermaidRenderActive = true;
    var tick = window.requestAnimationFrame || function(fn){ setTimeout(fn, 0); };
    tick(function(){
      var scope = window.__dandelionMermaidRenderScope;
      window.__dandelionMermaidRenderScope = null;
      var chain = window.__dandelionMermaidRenderChain || Promise.resolve();
      window.__dandelionMermaidRenderChain = chain.then(function(){
        window.__dandelionMermaidRenderQueued = false;
        if(!scope || scope.isConnected === false) scope = document.getElementById('stream');
        if(!scope || !scope.querySelector('pre.mermaid:not([data-processed])')) return null;
        return drawMermaid(scope);
      }, function(){
        window.__dandelionMermaidRenderQueued = false;
        if(!scope || scope.isConnected === false) scope = document.getElementById('stream');
        if(!scope || !scope.querySelector('pre.mermaid:not([data-processed])')) return null;
        return drawMermaid(scope);
      }).then(function(){
        window.__dandelionMermaidRenderActive = false;
        if(window.__dandelionMermaidRenderScope) queueMermaidRender(window.__dandelionMermaidRenderScope);
      }, function(err){
        window.__dandelionMermaidRenderActive = false;
        mermaidWarn(err);
        if(window.__dandelionMermaidRenderScope) queueMermaidRender(window.__dandelionMermaidRenderScope);
      });
    });
  }
  // Initialised once with manual start so we control *when* it runs (after a
  // render, never mid-stream on partial source).
  function drawMermaid(el){
    if(!el || !window.mermaid) return Promise.resolve();
    if(!window.__mermaidInit){
      // Theme mermaid to the app's warm Claude palette (default theme is purple
      // and clashes with the cream/terracotta UI). 'base' + themeVariables lets us
      // pin every colour; values mirror the CSS :root vars.
      try { window.mermaid.initialize({
        startOnLoad:false, securityLevel:'strict',
        theme:'base', fontFamily:"'Styrene B','Segoe UI',system-ui,-apple-system,sans-serif",
        // useMaxWidth:true — a diagram never grows wider than its cell. mermaid emits
        // svg width:100% + max-width:<natural>px, so a diagram that already fits renders
        // at natural size (crisp, unchanged), and only one that WOULD overflow scales
        // down to fit (text shrinks mildly) instead of spilling out or forcing a
        // sideways scroll. We lean on hard top-down (`flowchart TD`) generation — see
        // _DIAGRAM_GUIDANCE — to keep diagrams narrow, so the shrink rarely bites.
        // Moderate spacing — tighter than mermaid's defaults but not crowded.
        // htmlLabels:false — node sizing then comes from SVG <text> getComputedTextLength
        // rather than measuring a <foreignObject> HTML label. foreignObject measurement
        // returns 0 whenever the node is rendered while its container isn't laid out
        // (the transient state during a #stream swap, or a display:none collapsed
        // section), which makes dagre pile every node onto one point — diagrams that
        // had rendered fine "corrupt" into a stack of overlapping boxes on the next
        // unrelated action. SVG text measurement is far more robust to that timing.
        flowchart:{ curve:'basis', htmlLabels:false, padding:12, nodeSpacing:40, rankSpacing:46, useMaxWidth:true },
        sequence:{ useMaxWidth:true, boxMargin:10, mirrorActors:false, actorMargin:50, width:150, height:42 },
        themeVariables:{
          background:'#FAF9F5',
          primaryColor:'#F5E9E2',          // node fill (soft terracotta tint)
          primaryBorderColor:'#D97757',     // accent
          primaryTextColor:'#2B2A27',       // ink
          secondaryColor:'#EDEAE1',
          tertiaryColor:'#F0EEE6',
          lineColor:'#9C988E',              // edges: muted, readable on cream
          textColor:'#2B2A27',
          mainBkg:'#F5E9E2', nodeBorder:'#D97757', clusterBkg:'#F0EEE6',
          clusterBorder:'#E4E1D8', titleColor:'#2B2A27', edgeLabelBackground:'#FAF9F5',
          fontSize:'15px',
          noteBkgColor:'#FBF3E7', noteBorderColor:'#D97757', noteTextColor:'#2B2A27',
          actorBkg:'#F5E9E2', actorBorder:'#D97757', actorTextColor:'#2B2A27',
          signalColor:'#73706A', signalTextColor:'#2B2A27', labelBoxBkgColor:'#FBF3E7',
          labelBoxBorderColor:'#D97757', activationBkgColor:'#EDEAE1'
        }
      }); } catch(e){}
      window.__mermaidInit = true;
    }
    var nodes = Array.prototype.slice.call(el.querySelectorAll('pre.mermaid:not([data-processed])'))
      .filter(function(n){ return (n.__dandelionMermaidTries || 0) < MERMAID_MAX_TRIES; });
    if(!nodes.length) return Promise.resolve();
    return nodes.reduce(function(p, n){
      return p.then(function(){ return renderMermaidNode(n); });
    }, Promise.resolve()).then(function(){ scheduleMermaidRetry(el); });
  }

  // Add a hover Copy button to each highlighted code block in answers/notes.
  function copyText(text, btn){
    function done(){ btn.textContent = 'Copied!'; setTimeout(function(){ btn.textContent = 'Copy'; }, 1200); }
    if(navigator.clipboard && navigator.clipboard.writeText){
      navigator.clipboard.writeText(text).then(done).catch(function(){ done(); });
    } else {
      var t = document.createElement('textarea'); t.value = text;
      t.style.position='fixed'; t.style.opacity='0'; document.body.appendChild(t); t.select();
      try { document.execCommand('copy'); } catch(e){}
      document.body.removeChild(t); done();
    }
  }
  function addCopyButtons(el){
    if(!el) return;
    el.querySelectorAll('.highlight').forEach(function(block){
      if(block.__copy) return; block.__copy = true;
      block.style.position = 'relative';
      var btn = document.createElement('button');
      btn.type = 'button'; btn.className = 'copy-btn'; btn.textContent = 'Copy';
      btn.addEventListener('click', function(e){
        e.stopPropagation();             // don't trigger a note's click-to-edit
        var pre = block.querySelector('pre');
        copyText(pre ? pre.innerText : block.innerText, btn);
      });
      block.appendChild(btn);
    });
  }
  document.querySelectorAll('#stream .md').forEach(function(el){   // already-rendered answers/notes
    renderMath(el); renderMermaid(el); addCopyButtons(el);
  });
  if(window.buildTOC) window.buildTOC();   // refresh the table of contents on every render

  // Drag-to-reorder: SortableJS on the cell list, dragged via each cell's handle.
  // The wrap is a fresh element on every swap, so init once per wrap.
  var wrap = document.querySelector('#stream .wrap');
  if(wrap && window.Sortable && !wrap.__sortable){
    wrap.__sortable = Sortable.create(wrap, {
      draggable: '.row', handle: '.drag-handle', animation: 150,
      ghostClass: 'sortable-ghost', chosenClass: 'sortable-chosen',
      onEnd: function(){
        var ids = Array.prototype.map.call(wrap.querySelectorAll('.row'),
          function(r){ return r.id.replace('cell-', ''); });
        fetch('/cell/move', {
          method: 'POST', headers: {'Content-Type': 'application/x-www-form-urlencoded'},
          body: 'ids=' + encodeURIComponent(ids.join(','))
        }).catch(function(){});            // best-effort; the DOM is already reordered
        if(window.buildTOC) window.buildTOC();
      }
    });
  }

  // Live AI answers: connect a vanilla EventSource for each streaming bubble.
  // 'msg' events carry the cumulative rendered markdown; 'done' closes the stream.
  // Runs on every #stream (re)render so newly-inserted placeholders get wired.
  // A browser keeps at most 6 connections to one server, over all tabs: with more than
  // that open for streams, no other request gets through and the page looks frozen. So
  // the ones whose element is gone are closed, and only the first few are opened: the
  // others follow when one ends (each end re-renders #stream).
  var MAX_STREAMS = 3;
  var here = document.getElementById('stream');        // the new one, while both are in the page
  window.__streams = (window.__streams || []).filter(function(x){
    if(here && here.contains(x.el) && x.es.readyState !== 2) return true;
    x.es.close(); return false;
  });
  function openStream(el, url){
    var es = new EventSource(url);
    window.__streams.push({el: el, es: es});
    return es;
  }
  document.querySelectorAll('[data-stream-url]').forEach(function(el){
    if(el.__streaming || !here.contains(el) || window.__streams.length >= MAX_STREAMS) return;
    el.__streaming = true;
    var es = openStream(el, el.getAttribute('data-stream-url'));
    es.addEventListener('msg', function(e){
      var s = el.closest('.stream');
      // Follow the stream ONLY when the viewport is already at the bottom (a
      // composer send / last-cell ask, where the answer really is the newest
      // thing). For a re-ask in the middle of the notebook, pinning to
      // scrollHeight would yank the viewport all the way down past the answer —
      // the "incomprehensible scroll down" — so leave the scroll position alone.
      // Measured BEFORE innerHTML grows the container.
      var stick = s && (s.scrollHeight - s.scrollTop - s.clientHeight) < 80;
      el.innerHTML = e.data;
      el.classList.add('streaming');                   // blinking caret while tokens arrive
      renderMath(el); addCopyButtons(el);              // typeset math + copy buttons as it streams
      if(stick) s.scrollTop = s.scrollHeight;
    });
    es.addEventListener('cost', function(e){
      // Turn finished: refresh the foot-of-stream meter's running cost in place.
      var meter = document.getElementById('ctxMeter');
      if(meter) meter.textContent = e.data;
    });
    es.addEventListener('done', function(e){
      el.classList.remove('streaming');                // generation finished → drop the caret
      renderMath(el); renderMermaid(el); addCopyButtons(el);  // diagrams only once source is complete
      es.close(); el.removeAttribute('data-stream-url'); el.__streaming = false;
      // The AI's tools edited cells this turn — refresh #stream so they appear.
      var row = el.closest('.row');
      if(!window.htmx) return;
      if(e && e.data && e.data.indexOf('reload') >= 0){
        window.htmx.ajax('GET', '/stream/refresh', {target:'#stream', swap:'outerHTML'});
      } else if(row && !row.querySelector('.cell-edit')){
        // The cell at rest: its answer can be edited, its code split into cells.
        window.htmx.ajax('GET', '/cell/view?id=' + row.id.replace('cell-', ''),
                         {target:'#' + row.id, swap:'outerHTML'});
      }
    });
    es.onerror = function(){ es.close(); };
  });

  // Live code execution: connect an EventSource for each running code cell.
  // 'msg' events carry the accumulated stdout/stderr (a <pre>) as it streams;
  // 'done' persists server-side and reloads #stream so the finished cell (plots,
  // normal Run button) renders. Mirrors the answer-streaming loop above.
  Array.prototype.slice.call(document.querySelectorAll('[data-exec-url]')).sort(function(a, b){
    return a.getAttribute('data-seq') - b.getAttribute('data-seq');    // started first = ends first
  }).forEach(function(el){
    if(el.__execing || !here.contains(el) || window.__streams.length >= MAX_STREAMS) return;
    el.__execing = true;
    var es = openStream(el, el.getAttribute('data-exec-url'));
    es.addEventListener('msg', function(e){
      var s = el.closest('.stream');                   // stick to bottom only if already there
      var stick = s && (s.scrollHeight - s.scrollTop - s.clientHeight) < 80;
      var box = document.createElement('div'); box.innerHTML = e.data;
      el.textContent = box.textContent;                // cumulative output snapshot (el is the <pre>)
      if(stick) s.scrollTop = s.scrollHeight;
    });
    es.addEventListener('done', function(e){
      es.close(); el.removeAttribute('data-exec-url'); el.__execing = false;
      if(window.htmx){                                 // re-render the finished cell
        window.htmx.ajax('GET', '/stream/refresh', {target:'#stream', swap:'outerHTML'});
      }
    });
    es.onerror = function(){ es.close(); };
  });

  // ---- Jupyter-style command mode ---------------------------------------
  // A cell is "selected" (command mode) by id; the highlight is re-applied on
  // every swap since #stream is replaced wholesale. Defined every render (cheap
  // reassign) so the per-render call below and the once-bound listeners share them.
  window.__cellIds = function(){
    return Array.prototype.map.call(document.querySelectorAll('#stream .row'),
      function(r){ return r.id.replace('cell-', ''); });
  };
  window.__inEditor = function(t){
    return !!(t && (t.tagName === 'TEXTAREA' || t.tagName === 'INPUT' || t.tagName === 'SELECT'
                    || t.isContentEditable || (t.closest && t.closest('.CodeMirror'))));
  };
  window.__selectCell = function(id, scroll){
    window.__selCell = id || null;
    document.querySelectorAll('#stream .row.selected').forEach(function(r){
      r.classList.remove('selected'); });
    if(!id) return;
    var row = document.getElementById('cell-' + id);
    if(row){ row.classList.add('selected'); if(scroll) row.scrollIntoView({block:'nearest'}); }
    else window.__selCell = null;
  };
  // Re-apply the selection highlight after this (re)render; drop it if the cell is gone.
  window.__selectCell(window.__selCell, false);

  // ---- collapsible sections (a heading note folds the cells beneath it) -------
  // Per-dialog collapse state in localStorage; re-applied on every render since
  // #stream is rebuilt on each action. A section runs from a heading note down to
  // the next heading of the same-or-higher level (so a # folds its ## subsections).
  function _secKey(){ var s = document.getElementById('stream');
    return 'dandelion_collapsed_' + (s ? s.getAttribute('data-dialog') : ''); }
  function _secLoad(){ try { return new Set(JSON.parse(localStorage.getItem(_secKey()) || '[]')); }
                       catch(e){ return new Set(); } }
  function _secSave(set){ try { localStorage.setItem(_secKey(), JSON.stringify(Array.from(set))); } catch(e){} }
  window.__applyCollapsed = function(){
    var set = _secLoad();
    var rows = Array.prototype.slice.call(document.querySelectorAll('#stream .row'));
    rows.forEach(function(r){ r.classList.remove('sec-hidden'); });
    function levelOf(r){ var c = r.querySelector('.sec-caret');
                         return c ? parseInt(c.getAttribute('data-sec-level'), 10) : 0; }
    for(var i = 0; i < rows.length; i++){
      var caret = rows[i].querySelector('.sec-caret');
      if(!caret) continue;
      var lvl = parseInt(caret.getAttribute('data-sec-level'), 10);
      var collapsed = set.has(caret.getAttribute('data-sec')), count = 0;
      caret.classList.toggle('collapsed', collapsed);
      for(var j = i + 1; j < rows.length; j++){
        var l = levelOf(rows[j]);
        if(l > 0 && l <= lvl) break;             // next same-or-higher heading ends the section
        if(collapsed) rows[j].classList.add('sec-hidden');
        count++;
      }
      var pill = rows[i].querySelector('.sec-count');
      if(pill){ pill.textContent = count + ' hidden';
                pill.style.display = (collapsed && count) ? '' : 'none'; }
    }
  };
  window.__toggleSection = function(id){
    var set = _secLoad();
    if(set.has(id)) set.delete(id); else set.add(id);
    _secSave(set); window.__applyCollapsed();
  };
  window.__applyCollapsed();

  if(window.__dandelionCells) return;                            // bind document listeners once
  window.__dandelionCells = true;
  // Highlighting text is for copy/paste — it must NOT open the editor. A drag to
  // select ends with a click, which htmx's click-to-edit (.clickedit hx-get)
  // would fire, swapping in the editor and discarding the selection. Guard it in
  // the CAPTURE phase (before the element's own htmx listener) and cancel the
  // click when a non-empty text selection lives inside the very cell being
  // clicked. A plain click collapses the selection on mousedown, so it passes
  // through and still opens the editor; a stray selection in another cell doesn't
  // block editing this one (anchorNode must be within the clicked view).
  document.addEventListener('click', function(e){
    var ce = e.target.closest && e.target.closest('.clickedit');
    if(!ce) return;
    var sel = window.getSelection && window.getSelection();
    if(sel && !sel.isCollapsed && sel.toString() && ce.contains(sel.anchorNode)){
      e.preventDefault();
      e.stopImmediatePropagation();     // keep htmx (and the row-select click) from firing
    }
  }, true);
  // Remember the notebook's scroll position right before htmx replaces #stream,
  // so the fresh render (above) can restore it instead of jumping to the top.
  document.addEventListener('htmx:beforeSwap', function(){
    var s = document.getElementById('stream');
    if(s) window.__streamScroll = s.scrollTop;
  });
  // Re-apply the command-mode selection highlight once htmx finishes a swap.
  // (The inline reapply runs too early on script-bearing swaps, so the class
  // gets dropped; afterSettle reliably lands after the new DOM is in place.)
  document.addEventListener('htmx:afterSettle', function(){
    // __escToCell (Esc out of an editor) and __viewCell (e.g. the neighbor a `dd`
    // delete lands on) both mean "keep this cell in view after the swap" — select
    // it AND scroll it into view (scroll:true → block:'nearest', so no jump when
    // it's already visible), instead of letting the raw scroll-restore settle the
    // viewport somewhere else (the bottom / composer, or drifting on a delete).
    var view = window.__escToCell || window.__viewCell;
    if(view && window.__selectCell){
      window.__selectCell(view, true);
      window.__escToCell = null; window.__viewCell = null;
    } else if(window.__selCell && window.__selectCell){
      window.__selectCell(window.__selCell, false);
    }
    if(window.__applyCollapsed) window.__applyCollapsed();     // re-fold sections after a swap
    // Partial swaps (answer save/cancel, single-cell view) replace a fragment
    // without re-running STREAM_JS, so the line-1198 render loop never touches
    // them. Re-scan #stream so freshly-swapped diagrams/math/copy buttons render.
    // (e.detail.target is the *detached* old node on outerHTML swaps, so we can't
    // rely on it.) Idempotent: renderMermaid skips [data-processed], addCopyButtons
    // skips __copy, and KaTeX re-typeset is a no-op once delimiters are gone.
    document.querySelectorAll('#stream .md').forEach(function(el){
      renderMath(el); renderMermaid(el); addCopyButtons(el);
    });
  });
  // Click a section caret to fold/unfold the cells beneath its heading.
  document.addEventListener('click', function(e){
    var caret = e.target.closest && e.target.closest('#stream .sec-caret');
    if(caret && window.__toggleSection) window.__toggleSection(caret.getAttribute('data-sec'));
  });
  if(!hasFieldSizing){
    document.addEventListener('input', function(e){
      if(e.target.classList && e.target.classList.contains('cell-edit')) autosize(e.target);
    });
    window.addEventListener('resize', sizeAll);
  }
  document.addEventListener('keydown', function(e){
    if(e.target.classList && e.target.classList.contains('cell-edit')
       && (e.metaKey || e.ctrlKey || e.shiftKey) && e.key === 'Enter'){
      e.preventDefault();
      // Prefer a Save/Run button inside the same answer editor; fall back to the
      // cell's own run button. So Cmd+Enter while editing an AI answer saves the
      // answer rather than re-asking the question.
      var scope = e.target.closest('.answer') || e.target.closest('.row');
      var btn = scope && scope.querySelector('.cell-btn.run');
      if(btn) btn.click();                  // Shift/Cmd/Ctrl+Enter runs; plain Enter = newline
    }
  });
  // Track the cell under the cursor — the fallback target for a/b before anything
  // is selected. Clicking a cell selects it (so Esc later lands on the right one).
  document.addEventListener('mouseover', function(e){
    var row = e.target.closest && e.target.closest('#stream .row');
    if(row) window.__activeRow = row;
  });
  document.addEventListener('click', function(e){
    var row = e.target.closest && e.target.closest('#stream .row');
    if(row) window.__selectCell(row.id.replace('cell-', ''), false);
  });

  // Jupyter-style command mode: Esc leaves the editor; ↑/↓ or j/k move the
  // selection; Enter edits; a/b insert; dd deletes; z undoes the last delete.
  // Single-letter keys only fire when no editor/input is focused.
  function _insert(where){
    var id = window.__selCell ||
             (window.__activeRow && window.__activeRow.id.replace('cell-', ''));
    if(!id || !window.htmx) return;
    htmx.ajax('POST', '/cell/insert', {target: '#stream', swap: 'outerHTML',
      values: {id: id, where: where}});   // no type -> server inherits the anchor's
  }
  document.addEventListener('keydown', function(e){
    if((e.metaKey || e.ctrlKey) && e.key !== 'Enter') return;   // allow Cmd/Ctrl+Enter through
    if(e.target.closest && e.target.closest('.side, #grpMenu')) return;  // sidebar keys stay in the sidebar
    var inEditor = window.__inEditor(e.target);

    if(e.key === 'Escape'){                        // leave edit mode -> command mode
      if(!inEditor) return;
      var row = e.target.closest('#stream .row');
      if(!row) return;
      e.preventDefault();
      var cid = row.id.replace('cell-', '');
      // An AI answer is just another markdown view: Esc renders it (clicks the
      // answer's OWN Save), same as a note — scoped to .answer so it doesn't hit
      // the prompt row's Ask button. Mirrors the Cmd+Enter handler above.
      // __escToCell: the Esc-triggered Save below swaps all of #stream, and the
      // synchronous scroll-restore can land at the bottom (near the composer)
      // when the freshly-swapped content isn't laid out yet. Re-assert this cell
      // into view once the swap settles (see htmx:afterSettle) so Esc keeps you
      // exactly where you were editing, never yanked down to the composer.
      var ans = e.target.closest('.answer');
      if(ans){
        var asave = ans.querySelector('.cell-btn.run');
        if(asave){ window.__selCell = cid; window.__escToCell = cid; asave.click(); return; }
      }
      // A note (markdown) cell renders on Esc — same as Save — instead of just
      // dropping focus while it keeps showing the raw source. Code/prompt cells
      // only fall back to command mode (Jupyter never runs code on Esc).
      if(row.classList.contains('note')){
        var save = row.querySelector('.cell-btn.run');
        if(save){ window.__selCell = cid; window.__escToCell = cid; save.click(); return; }
      }
      if(e.target.blur) e.target.blur();
      window.__selectCell(cid, false);
      return;
    }
    if(inEditor || e.altKey) return;               // everything below is command-mode only
    if(e.key !== 'd') window.__lastD = 0;           // any other key breaks a pending 'dd'

    var ids = window.__cellIds();
    if(!ids.length) return;
    var idx = ids.indexOf(window.__selCell);

    if(e.key === 'ArrowDown' || e.key === 'j'){
      e.preventDefault();
      window.__selectCell(ids[idx < 0 ? 0 : Math.min(ids.length - 1, idx + 1)], true);
    } else if(e.key === 'ArrowUp' || e.key === 'k'){
      e.preventDefault();
      window.__selectCell(ids[idx < 0 ? ids.length - 1 : Math.max(0, idx - 1)], true);
    } else if(e.key === 'Enter'){
      if(idx < 0) return;
      e.preventDefault();
      var row = document.getElementById('cell-' + window.__selCell);
      if(e.shiftKey || e.metaKey || e.ctrlKey){    // Jupyter: run the cell, don't edit it
        var rb = row && row.querySelector('.cell-btn.run');
        if(rb) rb.click();                         // code/prompt run; a note is already rendered
        // Shift+Enter advances to the next cell (Jupyter) — but a prompt streams
        // its answer in below, so stay on it and watch instead of jumping to the
        // next section. Only code/note cells advance.
        if(e.shiftKey && !e.metaKey && !e.ctrlKey && row && !row.classList.contains('prompt'))
          window.__selectCell(ids[Math.min(ids.length - 1, idx + 1)], true);
        return;
      }
      var view = row && row.querySelector('.clickedit');
      if(view){ view.click(); return; }            // plain Enter: rendered cell -> open its editor
      var cm = row && row.querySelector('.CodeMirror');
      if(cm && cm.CodeMirror){ cm.CodeMirror.focus(); return; }
      var ta = row && row.querySelector('textarea');
      if(ta) ta.focus();
    } else if(e.key === 'a' || e.key === 'b'){
      e.preventDefault();
      _insert(e.key === 'a' ? 'above' : 'below');
    } else if(e.key === 'y' || e.key === 'm' || e.key === 'i'){   // convert cell type
      if(idx < 0 || !window.htmx) return;
      e.preventDefault();
      var t = e.key === 'y' ? 'code' : (e.key === 'm' ? 'note' : 'prompt');
      htmx.ajax('POST', '/cell/type', {target: '#stream', swap: 'outerHTML',
        values: {id: ids[idx], msg_type: t}});   // id is unchanged -> selection persists
    } else if(e.key === 'd'){                       // dd within 600ms = delete
      var now = Date.now();
      if(window.__lastD && now - window.__lastD < 600){
        window.__lastD = 0;
        if(idx < 0 || !window.htmx) return;
        e.preventDefault();
        // Land on the cell directly following the deleted one (or the previous one
        // if it was last) and bring it into view with minimal scroll — no drifting
        // down to the composer, focus stays right where the deleted cell was.
        window.__selCell = ids[idx + 1] || ids[idx - 1] || null;
        window.__viewCell = window.__selCell;
        htmx.ajax('POST', '/cell/delete', {target: '#stream', swap: 'outerHTML',
          values: {id: ids[idx]}});
      } else { window.__lastD = now; }
    } else if(e.key === 'z'){                       // undo last delete
      if(!window.htmx) return;
      e.preventDefault();
      htmx.ajax('POST', '/cell/undo', {target: '#stream', swap: 'outerHTML', values: {}});
    }
  });
})();
"""


# Published API rates ($/1M tokens) for the models the subscription CLI routes
# to, so we can show an estimated session cost when the CLI reports
# total_cost_usd == 0 (some Max setups do). Cache reads bill ~0.1x input, writes
# ~1.25x. Keep in sync with kernel_server.MODEL_NAMES / shared/models.md.
_PRICES = {"opus": (5.0, 25.0), "sonnet": (3.0, 15.0), "haiku": (1.0, 5.0)}


def _est_usd(cost: dict, tier: str = "sonnet") -> float:
    """Estimate session cost from accumulated token usage at published API rates —
    the fallback when the CLI itself doesn't report a dollar figure. Defaults to the
    Sonnet tier (the notebook CLI's default model)."""
    in_rate, out_rate = _PRICES.get(tier, _PRICES["sonnet"])
    return (cost["input"] * in_rate + cost["output"] * out_rate
            + cost["cache_read"] * in_rate * 0.1
            + cost["cache_write"] * in_rate * 1.25) / 1_000_000


def _cost_label(cost: dict) -> str:
    """Compact running-cost segment for the context meter: the dollar figure the
    Max-plan CLI reported this session, or a token-based estimate if it reported
    none, plus the turn count."""
    usd, estimated = cost["usd"], False
    if usd <= 0:                                   # subscription reported no $ — estimate
        usd, estimated = _est_usd(cost), True
    money = f"${usd:.2f}" if usd >= 0.01 else f"${usd:.3f}"
    turns = cost["turns"]
    return f"{'~' if estimated else ''}{money} this session · {turns} turn{'' if turns == 1 else 's'}"


def _ctx_meter_text(msgs, dialog=None):
    """The foot-of-stream read-out: how much of the notebook the AI would see right
    now, plus — once the session has run a turn — its running cost."""
    toks = est_tokens(build_context(msgs))
    n_muted = sum(1 for m in msgs if m.muted)
    n_pin = sum(1 for m in msgs if m.pinned)
    bits = [f"AI context ≈ {toks:,} tokens", f"{len(msgs) - n_muted}/{len(msgs)} cells in"]
    if n_pin:
        bits.append(f"{n_pin} pinned")
    if n_muted:
        bits.append(f"{n_muted} muted")
    cost = cost_for(dialog if dialog is not None else cur("dialog"))
    if cost and cost["turns"]:
        bits.append(_cost_label(cost))
    return " · ".join(bits)


def _ctx_meter(msgs):
    """A live read-out of context size and running cost. `id` so the SSE answer
    stream can refresh just this line (a `cost` event) after each turn."""
    return Div(_ctx_meter_text(msgs), id="ctxMeter", cls="ctx-meter",
               title="context is estimated (~4 chars/token); running cost is what the "
                     "Max-plan CLI reports this session would bill at API rates")


# (label, composer mode, text) offered on an empty dialog; clicking only fills the box.
_EXAMPLES = (
    ("Plot a wave", "code", "import numpy as np\nimport matplotlib.pyplot as plt\n\n"
                            "x = np.linspace(0, 10, 200)\nplt.plot(x, np.sin(x));"),
    ("Understand attention", "prompt", "Help me understand attention in transformers, one small step at a time."),
)


def Stream():
    msgs = STATE["backend"].messages(cur("dialog"))
    editing = pop_cur("editing", None)            # a just-inserted cell opens in edit mode (one-shot)
    focus_start = pop_cur("focus_start", None)    # inserted cells put the cursor at the beginning
    scroll_to = pop_cur("scroll_to", None)        # scroll a just-added cell into view (one-shot)
    flash = pop_cur("flash", None)                # transient confirmation banner (one-shot)
    if not msgs:
        start = lambda mode, icon, label, sub: Button(
            _icon(icon, 18), Span(Strong(label), Span(sub, cls="muted")), type="button",
            cls="start-btn",
            onclick=f"setMode('{mode}');setTimeout(function(){{var c=document.querySelector("
                    "'.composer .CodeMirror');if(c&&c.CodeMirror)c.CodeMirror.focus();else{{var t="
                    "document.getElementById('composerInput');if(t)t.focus();}}}},0);")
        inner = Div(Div(
            Div("What would you like to work on?", cls="empty-title"),
            Div("A dialog is one page of code, notes and questions to the AI. "
                "Work in small steps, and ask when you're stuck.", cls="empty-sub"),
            Div(start("prompt", "sparkle", "Ask AI", "Get a hint or an explanation"),
                start("code", "code", "Code", "Write Python and run it"),
                start("note", "note", "Note", "Write down what you learn"),
                cls="start-grid"),
            Div(Span("Or try an example:", cls="muted"),
                *[Button(label, type="button", cls="example", title="Puts it in the box below; nothing is sent yet",
                         onclick=f"__fillComposer({json.dumps(mode)},{json.dumps(text)})")
                  for label, mode, text in _EXAMPLES], cls="examples"),
            cls="empty"), cls="wrap")
    else:
        rows = [
            _cell_edit(m, num=i, focus_start=(m.id == focus_start), fresh=True)
            if m.id == editing else MsgRow(m, num=i)
            for i, m in enumerate(msgs, 1)
        ]
        inner = Div(*_run_bar(), *rows, _ctx_meter(msgs), cls="wrap")
    extra = ()
    if scroll_to:
        # The #stream swap resets the scroll container to the top; bring the target
        # cell back into view. scrollIntoView (not scrollTop=scrollHeight) handles
        # both a just-added cell at the bottom (composer /send) and a re-run cell in
        # the middle (re-asking a prompt). rAF so it runs after layout settles.
        #
        # Always 'nearest' — the LEAST scroll that makes the cell visible: no
        # movement at all when it's already on screen (the common case for a
        # re-run), and only a minimal nudge otherwise. Never 'center': in a long
        # notebook centering yanks a top cell halfway down for no reason, and can't
        # center a bottom cell so it scrolls unpredictably. The streaming answer
        # follows tokens only when already at the bottom (see STREAM_JS), so a
        # mid-notebook re-ask stays exactly where the user left it.
        extra = (Script("requestAnimationFrame(function(){var c="
                        f"document.getElementById('cell-{scroll_to}');"
                        "if(c)c.scrollIntoView({block:'nearest'});});"),)
    if flash:
        # A self-removing banner: fades after a couple seconds so a copy lands with
        # visible feedback even though the current dialog's cells don't change.
        extra = extra + (Div(flash, cls="flash", id="flash"),
                         Script("setTimeout(function(){var f=document.getElementById('flash');"
                                "if(f)f.remove();},2400);"))
    was = pop_cur("renamed_from", None)           # just named itself: sidebar.js updates the page
    return Div(inner, Script(STREAM_JS), *extra, cls="stream", id="stream",
               **{"data-dialog": cur("dialog"), **({"data-was": was} if was else {})})


COMPOSER_JS = _static_text("js/composer.js")


# A floating "Ask AI ↗" bubble over text selected in the dialog stream — the paper
# panel's selection toolbar, but for the conversation itself. Attaches once at the
# document level so it survives #stream htmx swaps, and reuses __askComposer.
STREAM_SEL_JS = _static_text("js/stream_sel.js")


def _usable(mid: str) -> bool:
    """Whether this machine can reach the model: its command-line tool is installed, or
    its API key is set. A model we know nothing about counts as usable."""
    if codex_cli.is_cli_model(mid):
        return codex_cli.codex_bin() is not None
    if claude_cli.is_cli_model(mid):
        return claude_cli.claude_bin() is not None
    if mid in secrets_store.PROVIDERS:
        return bool(secrets_store.key_for_model(mid))
    return True


def _runs_here() -> bool:
    """Whether AI answers come from this computer's own sign-ins and keys."""
    target = getattr(STATE["backend"], "target", None)
    return getattr(target, "backend", "kernel") == "kernel" and not getattr(target, "is_remote", False)


def _model_choices() -> list[dict]:
    """The models that can answer from here: what each sign-in and key can use, once the
    providers have said so. With the kernel elsewhere its keys are unknown, so targets.yaml
    stands as it is. The model in use is always there."""
    listed = list_models()
    if _runs_here():
        modelslib.refresh()
        models = [m for m in modelslib.offered(listed) if _usable(m["id"])]
        if models:
            if all(m["id"] != STATE["model"] for m in models):
                models.append({"id": STATE["model"], "label": _model_label(STATE["model"]),
                               "group": modelslib.MAIN})
            return models
    usual = lambda i: i.endswith("-high") or not _is_subscription_model(i)
    return [{**m, "group": modelslib.MAIN if usual(m["id"]) else modelslib.EFFORT} for m in listed]


def ModelSelect():
    """The models that can answer from here, the usual one of each family first."""
    models = _model_choices()
    groups = [Optgroup(*[Option(m["label"], value=m["id"], selected=(m["id"] == STATE["model"]))
                         for m in models if m["group"] == g], label=text)
              for g, text in ((modelslib.MAIN, "Models"),
                              (modelslib.EFFORT, "Faster (low) or deeper (max)"),
                              (modelslib.OLDER, "Earlier versions"))
              if any(m["group"] == g for m in models)]
    # Submitted with the send form (name="model"); also persisted on change via
    # hx_post so the picker is authoritative even without sending — a re-run of an
    # existing cell reads STATE["model"], not the composer form.
    # While the providers are being asked, the picker fetches itself again, once.
    late = Span(hidden=True, hx_get="/model/picker", hx_trigger="load", hx_target="#modelPicker",
                hx_swap="outerHTML") if _runs_here() and modelslib.pending() else ""
    return Span(Select(*groups, name="model", cls="msel",
                  title="Which AI answers. Models that need a sign-in or a key appear once set up in Settings.",
                  hx_post="/model/select", hx_trigger="change", hx_swap="none"),
                late, id="modelPicker")


def ModeSelect():
    """The SolveIt AI mode — how the assistant should respond (learning/concise/
    standard). Submitted with the send form (name="ai_mode") and remembered."""
    cur = STATE.get("ai_mode", DEFAULT_MODE)
    says = {"learning": "hints", "concise": "short", "standard": "full"}
    opts = [Option(f"{label} · {says[mid]}" if mid in says else label, value=mid, selected=(mid == cur))
            for mid, label in AI_MODES]
    return Select(*opts, name="ai_mode", cls="msel",
                  title="How the AI answers. Learning: hints and questions, so you work it out. "
                        "Concise: short answers. Standard: full answers.")


def Composer():
    cur = STATE.get("msg_type", "prompt")

    def mode(val, label):
        sel = val == cur
        # Clicking a mode sets the hidden msg_type and highlights the chip.
        return Label(label, cls=f"mode{' sel' if sel else ''}",
                     onclick=f"setMode('{val}')", **{"data-val": val})

    return Div(Div(Div(
        Form(
            Input(type="hidden", name="msg_type", value=cur, id="msgType"),
            Textarea(name="content", id="composerInput", rows="1",
                     placeholder="Ask, write code, or add a note…   ⇧↵ to send",
                     title="Shift+Enter sends · Enter adds a newline · Tab switches Ask AI / Code / Note"),
            Div(
                Div(mode("prompt", "Ask AI"), mode("code", "Code"),
                    mode("note", "Note"), cls="modes", id="modeChips",
                    # Keep the text box focused: on a phone, losing it folds the row
                    # below, which moves the chips from under the finger mid-tap.
                    onmousedown="event.preventDefault()"),
                Div(ModeSelect(), ModelSelect(),
                    Button(_icon("send", 16), cls="send", type="button", title="Send  (Shift+Enter)",
                           onclick="_submitComposer()"),
                    cls="compose-opts"),
                cls="row2",
            ),
            # htmx swaps just #stream (no full-page reload) so the answer streams
            # sooner; native method/action stays as a no-JS fallback.
            method="post", action="/send", id="composerForm", cls="box",
            hx_post="/send", hx_target="#stream", hx_swap="outerHTML",
        ),
        Script(src="/static/js/ask_history.js"),
        Script(src="/static/js/composer.js"),
        cls="wrap"), cls="composer"))


def TitleEditor():
    """The dialog name, editable in place. Submits on Enter or blur."""
    return Form(
        Input(name="new", value=cur("dialog"), cls="title-edit",
              title="Rename this dialog — press Enter",
              onblur="if(this.value!==this.defaultValue)this.form.submit()",
              onkeydown="if(event.key==='Enter'){event.preventDefault();this.form.submit();}"),
        Input(type="hidden", name="old", value=cur("dialog")),
        method="post", action="/rename", cls="title-form",
    )


def _is_subscription_model(mid: str) -> bool:
    """True for models served by a signed-in CLI (plan limits), not an API key."""
    return claude_cli.is_cli_model(mid) or codex_cli.is_cli_model(mid)


_AUTH_TTL = 30.0                 # seconds; Save shouldn't re-probe two slow CLIs
_AUTH_CACHE: dict = {"at": 0.0, "val": None}
_AUTH_LOCK = threading.Lock()


def _clear_auth_cache():
    with _AUTH_LOCK:
        _AUTH_CACHE.update(at=0.0, val=None)


def _auth_probes() -> tuple[dict, dict]:
    """(claude, codex) sign-in states: probed concurrently, cached for _AUTH_TTL."""
    with _AUTH_LOCK:
        if _AUTH_CACHE["val"] is not None and time.monotonic() - _AUTH_CACHE["at"] < _AUTH_TTL:
            return _AUTH_CACHE["val"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        c, x = pool.submit(claude_cli.auth_status), pool.submit(codex_cli.auth_status)
        val = (c.result(), x.result())
    with _AUTH_LOCK:
        _AUTH_CACHE.update(at=time.monotonic(), val=val)
    return val


def _plan_card(title, *, via, st, status, status_cls, login_cmd, check_cmd, install_hint,
               used_by, note="", extra=""):
    """One subscription card: live sign-in state plus how to sign in."""
    howto = ""
    if not st["installed"]:
        howto = Div(install_hint, cls="muted small")
    elif st["logged_in"] is None:
        howto = Div(f"Run `{check_cmd}` in a terminal to check.",
                    cls="muted small")
    elif not st["logged_in"]:
        howto = Div(
            Div("Sign in from a terminal (opens your browser). No restart needed:",
                cls="small"),
            Code(login_cmd, cls="prov-cmd"))
    return Div(
        Div(Strong(title), Span(f"  ·  via {via}", cls="muted"), cls="prov-head"),
        Div(status, cls=f"prov-status {status_cls}"),
        howto,
        Div(f"Used by: {used_by}", cls="muted small"),
        (Div(note, cls="muted small") if note else ""),
        (Div(extra, cls="muted small") if extra else ""),
        cls="prov-card",
    )


def _card_state(st, via, signed_in):
    """(status text, css class) shared by the cards; `signed_in` is (text, cls)."""
    if not st["installed"]:
        return f"✗ {via} not installed", "warn"
    if st["logged_in"] is None:
        return f"? couldn't read {via} sign-in status", "warn"
    if not st["logged_in"]:
        return "✗ not signed in", "warn"
    return signed_in


def _data_folder_card(msg=None):
    """Settings row: where the data live, where that comes from, and how to change it."""
    root, src = datadir.data_root(), datadir.data_root_source()
    env = src == "env"
    refused, pending = datadir.store_refusal(), datadir.pending_root()
    why = {"env": "set by the DANDELION_DATA environment variable, which overrides the setting below",
           "pointer": f"chosen here (saved in {datadir.config_dir() / 'data-root'})",
           "default": "the default"}[src]
    return Div(
        Div("Data folder", Span(" · dialogs, papers, blog; keys stay in "
                                f"{datadir.config_dir()}", cls="muted"), cls="settings-h"),
        Div(f"Using {root}", Span(f"  ·  {why}", cls="muted"), cls="prov-card"),
        (Div(f"Pending: {pending}. It applies after you restart Dandelion; until then "
             f"{root} stays in use.", cls="muted small") if pending else ""),
        (Div("⚠ ", refused, cls="banner") if refused else ""),
        (Div(lease, cls="muted small") if (lease := datadir.lease_status()) and not refused else ""),
        (Div(msg[1], cls="saved" if msg[0] else "banner") if msg else ""),
        Details(Summary("Change folder…"), Form(
            Input(type="text", name="path", placeholder="/absolute/path/to/folder",
                  value=str(datadir.read_pointer() or ""), disabled=env, cls="keyinput",
                  aria_label="Data folder"),
            Div(Input(type="checkbox", name="confirm", id="df_confirm", disabled=env),
                Label(" I am sure. Is your cloud drive running? An unmounted drive looks like "
                      "an empty folder; this also covers a folder that already has other "
                      "files", fr="df_confirm"), cls="muted small"),
            Div("Applies after you restart Dandelion. It never moves or copies your existing "
                "dialogs: to bring them along, run dandelion backup first (with DANDELION_DATA "
                "set to the folder shown above) and dandelion restore after the restart.", cls="muted small"),
            Button("Use this folder", cls="save-btn", type="submit", name="action",
                   value="use", disabled=env),
            Button("Back to the default", cls="save-btn", type="submit", name="action",
                   value="clear", disabled=env or src != "pointer"),
            method="post", action="/settings/data-folder",
        ), cls="data-change", open=bool(msg or pending or refused)))


def _when_text(t: float) -> str:
    days = (date.today() - date.fromtimestamp(t)).days
    day = {0: "today", 1: "yesterday"}.get(days) or time.strftime("%b %d, %Y", time.localtime(t))
    return f"{day} at {time.strftime('%H:%M', time.localtime(t))}"


def _backups_card(msg=None, typed=""):
    """Settings row: the last full backup, a button to make one, and the automatic copies."""
    last = datadir.last_backup()
    size = "" if last is None or last["size"] is None else (
        f"{last['size'] / 1e6:.1f} MB" if last["size"] >= 1e5 else f"{last['size'] / 1e3:.0f} KB")
    if last is None:
        state = Div("No full backup recorded on this computer yet.", cls="prov-status warn")
    elif last["size"] is None:
        state = Div(Div(f"The last backup, {_when_text(last['at'])}, can't be found now. Was it "
                        "moved, or is its drive off?", cls="prov-status warn"),
                    Div(datadir.tilde(last["path"]), cls="muted small"))
    else:
        state = Div(Div(f"✓ Last backup {_when_text(last['at'])}", cls="prov-status ok"),
                    Div(f"{datadir.tilde(last['path'])}  ·  {size}", cls="muted small"))
    folder, n, newest = datadir.automatic_copies()
    cloud_hint = "Pick a folder on a cloud drive to have a copy off this computer."
    archive = shlex.quote(str(last["path"])) if last else "<backup file>"
    port = os.environ.get("DANDELION_PORT", "8000")
    stop = "just stop" if port == "8000" else f"just ui_port={port} stop"
    return Div(
        Div("Backups", Span(" · a copy of all your work in one file", cls="muted"),
            cls="settings-h"),
        (Div(msg[1], cls="saved" if msg[0] else "banner", role="status") if msg else ""),
        Div(state,
            Form(Label("Backup folder", fr="backup_folder", cls="small"),
                 Input(type="text", name="path", id="backup_folder", cls="keyinput",
                       value=typed or (datadir.tilde(last["path"].parent) if last else "~/Dandelion backups")),
                 Div(cloud_hint, " Dialogs marked “keep local only” are included; API keys are not.",
                     cls="muted small"),
                 Button("Back up now", cls="save-btn", type="submit"),
                 method="post", action="/settings/backup#backups", cls="backup-form",
                 onsubmit="var b=this.querySelector('button');b.disabled=true;b.textContent='Backing up…'"),
            cls="prov-card"),
        Div(f"Dandelion also keeps earlier versions of each dialog by itself while you work, in "
            f"{datadir.tilde(folder)}" + (f" ({n} now, the newest from {_when_text(newest)})" if n else "") +
            ". They are in the data folder, so they don't replace a full backup.", cls="muted small"),
        Details(Summary("Restore a backup…"),
                Div("In a terminal, in Dandelion's folder, stop Dandelion, restore the file, then "
                    "start Dandelion again. Files you already have are kept; add --force to replace "
                    "them with the ones in the backup.", cls="muted small"),
                Code(stop, cls="prov-cmd"), Code(f"just restore {archive}", cls="prov-cmd"),
                cls="data-change"), id="backups")


def SettingsPage(saved=False, data_msg=None, backup_msg=None, backup_folder=""):
    modelslib.refresh(max_age=_AUTH_TTL)        # you may have just signed in or out
    cst, xst = _auth_probes()
    modelslib.wait(5)
    models, default = _model_choices(), effective_default_model()
    if all(m["id"] != default for m in models):
        models.append({"id": default, "label": _model_label(default)})
    label_of = {m["id"]: m["label"] for m in list_models()}
    plan = (cst["plan"] or "").capitalize()
    token = cst["method"] == "oauth_token"      # `claude setup-token`: billed to the plan too
    on_plan = token or cst["method"] == "claude.ai" or (not cst["method"] and bool(plan))
    if token:   # `claude auth status` only sees that the token is set, not that it works
        claude_in = ("✓ long-lived token set", "ok")
    elif on_plan:
        claude_in = ("✓ signed in" + (f" · {plan} plan" if plan else "") + (
            f" · {cst['email']}" if cst["email"] else ""), "ok")
    else:
        how = cst["method"] or "an unknown method"
        claude_in = (f"signed in with {how} — billed to that account, not a plan", "warn")
    cstatus, ccls = _card_state(cst, "claude CLI", claude_in)
    codex_in = {"chatgpt": ("✓ signed in · ChatGPT plan", "ok"),
                "api_key": ("✓ signed in with an API key (billed per token, not a plan)", "warn"),
                }.get(xst["method"], ("✓ signed in", "ok"))
    xstatus, xcls = _card_state(xst, "codex CLI", codex_in)
    signed_in_claude = cst["installed"] and cst["logged_in"]
    claude_extra = ""
    if signed_in_claude and token:
        claude_extra = ("If Ask AI reports an invalid token, it has expired or been revoked: "
                        "run claude setup-token again.")
    elif signed_in_claude:
        claude_extra = "If Ask AI reports an expired session, run claude auth login." + (
            " claude setup-token makes the sign-in last (guide: Signing in to Claude)." if on_plan else "")
    plan_cards = [
        _plan_card("Claude subscription (Pro / Max)", via="claude CLI", st=cst,
                   status=cstatus, status_cls=ccls, login_cmd="claude auth login",
                   check_cmd="claude auth status",
                   install_hint="Install Claude Code (claude.com/claude-code), then sign in with: claude auth login",
                   used_by="the “Claude · …” models",
                   note=("Dandelion hides ANTHROPIC_API_KEY from these calls, so they always use "
                         "your plan and never bill API credits.") if signed_in_claude and on_plan else "",
                   extra=claude_extra),
        _plan_card("ChatGPT subscription (Plus / Pro)", via="codex CLI", st=xst,
                   status=xstatus, status_cls=xcls, login_cmd="codex login", check_cmd="codex login status",
                   install_hint="Install the Codex CLI (npm i -g @openai/codex), then sign in with: codex login",
                   used_by="the “Codex” models"),
    ]

    rows = []
    for s in secrets_store.status():
        is_default = s["model"] == default
        status_txt = (
            (f"✓ set ({s['masked']})" + (" — from env" if s["from_env"] else ""))
            if s["set"] else "not set"
        )
        rows.append(Div(
            Div(Strong(s["label"]),
                Span(f"  ·  {s['model']}", cls="muted"),
                (Span("  default", cls="pill-default") if is_default else ""),
                cls="prov-head"),
            Div(status_txt, cls=f"prov-status {'ok' if s['set'] else 'off'}"),
            Input(type="password", name=s["env"],
                  placeholder=("leave blank to keep current" if s["set"] else f"paste {s['label']} API key"),
                  cls="keyinput"),
            Div(f"Used by: the “{label_of.get(s['model'], s['model'])}” model  ·  "
                f"env var: {s['env']}", cls="muted small"),
            cls="prov-card",
        ))

    def _opts(pred):
        return [Option(m["label"], value=m["id"], selected=(m["id"] == default))
                for m in models if pred(m["id"])]

    groups = [Optgroup(*opts, label=lbl) for lbl, opts in (
        ("Subscription", _opts(_is_subscription_model)),
        ("API key (billed per token)", _opts(lambda i: not _is_subscription_model(i)))) if opts]

    return Html(
        Head(Title("Settings · Dandelion"), *app.hdrs, Link(rel="stylesheet", href="/static/css/app.css")),
        Body(Div(
            Div(
                Div(A("←  Back", href="/", cls="back"), Div("Settings", cls="title"),
                    cls="settings-top"),
                (Div("✓ Saved.", cls="saved") if saved else ""),
                Div("Ask AI reaches a model one of two ways. A ", Strong("subscription"),
                    " uses the plan you already pay for: sign in once with the provider's "
                    "command-line tool, no key needed. An ", Strong("API key"),
                    " is billed per token to that provider's account. Each model in the "
                    "picker uses exactly one of these.",
                    cls="settings-intro"),
                Div("Subscription", Span(" · sign in, no key, uses your plan", cls="muted"),
                    cls="settings-h"),
                *plan_cards,
                Form(
                    Div("Default model", cls="settings-h"),
                    Div(Select(*groups, name="default_model", id="default_model",
                               aria_label="Default model", cls="keyinput"),
                        Div("What the picker starts on when Dandelion starts. Changing the model "
                            "under the text box lasts until then.", cls="muted small"),
                        cls="prov-card"),
                    Div("API keys", Span(" · billed per token", cls="muted"), cls="settings-h"),
                    Div("Only needed for the models listed on each card. Keys are stored "
                        f"locally in {secrets_store.secrets_path()} (chmod 600) and never "
                        "committed; an env var of the same name overrides the file.",
                        cls="settings-intro"),
                    *rows,
                    Button("Save", cls="save-btn", type="submit"),
                    method="post", action="/settings",
                ),
                _backups_card(backup_msg, backup_folder),
                _data_folder_card(data_msg),
                cls="settings-wrap",
            ),
            cls="settings-page",
        )),
    )


def _lib_result_banner(result):
    if not result:
        return ""
    if result.get("error"):
        return Div("⚠ " + result["error"], cls="banner")
    if result.get("use"):
        pkg = result["pkg"]
        if result.get("ok"):
            return Div(Span(f"'{result['use']}' is on the kernel path — "),
                       Code(f"import {pkg}"),
                       Span(" now works in any dialog (build it first if you haven't)."),
                       cls="saved")
        return Div("⚠ couldn't reach the kernel to add the path.", cls="banner")
    nb = ("✓ built with nbdev" if result.get("nbdev_ok")
          else "notebooks emitted — " + result.get("nbdev_detail", ""))
    mods = ", ".join(result.get("modules") or []) or "no tagged cells"
    return Div(f"Built '{result['name']}': {mods}  ·  {nb}  ·  → {result.get('path','')}",
               cls="saved")


def LibrariesPage(result=None, saved=False):
    backend = STATE["backend"]
    has_kernel = hasattr(backend, "add_syspath")
    # The remote SolveIt LiveBackend can't enumerate dialogs (list_dialogs() -> []),
    # so a cross-dialog build would silently show nothing tagged. Flag it instead.
    live_cliff = (getattr(backend, "live", False) and not backend.list_dialogs())
    cards = []
    for lib in libraries.load():
        mods = nbdev_export.gather(backend, lib["name"])
        ncells = sum(len(v) for v in mods.values())
        summary = (f"{ncells} cells · {len(mods)} modules"
                   + (f" ({', '.join(sorted(mods))})" if mods else " · nothing tagged yet"))
        actions = [Form(Input(type="hidden", name="name", value=lib["name"]),
                        Button("Build", cls="cell-btn run", type="submit"),
                        method="post", action="/library/build", style="display:inline")]
        if has_kernel:
            actions.append(Form(
                Input(type="hidden", name="name", value=lib["name"]),
                Button("Use in kernel", cls="cell-btn", type="submit",
                       title=f"Put this library on the kernel path so `import {lib['pkg']}` "
                             f"works in any dialog"),
                method="post", action="/library/use", style="display:inline"))
        actions.append(Form(
            Input(type="hidden", name="name", value=lib["name"]),
            Button("Remove", cls="cell-btn del", type="submit"),
            method="post", action="/library/remove", style="display:inline",
            onsubmit=f"return confirm('Remove library {lib['name']}? "
                     f"(the registry entry only — no files are deleted)')"))
        cards.append(Div(
            Div(Strong(lib["name"]), Span(f"  ·  pkg {lib['pkg']}", cls="muted"), cls="prov-head"),
            Div(summary, cls="muted small"),
            Div(f"→ {lib['path']}", cls="muted small"),
            Div(*actions, cls="lib-actions", style="display:flex;gap:8px;margin-top:8px"),
            cls="prov-card"))
    if not cards:
        cards = [Div("No libraries yet. Create one below, then tag code cells from "
                     "their ⋯ menu (or type ", Code("#| export <name>:<module>"), ").",
                     cls="settings-intro")]
    add_form = Form(
        Span("New library", cls="ins-col-head"),
        Input(name="name", placeholder="name — used as #| export <name>:module", cls="keyinput"),
        Input(name="pkg", placeholder="package name (optional; defaults to a slug of name)",
              cls="keyinput"),
        Input(name="path", placeholder="nbdev project dir (optional)", cls="keyinput"),
        Button("Add library", cls="save-btn", type="submit"),
        method="post", action="/library/add")
    return Html(
        Head(Title("Libraries · Dandelion"), *app.hdrs, Link(rel="stylesheet", href="/static/css/app.css")),
        Body(Div(
            Div(
                Div(A("←  Back", href="/", cls="back"), Div("Libraries", cls="title"),
                    cls="settings-top"),
                (Div("✓ Saved.", cls="saved") if saved else ""),
                (Div("⚠ Cross-dialog build needs the local kernel backend (the live "
                     "SolveIt backend can't enumerate dialogs yet).", cls="banner")
                 if live_cliff else ""),
                _lib_result_banner(result),
                Div("Build a Python library from cells tagged across your dialogs. Dandelion "
                    "projects them into an nbdev project; nbdev builds the package. See the "
                    "design note for the model.", cls="settings-intro"),
                *cards,
                add_form,
                cls="settings-wrap",
            ),
            cls="settings-page",
        )),
    )


# Table of contents built from note headings (h1–h6 inside .note-view). Lives in
# Page() (not #stream), so it persists across htmx swaps; STREAM_JS calls
# window.buildTOC() on each render to keep it in sync. Toggle state is saved.
MSGLINK_JS = _static_text("js/msglink.js")

TOC_JS = _static_text("js/toc.js")


def _paper_blocks(p: dict) -> list[str]:
    """Block-split of the open paper, memoized on the paper state (md is immutable
    once ready, so the split is computed once instead of on every render)."""
    if "blocks" not in p:
        p["blocks"] = paperlib.split_blocks(p.get("md", ""))
    return p["blocks"]


def _paper_sections(p: dict) -> list[str]:
    """Section-split of the open paper, memoized — reuses the cached blocks so the
    document isn't walked twice."""
    if "sections" not in p:
        p["sections"] = paperlib.split_sections(p.get("md", ""), blocks=_paper_blocks(p))
    return p["sections"]


def PaperPanel():
    """Left reading column: the open paper as rendered markdown, or a converting
    spinner that polls until ready. Selecting text shows an 'Ask AI' button."""
    p = _paper()
    if not p:
        return Div(cls="paper", id="paperPanel")
    actions = []
    if p.get("status") == "ready":
        # The primary flow is highlight → import (see the badge + selection toolbar).
        # The sequential stepper and whole-paper bulk import live in this menu so the
        # header stays clean.
        n = len(_paper_sections(p))
        step = p.get("step", 0)
        if step < n:
            stepper = Form(
                Button(f"Next section ▸  ({step}/{n})", cls="cell-btn run", type="submit",
                       title="Bring the next section into the notebook as a note + "
                             "a code cell to reimplement it yourself"),
                method="post", action="/paper/step", cls="paper-import")
        else:
            stepper = Span(f"All {n} sections imported ✓", cls="muted small")
        bulk = Form(
            Span("Whole paper:", cls="muted small"),
            Button("¶", cls="cell-btn", type="submit", name="mode", value="para",
                   title="Import the whole paper at once — one note per paragraph"),
            Button("§", cls="cell-btn", type="submit", name="mode", value="section",
                   title="Import the whole paper at once — one note per section"),
            method="post", action="/paper/import", cls="paper-import")
        actions.append(_dropdown(
            "Import…",
            Span("Step by step", cls="ins-col-head"), stepper,
            Span("Or all at once", cls="ins-col-head"), bulk,
            title="Step through by section, or import the whole paper",
            menu_cls="paper-import-menu"))
        # collapse just the paper text — the header (incl. Import) stays put
        actions.append(Span("▾", cls="gear paper-toggle", title="Show/hide the paper text",
                            onclick="toggleCol('paper-collapsed','dandelion_paperhidden')"))
    actions.append(A("✕", href="/paper/close", cls="gear", title="Close paper"))
    head = Div(Span(p["name"], cls="paper-name"), Div(*actions, cls="paper-actions"),
               cls="paper-head")
    if p.get("status") == "converting":
        body = Div("Converting… first time runs the model and can take a bit.",
                   cls="paper-converting",
                   hx_get="/paper/status", hx_trigger="every 2s",
                   hx_target="#paperPanel", hx_swap="outerHTML")
        return Div(head, body, cls="paper", id="paperPanel")
    badge = Span(f"via {p.get('engine', '?')} · highlight text → import to notebook or ask the AI",
                 cls="muted small paper-badge")
    # Render block-by-block, each block carrying its *source markdown* in data-md,
    # so a highlight can be imported as real markdown (headings/formatting kept)
    # rather than the rendered plain text.
    body = Div(*[Div(render_md(b), cls="pblock", **{"data-md": b}) for b in _paper_blocks(p)],
               cls="paper-body md", id="paperBody")
    return Div(head, badge, body, Script(PAPER_JS), cls="paper", id="paperPanel")


# Select text in the paper → a floating button → prefill the composer (Ask AI)
# with the quoted passage, so the next question carries the paragraph as context.
PAPER_JS = """
(function(){
  // Typeset LaTeX in the paper (marker emits $$/inline math). Runs on each
  // render/swap; mistune already turned $…$ into \\(…\\), so no bare-$ delimiter.
  var body = document.getElementById('paperBody');
  if(body && window.renderMathInElement){
    try { renderMathInElement(body, { throwOnError:false, delimiters:[
      {left:'$$', right:'$$', display:true},
      {left:'\\\\[', right:'\\\\]', display:true},
      {left:'\\\\(', right:'\\\\)', display:false}
    ]}); } catch(e){}
  }
  if(window.__paperSel) return; window.__paperSel = true;
  var bar = null, curText = '', curMd = '';
  function hide(){ if(bar) bar.style.display = 'none'; }
  // Source markdown for the highlighted range: every block the selection touches,
  // in document order, so the imported note keeps headings/formatting. Snaps to
  // whole blocks (partial selection of a block still imports that block's source).
  function selectedMarkdown(sel){
    if(!sel.rangeCount) return '';
    var range = sel.getRangeAt(0), out = [];
    var blocks = document.querySelectorAll('#paperBody .pblock');
    for(var i = 0; i < blocks.length; i++){
      // intersectsNode is reliable at block boundaries (containsNode(.,true) can
      // drop a block the selection only partially covers → silent plain-text loss).
      var hit;
      try { hit = range.intersectsNode(blocks[i]); }
      catch(e){ hit = sel.containsNode(blocks[i], true); }
      if(hit){ var md = blocks[i].getAttribute('data-md'); if(md) out.push(md); }
    }
    return out.join('\\n\\n').trim();
  }
  function ask(text){
    if(window.__askComposer) window.__askComposer(text);   // shared composer prefill
    hide();
  }
  function toNotebook(text){
    // full-page POST so the new code cell opens focused (the Page render keeps
    // STATE['editing'], which an htmx/fetch round-trip would consume early).
    var f = document.createElement('form');
    f.method = 'POST'; f.action = '/paper/import-selection';
    var i = document.createElement('input');
    i.type = 'hidden'; i.name = 'text'; i.value = text;
    f.appendChild(i); document.body.appendChild(f); f.submit();
  }
  document.addEventListener('mouseup', function(){
    var paper = document.getElementById('paperBody');
    var sel = window.getSelection();
    var text = sel ? sel.toString().trim() : '';
    if(!paper || !text || !sel.anchorNode || !paper.contains(sel.anchorNode)){ hide(); return; }
    if(!bar){
      bar = document.createElement('div'); bar.className = 'sel-tools';
      var b1 = document.createElement('button');
      b1.className = 'sel-btn import'; b1.textContent = '→ Notebook';
      b1.title = 'Import this highlighted passage as a note + a code cell to reimplement it';
      b1.addEventListener('mousedown', function(e){ e.preventDefault(); toNotebook(curMd || curText); });
      var b2 = document.createElement('button');
      b2.className = 'sel-btn'; b2.textContent = 'Ask AI ↗';
      b2.title = 'Drop the passage into the composer as an Ask-AI question';
      b2.addEventListener('mousedown', function(e){ e.preventDefault(); ask(curText); });
      bar.appendChild(b1); bar.appendChild(b2);
      document.body.appendChild(bar);
    }
    curText = text;
    curMd = selectedMarkdown(sel) || text;     // source markdown for import, plain for ask
    var r = sel.getRangeAt(0).getBoundingClientRect();
    bar.style.top = (window.scrollY + r.bottom + 6) + 'px';
    bar.style.left = (window.scrollX + r.left) + 'px';
    bar.style.display = 'flex';
  });
})();
"""


def _lease_banner():
    """Read-only because of the lease: why, and the two ways out."""
    text = datadir.lease_banner()
    if not text:
        return None
    return Div(
        "⚠ ", text,
        Form(Button("Check again", type="submit"),
             method="post", action="/lease/check", style="display:inline;margin-left:10px"),
        Form(Input(type="checkbox", name="confirm", id="lease_confirm"),
             Label(" ", datadir.lease_takeover_warning(), fr="lease_confirm"),
             Button("Take over", type="submit"),
             method="post", action="/lease/take-over", style="display:inline;margin-left:10px"),
        cls="banner", id="lease-banner")


def _ro_banner(oob: bool = False):
    """Why nothing is saved (a refused folder, the lease), or an empty slot. It
    polls /lease/status so an idle page notices a switch to read-only, and
    _ReadOnlyBanner adds it out-of-band to htmx partials, which never re-render it."""
    lease = _lease_banner()
    root = datadir.store_refusal() if not lease else datadir._root_refusal()
    failed = save_failure()                      # a disk error on the last save
    return Div(*[Div("⚠ ", t, cls="banner") for t in (root, failed) if t],
               *([lease] if lease else []),
               id="ro-banner", hx_get="/lease/status", hx_trigger="every 30s",
               hx_swap="outerHTML", **({"hx_swap_oob": "true"} if oob else {}))


def Page():
    banner = (Div("⚠ ", STATE["warning"], " — showing a mock so you can still explore the UI.",
                  cls="banner") if STATE["warning"] else None)
    from . import client as _client              # a recovered (corrupt) dialog store
    store_notes = [_ro_banner(), *(Div("⚠ ", n, cls="banner") for n in
                   [*filter(None, [datadir.lease_notice()]), *_client.STORE_NOTICES])]
    return Html(
        # *app.hdrs carries htmx (+ fasthtml.js): without it the per-cell
        # hx-post buttons render but do nothing, since we return a full Html
        # document and FastHTML only auto-injects those headers when it wraps
        # body content itself.
        # app.hdrs carries everything (htmx + CodeMirror + KaTeX + Sortable),
        # all served locally from /vendor — see _LOCAL_HDRS. Fully offline.
        Head(Title("Dandelion"), *app.hdrs, Link(rel="stylesheet", href="/static/css/app.css")),
        Body(Div(
            # global top bar — above all columns, so its toggles stay reachable
            # even when the dialogs panel is hidden.
            Div(
                Div(A(Span(NotStr(_MARK_SVG), cls="mark", aria_hidden="true"),
                      Span("Dandelion", cls="name"), href="/", cls="brand top-brand", title="Dandelion"),
                    Span(_icon("panel"), cls="gear tgl icon-btn", id="tgl-side", role="button", tabindex="0",
                         aria_label="Toggle dialogs panel",
                         title="Show/hide the dialogs panel",
                         onclick="toggleCol('no-side','dandelion_noside')"),
                    # paper open → show/hide toggle; closed but this dialog
                    # remembers its source → reopen it (see /paper/reopen)
                    (Span(_icon("book"), cls="gear tgl icon-btn", id="tgl-paper", role="button", tabindex="0",
                          aria_label="Toggle paper viewer",
                          title="Show/hide the paper (PDF / markdown) viewer",
                          onclick="toggleCol('no-paper','dandelion_nopaper')")
                     if _paper() else
                     (A(_icon("book"), href="/paper/reopen", cls="gear tgl icon-btn", id="tgl-paper",
                        title="Reopen this dialog's paper",
                        onclick="try{localStorage.removeItem('dandelion_nopaper')}catch(e){}")
                      if _paper_source_for(cur("dialog")) else None)),
                    Span(_icon("toc"), cls="gear tgl toc-toggle icon-btn", id="tgl-toc", role="button", tabindex="0",
                         aria_label="Toggle table of contents",
                         title="Show/hide the table of contents",
                         onclick="toggleCol('toc-open','dandelion_toc')"),
                    TitleEditor(),
                    cls="topbar-left"),
                Div(Details(
                        Summary(_icon("source"), Span("Open", cls="lbl"), cls="gear icon-btn", title="Open a source — a PDF or a web page"),
                        Form(
                            # Explicit button → input.click() rather than a label
                            # wrapping the hidden input: nested-label + display:none
                            # file inputs fail to open the picker in some browsers.
                            # This triggers the native dialog reliably everywhere.
                            Input(type="file", name="pdf", id="pdfPick",
                                  accept="application/pdf,.pdf", cls="paper-file",
                                  onchange="try{localStorage.removeItem('dandelion_nopaper')}catch(e){};this.form.submit()"),
                            Button("Choose a PDF…", type="button", cls="src-file-label",
                                   onclick="document.getElementById('pdfPick').click()"),
                            Span("or a web page / blog", cls="ins-col-head"),
                            # type="text" (not "url") so the browser doesn't silently
                            # refuse a scheme-less paste like "arxiv.org/abs/1706.03762";
                            # the server adds https:// (paperlib.normalize_url).
                            Input(name="url", type="text", inputmode="url",
                                  placeholder="arxiv.org/abs/…  or  https://…", cls="src-url"),
                            Button("Open URL", cls="cell-btn run", type="submit"),
                            # or a file already on disk — opened in place by its path
                            # (no re-upload). Confined to home / the papers cache /
                            # $DANDELION_PAPER_DIR by _paper_path_allowed.
                            Span("or a file on this machine", cls="ins-col-head"),
                            Input(name="path", type="text",
                                  placeholder="~/papers/attention.pdf", cls="src-url",
                                  title="Open a PDF already on disk by its path (under your "
                                        "home dir, the papers cache, or $DANDELION_PAPER_DIR)"),
                            Button("Open file", cls="cell-btn run", type="submit"),
                            method="post", action="/paper/open", enctype="multipart/form-data",
                            cls="src-form",
                            onsubmit="try{localStorage.removeItem('dandelion_nopaper')}catch(e){}"),
                        cls="export"),
                    Details(Summary(_icon("download"), Span("Export", cls="lbl"), cls="gear icon-btn", title="Export this dialog"),
                            Div(A("Jupyter notebook (.ipynb)", href="/export/ipynb"),
                                A("Markdown (.md)", href="/export/md"),
                                Form(Button("Export folder…", type="submit", cls="export-link",
                                            title="Choose a folder: writes the .md, its images and the .ipynb there"),
                                     method="post", action="/export/folder", cls="export-folder"),
                                A("Python package (.zip)", href="/export/package"),
                                A("Publish to blog", href="/publish/blog", target="_blank",
                                  title="Build this dialog into your Quarto blog and open it"),
                                A("Recall / Quiz me", href="/recall",
                                  title="Generate retrieval-practice questions from this dialog"),
                                cls="export-menu"),
                            cls="export"),
                    Button(_icon("runall"), Span("Run all", cls="lbl"), cls="gear icon-btn", type="button",
                           title="Run all code cells in this dialog, top to bottom",
                           hx_post="/cell/run-all", hx_target="#stream", hx_swap="outerHTML"),
                    A(_icon("settings"), href="/settings", cls="gear icon-btn",
                      title="Settings — AI models, API keys, data folder"),
                    Details(Summary("⋯", cls="gear icon-btn", title="More"),
                            Div(Button("Restart Python", cls="export-link", type="button",
                                       title="Restart the kernel — clear all variables for this dialog",
                                       hx_post="/kernel/restart", hx_target="#stream", hx_swap="outerHTML",
                                       **{"hx-confirm": "Restart Python? This clears all variables "
                                                        "defined in this dialog. Your cells stay."}),
                                A("Libraries", href="/libraries",
                                  title="Build Python packages from tagged cells"),
                                A("Guide", href=_GUIDE, target="_blank", rel="noopener"),
                                A("Keyboard shortcuts", href=_GUIDE + "#keyboard-shortcuts-jupyter-style",
                                  target="_blank", rel="noopener"),
                                cls="export-menu"),
                            cls="export"),
                    TargetSwitcher(),
                    cls="topbar-right"),
                cls="topbar"),
            # the columns row
            Div(
                Sidebar(),
                Div(cls="gutter gutter-side", data_resize="side"),
                PaperPanel(),
                Div(cls="gutter gutter-paper", data_resize="paper"),
                Div(banner, *store_notes, _undo_notice(), Stream(), Composer(), cls="main"),
                Div(cls="gutter gutter-toc", data_resize="toc"),
                Div(Div("Contents", cls="toc-head"), Div(id="tocList", cls="toc-list"),
                    cls="toc", id="toc"),
                cls="cols"),
            cls="app" + (" paper-open" if _paper() else ""),
        ),
            # The address names the dialog: a reload shows this one again (and never
            # repeats a POST or /new), and requests tell the server which tab they're from.
            Script("(function(){var s=document.getElementById('stream');if(s)history.replaceState("
                   "null,'','/open?dialog='+encodeURIComponent(s.getAttribute('data-dialog'))"
                   "+location.hash);})();"),
            Script(src="/static/js/toc.js"), Script(src="/static/js/menus.js"), Script(src="/static/js/msglink.js")),
    )


# ---- export (.ipynb / .md) --------------------------------------------------
# The pure notebook/markdown serializers live in dandelion.export_nb (no app
# state). Re-exported here so existing references (incl. tests using app.to_ipynb
# / app.to_markdown) keep resolving.
from .export_nb import to_ipynb, to_markdown  # noqa: E402,F401


# ---- routes -----------------------------------------------------------------
# All front-end assets are vendored under dandelion/static/vendor and served from
# /vendor, so the app is fully offline — no CDN. This REPLACES FastHTML's default
# CDN headers (default_hdrs=False): local htmx + fasthtml.js, then CodeMirror,
# KaTeX, and Sortable.
_VENDOR_DIR = Path(__file__).parent / "static" / "vendor"
# The Dandelion mark, inlined so its strands follow the theme's ink (currentColor).
# A missing file costs the logo, never the import.
try:
    _MARK_SVG = (Path(__file__).parent / "static" / "img" / "mark.svg").read_text()
except OSError:
    _MARK_SVG = ""
_GUIDE = "https://github.com/slegroux/dandelion/blob/main/docs/GUIDE.md"
_LOCAL_HDRS = (
    Meta(charset="utf-8"),
    Meta(name="viewport", content="width=device-width, initial-scale=1, viewport-fit=cover"),
    Link(rel="icon", href="/static/img/favicon.svg", type="image/svg+xml"),
    Style(_PYG_RUN_CSS),                         # runnable-cell token colours, light + dark
    # Layout state (panels, column widths, folded sections) was kept under
    # pappus_* keys before the rename: copy each to its dandelion_* name once,
    # before any script reads it. The old keys stay for an older checkout.
    Script("try{var ks=[];for(var i=0;i<localStorage.length;i++)ks.push(localStorage.key(i));"
           "ks.forEach(function(k){if(k&&k.indexOf('pappus_')===0){var n='dandelion_'+k.slice(7);"
           "if(localStorage.getItem(n)===null)localStorage.setItem(n,localStorage.getItem(k));}});"
           "}catch(e){}"),
    Script(src="/vendor/htmx.min.js"),
    Script(src="/vendor/fasthtml.js"),
    Script(src="/vendor/surreal.js"),
    Script(src="/vendor/css-scope.js"),
    Link(rel="stylesheet", href="/vendor/codemirror.min.css"),
    Link(rel="stylesheet", href="/vendor/monokai.min.css"),
    Link(rel="stylesheet", href="/vendor/show-hint.min.css"),
    Script(src="/vendor/codemirror.min.js"),
    Script(src="/vendor/python.min.js"),
    Script(src="/vendor/placeholder.min.js"),
    Script(src="/vendor/show-hint.min.js"),     # Ctrl+Space completion dropdown
    Script(src="/static/js/drafts.js"),                            # keeps open editors across swaps
    Script(src="/static/js/media.js"),                             # keeps sound playing across swaps
    Script(src="/static/js/comment.js"),                           # defines window.__toggleComment (Cmd/Ctrl+/)
    Script(src="/static/js/complete.js"),                          # defines window.__kernelHint
    Script(src="/static/js/stream_sel.js"),                        # Ask-AI bubble over dialog-stream selections
    Link(rel="stylesheet", href="/vendor/katex.min.css"),
    Script(src="/vendor/katex.min.js"),
    Script(src="/vendor/auto-render.min.js"),
    # mermaid.min.js (~3.2MB) is NOT eager-loaded — renderMermaid lazy-loads it on
    # first use via ensureMermaid(), so pages without a diagram never fetch it.
    Script(src="/vendor/sortable.min.js"),
)
app, rt = fast_app(pico=False, default_hdrs=False, hdrs=_LOCAL_HDRS)
# FastHTML registers a generic "/{fname:path}.{ext:static}" route that serves
# from cwd and would shadow /vendor (404ing our assets). Drop it — we serve our
# own static files from /vendor below.
app.routes[:] = [r for r in app.routes if getattr(r, "path", "") != "/{fname:path}.{ext:static}"]


# ---- localhost-only defense (peer address + Host/Origin) -------------------
# The app executes code on the box it runs on and has no auth layer, so every
# request must originate from loopback. The PRIMARY gate is the real TCP peer
# address (scope["client"]), which the client cannot forge — so even if the app
# is bound to 0.0.0.0 by a raw `uvicorn dandelion.app:app --host 0.0.0.0` (the CLI
# refuses this, but the ASGI app can be run directly), a remote box is rejected.
# The Host/Sec-Fetch/Origin checks below remain as defense-in-depth against a
# malicious local web page driving the POST routes cross-origin; they are NOT the
# authentication (the Host header is client-controlled and must never be trusted
# for that — the reason this gate exists).
# Extra Host values accepted for the defense-in-depth Host check, e.g. a Tailscale
# MagicDNS name when the UI is fronted by `tailscale serve` (see DANDELION_TRUST_TAILNET
# below for why the peer gate also has to be widened). Comma-separated.
_EXTRA_ALLOWED_HOSTS = frozenset(
    h.strip().lower() for h in os.environ.get("DANDELION_ALLOWED_HOSTS", "").split(",") if h.strip()
)
_ALLOWED_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "testserver"}) | _EXTRA_ALLOWED_HOSTS
# Real peer addresses that count as loopback. "testclient" is what Starlette's
# in-process TestClient reports; no network peer can present it (the OS sets the
# source address), so allowlisting it is safe and keeps the test suite working.
_LOOPBACK_PEERS = frozenset({"127.0.0.1", "::1", "testclient"})

# Opt-in: also trust peers inside Tailscale's address ranges (CGNAT 100.64.0.0/10 and
# the ULA 6 range fd7a:115c:a1e0::/48). Needed because on macOS `tailscale serve` runs
# in userspace-networking mode and forwards each request to the loopback-bound app
# WITH THE ORIGINATING TAILNET IP as the peer (not 127.0.0.1) — so the primary peer
# gate would otherwise 403 every tailnet request. Enabling this extends "allowed to
# drive the code-executing app" from loopback-only to any node on your tailnet, so it
# is OFF by default; Tailscale ACLs then govern who is on the tailnet. The app still
# binds to 127.0.0.1, so a tailnet peer can only ever arrive via `tailscale serve`.
_TRUST_TAILNET = os.environ.get("DANDELION_TRUST_TAILNET", "").strip().lower() in ("1", "true", "yes", "on")
_TAILNET_NETS = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))


def _peer_ok(peer: str | None) -> bool:
    """True if this TCP peer may drive the app: always loopback; tailnet ranges too
    when DANDELION_TRUST_TAILNET is set (for `tailscale serve` on macOS)."""
    if peer in _LOOPBACK_PEERS:
        return True
    if not _TRUST_TAILNET or not peer:
        return False
    try:
        addr = ipaddress.ip_address(peer)
    except ValueError:
        return False
    return any(addr in net for net in _TAILNET_NETS)


def _host_only(raw: str) -> str:
    """The host part of a Host header, port stripped (handles IPv6 brackets)."""
    raw = (raw or "").strip()
    if raw.startswith("["):                      # [::1] or [::1]:8000
        return raw[1:raw.index("]")] if "]" in raw else raw
    if raw.count(":") == 1:                       # host:port
        return raw.rsplit(":", 1)[0]
    return raw                                     # bare host, or bare IPv6 (no port)


class _LocalGuard:
    """Pure-ASGI middleware (kept pure so it never buffers the /stream SSE
    response the way BaseHTTPMiddleware can)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        # PRIMARY auth: the unforgeable TCP peer address. Fail closed if unknown.
        client = scope.get("client")
        peer = client[0] if client else None
        if not _peer_ok(peer):
            await self._forbid(scope, receive, send, "non-loopback peer")
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1")
                   for k, v in scope.get("headers", [])}
        host_hdr = headers.get("host", "")
        if _host_only(host_hdr) not in _ALLOWED_HOSTS:
            await self._forbid(scope, receive, send, "host not allowed")
            return
        # Sec-Fetch-Site is set by browsers and cannot be spoofed from JS, so it
        # catches cross-site requests the Origin check misses (absent Origin on a
        # POST, and state-changing GET routes like /new or /publish/blog). Non-
        # browser clients omit it entirely → treated as trusted (on a loopback
        # bind that means local processes, which already have full access).
        sfs = headers.get("sec-fetch-site")
        if sfs and sfs not in ("same-origin", "none"):
            await self._forbid(scope, receive, send, f"cross-site request ({sfs})")
            return
        if scope["method"] == "POST":
            origin = headers.get("origin")
            if origin:
                from urllib.parse import urlparse
                if urlparse(origin).netloc != host_hdr:   # cross-origin POST
                    await self._forbid(scope, receive, send, "cross-origin POST")
                    return
        await self.app(scope, receive, send)

    async def _forbid(self, scope, receive, send, why):
        from starlette.responses import PlainTextResponse
        _dbg(f"blocked request: {why}")
        await PlainTextResponse(f"forbidden: {why}", status_code=403)(scope, receive, send)


class _SessionScope:
    """Pure-ASGI middleware that gives every browser session its own per-tab UI
    state. Reads the `sk_sid` cookie (minting one on the response when absent),
    and binds it to the _CUR_SID ContextVar for the duration of the request so
    cur/set_cur/pop_cur — used deep inside the render helpers — resolve to THIS
    session's overlay without every handler having to thread a session through.

    The sid is an opaque random key into the in-process SESSIONS dict; it carries
    no authority (the app is already loopback- and same-origin-guarded), it only
    selects which tab's dialog/transients you see. Non-browser / cookie-less
    callers (the MCP subprocess, tests calling handlers directly) never get a sid
    → cur/set_cur fall back to the shared global STATE, exactly as before."""

    _COOKIE = "sk_sid"

    def __init__(self, app):
        self.app = app

    def _read_sid(self, scope) -> str | None:
        for k, v in scope.get("headers", []):
            if k == b"cookie":
                for part in v.decode("latin-1").split(";"):
                    name, _, val = part.strip().partition("=")
                    if name == self._COOKIE and val:
                        return val
        return None

    @staticmethod
    def _page_dialog(scope) -> str | None:
        """The dialog of the page that sent this request: every page's address is
        /open?dialog=<name> (see Page)."""
        from urllib.parse import parse_qs, urlsplit
        h = dict(scope.get("headers", []))
        url = urlsplit((h.get(b"hx-current-url") or h.get(b"referer") or b"").decode("latin-1"))
        if url.path != "/open" or url.netloc != h.get(b"host", b"").decode("latin-1"):
            return None
        return (parse_qs(url.query).get("dialog") or [None])[0]

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        sid = self._read_sid(scope)
        minted = sid is None
        if minted:
            sid = secrets.token_urlsafe(16)
        page = self._page_dialog(scope) if STATE.get("backend") is not None else None
        name = _live_name(page) if page else None
        if page and not name and scope["method"] == "POST" \
                and scope["path"].startswith(("/cell/", "/send", "/kernel/")):
            await _gone(f"{_missing(page)}, so this was not saved.")(
                scope, receive, send)
            return
        token = _CUR_SID.set(sid)
        tab_token = _TAB.set({"dialog": name} if name else None)

        async def _send(message):
            if minted and message["type"] == "http.response.start":
                message = dict(message)
                headers = list(message.get("headers", []))
                cookie = (f"{self._COOKIE}={sid}; Path=/; HttpOnly; SameSite=Lax")
                headers.append((b"set-cookie", cookie.encode("latin-1")))
                message["headers"] = headers
            await send(message)

        try:
            await self.app(scope, receive, _send)
        finally:
            _CUR_SID.reset(token)
            _TAB.reset(tab_token)


def _gone(text: str):
    """409: what this was meant for is no longer there. The page shows the text and keeps
    what was typed (drafts.js)."""
    from starlette.responses import PlainTextResponse
    return PlainTextResponse(text, status_code=409)


def _oob_banner() -> bytes:
    return to_xml(_ro_banner(oob=True)).encode() if datadir.store_refusal() or save_failure() else b""


class _QuietLeasePoll(logging.Filter):
    """Keep the every-30-s /lease/status poll out of uvicorn's access log."""

    def filter(self, record):
        args = record.args if isinstance(record.args, tuple) else ()
        return not (len(args) > 2 and str(args[2]).startswith("/lease/status"))


logging.getLogger("uvicorn.access").addFilter(_QuietLeasePoll())


class _ReadOnlyBanner:
    """Pure-ASGI middleware: htmx swaps only part of the page, so a switch to
    read-only mid-session (another Mac took over, this Mac's hold lapsed, the
    folder went away) would never show and edits would look saved. Every htmx
    HTML response carries the banner out-of-band while anything is refused."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("path") == "/lease/status" \
                or not any(k == b"hx-request" for k, _ in scope.get("headers", [])):
            await self.app(scope, receive, send)
            return
        held, chunks = [], []

        async def _send(message):
            if message["type"] == "http.response.start":
                ctype = dict(message.get("headers", [])).get(b"content-type", b"")
                if ctype.startswith(b"text/html"):
                    held.append(message)             # hold it until the body is known
                    return
            elif message["type"] == "http.response.body" and held:
                chunks.append(message.get("body", b""))
                if message.get("more_body"):
                    return
                body = b"".join(chunks)
                if b'id="ro-banner"' not in body:
                    # off the event loop: it stats the mount and may wait on the lease lock
                    body += await anyio.to_thread.run_sync(_oob_banner)
                headers = [(k, v) for k, v in held[0].get("headers", [])
                           if k.lower() != b"content-length"]
                await send({**held[0], "headers": [*headers, (b"content-length",
                                                               str(len(body)).encode())]})
                await send({"type": "http.response.body", "body": body})
                return
            await send(message)

        await self.app(scope, receive, _send)


app.add_middleware(_ReadOnlyBanner)
app.add_middleware(_LocalGuard)
app.add_middleware(_SessionScope)


@app.on_event("startup")
def _resolve_target_on_startup():
    """Resolve the configured target (config + network probe) when the server
    actually starts, so import stays side-effect-free (S8)."""
    _ensure_target()
    modelslib.refresh()                      # so the first page already has the real list


@rt("/vendor/{fname:path}")
def vendor(fname: str, request=None):
    """Serve a vendored front-end asset (with a path-traversal guard)."""
    return _asset(_VENDOR_DIR, fname, request)


def _asset(root: Path, fname: str, request):
    """A file under `root`. The browser keeps its copy and asks whether it changed, so a
    page load doesn't send the libraries (about 700 KB) again."""
    from starlette.responses import FileResponse, PlainTextResponse, Response
    p = (root / fname).resolve()
    if not (p.is_relative_to(root.resolve()) and p.is_file()):
        return PlainTextResponse("not found", status_code=404)
    st = p.stat()
    r = FileResponse(p, stat_result=st, headers={"Cache-Control": "no-cache"})
    if request is not None and request.headers.get("if-none-match") == r.headers["etag"]:
        return Response(status_code=304, headers={"ETag": r.headers["etag"],
                                                  "Cache-Control": "no-cache"})
    return r


@rt("/static/{fname:path}")
def static(fname: str, request=None):
    """Serve a bundled JS/CSS asset from dandelion/static (path-traversal guarded)."""
    return _asset(_STATIC_DIR, fname, request)


@rt("/")
def index():
    return Page()


@rt("/switch", methods=["post"])
def switch(target: str):
    use_target(target)
    return Page()


@rt("/settings", methods=["get"])
def settings_get():
    return SettingsPage()


@rt("/settings", methods=["post"])
def settings_post(ANTHROPIC_API_KEY: str = "", ZHIPU_API_KEY: str = "",
                  OPENAI_API_KEY: str = "", default_model: str = ""):
    incoming = {
        "ANTHROPIC_API_KEY": ANTHROPIC_API_KEY,
        "ZHIPU_API_KEY": ZHIPU_API_KEY,
        "OPENAI_API_KEY": OPENAI_API_KEY,
    }
    for env, val in incoming.items():
        val = (val or "").strip()
        if val:                              # blank = keep current (don't clear)
            secrets_store.save(env, val)
            modelslib.refresh(max_age=0)     # a new key: other models
    if default_model and default_model != effective_default_model():
        save_default_model(default_model)    # and use it now; else the picker stays as it is
        STATE["model"] = default_model
    if not (datadir.store_refusal() or save_failure()):    # it would drop what isn't saved yet
        use_target(STATE["target_name"])     # reconnect so new key takes effect
    return SettingsPage(saved=True)


@rt("/settings/backup", methods=["post"])
def settings_backup(path: str = ""):
    ok, text = datadir.backup_to_folder(path)
    if ok and save_failure():
        ok, text = False, f"{text}, but without your latest edits, which could not be saved yet."
    return SettingsPage(backup_msg=(ok, text), backup_folder="" if ok else path)


@rt("/settings/data-folder", methods=["post"])
def settings_data_folder(action: str = "use", path: str = "", confirm: str = ""):
    if datadir.data_root_source() == "env":
        return SettingsPage(data_msg=(False, "DANDELION_DATA is set and overrides this."))
    if action == "clear":
        return SettingsPage(data_msg=datadir.clear_pointer())
    return SettingsPage(data_msg=datadir.use_folder(path, confirm=bool(confirm)))


def _leave_read_only(force: bool):
    """'Check again' / 'Take over': under the save lock, so no save slips in
    between; the dialogs are reloaded from disk before the first save, and the
    ones dropped from memory are kept in a local file."""
    from starlette.responses import RedirectResponse
    from . import client as _client
    if STATE.get("pending_stream") or _ANSWERS:
        set_cur("flash", "An AI answer is still coming in; press it again once it has finished "
                         "(reloading the dialogs now would lose it).")
        return RedirectResponse("/", status_code=303)
    backend, kept = STATE["backend"], []
    before = (lambda: kept.append(backend.reload())) if hasattr(backend, "reload") else None
    with _client._SAVE_LOCK:
        try:
            ok, msg = datadir.take_lease(force=force, before=before)
        except (_client.StoreUnreadable, OSError) as e:      # still read-only
            ok, msg = False, f"Still read-only: could not reload the dialogs ({e})."
        if ok and kept and getattr(backend, "last_reload_kept", False):
            backend._save()                  # the edits refused meanwhile, now saved
            msg += " Nothing changed meanwhile, so your edits were kept and saved."
        elif ok and kept:
            msg += " Dialogs reloaded from disk."
    if kept and kept[0]:
        msg += f" Edits this Mac could not save are kept in {kept[0]} (on this Mac only)."
    set_cur("flash", msg)
    return RedirectResponse("/", status_code=303)


@rt("/lease/status", methods=["get"])
def lease_status():
    return _ro_banner()


@rt("/lease/check", methods=["post"])
def lease_check():
    return _leave_read_only(force=False)


@rt("/lease/take-over", methods=["post"])
def lease_take_over(confirm: str = ""):
    if not confirm:
        from starlette.responses import RedirectResponse
        set_cur("flash", datadir.lease_takeover_warning() + " Tick the box to confirm.")
        return RedirectResponse("/", status_code=303)
    return _leave_read_only(force=True)


@rt("/libraries", methods=["get"])
def libraries_get():
    return LibrariesPage()


@rt("/library/add", methods=["post"])
def library_add(name: str = "", pkg: str = "", path: str = ""):
    try:
        libraries.add(name, pkg or None, path or None)
    except (ValueError, OSError) as e:
        return LibrariesPage(result={"error": str(e)})
    return LibrariesPage(saved=True)


@rt("/library/remove", methods=["post"])
def library_remove(name: str = ""):
    try:
        libraries.remove(name)
    except OSError as e:
        return LibrariesPage(result={"error": f"not removed: {e}"})
    return LibrariesPage()


@rt("/library/build", methods=["post"])
def library_build(name: str = ""):
    lib = libraries.get(name)
    if lib is None:
        return LibrariesPage(result={"error": f"no library named '{name}'"})
    try:
        res = nbdev_export.build_library(STATE["backend"], name, lib["path"], lib["pkg"])
    except (ValueError, OSError) as e:
        return LibrariesPage(result={"error": str(e)})
    return LibrariesPage(result={"name": name, "path": lib["path"], **res})


@rt("/library/use", methods=["post"])
def library_use(name: str = ""):
    """Make a built library importable in the kernel (put its dir on sys.path)."""
    lib = libraries.get(name)
    if lib is None:
        return LibrariesPage(result={"error": f"no library named '{name}'"})
    fn = getattr(STATE["backend"], "add_syspath", None)
    if fn is None:
        return LibrariesPage(result={"error": "this target has no kernel to import into "
                                              "(switch to the kernel backend)"})
    ok = fn(lib["path"])
    return LibrariesPage(result={"use": name, "pkg": lib["pkg"], "ok": ok})


@rt("/cell/export-to", methods=["post"])
def cell_export_to(id: str, lib: str = "", module: str = "core", draft: str = None):
    """Tag a code cell into `<lib>:<module>` (the per-cell library picker)."""
    _keep_draft(id, draft)
    backend = STATE["backend"]
    m = _msg_by_id(backend, cur("dialog"), id)
    if m is not None and m.msg_type == "code" and lib.strip():
        target = f"{lib.strip()}:{module.strip() or 'core'}"
        new = export.set_export_target(m.content, target)
        if isinstance(backend, _InMemoryBackend):
            backend.set_source(cur("dialog"), id, new)       # keeps the output
        elif hasattr(backend, "update"):
            backend.update(cur("dialog"), id, new)
    return Stream()


def _rename_one(old: str, new: str) -> None:
    """Rename a dialog: the backend (cells, kernel namespace), the Codex session,
    and the open dialog if it was this one. Raises ValueError on a name clash."""
    backend = STATE["backend"]
    if not hasattr(backend, "rename"):
        raise ValueError("This backend can't rename dialogs.")
    if old not in backend.list_dialogs():       # renamed/deleted meanwhile (another tab)
        raise ValueError(f"No dialog named '{old}'.")
    backend.rename(old, new)
    try:
        codex_cli.rename(old, new)
        claude_cli.rename(old, new)
    except Exception:  # noqa: BLE001 — session carry is best-effort
        _dbg(f"CLI session rename({old!r}, {new!r}) failed")
    # Every tab that has `old` open follows it; a stale name would otherwise be
    # recreated as an empty dialog on that tab's next render.
    with _STATE_LOCK:
        if STATE.get("dialog") == old:
            STATE["dialog"] = new
        for ov in SESSIONS.values():
            if ov.get("dialog") == old:
                ov["dialog"] = new
        # and so do the answers and runs still going in it
        if (STATE.get("pending_stream") or ("",))[0] == old:
            STATE["pending_stream"] = (new, STATE["pending_stream"][1])
        for going in (_ANSWERS, STATE["pending_run"]):
            for d, mid in [k for k in going if k[0] == old]:
                going[(new, mid)] = going.pop((d, mid))
        for held in (_QUEUES, _RUN_NOTES):
            if (k := _qkey(STATE["backend"], old)) in held:
                held[(k[0], new)] = held.pop(k)
        target = STATE["target_name"]
        if (target, old) in PAPERS:
            PAPERS[(target, new)] = PAPERS.pop((target, old))
        for (t, _), paper in PAPERS.items():
            if t == target and paper.get("dialog") == old:
                paper["dialog"] = new
    _MOVED.pop(new, None)
    _MOVED[old] = new
    _move_paper_source(old, new)
    if cur("dialog") == old:
        _set_dialog(new)


@rt("/rename", methods=["post"])
def rename_dialog(old: str, new: str):
    """Rename from the title above the notebook."""
    target = _clean_path(new)
    if target and target != old:
        try:
            _rename_one(old, target)
            groupslib.rename_dialog(old, target)
            _set_dialog(target)
        except ValueError as e:
            set_cur("flash", f"Not renamed: {e}")
    return Page()


# ---- new dialogs name themselves ---------------------------------------------
_PLACEHOLDER = re.compile(r"dialog-\d+|untitled(-\d+)?")       # the names /new and /group/new give
_NAME_LATER: set[str] = set()       # a cell was running when the first question came


def _name_from(m) -> str:
    """The dialog name a cell suggests: a note's first heading or a question's first
    line, as `a-few-words`. "" when it has none, or too little to tell dialogs apart."""
    text = re.sub(r"```.*?(```|\Z)", "", (m.content or "").replace("\r\n", "\n"), flags=re.S)
    if m.msg_type == "note":
        found = re.search(r"^ {0,3}#{1,6}[ \t]+(.+)", text, flags=re.M)
        text = found.group(1) if found else ""
    elif m.msg_type != "prompt":
        return ""
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)        # a link: its words
    text = re.sub(r"https?://\S+|\$`[^`]*`", " ", text)
    text = re.sub(r"['’]", "", text)                             # don't -> dont
    line = next((ln for ln in text.splitlines() if re.search(r"\w", ln)), "")
    slug = _clean_path("-".join(re.findall(r"\w+", line.lower())).strip("_-")) or ""
    if len(slug) > 40:
        slug = slug[:41].rpartition("-")[0] or slug[:40]         # whole words
    return slug if len(slug) >= 6 and not _PLACEHOLDER.fullmatch(slug) else ""


def _unnamed() -> bool:
    """Is the open dialog still waiting for a name? Asked before a cell is added or
    changed: once a question or heading is there, the name is left alone, so a dialog
    from before this, or one renamed back by hand, never changes by itself."""
    d, backend = cur("dialog"), STATE["backend"]
    return bool(_PLACEHOLDER.fullmatch(d.rsplit("/", 1)[-1])) and hasattr(backend, "rename") \
        and (d in _NAME_LATER or not any(_name_from(m) for m in _cells(backend, d)))


def _name_dialog(m) -> None:
    """Name the open dialog, `_unnamed()` until now, after its cell `m`; its folder stays.
    Called before `m` runs. Best effort: the cell matters more than the name."""
    slug, old = _name_from(m) if m is not None else "", cur("dialog")
    if not slug:
        return
    if any(k[0] == old for k in list(STATE["pending_run"])):     # the kernel would wait for it
        _NAME_LATER.add(old)
        return
    folder = old.rpartition("/")[0]
    try:
        new = _unique_dialog(STATE["backend"], f"{folder}/{slug}" if folder else slug)
        _rename_one(old, new)
        _NAME_LATER.discard(old)
        set_cur("renamed_from", old)
        groupslib.rename_dialog(old, new)
    except Exception as e:  # noqa: BLE001
        _dbg(f"naming {old!r} failed: {type(e).__name__}: {e}")


# ---- sidebar editing: groups (name prefixes) and their arrangement ----------
def _clean_path(name: str) -> str | None:
    """A group or dialog path as typed: NFC-normalised, trimmed, no empty/./..
    segments and no invisible or control characters (look-alike names)."""
    import unicodedata
    name = unicodedata.normalize("NFC", name or "")
    if any(unicodedata.category(ch) in ("Cc", "Cf") for ch in name):
        return None
    parts = [p.strip() for p in name.strip().strip("/").split("/")]
    if not parts or any(p in ("", ".", "..") for p in parts):
        return None
    return "/".join(parts)


def _group_members(group: str) -> list[str]:
    return [d for d in STATE["backend"].list_dialogs() if d.startswith(group + "/")]


def _rename_group(old: str, new: str) -> None:
    """Rename every dialog under `old` to live under `new`, all or nothing: on any
    failure the dialogs already moved are moved back. Raises ValueError."""
    new = _clean_path(new)
    if not (old or "").strip() or not new:
        raise ValueError("A folder name can't be empty or contain empty parts.")
    if new == old:
        return
    if new.startswith(old + "/"):
        raise ValueError("A folder can't be moved inside itself.")
    members = _group_members(old)
    if not members:
        raise ValueError(f"No folder named '{old}'.")
    _rename_all([(d, new + d[len(old):]) for d in members])
    groupslib.rename_group(old, new)


def _rename_all(pairs: list[tuple[str, str]]) -> None:
    """Rename dialogs (old, new), all or nothing. Raises ValueError on a name clash."""
    seen = set(STATE["backend"].list_dialogs()) - {a for a, _ in pairs}
    for _, new in pairs:
        if new in seen:
            raise ValueError(f"'{new}' already exists.")
        seen.add(new)                           # two of them may want the same name
    done = []
    try:
        for a, b in pairs:
            _rename_one(a, b)
            done.append((a, b))
    except Exception:
        for a, b in reversed(done):             # roll back what already moved
            try:
                _rename_one(b, a)
            except Exception as e:  # noqa: BLE001 — keep undoing the rest
                _dbg(f"rollback {b!r} -> {a!r} failed: {e}")
        raise


def _ok(**kw):
    """Success, plus the dialog this tab should show next (`open`): the client
    navigates there instead of reloading a URL that may name a renamed dialog."""
    return _json({"ok": True, "open": cur("dialog"), **kw})


def _err(e) -> object:
    return _json({"ok": False, "error": str(e)}, 400)


@rt("/dialog/rename-to", methods=["post"])
def sidebar_rename_dialog(old: str, new: str):
    """Rename from the sidebar; stays on whichever dialog is open."""
    target = _clean_path(new)
    if not target:
        return _err("A dialog name can't be empty.")
    try:
        if target != old:
            _rename_one(old, target)
            groupslib.rename_dialog(old, target)
        return _ok(name=target)
    except ValueError as e:
        return _err(e)


@rt("/dialog/move", methods=["post"])
def sidebar_move_dialog(dialog: str = "", group: str = "", names: str = ""):
    """Move `dialog`, or every dialog in `names` (a JSON list), all or nothing."""
    try:
        moving = list(dict.fromkeys(json.loads(names))) if names else [dialog]
    except (ValueError, TypeError):
        moving = []
    if not moving or not all(isinstance(d, str) and d.rsplit("/", 1)[-1].strip() for d in moving):
        return _err("That dialog name isn't valid.")
    grp = _clean_path(group) if (group or "").strip() else ""
    if grp is None:
        return _err("That folder name isn't valid.")
    to = {d: "/".join(filter(None, (grp, d.rsplit("/", 1)[-1]))) for d in moving}
    pairs = [(a, b) for a, b in to.items() if a != b]
    try:
        _rename_all(pairs)
        for a, b in pairs:
            groupslib.rename_dialog(a, b)
        return _ok(name=to[moving[0]])
    except ValueError as e:
        return _err(e)


@rt("/group/rename", methods=["post"])
def sidebar_rename_group(old: str, new: str):
    try:
        _rename_group(old, new)
        return _ok(name=_clean_path(new))
    except ValueError as e:
        return _err(e)


@rt("/group/new", methods=["post"])
def sidebar_new_group(name: str):
    """A group exists through its dialogs, so a new group starts with one empty
    dialog, `<group>/untitled`, which opens."""
    grp = _clean_path(name)
    if not grp:
        return _err("A folder name can't be empty.")
    backend = STATE["backend"]
    dialog = _unique_dialog(backend, f"{grp}/untitled")
    backend.messages(dialog)                    # touch -> create (as /new does)
    save = getattr(backend, "_save", None)
    if callable(save):
        save()                                  # a new group survives a restart
    _set_dialog(dialog)
    return _ok(name=dialog)


@rt("/sidebar/order", methods=["post"])
def sidebar_order(parent: str = "", keys: str = "[]"):
    try:
        items = json.loads(keys)
    except ValueError:
        return _err("Bad order.")
    if not isinstance(items, list) or not all(isinstance(k, str) for k in items):
        return _err("Bad order.")
    groupslib.set_order(parent or "", items)
    return _ok()


@rt("/group/collapse", methods=["post"])
def sidebar_collapse(path: str, collapsed: int = 1):
    groupslib.set_collapsed(path, bool(collapsed))
    return _ok()


@rt("/open")
def open_dialog(dialog: str):
    name = _live_name(dialog)
    if name:
        _set_dialog(name)
    else:
        backend = STATE["backend"]
        if _live_name(cur("dialog")) is None:    # never bring it back as an empty one
            _set_dialog((backend.list_dialogs() or ["demo/welcome"])[0])
        set_cur("flash", f"{_missing(dialog)}.")
    return Page()


@rt("/new")
def new_dialog():
    n = 1
    # a number used before may be the address of a tab whose dialog has its own name now
    existing = {*STATE["backend"].list_dialogs(), *_MOVED}
    while f"untitled/dialog-{n}" in existing:
        n += 1
    _set_dialog(f"untitled/dialog-{n}")
    STATE["backend"].messages(cur("dialog"))  # touch -> create
    return Page()


# What was deleted lately, newest last, each entry one press of Delete: {id, at, backend,
# dialogs: [name], papers: {name: open paper}, sources: {name: its paper's source}}.
_DELETED: list[dict] = []
_DELETED_ID = itertools.count(1)
UNDELETE_SECS = 600


def _undo_notice():
    """"Deleted “x”. Undo", on every page for a while after a deletion."""
    d = next((d for d in reversed(_DELETED) if d["backend"] is STATE["backend"]
              and time.monotonic() - d["at"] < UNDELETE_SECS), None)
    if d is None:
        return None
    n = len(d["dialogs"])
    what = f"“{d['dialogs'][0]}”" if n == 1 else f"{n} dialogs"
    return Div(Span(f"Deleted {what}."),
               Form(Input(type="hidden", name="id", value=str(d["id"])),
                    Button("Undo", type="submit", cls="cell-btn run"),
                    Button("✕", type="submit", cls="gear", formaction="/dialog/undelete/dismiss",
                           title="Hide this message", aria_label="Hide this message"),
                    method="post", action="/dialog/undelete"),
               cls="undo-notice", id="undo-notice", role="status")


def _take_deleted(id: str) -> dict | None:
    with _STATE_LOCK:
        d = next((d for d in _DELETED if str(d["id"]) == id), None)
        if d is not None:
            _DELETED.remove(d)
    return d


@rt("/dialog/undelete", methods=["post"])
def dialog_undelete(id: str = ""):
    """Bring back the dialogs of one deletion, where they were, and open the first."""
    d, backend = _take_deleted(id), STATE["backend"]
    if d is None or d["backend"] is not backend:
        set_cur("flash", "Nothing to undo.")
        return Page()
    back = {}
    for name in reversed(d["dialogs"]):          # last out, first in: the order comes back too
        if new := backend.restore_dialog(name):
            back[name] = new
            _MOVED.pop(new, None)
            if name in d["papers"]:
                _set_paper(d["papers"][name], new)
            if name in d["sources"]:
                _record_paper_source(new, d["sources"][name])
    if back:
        groupslib.refresh()
        _set_dialog(back[next(n for n in d["dialogs"] if n in back)])
        set_cur("flash", "Restored. Run the code cells again to get the variables back.")
    return Page()


@rt("/dialog/undelete/dismiss", methods=["post"])
def dialog_undelete_dismiss(id: str = ""):
    _take_deleted(id)
    return Page()


def _delete_dialogs(targets: list[str]):
    """Delete each dialog in `targets`; if the active one is among them, fall back
    to a survivor (or a fresh demo/welcome if none remain)."""
    backend = STATE["backend"]
    if hasattr(backend, "delete_dialog"):
        gone = []
        for d in targets:
            if backend.delete_dialog(d):
                gone.append(d)
            _MOVED[d] = None
        if gone:
            entry = {"id": next(_DELETED_ID), "at": time.monotonic(), "backend": backend,
                     "dialogs": gone,
                     "sources": {d: r for d in gone if (r := _paper_source_for(d))}}
            with _STATE_LOCK:                      # a paper still converting is handed over whole
                entry["papers"] = {d: p for d in gone
                                   if (p := PAPERS.pop((STATE["target_name"], d), None))}
                _DELETED[:] = [x for x in _DELETED
                               if entry["at"] - x["at"] < UNDELETE_SECS] + [entry]
    for d in targets:
        _drop_queue(_qkey(backend, d))
        _RUN_NOTES.pop(_qkey(backend, d), None)
    if hasattr(backend, "reset"):                  # its variables go too; the kernel may be down
        threading.Thread(target=lambda: [backend.reset(d) for d in targets], daemon=True).start()
    with _STATE_LOCK:
        for k in [k for k in STATE["pending_run"] if k[0] in targets]:
            del STATE["pending_run"][k]
    for d in targets:
        _move_paper_source(d, None)
    for d in targets:                              # evict any lingering CLI session/cost
        try:
            from . import claude_cli
            claude_cli.drop(d)
        except Exception:  # noqa: BLE001 — eviction is best-effort cleanup
            _dbg(f"drop({d!r}) failed during delete")
        try:
            from . import codex_cli
            codex_cli.drop(d)
        except Exception:  # noqa: BLE001 — eviction is best-effort cleanup
            _dbg(f"codex drop({d!r}) failed during delete")
    if cur("dialog") in targets:
        remaining = backend.list_dialogs()
        _set_dialog(remaining[0] if remaining else "demo/welcome")
        backend.messages(cur("dialog"))       # touch -> ensure it exists


@rt("/dialog/delete", methods=["post"])
def dialog_delete(dialog: str):
    """Delete one dialog (the row's ⋯ menu)."""
    _delete_dialogs([dialog])
    return Page()


@rt("/dialog/private", methods=["post"])
def dialog_private(dialog: str):
    """Toggle whether a dialog stays local-only. Moves its file between dialogs-<key>.d
    in the data folder and dialogs-<key>.local.d in datadir.private_root()."""
    backend = STATE["backend"]
    if hasattr(backend, "set_private"):
        backend.set_private(dialog)
        if not _may_note_paper(dialog):
            _move_paper_source(dialog, None)
        groupslib.refresh()
    return Page()


@rt("/dialog/duplicate", methods=["post"])
def dialog_duplicate(dialog: str):
    """Copy an entire dialog's cells into a fresh '<name> copy' dialog, then open
    it. A local-only dialog's copy is local-only too."""
    backend = STATE["backend"]
    if not hasattr(backend, "duplicate"):
        return Page()
    existing = set(backend.list_dialogs())
    new = f"{dialog} copy"
    while new in existing:                       # avoid clobbering an earlier copy
        new += " copy"
    backend.duplicate(dialog, new)
    set_cur("dialog", new)
    return Page()


@rt("/dialog/delete-bulk", methods=["post"])
def dialog_delete_bulk(names: str = "[]"):
    """Delete several dialogs at once (shift/⌘-click multi-select). `names` is a
    JSON array of dialog names."""
    try:
        targets = [d for d in json.loads(names) if isinstance(d, str)]
    except (ValueError, TypeError):
        targets = []
    _delete_dialogs(targets)
    return Page()


@rt("/model/picker", methods=["get"])
def model_picker():
    """The picker again, once the providers have said which models they offer."""
    modelslib.wait(20)
    if modelslib.pending():                  # still waiting: 204 leaves the one there
        from starlette.responses import Response
        return Response(status_code=204)
    return ModelSelect()


@rt("/model/select", methods=["post"])
def model_select(model: str = None):
    """Persist the AI-model picker's selection without sending. Keeps STATE the
    single source of truth so re-running an existing cell (which doesn't submit the
    composer form) honors the picker. Returns nothing (hx_swap="none")."""
    if model:
        STATE["model"] = model
    return ""


@rt("/send", methods=["post"])
def send(content: str, msg_type: str = "prompt", model: str = None,
         ai_mode: str = None, htmx=None):
    content = (content or "").strip()
    if model:
        STATE["model"] = model           # remember last-used model
    if ai_mode:
        STATE["ai_mode"] = ai_mode       # remember last-used AI mode
    if msg_type:
        STATE["msg_type"] = msg_type     # remember last-used compose mode
    if content:
        backend = STATE["backend"]
        use_model = STATE["model"] if msg_type == "prompt" else None
        use_mode = STATE["ai_mode"] if msg_type == "prompt" else None
        unnamed = _unnamed()
        m = backend.add(cur("dialog"), content, msg_type, model=use_model, ai_mode=use_mode)
        if unnamed:
            _name_dialog(m)
        set_cur("scroll_to", m.id)           # render scrolls to the new cell
        if msg_type == "prompt" and _can_stream(backend, use_model):
            # Defer the AI call: the page renders an SSE-wired answer that streams
            # tokens in (the browser opens /stream), instead of blocking here.
            _set_pending_stream(cur("dialog"), m.id)
        elif msg_type == "code" and _exec_streams(backend):
            _start_streamed_exec(backend, cur("dialog"), m.id)
        elif msg_type in ("code", "prompt"):
            backend.exec(cur("dialog"), m.id)
    # The composer posts via htmx → swap just #stream (no full-page reload, so the
    # answer starts streaming sooner). A no-JS submit gets the whole page.
    return Stream() if (htmx and htmx.request) else Page()


def _cells(backend, dialog: str) -> list:
    """The dialog's cells, without creating a dialog that was renamed or deleted
    meanwhile (messages() would, and a local-only name would come back as a new one)."""
    if isinstance(backend, _InMemoryBackend):
        return backend._dialogs.get(dialog, [])
    return backend.messages(dialog)


def _msg_by_id(backend, dialog: str, mid: str):
    for m in _cells(backend, dialog):
        if m.id == mid:
            return m
    return None


def _resolve_injections(backend, dialog: str, content: str) -> str:
    """Fill $`expr` in a prompt with live kernel values before it reaches the AI.

    Only the kernel backend can evaluate (the namespace lives in its server); a
    real solveit target injects on its own side, and the mock has no namespace —
    both leave the text untouched. Best-effort by design: never block a prompt.
    """
    if not content or "$`" not in content:
        return content
    fn = getattr(backend, "eval_exprs", None)
    if fn is None:
        return content
    resolved, _warnings = fn(dialog, content)
    return resolved


def _cell_number(backend, dialog: str, mid: str):
    """The cell's 1-based number (its position in the dialog) — so a single-row
    htmx swap shows the same badge as a full render."""
    for i, m in enumerate(_cells(backend, dialog), 1):
        if m.id == mid:
            return i
    return None


_NO_CELL = "This cell is no longer in the dialog, so it was not saved. Copy your text, then reload."


def _keep_draft(id: str, draft: str | None, answer: str | None = None) -> None:
    """Store the text typed in a cell's open editor (or in its answer's) before an action
    that works on it (drafts.js sends it along)."""
    backend = STATE["backend"]
    if answer is not None and hasattr(backend, "update_output"):
        m = _msg_by_id(backend, cur("dialog"), id)
        if m is not None and m.msg_type == "prompt":
            backend.update_output(cur("dialog"), id, answer)
    if draft is not None and hasattr(backend, "update") \
            and _msg_by_id(backend, cur("dialog"), id) is not None:
        backend.update(cur("dialog"), id, draft)


@rt("/cell/run", methods=["post"])
def cell_run(id: str, content: str = ""):
    """Save a cell's edited source, then (re)execute it. Returns just the stream."""
    backend = STATE["backend"]
    if _msg_by_id(backend, cur("dialog"), id) is None:
        return _gone(_NO_CELL)
    unnamed = _unnamed()
    if hasattr(backend, "update"):
        backend.update(cur("dialog"), id, content)
    m = _msg_by_id(backend, cur("dialog"), id)
    if unnamed:
        _name_dialog(m)
    _apply_selected_model(backend, cur("dialog"), m)    # picker is authoritative on run
    if m is not None and m.msg_type == "prompt" and _can_stream(backend, m.model):
        _set_pending_stream(cur("dialog"), id)          # re-ask, streamed live
        # The #stream swap resets the scroll container to the top, so bring the
        # re-run cell (and its "Thinking…" spinner) back into view — otherwise a
        # mid-notebook re-ask looks frozen because the spinner is below the fold.
        set_cur("scroll_to", id)
    elif m is not None and m.msg_type == "code" and _exec_streams(backend):
        _start_streamed_exec(backend, cur("dialog"), id)
    elif m is not None and m.msg_type in ("code", "prompt"):
        backend.exec(cur("dialog"), id)
    return Stream()


def _answer_deltas(backend, dialog: str, m):
    """Start the selected local CLI on prompt `m`: (our own lead-in note, the text
    deltas). The notebook context is built, and $`expr` injections are resolved
    against the live kernel, fresh here; the cell's stored source keeps the raw $`…`."""
    msgs = _cells(backend, dialog)
    context = build_context(msgs, upto_id=m.id)
    content = _resolve_injections(backend, dialog, m.content)
    try:
        images, notes = collect_images(msgs, upto_id=m.id)
        n_images = count_image_outputs(msgs, upto_id=m.id)
    except Exception:  # noqa: BLE001 — a malformed stored output must not hang the answer
        images, notes, n_images = [], [], 0
    # the session is matched against the notebook, which has the question as typed
    asked = {"asked": m.content} if content != m.content else {}
    if codex_cli.is_cli_model(m.model):
        if not n_images:
            return "", stream_codex(dialog, content, context, model=m.model, mode=m.ai_mode,
                                    **asked)
        note = f"{n_images} image output(s) not sent: the Codex route is text-only"
        return f"_{note}._\n\n", stream_codex(dialog, content, context, model=m.model,
                                              mode=m.ai_mode, image_note=note, **asked)
    # only the Claude route carries images
    return "", stream_claude(dialog, content, context, model=m.model, mode=m.ai_mode,
                             images=images, image_notes=notes, **asked)


def _stopped_text(text: str) -> str:
    """An answer cut short by Stop, marked so for the reader and for the AI's next turn."""
    if len(re.findall(r"^ {0,3}```", text, flags=re.M)) % 2:
        text += "\n```"                                  # or the mark would land in the code
    return text + "\n\n_[stopped]_"


def _generate_answer(job: _Answer, backend, dialog: str, m) -> None:
    """Thread body: run the turn to its end, then store the answer."""
    acc = lead = ""                                      # lead: our own note, not the model's words
    deltas = None
    claude_cli.TURN.on_start = job.started               # so that Stop can end the CLI
    try:
        _reset_cells_dirty()                             # the AI's tools may flip this
        try:
            lead, deltas = _answer_deltas(backend, dialog, m)
            acc = lead
            if lead:
                job.push(acc)
            for delta in deltas:
                if job.cancelled:                        # replaced by a changed question
                    return
                if job.stopped:                          # what comes now is the CLI's last gasp
                    break
                acc += delta
                job.push(acc)
        except Exception as e:  # noqa: BLE001 — a failed turn must still end the stream
            _dbg(f"answer failed: {type(e).__name__}: {e}")
            if acc != lead or not m.output:              # never replaces an earlier answer
                acc += f"\n\n_[answer failed: {type(e).__name__}: {e}]_"
        job.edited = _consume_cells_dirty()              # atomic read+clear vs the MCP thread
        if job.stopped:
            acc = _stopped_text(acc) if acc != lead else lead
        elif acc == lead and job.edited:                 # tool-only turn: say something
            acc += "_Updated the notebook cells as requested._"
        if acc == lead and (m.output or job.stopped):    # nothing new: keep the earlier answer
            job.push(m.output)
        elif not job.cancelled:
            question, model = job.source
            if backend.store_result(dialog, m.id, question, acc, model=model) is None:
                job.edited = True                        # the cell changed or went: show it as it is
            job.push(acc)
    finally:
        if hasattr(deltas, "close"):
            deltas.close()                               # reaps the CLI if we stopped early
        with _STATE_LOCK:
            for k in [k for k, v in _ANSWERS.items() if v is job]:
                del _ANSWERS[k]
        with job.cond:
            job.done = True
            job.cond.notify_all()


def _join_answer(backend, dialog: str, m) -> _Answer | None:
    """The answer being generated for `m`, started now if it was asked and isn't
    running (so a reload, or a second tab, never asks twice). None when there is
    nothing to generate: it finished before this connection arrived."""
    with _STATE_LOCK:
        key, source = (dialog, m.id), (m.content, m.model)
        job, asked = _ANSWERS.get(key), STATE.get("pending_stream") == key
        if asked:                                        # taken: from here on _ANSWERS says so
            STATE["pending_stream"] = None
        if job is not None and (job.source == source or not asked):
            return job
        if job is not None:
            job.cancelled = True                         # asked again with other words or model
        elif not asked:
            return None
        job = _ANSWERS[key] = _Answer(source)
    threading.Thread(target=_generate_answer, args=(job, backend, dialog, m), daemon=True).start()
    return job


@rt("/stream")
def stream_answer(dialog: str, id: str):
    """Server-Sent-Events: follow a prompt's AI answer as it is generated.

    The browser's EventSource (see STREAM_JS) connects here for a cell whose answer
    is pending. The answer runs in its own thread; this sends its cumulative rendered
    markdown as `msg` events and finishes with a `done` event so the client closes the
    connection. Leaving the page only ends this connection, not the answer.
    """
    backend = STATE["backend"]
    m = _msg_by_id(backend, dialog, id)
    job = _join_answer(backend, dialog, m) if m is not None else None

    def gen():
        if m is None:
            yield sse_message(Div(""), event="done")
            return
        sent = ""
        while job is not None:
            with job.cond:
                if not job.done and job.text == sent:
                    job.cond.wait(15)
                text, done = job.text, job.done
            if done:
                break
            if text != sent:
                # str() unwraps NotStr -> raw (already-safe) markdown HTML for the data lines
                yield sse_message(str(render_md(text)), event="msg")
                sent = text
            else:
                yield ": keepalive\n\n"                  # lets a closed page be noticed
        final = job.text if job is not None else m.output
        yield sse_message(str(render_md(final)), event="msg")     # final state
        # Refresh the foot-of-stream meter with this turn's accrued cost/usage
        # without a full reload (the client swaps just #ctxMeter's text).
        yield sse_message(_ctx_meter_text(_cells(backend, dialog), dialog), event="cost")
        # 'reload' tells the client to refresh #stream so the AI's cell edits show.
        yield sse_message(Div("reload" if job is not None and job.edited else ""), event="done")

    return StreamingResponse(gen(), media_type="text/event-stream")


# How long a run keeps being asked about when the kernel stops answering: a dropped
# tunnel comes back and the run is still going. A tenth of it for a kernel on this machine.
POLL_GRACE_S = 60.0


@rt("/exec_stream")
def exec_stream(dialog: str, id: str, run_id: str):
    """Server-Sent-Events: stream a code cell's execution output as it runs.

    The browser's EventSource (see STREAM_JS) connects here for a code cell whose
    run is pending. We emit the accumulated stdout/stderr as `msg` events and — when the
    run has finished and is saved (_follow_run) — emit a `done` event carrying 'reload' so
    the client refreshes #stream (rendering plots and the normal Run button)."""
    backend = STATE["backend"]

    def gen():
        with _STATE_LOCK:
            known = run_id in _RUN_CODE or run_id in STATE["pending_run"].values()
        if hasattr(backend, "exec_poll") and (known or _msg_by_id(backend, dialog, id) is not None):
            for out in _follow_run(backend, dialog, id, run_id):
                # a comment line, which EventSource ignores, when there is nothing new
                yield ": keepalive\n\n" if out is None else sse_message(Pre(out, cls="out"), event="msg")
        else:
            _clear_pending_run(dialog, id)
        # 'reload' → the client refreshes #stream so the finished cell (rich plots,
        # restored Run button) and the one that runs now render.
        yield sse_message(Div("reload"), event="done")

    return StreamingResponse(gen(), media_type="text/event-stream")


@rt("/cell/stop", methods=["post"])
def cell_stop(id: str):
    """Stop what this cell is doing: end the AI's answer, take a waiting cell out of the
    queue, or interrupt a running one (KeyboardInterrupt in the kernel worker) and drop
    the cells waiting for it. The cell's live EventSource sees it finish."""
    backend, dialog = STATE["backend"], cur("dialog")
    with _STATE_LOCK:
        job, asked = _ANSWERS.get((dialog, id)), STATE.get("pending_stream") == (dialog, id)
        if asked:
            STATE["pending_stream"] = None
    if job is not None or asked:
        if job is not None:
            job.stop()
        return Stream() if job is None else Div("", id=f"stop-{id}")     # not swapped in
    with _RUN_LOCK:
        run_id = _pending_run_id(dialog, id)
        q = _QUEUES.get(_qkey(backend, dialog))
        if q is not None and id in q.ids and not run_id:
            q.ids.remove(id)
            q.total -= 1
            return Stream()
    if run_id:
        _stop_run(backend, dialog, run_id)
    return Stream()


def _stop_run(backend, dialog: str, run_id: str) -> None:
    _drop_queue(_qkey(backend, dialog), "Stopped.")      # first, so that none starts now
    _STOPPING.add(run_id)
    if hasattr(backend, "exec_stop"):
        backend.exec_stop(dialog, run_id)


@rt("/run/stop", methods=["post"])
def run_stop():
    """Stop Run all: the running cell and the ones waiting."""
    backend, dialog = STATE["backend"], cur("dialog")
    now = _running_in(backend, dialog)
    if now is not None:
        _stop_run(backend, dialog, now[1])
    else:
        _drop_queue(_qkey(backend, dialog), "Stopped.")
    return Stream()


@rt("/kernel/restart", methods=["post"])
def kernel_restart():
    """Restart the kernel for the current dialog: drop its server-side namespace via
    the kernel's /reset endpoint, so the next run starts from a clean slate."""
    backend = STATE["backend"]
    dialog = cur("dialog")
    _drop_queue(_qkey(backend, dialog))
    ok = backend.reset(dialog) if hasattr(backend, "reset") else True
    if ok:
        with _STATE_LOCK:                        # its running cell was stopped with it
            for k in [k for k in STATE["pending_run"] if k[0] == dialog]:
                del STATE["pending_run"][k]
    set_cur("flash", "Kernel restarted — variables cleared." if ok else
            "The kernel did not answer, so it was not restarted.")
    return Stream()


@rt("/cell/run-all", methods=["post"])
def cell_run_all():
    """Run every code cell in the current dialog, top to bottom, until one fails. On the
    kernel they go through the queue, after the cell that may be running now."""
    backend = STATE["backend"]
    dialog = cur("dialog")
    cells = [m.id for m in backend.messages(dialog) if m.msg_type == "code"]
    if _exec_streams(backend):
        with _RUN_LOCK:
            key = _qkey(backend, dialog)
            q = _QUEUES.get(key)
            if cells and not (q is not None and q.every):    # pressed twice: once is enough
                _QUEUES[key] = _Queue(cells, every=True)
                if _running_in(backend, dialog) is None:
                    _RUN_NOTES.pop(key, None)
                    _run_next(key, backend)
        return Stream()
    for mid in cells:
        with _STATE_LOCK:       # an earlier run of this cell must not save over this one
            _RUN_CODE.pop(STATE["pending_run"].get((dialog, mid)), None)
        backend.exec(dialog, mid)
    return Stream()


# ---- internal API for the AI's cell-editing MCP tools (server/mcp_cells) -----
# Loopback + shared-token only. The MCP server (spawned by `claude -p`) calls
# these to read and edit the live notebook; mutating routes flag #stream dirty so
# the streamed answer's `done` event reloads it.
def _mcp_ok(tok: str) -> bool:
    want = STATE.get("mcp_token")
    # constant-time compare — these routes rewrite arbitrary notebook cells, so
    # don't leak the token length/prefix through `==` timing.
    return bool(want) and hmac.compare_digest(tok or "", want)


def _loopback_req(request) -> bool:
    """True when the request comes from loopback. The /internal/* routes mutate the
    live notebook; the shared token is a second factor, not the only one, so they
    must stay unreachable off-box even when the UI is bound to 0.0.0.0
    (DANDELION_HOST). If we can't determine the client (no request), fail closed."""
    client = getattr(request, "client", None) if request is not None else None
    host = getattr(client, "host", "") if client is not None else None
    return host in ("127.0.0.1", "::1", "localhost", "")


def _mcp_guard(request, tok: str):
    """Shared gate for /internal/* routes: loopback origin AND valid token. Returns
    a 403 response to short-circuit, or None when the request may proceed."""
    if not _loopback_req(request) or not _mcp_ok(tok):
        return _json({"ok": False, "error": "forbidden"}, 403)
    return None


def _json(obj, status: int = 200):
    from starlette.responses import JSONResponse
    return JSONResponse(obj, status_code=status)


@rt("/internal/cells")
def internal_cells(dialog: str, tok: str = "", request=None):
    """List a dialog's cells for the AI (id, type, source)."""
    if (deny := _mcp_guard(request, tok)) is not None:
        return deny
    backend = STATE["backend"]
    if dialog not in (backend.list_dialogs() or []):
        return _json({"ok": False, "error": f"no dialog {dialog!r}"}, 404)
    cells = [{"id": m.id, "type": m.msg_type, "content": m.content or "",
              "output": m.output or ""} for m in backend.messages(dialog)]
    return _json({"ok": True, "cells": cells})


def _output_edit_refusal(backend, dialog: str, m, field: str):
    """For `field="output"` (a prompt cell's AI answer) return a 400 JSON refusal
    when that edit isn't allowed, else None. Answers are edited only on prompt cells,
    only on backends with `update_output`, and never while still streaming (the
    stream would overwrite the edit on completion). Other fields pass through."""
    if field not in ("content", "output"):
        return _json({"ok": False, "error": f"bad field {field!r} (use content or output)"}, 400)
    if field != "output":
        return None
    if m.msg_type != "prompt":
        return _json({"ok": False, "error": f"cell {m.id} is a {m.msg_type} cell; "
                      "only a prompt cell has an AI answer to edit"}, 400)
    if not hasattr(backend, "update_output"):
        return _json({"ok": False, "error": "this backend can't edit AI answers"}, 400)
    if _answer_pending(dialog, m.id):
        return _json({"ok": False, "error": f"cell {m.id}'s answer is still streaming; "
                      "try again once it finishes"}, 400)
    return None


@rt("/internal/cell/update", methods=["post"])
def internal_cell_update(dialog: str, id: str, content: str = "", field: str = "content",
                         tok: str = "", request=None):
    if (deny := _mcp_guard(request, tok)) is not None:
        return deny
    backend = STATE["backend"]
    m = _msg_by_id(backend, dialog, id)
    if not hasattr(backend, "update") or m is None:
        return _json({"ok": False, "error": f"no cell {id}"}, 404)
    if (deny := _output_edit_refusal(backend, dialog, m, field)) is not None:
        return deny
    if field == "output":
        backend.update_output(dialog, id, content)
        _AI_EDITED[id] = m.output or ""
    else:
        backend.update(dialog, id, content)
    _mark_cells_dirty()
    return _json({"ok": True, "message": f"updated cell {id}"})


@rt("/internal/cell/str_replace", methods=["post"])
def internal_cell_str_replace(dialog: str, id: str, old: str = "", new: str = "",
                              field: str = "content", tok: str = "", request=None):
    if (deny := _mcp_guard(request, tok)) is not None:
        return deny
    backend = STATE["backend"]
    m = _msg_by_id(backend, dialog, id)
    if m is None or not hasattr(backend, "update"):
        return _json({"ok": False, "error": f"no cell {id}"}, 404)
    if (deny := _output_edit_refusal(backend, dialog, m, field)) is not None:
        return deny
    src = (m.output if field == "output" else m.content) or ""
    n = src.count(old)
    if n == 0:
        return _json({"ok": False, "error": "old_str not found"}, 400)
    if n > 1:
        return _json({"ok": False, "error": f"old_str matches {n}× (must be unique)"}, 400)
    if field == "output":
        backend.update_output(dialog, id, src.replace(old, new))
        _AI_EDITED[id] = m.output or ""
    else:
        backend.update(dialog, id, src.replace(old, new))
    _mark_cells_dirty()
    return _json({"ok": True, "message": f"edited cell {id}"})


@rt("/internal/cell/insert", methods=["post"])
def internal_cell_insert(dialog: str, content: str = "", cell_type: str = "code",
                         after_id: str = "", tok: str = "", request=None):
    if (deny := _mcp_guard(request, tok)) is not None:
        return deny
    if cell_type not in ("code", "note", "prompt"):
        return _json({"ok": False, "error": "bad cell_type"}, 400)
    backend = STATE["backend"]
    if dialog not in (backend.list_dialogs() or []):
        return _json({"ok": False, "error": f"no dialog {dialog!r}"}, 404)
    if after_id and hasattr(backend, "insert") and _msg_by_id(backend, dialog, after_id):
        m = backend.insert(dialog, content, cell_type, after_id, above=False)
    else:
        m = backend.add(dialog, content, cell_type)
    _mark_cells_dirty()
    return _json({"ok": True, "message": f"inserted cell {m.id}"})


@rt("/complete", methods=["post"])
def complete(code: str = "", line: int = 1, col: int = 0):
    """Code-completion proxy: forward to the kernel's live namespace (Ctrl+Space in
    a code cell). Only the kernel backend introspects a namespace; other backends
    return nothing. Best-effort — never raises into the editor."""
    backend = STATE["backend"]
    comps = []
    if hasattr(backend, "complete"):
        try:
            comps = backend.complete(cur("dialog"), code, int(line), int(col))
        except Exception as e:  # noqa: BLE001
            _dbg(f"kernel completion failed: {e}")
            comps = []
    return _json({"completions": comps})


@rt("/stream/refresh")
def stream_refresh():
    """Re-render #stream — the client swaps this in after a turn whose AI tools
    edited cells, so the edits become visible without a full page reload."""
    return Stream()


@rt("/cell/save", methods=["post"])
def cell_save(id: str, content: str = ""):
    """Save a cell's edited source without executing (used by note cells)."""
    backend = STATE["backend"]
    if _msg_by_id(backend, cur("dialog"), id) is None:
        return _gone(_NO_CELL)
    unnamed = _unnamed()
    if hasattr(backend, "update"):
        backend.update(cur("dialog"), id, content)
    if unnamed:
        _name_dialog(_msg_by_id(backend, cur("dialog"), id))
    return Stream()


@rt("/cell/answer/edit")
def cell_answer_edit(id: str):
    """Swap a prompt's AI answer into edit mode (textarea over its output)."""
    bk, d = STATE["backend"], cur("dialog")
    m = _msg_by_id(bk, d, id)
    if m is None or m.msg_type != "prompt" or not _can_edit_answer():
        return Stream()
    return _answer_edit(m)


@rt("/cell/answer/view")
def cell_answer_view(id: str):
    """Swap a prompt's AI answer back to its rendered view — used by Cancel."""
    bk, d = STATE["backend"], cur("dialog")
    m = _msg_by_id(bk, d, id)
    return _answer_view(m) if m is not None and m.msg_type == "prompt" else Stream()


@rt("/cell/answer/save", methods=["post"])
def cell_answer_save(id: str, output: str = ""):
    """Persist an edited AI answer in place (no re-ask), then render it read-only.
    Only prompt cells have an editable answer, so other types are left untouched."""
    bk, d = STATE["backend"], cur("dialog")
    m = _msg_by_id(bk, d, id)
    if m is None:
        return _gone(_NO_CELL)
    if m.msg_type != "prompt":
        return Stream()
    if hasattr(bk, "update_output"):
        bk.update_output(d, id, output)
        _AI_EDITED.pop(id, None)        # now the user's own text
    return _answer_view(m)


@rt("/cell/delete", methods=["post"])
def cell_delete(id: str):
    backend = STATE["backend"]
    if hasattr(backend, "delete"):
        backend.delete(cur("dialog"), id)
    return Stream()


@rt("/cell/type", methods=["post"])
def cell_type(id: str, msg_type: str = "code", draft: str = None):
    """Convert a cell to another type in place (y=code, m=note, i=prompt), then
    open it in edit mode right there. Without this, a keyboard convert (`Esc i` to
    turn a just-inserted note into an Ask-AI cell) left the cell read-only, dropped
    focus out of the stream, and drifted the view down to the composer. Mirror
    `/cell/insert`: land the cursor in the converted cell, in view, inline."""
    backend = STATE["backend"]
    _keep_draft(id, draft)
    if hasattr(backend, "set_type"):
        m = backend.set_type(cur("dialog"), id, msg_type)
        if m is not None:
            set_cur("editing", m.id)
            set_cur("focus_start", m.id)     # cursor at the start; 'nearest' scroll (no jump)
            set_cur("scroll_to", m.id)
    return Stream()


@rt("/cell/undo", methods=["post"])
def cell_undo():
    """Restore the last deleted cell in this dialog (Jupyter's 'z')."""
    backend = STATE["backend"]
    if hasattr(backend, "undo"):
        backend.undo(cur("dialog"))
    return Stream()


@rt("/cell/mute", methods=["post"])
def cell_mute(id: str):
    """Toggle whether this cell is included in the AI's notebook context."""
    backend = STATE["backend"]
    if hasattr(backend, "set_muted"):
        backend.set_muted(cur("dialog"), id)
    return Stream()


@rt("/cell/mute-above", methods=["post"])
def cell_mute_above(id: str, muted: int = 0):
    """Mute (muted=1) or unmute (muted=0) every cell above this one in one save.
    Muting also drops the dialog's Claude/Codex CLI sessions (a resume would still
    hold the muted cells' history), keeping the Claude cost tally."""
    backend = STATE["backend"]
    if hasattr(backend, "set_muted_above"):
        d = cur("dialog")
        n = backend.set_muted_above(d, id, bool(muted))
        if muted and n:
            claude_cli.CLI_SESSIONS.pop(d, None)
            codex_cli.drop(d)
        set_cur("flash", f"{'Muted' if muted else 'Unmuted'} {n} cell{'' if n == 1 else 's'} above")
    return Stream()


@rt("/cell/pin", methods=["post"])
def cell_pin(id: str):
    """Toggle whether this cell is pinned into context (survives trimming)."""
    backend = STATE["backend"]
    if hasattr(backend, "set_pinned"):
        backend.set_pinned(cur("dialog"), id)
    return Stream()


@rt("/cell/export", methods=["post"])
def cell_export(id: str, draft: str = None):
    """Toggle this code cell's `#| export` directive (whether it's tangled into the package)."""
    _keep_draft(id, draft)
    backend = STATE["backend"]
    m = _msg_by_id(backend, cur("dialog"), id)
    if m is not None and m.msg_type == "code":
        new = export.toggle_export(m.content)
        if isinstance(backend, _InMemoryBackend):
            backend.set_source(cur("dialog"), id, new)       # keeps the output
        elif hasattr(backend, "update"):
            backend.update(cur("dialog"), id, new)
    return Stream()


@rt("/export/package")
def export_package():
    """Tangle the current dialog's `#| export` cells into a downloadable package zip."""
    dialog = cur("dialog")
    msgs = STATE["backend"].messages(dialog)
    pkg = export.slug(dialog)
    files = export.dialog_to_package(msgs, dialog, dialog_name=dialog)
    blob = export.package_zip(files, pkg)
    return _download(blob, f"{pkg}.zip", "application/zip")


@rt("/cell/edit")
def cell_edit(id: str):
    """Swap a single cell into edit mode (raw textarea)."""
    bk, d = STATE["backend"], cur("dialog")
    m = _msg_by_id(bk, d, id)
    return _cell_edit(m, num=_cell_number(bk, d, id)) if m else Stream()


@functools.lru_cache(maxsize=2)                  # a player asks for its file in pieces
def _media_bytes(data: str) -> bytes:
    return base64.b64decode(data)


# Around an output that runs scripts. The signs stand in for the icon font that
# matplotlib's animation player loads from the internet.
_FRAME_HEAD = """<!doctype html><meta charset="utf-8"><style>
body{margin:8px;font:14px system-ui,sans-serif;background:#fff;color:#111}
.fa{font-style:normal}.fa-minus::before{content:"−"}.fa-plus::before{content:"+"}
.fa-fast-backward::before{content:"⏮"}.fa-step-backward::before{content:"‹"}
.fa-play::before{content:"▶"}.fa-pause::before{content:"❚❚"}
.fa-step-forward::before{content:"›"}.fa-fast-forward::before{content:"⏭"}
.fa-flip-horizontal{display:inline-block;transform:scaleX(-1)}</style>"""
_FRAME_TAIL = """<script>(function(){
  function say(){ parent.postMessage({dandelionHeight: document.documentElement.offsetHeight}, '*'); }
  new ResizeObserver(say).observe(document.documentElement); say();
})()</script>"""
_FRAME_CSP = ("sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline' 'unsafe-eval'; "
              "style-src 'unsafe-inline'; img-src data: blob:; media-src data: blob:; font-src data:")


@rt("/cell/output", methods=["get"])
def cell_output(dialog: str, id: str, n: int = 0, v: str = "", request=None):
    """One sound, video, GIF or scripted page that a cell gave, as a file of its own. With
    ranges: Safari plays nothing without them, and the others need them to jump ahead."""
    from starlette.responses import PlainTextResponse, Response
    m = _msg_by_id(STATE["backend"], dialog, id)
    item = m.rich[n] if m is not None and 0 <= n < len(m.rich) else {}
    t, data = item.get("type"), item.get("data")
    if not isinstance(data, str) or not (t in _LINKED or _runs_scripts(item)):
        return PlainTextResponse("not found", status_code=404)
    same = v == f"{hash(data) & 0xffffffffffffffff:x}"      # else the cell ran again since
    h = {"Cache-Control": "private, max-age=86400" if same else "no-store",
         "X-Content-Type-Options": "nosniff"}
    if t == "text/html":
        return Response(_FRAME_HEAD + data + _FRAME_TAIL, media_type="text/html",
                        headers=h | {"Content-Security-Policy": _FRAME_CSP})
    try:
        body = _media_bytes(data)
    except ValueError:
        return PlainTextResponse("not found", status_code=404)
    h["Accept-Ranges"] = "bytes"
    want = re.fullmatch(r"bytes=(\d*)-(\d*)", request.headers.get("range", "") if request else "")
    if not want or not any(want.groups()):
        return Response(body, media_type=t, headers=h)
    a, b = want.groups()
    size = len(body)
    start = int(a) if a else max(0, size - int(b))
    end = min(int(b), size - 1) if a and b else size - 1
    if start > end:
        return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
    return Response(body[start:end + 1], status_code=206, media_type=t,
                    headers=h | {"Content-Range": f"bytes {start}-{end}/{size}"})


@rt("/cell/view")
def cell_view(id: str):
    """Swap a single cell back to its rendered (read-only) view — used by Cancel."""
    bk, d = STATE["backend"], cur("dialog")
    m = _msg_by_id(bk, d, id)
    return MsgRow(m, num=_cell_number(bk, d, id)) if m else Stream()


@rt("/cell/exec", methods=["post"])
def cell_exec(id: str):
    """Re-run a cell's stored source without editing (the rendered-view Run/Ask)."""
    backend = STATE["backend"]
    m = _msg_by_id(backend, cur("dialog"), id)
    _apply_selected_model(backend, cur("dialog"), m)    # picker is authoritative on run
    if m is not None and m.msg_type == "prompt" and _can_stream(backend, m.model):
        # the previous answer stays stored until the new one replaces it
        _set_pending_stream(cur("dialog"), id)          # re-ask, streamed live
        # The #stream swap resets the scroll container to the top, so a mid-notebook
        # re-run looks frozen — the "Thinking…" spinner is below the fold. Bring the
        # re-run cell back into view (matches /cell/run).
        set_cur("scroll_to", id)
    elif m is not None and m.msg_type == "code" and _exec_streams(backend):
        _start_streamed_exec(backend, cur("dialog"), id)
    elif m is not None:
        backend.exec(cur("dialog"), id)
    return Stream()


@rt("/cell/insert", methods=["post"])
def cell_insert(id: str, msg_type: str = "", where: str = "below"):
    """Insert a new (empty) cell above/below `id` and open it in edit mode.

    With no `msg_type` the new cell inherits the anchor cell's type — the a/b
    shortcuts, where the user picked a position but not a kind, so working in a
    run of code cells keeps making code cells. The ＋ menu always names a type
    explicitly; a named-but-invalid type still falls back to code."""
    backend = STATE["backend"]
    if not msg_type:
        anchor = _msg_by_id(backend, cur("dialog"), id)
        msg_type = anchor.msg_type if anchor else "code"
    if msg_type not in ("code", "note", "prompt"):
        msg_type = "code"
    if hasattr(backend, "insert"):
        m = backend.insert(cur("dialog"), "", msg_type, anchor_id=id,
                           above=(where == "above"))
        set_cur("editing", m.id)
        set_cur("focus_start", m.id)
        set_cur("scroll_to", m.id)
    return Stream()


@rt("/cell/copy-menu")
def cell_copy_menu(id: str):
    """The dialogs a cell can be copied to, for its ⧉ menu."""
    return tuple(_copy_items(id))


@rt("/cell/copy", methods=["post"])
def cell_copy(id: str, target: str = "", draft: str = None, answer: str = None):
    """Copy a cell into another dialog (appended at its end). We stay in the current
    dialog — the stream re-renders unchanged but for a one-shot flash confirming where
    the copy landed."""
    backend = STATE["backend"]
    _keep_draft(id, draft, answer)
    if target and target != cur("dialog") and hasattr(backend, "copy_cell"):
        m = backend.copy_cell(cur("dialog"), id, target)
        set_cur("flash", f"Copied cell to “{target}”" if m else "Couldn't copy that cell.")
    return Stream()


@rt("/cell/split", methods=["post"])
def cell_split(id: str, answer: str = None):
    """Split-to-code (SolveIt's `W`): take the fenced code blocks from a prompt's
    answer and insert them as runnable code cells just below it, in order. The
    cells aren't auto-run — the user still runs each one (small-steps contract)."""
    _keep_draft(id, None, answer)
    backend = STATE["backend"]
    m = _msg_by_id(backend, cur("dialog"), id)
    if m is not None and m.msg_type == "prompt" and hasattr(backend, "insert"):
        anchor, last = id, None
        for lang, code in _answer_code_blocks(m.output):
            # mermaid isn't kernel code — land it in a note, which renders the fence
            # as a diagram; everything else becomes a runnable code cell.
            if lang == "mermaid":
                last = backend.insert(cur("dialog"), f"```mermaid\n{code}\n```",
                                      "note", anchor_id=anchor)
            else:
                last = backend.insert(cur("dialog"), code, "code", anchor_id=anchor)
            anchor = last.id
        if last is not None:
            set_cur("scroll_to", last.id)
    return Stream()


# ── Faded scaffolding (F6) ───────────────────────────────────────────────────
# A "faded exercise" is just an ordinary CODE cell (no new cell type) whose first
# line is this marker comment — that both tells the learner what to do and lets
# us detect the cell so re-fading updates it in place instead of stacking copies.
_EXERCISE_HEADER = "# ✏️ Exercise — fill in the ___ blanks (faded from the worked cell above)"


def _exercise_content(faded: str) -> str:
    """Wrap faded code as an exercise cell (marker header + the faded body)."""
    return f"{_EXERCISE_HEADER}\n{faded}"


def _is_exercise(content: str) -> bool:
    return (content or "").lstrip().startswith(_EXERCISE_HEADER)


def _strip_exercise_marker(content: str) -> str:
    """The learner's attempt without the marker header line."""
    lines = (content or "").splitlines()
    if lines and lines[0].lstrip().startswith(_EXERCISE_HEADER):
        lines = lines[1:]
    return "\n".join(lines)


def _fade_source(msgs, idx: int):
    """The worked code cell an exercise at position `idx` was faded from: the
    nearest preceding code cell that is not itself an exercise."""
    for j in range(idx - 1, -1, -1):
        s = msgs[j]
        if s.msg_type == "code" and not _is_exercise(s.content):
            return s
    return None


@rt("/cell/fade", methods=["post"])
def cell_fade(id: str, level: int = 1, draft: str = None):
    """Fade a worked code cell into a graded exercise — a cell TRANSFORM in the
    same spirit as "Add code as cells" (`/cell/split`).

    From a worked (non-exercise) code cell it inserts ONE derived exercise cell
    below at `level` (reusing the same `backend.insert` split uses); if an
    exercise already sits directly below, it re-fades that in place. Called on an
    existing exercise cell it re-fades in place from its worked source above —
    so `level` 0/1/2 = "show worked answer" / "fill-in" / "from scratch"."""
    backend = STATE["backend"]
    if not hasattr(backend, "insert"):
        return Stream()
    _keep_draft(id, draft)
    msgs = backend.messages(cur("dialog"))
    idx = next((i for i, m in enumerate(msgs) if m.id == id), None)
    if idx is None or msgs[idx].msg_type != "code":
        return Stream()
    m = msgs[idx]

    if _is_exercise(m.content):
        src = _fade_source(msgs, idx)
        if src is None:
            return Stream()
        content = _exercise_content(scaffold.fade_code(src.content, level))
        if hasattr(backend, "update"):
            backend.update(cur("dialog"), m.id, content)
        set_cur("scroll_to", m.id)
        return Stream()

    content = _exercise_content(scaffold.fade_code(m.content, level))
    nxt = msgs[idx + 1] if idx + 1 < len(msgs) else None
    if nxt is not None and nxt.msg_type == "code" and _is_exercise(nxt.content) \
            and hasattr(backend, "update"):
        backend.update(cur("dialog"), nxt.id, content)
        set_cur("scroll_to", nxt.id)
    else:
        new = backend.insert(cur("dialog"), content, "code", anchor_id=id)
        set_cur("scroll_to", new.id)
    return Stream()


@rt("/cell/check", methods=["post"])
def cell_check(id: str, draft: str = None):
    """AI-check step for a faded exercise. This does NOT add any AI wiring: it
    inserts an ordinary prompt cell pre-filled with `scaffold.check_prompt(...)`
    below the exercise, then drops the learner into it so they hit the existing
    "Ask" button — the answer streams through the normal `/cell/run` prompt path
    with full dialog context."""
    backend = STATE["backend"]
    if not hasattr(backend, "insert"):
        return Stream()
    _keep_draft(id, draft)
    msgs = backend.messages(cur("dialog"))
    idx = next((i for i, m in enumerate(msgs) if m.id == id), None)
    if idx is None:
        return Stream()
    src = _fade_source(msgs, idx)
    original = src.content if src is not None else ""
    attempt = _strip_exercise_marker(msgs[idx].content)
    prompt = scaffold.check_prompt(original, attempt)
    m = backend.insert(cur("dialog"), prompt, "prompt", anchor_id=id)
    set_cur("editing", m.id)         # let the learner review, then click Ask
    set_cur("scroll_to", m.id)
    return Stream()


@rt("/cell/move", methods=["post"])
def cell_move(ids: str = ""):
    """Persist a new cell order after a drag. SortableJS has already reordered the
    DOM, so we just save the order — no re-render needed (returns empty)."""
    backend = STATE["backend"]
    order = [i for i in ids.split(",") if i]
    if order and hasattr(backend, "reorder"):
        backend.reorder(cur("dialog"), order)
    return ""


def _download(body: str, fname: str, media: str):
    from starlette.responses import Response
    # A header is Latin-1: any other name goes in filename* (RFC 6266), with a plain stand-in.
    plain = re.sub(r'[^ -~]|["\\\\]', "_", fname)
    return Response(body, media_type=media, headers={
        "Content-Disposition": f"attachment; filename=\"{plain}\"; "
                               f"filename*=UTF-8''{quote(fname, safe='')}"})


@rt("/export/ipynb")
def export_ipynb():
    msgs = STATE["backend"].messages(cur("dialog"))
    fname = cur("dialog").replace("/", "-") + ".ipynb"
    return _download(json.dumps(to_ipynb(msgs), indent=1), fname, "application/x-ipynb+json")


@rt("/export/md")
def export_md():
    msgs = STATE["backend"].messages(cur("dialog"))
    fname = cur("dialog").replace("/", "-") + ".md"
    return _download(to_markdown(msgs), fname, "text/markdown; charset=utf-8")


def _choose_folder() -> str:
    """Ask the OS for a folder (macOS's native picker; the server runs on this Mac).
    Returns its path, or "" if the user cancelled. Raises ValueError where there is no
    picker to show."""
    import subprocess
    import sys
    if sys.platform != "darwin":
        raise ValueError("the folder picker needs macOS")
    script = ('tell application "System Events"\nactivate\n'
              'POSIX path of (choose folder with prompt "Export this dialog into folder:")\n'
              'end tell')
    try:
        r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=300)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ValueError(f"couldn't open the folder picker ({e.__class__.__name__})") from e
    if r.returncode != 0:
        if "-128" in r.stderr:                      # the user pressed Cancel
            return ""
        raise ValueError("couldn't open the folder picker")
    return r.stdout.strip()


@rt("/export/folder", methods=["post"])
def export_to_folder(request, dest: str = ""):
    """Write this dialog as a folder (Markdown + image files + .ipynb) and flash the
    written path, or why it couldn't be written. With no `dest`, the OS folder picker
    chooses it, but only for a request from this machine: the dialog opens on the
    server's screen."""
    from pathlib import Path
    from starlette.responses import RedirectResponse
    from .export_nb import export_folder
    dialog = cur("dialog")
    if not dest.strip():
        if (request.client.host if request.client else None) not in _LOOPBACK_PEERS:
            set_cur("flash", "Choosing a folder works only on the machine running Dandelion.")
            return RedirectResponse("/", status_code=303)
        try:
            dest = _choose_folder()
        except ValueError as e:
            set_cur("flash", f"Couldn't choose a folder: {e}")
            return RedirectResponse("/", status_code=303)
        if not dest:                                 # cancelled: nothing to say
            return RedirectResponse("/", status_code=303)
    path = Path(dest.strip()).expanduser()
    if not path.is_absolute():
        set_cur("flash", "Export folder must be an absolute path.")
    else:
        try:
            md = export_folder(STATE["backend"].messages(dialog), path, dialog)
            set_cur("flash", f"Exported to {md.parent}")
        except (OSError, ValueError) as e:
            set_cur("flash", f"Couldn't write the export folder: "
                             f"{e.strerror if isinstance(e, OSError) and e.strerror else e}")
    return RedirectResponse("/", status_code=303)


@rt("/dialog/export/ipynb")
def dialog_export_ipynb(dialog: str):
    """Export any named dialog to a notebook without opening it first (the sidebar
    ⋯ menu). Same serializer as /export/ipynb, but keyed by `dialog`."""
    msgs = STATE["backend"].messages(dialog)
    fname = dialog.replace("/", "-") + ".ipynb"
    return _download(json.dumps(to_ipynb(msgs), indent=1), fname, "application/x-ipynb+json")


@rt("/publish/blog")
def publish_blog():
    """Publish the current dialog as a post into your Quarto blog, then open it.

    A dialog is already a literate document (prose + code + outputs), so a blog is
    a per-dialog *publish* — the sibling of the ⬇ file exports, not a cross-dialog
    collection like a library. It builds in place into a persistent blog project
    (`blog.default_blog_dir()`), which accumulates posts across dialogs, and we
    redirect to the freshly-rendered post. If quarto isn't installed the render
    soft-fails and we flash where the source project was written instead."""
    from datetime import date
    from starlette.responses import RedirectResponse
    from . import blog
    dialog = cur("dialog")
    try:
        result = blog.publish_dialog(STATE["backend"], dialog, blog.default_blog_dir(),
                                     title="Dandelion Blog", date=date.today().isoformat())
    except datadir.StoreRefused as e:
        set_cur("flash", f"Not published: {e}")
        return RedirectResponse("/", status_code=303)
    if not result["render_ok"]:
        set_cur("flash", f"Post written to {blog.default_blog_dir()} — {result['render_detail']}")
        return RedirectResponse("/", status_code=303)
    return RedirectResponse(f"/blog/posts/{result['slug']}.html", status_code=303)


@rt("/recall")
def recall_quiz(n: int = 5):
    """Quiz the current dialog: ask the AI for `n` recall questions from its cells
    and drop them in as unanswered prompt cells for retrieval practice.

    A dialog is a literate record of what you worked through; recall is the
    projection that hides it and asks you to reconstruct it (the testing effect).
    Each question lands as a `prompt` cell so you can answer from memory and then
    Ask AI to check. Smallest working path: reuse `recall.build_quiz_prompt` +
    `parse_questions` (pure) around the existing `call` AI seam, then `backend.add`
    the cells the same way `/send` does. Returns to the dialog with the quiz
    appended."""
    from starlette.responses import RedirectResponse
    from . import recall
    backend = STATE["backend"]
    dialog = cur("dialog")
    prompt = recall.build_quiz_prompt(backend.messages(dialog), n=n)
    # A distinct session key ("recall:<dialog>") so quizzing never disturbs the
    # dialog's own resumable CLI session or its running cost tally.
    ai_text = call_claude(f"recall:{dialog}", prompt, context="", model=STATE["model"])
    questions = [] if ai_text.startswith(("[Claude", "[claude")) else recall.parse_questions(ai_text)
    if not questions:                        # the CLI's error text is not a question
        set_cur("flash", f"No quiz: {ai_text.strip('[]')[:300] or 'the AI sent no questions'}")
        return RedirectResponse("/", status_code=303)
    intro = backend.add(dialog, "## Recall quiz\n\nTry to answer each from memory, "
                                "then Ask AI to check.", "note")
    for q in questions:
        backend.add(dialog, q, "prompt")
    set_cur("scroll_to", intro.id)           # bring the fresh quiz into view
    return RedirectResponse("/", status_code=303)


@rt("/blog/{path:path}")
def blog_site(path: str):
    """Serve the rendered blog (its `_site/`), with a path-traversal guard —
    mirrors the /vendor asset route. Bare `/blog/` serves the listing index."""
    from starlette.responses import FileResponse, PlainTextResponse
    from . import blog
    site = Path(blog.default_blog_dir()) / "_site"
    p = (site / (path or "index.html")).resolve()
    if p.is_dir():
        p = p / "index.html"
    if p.resolve().is_relative_to(site.resolve()) and p.is_file():
        return FileResponse(p)
    return PlainTextResponse("not found", status_code=404)


def _convert_paper_async(path: str, name: str | None = None, dialog: str | None = None):
    """Convert a PDF in a background thread (marker can take a while), updating
    this dialog's paper from 'converting' to 'ready'/'error'. The panel polls.
    `dialog` re-links a reopened paper to its dialog so imports continue there."""
    name = name or os.path.basename(path)
    link = {"dialog": dialog} if dialog else {}
    job = {"name": name, "status": "converting", "source": path, **link}
    _set_paper(job)

    def work():
        try:
            md, engine = paperlib.convert(path)
            new = {"name": name, "status": "ready", "md": md, "engine": engine,
                   "source": path, **link}
        except Exception as e:  # noqa: BLE001 — surface conversion failures in the panel
            _dbg(f"paper convert failed for {path!r}: {e}")
            new = {"name": name, "status": "ready", "md": f"Could not open: {e}",
                   "engine": "error"}
        _finish_paper(job, new)

    threading.Thread(target=work, daemon=True).start()


def _url_name(url: str) -> str:
    """A readable panel/dialog name for a URL source: its last path segment, else
    host. Only strips known doc extensions so an arXiv id like '2305.18247' stays
    intact (os.path.splitext would chop it at the dot)."""
    from urllib.parse import urlparse
    u = urlparse(url)
    seg = [s for s in u.path.split("/") if s]
    base = seg[-1] if seg else u.netloc
    for ext in (".pdf", ".html", ".htm"):
        if base.lower().endswith(ext):
            base = base[:-len(ext)]
            break
    return base or u.netloc or "page"


def _convert_url_async(url: str, name: str, dialog: str | None = None):
    """Fetch + convert a web page to markdown in a background thread (same panel
    lifecycle as a PDF: 'converting' → 'ready'/'error', polled by the panel).
    `dialog` re-links a reopened paper to its dialog so imports continue there."""
    link = {"dialog": dialog} if dialog else {}
    job = {"name": name, "status": "converting", "source": url, **link}
    _set_paper(job)

    def work():
        try:
            md, engine = paperlib.convert_url(url)
            if md.strip():
                new = {"name": name, "status": "ready", "md": md,
                       "engine": engine, "source": url, **link}
            else:
                new = {"name": name, "status": "ready", "engine": "error",
                       "md": f"**Couldn't extract anything from** `{url}`"}
        except Exception as e:  # noqa: BLE001 — surface fetch/extract failures in the panel
            _dbg(f"url convert failed for {url!r}: {e}")
            new = {"name": name, "status": "ready", "engine": "error",
                   "md": f"Could not open `{url}`:\n\n```\n{e}\n```"}
        _finish_paper(job, new)

    threading.Thread(target=work, daemon=True).start()


def _save_upload(pdf) -> tuple[str, str] | None:
    """Save an uploaded PDF under the papers cache (keyed by content hash so the
    same file re-uses its conversion). Returns (path, display_name) or None."""
    if pdf is None or not getattr(pdf, "filename", ""):
        return None
    data = pdf.file.read()
    if not data:
        return None
    import hashlib
    updir = paperlib._cache_dir() / "uploads"
    datadir.check_writable(updir)
    datadir.make_dirs(updir)
    dst = updir / (hashlib.sha1(data).hexdigest()[:16] + ".pdf")
    if not dst.exists():                         # identical content already saved →
        dst.write_bytes(data)                    # keep it (and its mtime) so the markdown
    return str(dst), pdf.filename                # cache, keyed by path+mtime, still hits


def _paper_path_allowed(src: str) -> bool:
    """Whether a server-side `path` may be opened. The UI opens papers by upload or
    URL; this `path` entry is for callers/tests, and an unrestricted local-file read
    is a disclosure primitive (esp. if the loopback gate is ever bypassed). Confine
    it to the user's home, the papers cache, or DANDELION_PAPER_DIR — resolved, so
    `..`/symlinks can't escape."""
    from pathlib import Path
    bases = [Path.home()]
    extra = os.environ.get("DANDELION_PAPER_DIR")
    if extra:
        bases.append(Path(extra).expanduser())
    try:
        bases.append(paperlib._cache_dir())
    except Exception:  # noqa: BLE001 — cache dir is best-effort
        pass
    rp = Path(src).resolve()
    for b in bases:
        try:
            if rp == b.resolve() or rp.is_relative_to(b.resolve()):
                return True
        except (OSError, ValueError):
            continue
    return False


# ---- dialog → paper source ---------------------------------------------------
# Remembered when a paper's cells are imported into a dialog, persisted next to
# the conversion cache, so closing the panel (or restarting) isn't one-way: a
# paper/* dialog can reopen its source later via /paper/reopen.

def _paper_sources_file() -> Path:
    return paperlib._cache_dir() / "sources.json"


def _load_paper_sources() -> dict:
    try:
        return json.loads(_paper_sources_file().read_text())
    except Exception:  # noqa: BLE001 — missing/corrupt file → simply no reopen links
        return {}


def _may_note_paper(dialog: str) -> bool:
    """Not for a local-only dialog when the data folder may sync: the file holds names."""
    private = getattr(STATE["backend"], "is_private", lambda _d: False)(dialog)
    return not private or datadir.private_root() == datadir.data_root()


def _record_paper_source(dialog: str, p: dict) -> None:
    src = (p or {}).get("source")
    if not (dialog and src and _may_note_paper(dialog)):
        return
    try:
        f = _paper_sources_file()
        datadir.check_writable(f)
        datadir.make_dirs(f.parent)
        srcs = _load_paper_sources()
        srcs[dialog] = {"source": src, "name": p.get("name", "")}
        f.write_text(json.dumps(srcs, indent=1))
    except OSError as e:
        _dbg(f"could not record paper source for {dialog!r}: {e}")


def _move_paper_source(old: str, new: str | None) -> None:
    """The paper of a renamed dialog stays with it; a deleted dialog's is forgotten."""
    srcs = _load_paper_sources()
    if old not in srcs:
        return
    rec = srcs.pop(old)
    if new and _may_note_paper(new):
        srcs[new] = rec
    try:
        f = _paper_sources_file()
        datadir.check_writable(f)
        f.write_text(json.dumps(srcs, indent=1))
    except OSError as e:
        _dbg(f"could not move the paper source of {old!r}: {e}")


def _paper_source_for(dialog: str) -> dict | None:
    return _load_paper_sources().get(dialog)


@rt("/paper/open", methods=["post"])
def paper_open(pdf: UploadFile = None, path: str = "", url: str = ""):
    try:
        up = _save_upload(pdf)                   # an uploaded file takes precedence
    except datadir.StoreRefused as e:
        set_cur("flash", f"Not saved: {e}")
        return Page()
    if up:
        _convert_paper_async(*up)
        return Page()
    if url.strip():                              # a web page / blog URL
        u = paperlib.normalize_url(url)          # add https:// to a bare host so
        _convert_url_async(u, _url_name(u))      # `arxiv.org/abs/…` just works
        return Page()
    if path.strip():                             # a local file path (kept for callers/tests)
        src = os.path.expanduser(path.strip())
        if not _paper_path_allowed(src):
            _set_paper({"name": os.path.basename(src) or src, "status": "ready", "engine": "error",
                        "md": f"**Refused:** `{src}` is outside the allowed directory "
                              f"(home, the papers cache, or $DANDELION_PAPER_DIR)."})
        elif not os.path.exists(src):
            _set_paper({"name": os.path.basename(src) or src, "status": "ready",
                        "engine": "error", "md": f"**File not found:** `{src}`"})
        else:
            _convert_paper_async(src, os.path.basename(src))
    return Page()


@rt("/paper/status")
def paper_status():
    return PaperPanel()


@rt("/paper/asset/{key}/{name}")
def paper_asset(key: str, name: str):
    """Serve a converted paper's extracted figure (see paperlib._store_assets),
    with the same resolve-and-contain traversal guard as /blog and /vendor."""
    from starlette.responses import FileResponse, PlainTextResponse
    base = (paperlib._cache_dir() / "assets").resolve()
    p = (base / key / name).resolve()
    if p.is_relative_to(base) and p.is_file():
        return FileResponse(p)
    return PlainTextResponse("not found", status_code=404)


@rt("/paper/close")
def paper_close():
    _set_paper(None)
    return Page()


@rt("/paper/reopen")
def paper_reopen():
    """Reopen the current dialog's source paper in the reading panel. The source
    was remembered when the paper's cells were imported (see _record_paper_source),
    so ✕ or a restart isn't one-way. Conversion re-runs but hits the markdown
    cache, so this is fast."""
    rec = _paper_source_for(cur("dialog")) or {}
    src = rec.get("source", "")
    if src.startswith(("http://", "https://")):
        _convert_url_async(src, rec.get("name") or _url_name(src), dialog=cur("dialog"))
    elif src:
        path = os.path.expanduser(src)
        if _paper_path_allowed(path) and os.path.exists(path):
            _convert_paper_async(path, rec.get("name") or None, dialog=cur("dialog"))
    return Page()


def _safe_name(s: str) -> str:
    s = "".join(c if (c.isalnum() or c in "-_") else "-" for c in s).strip("-").lower()
    return s or "paper"


def _strip_doc_ext(name: str) -> str:
    """Drop a trailing document extension from a paper name for the dialog slug —
    but only a *real* extension, so an arXiv id like '1512.03385' keeps its full id
    (os.path.splitext would chop it at the dot → 'paper/1512')."""
    for ext in (".pdf", ".html", ".htm", ".md", ".txt"):
        if name.lower().endswith(ext):
            return name[:-len(ext)]
    return name


def _paper_title(p: dict) -> str:
    """The dialog-name base for an imported paper: the paper's *title* (its first
    markdown heading — marker/trafilatura put it first), so an arXiv upload becomes
    `paper/attention-is-all-you-need`, not `paper/1706-03762`. Falls back to the
    file/URL name when the conversion has no headings."""
    for line in (p.get("md") or "").splitlines():
        m = re.match(r"#{1,6}\s+(.+)", line.strip())
        if m:
            title = re.sub(r"[*_`]", "", m.group(1)).strip()
            if title:
                return title[:60]
    return _strip_doc_ext(p.get("name", "paper"))


def _unique_dialog(backend, base: str) -> str:
    existing = set(backend.list_dialogs())
    if base not in existing:
        return base
    n = 2
    while f"{base}-{n}" in existing:
        n += 1
    return f"{base}-{n}"


def _paper_dialog(backend, p: dict) -> str:
    """The dialog that the open paper's imported cells go into — a `paper/<name>`
    dialog, created on first use and remembered on the paper state."""
    dialog = p.get("dialog")
    if not dialog or _live_name(dialog) is None:     # or it is on the target used before
        dialog = _unique_dialog(backend, f"paper/{_safe_name(_paper_title(p))}")
        backend.messages(dialog)
        p["dialog"] = dialog
        _record_paper_source(dialog, p)
    _set_paper(p, dialog)                            # the reader goes there with it
    return dialog


def _append_passage(p: dict, text: str):
    """Add a passage to the paper's dialog as a note + an empty code cell to
    reimplement it, then open that code cell focused. Shared by the section
    stepper and the highlight-to-import flow."""
    backend = STATE["backend"]
    dialog = _paper_dialog(backend, p)
    backend.add(dialog, text, "note")            # the passage to read…
    code = backend.add(dialog, "", "code")       # …and a cell to reimplement it
    _set_dialog(dialog)
    set_cur("editing", code.id)                  # open the code cell, focused & in view


@rt("/paper/step", methods=["post"])
def paper_step():
    """Progressive paper reading (Jeremy Howard's piece-by-piece method): pull the
    *next* section of the open paper into the notebook as a note, plus an empty
    code cell to reimplement it yourself. Advances a cursor so each click brings
    the next piece — small steps, instead of dumping the whole paper at once."""
    p = _paper()
    if not p or p.get("status") != "ready" or not (p.get("md") or "").strip():
        return Page()
    sections = _paper_sections(p)                # cached; same split the panel counts
    i = p.get("step", 0)
    if i >= len(sections):
        return Page()                            # nothing left to bring in
    _append_passage(p, sections[i])              # note + code cell, opened focused
    p["step"] = i + 1
    return Page()


@rt("/paper/import-selection", methods=["post"])
def paper_import_selection(text: str = ""):
    """Import a passage the user highlighted in the paper into the notebook as a
    note + a code cell to reimplement it — cherry-pick the parts that matter,
    instead of stepping through the whole paper."""
    text = (text or "").strip()
    p = _paper()
    if text and p and p.get("status") == "ready":
        _append_passage(p, text)
    return Page()


@rt("/paper/import", methods=["post"])
def paper_import(mode: str = "para"):
    """Import the open paper into a new dialog as note cells, then switch to it.
    mode='para' → one cell per paragraph/block; mode='section' → one cell per
    heading-and-its-content. Headings become the dialog's table of contents."""
    p = _paper()
    if not p or p.get("status") != "ready" or not (p.get("md") or "").strip():
        return Page()
    chunks = (paperlib.split_sections if mode == "section" else paperlib.split_blocks)(p["md"])
    backend = STATE["backend"]
    name = _unique_dialog(backend, f"paper/{_safe_name(_paper_title(p))}")
    backend.messages(name)                       # create the dialog
    for c in chunks:
        backend.add(name, c, "note")
    _set_dialog(name)
    _set_paper(p, name)
    p.setdefault("dialog", name)                 # panel stays open — ✕ closes it, and
    _record_paper_source(name, p)                # further highlight imports join this dialog
    return Page()


if __name__ == "__main__":
    serve()
