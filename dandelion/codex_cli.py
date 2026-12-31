"""Codex via the installed `codex` CLI — current local Codex auth/config.

This is the Codex-native sibling of ``dandelion.claude_cli``. It lets Dandelion use
the user's already-installed Codex CLI (ChatGPT login, configured provider, model
defaults, plugins/auth) without requiring an OpenAI API key in Dandelion.

The Codex CLI is a full coding agent, so this path is intentionally conservative:
it runs in a neutral scratch directory, uses a read-only sandbox, and sends the
SolveIt/Polya persona as prompt text. When the Dandelion web app is running, it
can expose the same loopback notebook-cell MCP tools as the Claude path; those
tools edit visible cells only and never run code.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
from dataclasses import dataclass

from .claude_cli import (
    _CELL_EDIT_TURN_REMINDER,
    _DIAGRAM_GUIDANCE,
    _errors,
    _TOOLS_GUIDANCE,
    _question_kept,
    _wants_cell_edit,
    _wants_diagram,
    announce,
    system,
)


# A None model passes no --model, so Codex uses the one it recommends for the account
# (or the user's own config). A version named here breaks when OpenAI retires it.
_CODEX_MODEL_CONFIG = {
    "codex-default-high": (None, "high"),
    "codex-default-xhigh": (None, "xhigh"),
    # Retired from Codex for ChatGPT sign-in on 2026-10-14. Saved cells and custom
    # target files may still name them: run those on the default model instead.
    "codex-gpt-5.5-high": (None, "high"),
    "codex-gpt-5.5-xhigh": (None, "xhigh"),
    "codex-gpt-5.6-luna-low": ("gpt-5.6-luna", "low"),
}
CLI_MODELS = set(_CODEX_MODEL_CONFIG)
# Any other model the account has: "codex-<model>-<effort>".
_CLI_ID = re.compile(r"codex-([a-z]+-[a-z0-9.-]+)-(low|medium|high|xhigh|max|ultra)")


def is_cli_model(mid) -> bool:
    """Served by the `codex` command. Plain "codex" uses an API key."""
    return isinstance(mid, str) and mid.startswith("codex-")


# Out of the picker, but answers they wrote keep their name.
RETIRED_LABELS = {"codex-gpt-5.5-high": "Codex · GPT-5.5 high",
                  "codex-gpt-5.5-xhigh": "Codex · GPT-5.5 xhigh"}

MISSING = ("[Codex CLI: the `codex` binary isn't on PATH. Install Codex CLI "
           "and run `codex` once to sign in/configure it.]")

_CLI_CWD: str | None = None
CODEX_SESSIONS: dict[str, dict] = {}
_SESSION_VERSION = 1

_ALLOWED_TOOLS = ["list_cells", "read_cell", "update_cell", "str_replace", "insert_cell"]


@dataclass(frozen=True)
class _Cmd:
    argv: list[str]
    resume: bool
    session_id: str | None
    context: str
    mode: str | None
    model: str | None
    effort: str | None
    tools: bool


def codex_bin() -> str | None:
    return shutil.which("codex")


def auth_status(timeout: float = 5.0) -> dict:
    """Sign-in state of the local `codex` CLI, for Settings. Never raises.

    {"installed": bool, "logged_in": bool | None (None = couldn't tell),
     "method": "chatgpt" | "api_key" | ""}. `codex login status` exits 0 when
    signed in; its text is never echoed, since an API-key login prints part of it.
    """
    import subprocess
    codex = codex_bin()
    if codex is None:
        return {"installed": False, "logged_in": False, "method": ""}
    try:
        out = subprocess.run([codex, "login", "status"], capture_output=True, check=False,
                             encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL,
                             timeout=timeout, cwd=_cli_cwd())
    except (OSError, subprocess.SubprocessError):
        return {"installed": True, "logged_in": None, "method": ""}
    text = (out.stdout + out.stderr).lower()
    method = "chatgpt" if "chatgpt" in text else ("api_key" if "api key" in text else "")
    if out.returncode == 0:
        logged_in = True
    elif "not logged in" in text:
        logged_in = False
    else:
        logged_in = None                    # usage error / crash: can't tell
    return {"installed": True, "logged_in": logged_in, "method": method}


def list_models(timeout: float = 15.0) -> list[dict] | None:
    """The models this sign-in can use, from `model/list` on `codex app-server`:
    [{"value": what --model takes, "efforts": [...]}]. [] = not installed or signed out;
    None = couldn't tell. Never raises, and sends no prompt."""
    import subprocess
    import threading
    codex = codex_bin()
    if codex is None or auth_status()["logged_in"] is False:
        return []
    asks = ({"id": 0, "method": "initialize", "params": {"clientInfo": {
                "name": "dandelion", "title": "Dandelion", "version": "1"}}},
            {"method": "initialized", "params": {}},
            {"id": 1, "method": "model/list", "params": {}})
    try:
        p = subprocess.Popen([codex, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, encoding="utf-8", errors="replace",
                             cwd=_cli_cwd())
    except OSError:
        return None
    stop = threading.Timer(timeout, p.kill)          # it serves until told to stop
    stop.start()
    try:
        p.stdin.write("".join(json.dumps(a) + "\n" for a in asks))
        p.stdin.flush()
        for line in p.stdout:
            d = json.loads(line)
            if d.get("id") == 1:
                return [{"value": m["model"],
                         "efforts": [e["reasoningEffort"] for e in m["supportedReasoningEfforts"]]}
                        for m in d["result"]["data"] if not m.get("hidden")] or None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    finally:
        stop.cancel()
        p.kill()
        p.wait()
        p.stdout.close()
        try:
            p.stdin.close()
        except OSError:
            pass
    return None


def _cli_cwd() -> str:
    """A neutral scratch dir so Codex doesn't auto-load this repo as a workspace."""
    global _CLI_CWD
    if _CLI_CWD is None:
        import tempfile
        _CLI_CWD = tempfile.mkdtemp(prefix="dandelion-codex-")
    return _CLI_CWD


def _cell_tools_enabled() -> bool:
    """Cell tools are live only inside the web-app process.

    The app publishes a loopback URL and shared token at startup. Reuse
    DANDELION_CELL_TOOLS so one switch controls both Claude and Codex tool paths.
    """
    if os.environ.get("DANDELION_CELL_TOOLS", "1") == "0":
        return False
    return bool(os.environ.get("DANDELION_MCP_TOKEN") and os.environ.get("DANDELION_APP_URL"))


def _prompt(content: str, context: str = "", mode: str | None = None,
            tools: bool = False) -> str:
    """Combine the shared SolveIt persona, notebook context, and user turn."""
    user_msg = content or ""
    if _wants_diagram(user_msg):
        user_msg += _DIAGRAM_GUIDANCE
    sysmsg = system(context, mode)
    if tools:
        sysmsg += _TOOLS_GUIDANCE
        boundary = (
            "You are answering inside Dandelion. Do not run shell commands, "
            "create scratch files, or inspect unrelated filesystem state. You may "
            "use the provided notebook-cell MCP tools only when the user explicitly "
            "asks for a visible cell edit. The user still runs code cells."
        )
    else:
        boundary = (
            "You are answering inside Dandelion, not acting as an autonomous "
            "coding agent. Do not run shell commands, edit files, create scratch files, "
            "or inspect the filesystem. Use only the notebook context below and answer "
            "in the visible small-steps SolveIt style."
        )
    return (
        f"{boundary}\n\n"
        "System / notebook instructions:\n"
        f"{sysmsg}\n\n"
        "User prompt:\n"
        f"{user_msg}"
    )


def _toml(value: object) -> str:
    """Enough TOML literal formatting for codex -c values used here."""
    return json.dumps(value, ensure_ascii=False)     # TOML has no surrogate-pair escapes


def _mcp_overrides(dialog: str) -> list[str]:
    """Return `codex exec -c ...` args registering the Dandelion cell MCP server."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = {
        "PYTHONPATH": root,
        "DANDELION_APP_URL": os.environ["DANDELION_APP_URL"],
        "DANDELION_MCP_TOKEN": os.environ["DANDELION_MCP_TOKEN"],
        "DANDELION_DIALOG": dialog,
    }
    pairs: list[tuple[str, object]] = [
        ("mcp_servers.cells.command", sys.executable),
        ("mcp_servers.cells.args", ["-m", "server.mcp_cells"]),
        ("mcp_servers.cells.enabled_tools", _ALLOWED_TOOLS),
        # Non-interactive exec cannot pause for approval. The MCP server itself is
        # loopback-token guarded and the prompt restricts use to explicit cell edits.
        ("mcp_servers.cells.default_tools_approval_mode", "approve"),
        ("mcp_servers.cells.startup_timeout_sec", 10),
        ("mcp_servers.cells.tool_timeout_sec", 60),
    ]
    pairs.extend((f"mcp_servers.cells.env.{k}", v) for k, v in env.items())
    out: list[str] = []
    for key, value in pairs:
        out += ["-c", f"{key}={_toml(value)}"]
    return out


def _model_config(model_id: str | None) -> tuple[str | None, str]:
    """Map Dandelion model ids to concrete Codex CLI model + reasoning flags."""
    if model_id in _CODEX_MODEL_CONFIG:
        return _CODEX_MODEL_CONFIG[model_id]
    if m := _CLI_ID.fullmatch(model_id or ""):
        return m[1], m[2]
    env = os.environ.get("DANDELION_CODEX_CLI_MODEL")
    if env:
        return env, os.environ.get("DANDELION_CODEX_CLI_REASONING", "high")
    return _CODEX_MODEL_CONFIG["codex-default-high"]


def _session_ok(st: dict | None, context: str, mode: str | None,
                model: str | None, effort: str | None, tools: bool) -> bool:
    return bool(
        st
        and context.startswith(st.get("sent", ""))
        and _question_kept(st, context)
        and st.get("mode") == mode
        and st.get("model") == model
        and st.get("effort") == effort
        and st.get("tools") == tools
        and st.get("version") == _SESSION_VERSION
        and st.get("id")
    )


def _delta_prompt(content: str, context: str, sent: str) -> str:
    delta = context[len(sent):].strip()
    if not delta:
        return content
    return f"New notebook cells since my last message:\n{delta}\n\n{content}"


def _fresh_args(codex: str, stream: bool) -> list[str]:
    cmd = [
        codex,
        "exec",
        "--sandbox",
        "read-only",
        "--cd",
        _cli_cwd(),
        "--skip-git-repo-check",
        "--color",
        "never",
    ]
    if stream:
        cmd.append("--json")
    return cmd


def _resume_args(codex: str, stream: bool) -> list[str]:
    # `codex exec resume` has a narrower flag surface than fresh `exec`: no
    # --sandbox/--cd/--color. Preserve read-only intent through config and run
    # the subprocess from the same neutral cwd used to create the session.
    cmd = [
        codex,
        "exec",
        "resume",
        "-c",
        'sandbox_mode="read-only"',
        "--skip-git-repo-check",
    ]
    if stream:
        cmd.append("--json")
    return cmd


def _build_cmd_info(dialog: str, content: str, context: str = "",
                    mode: str | None = None, stream: bool = False,
                    model_id: str | None = None, image_note: str = "") -> _Cmd | None:
    codex = codex_bin()
    if not codex:
        return None
    tools = _cell_tools_enabled()
    model, effort = _model_config(model_id)
    st = CODEX_SESSIONS.get(dialog)
    resume = _session_ok(st, context, mode, model, effort, tools)
    sid = None
    if resume:
        sid = str(st["id"])
        cmd = _resume_args(codex, stream)
    else:
        cmd = _fresh_args(codex, stream)
    if tools:
        cmd += _mcp_overrides(dialog)
    if model:
        cmd += ["--model", model]
    if effort:
        cmd += ["-c", f"model_reasoning_effort={_toml(effort)}"]
    if image_note:                           # the Codex route can't carry images: say so
        content += f"\n\n({image_note})"
    prompt = (_delta_prompt(content, context, str(st.get("sent", "")))
              if resume else _prompt(content, context, mode, tools=tools))
    if resume and tools and _wants_cell_edit(content):
        prompt += _CELL_EDIT_TURN_REMINDER
    if resume:
        cmd.append(sid)
    cmd.append(prompt)
    return _Cmd(cmd, resume, sid, context, mode, model, effort, tools)


def _build_cmd(dialog: str, content: str, context: str = "", mode: str | None = None,
               stream: bool = False, model: str | None = None) -> list[str] | None:
    info = _build_cmd_info(dialog, content, context, mode, stream, model_id=model)
    return None if info is None else info.argv


def _run_cli(cmd, cwd, env, timeout):
    """Blocking subprocess.run (one place for tests to patch)."""
    import subprocess
    return subprocess.run(cmd, capture_output=True, text=True,
                          cwd=cwd, env=env, timeout=timeout)


def _popen(cmd, cwd, env):
    """Streaming subprocess.Popen (one place for tests to patch)."""
    import subprocess
    import tempfile
    err = tempfile.TemporaryFile()          # not a pipe: nobody reads it while this runs
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=err,
                         stdin=subprocess.DEVNULL, text=True, bufsize=1, cwd=cwd, env=env)
    p.errors = err
    return p


def _event_text(ev: dict) -> str:
    """Extract visible assistant text from a Codex JSONL event if present."""
    item = ev.get("item") or {}
    if item.get("type") != "agent_message":
        return ""
    # Current docs show item.completed with `item.text`. Be tolerant of possible
    # streamed/update shapes so the UI benefits if Codex emits partial messages.
    return item.get("text") or ev.get("text") or ""


def _session_id_from_event(ev: dict) -> str | None:
    for key in ("session_id", "thread_id", "conversation_id"):
        value = ev.get(key)
        if value:
            return str(value)
    item = ev.get("item") or {}
    for key in ("session_id", "thread_id", "conversation_id"):
        value = item.get(key)
        if value:
            return str(value)
    return None


def _record_session(dialog: str, info: _Cmd, session_id: str | None, asked: str) -> None:
    sid = session_id or info.session_id
    if not sid:
        return
    CODEX_SESSIONS[dialog] = {
        "id": sid,
        "sent": info.context,
        "mode": info.mode,
        "model": info.model,
        "effort": info.effort,
        "tools": info.tools,
        "version": _SESSION_VERSION,
        "asked": asked,
    }


def drop(dialog: str) -> None:
    """Evict a dialog's in-memory Codex session state."""
    CODEX_SESSIONS.pop(dialog, None)


def rename(old: str, new: str) -> None:
    """Carry a dialog's in-memory Codex session state across a dialog rename."""
    if old in CODEX_SESSIONS and new:
        CODEX_SESSIONS[new] = CODEX_SESSIONS.pop(old)


def call(dialog: str, content: str, context: str = "", model: str | None = None,
         mode: str | None = None) -> str:
    """Run one non-streaming Codex CLI turn and return the final stdout text."""
    before = CODEX_SESSIONS.get(dialog)
    out = _call(dialog, content, context, model, mode)
    if before is not None and CODEX_SESSIONS.get(dialog) is before:
        CODEX_SESSIONS.pop(dialog, None)    # failed turn: the next one starts fresh
    return out


def _call(dialog, content, context, model, mode) -> str:
    info = _build_cmd_info(dialog, content, context, mode, stream=True, model_id=model)
    if info is None:
        return MISSING
    try:
        r = _run_cli(info.argv, _cli_cwd(), dict(os.environ), 180)
    except Exception as e:  # noqa: BLE001 — incl. TimeoutExpired
        return f"[Codex CLI failed to run: {e}]"
    if r.returncode != 0:
        msg = (r.stderr or r.stdout or "").strip()[:600]
        return f"[Codex CLI error: {msg or f'exit {r.returncode}'}]"

    session_id = None
    last_text = ""
    saw_json = False
    for line in (r.stdout or "").splitlines():
        try:
            ev = json.loads(line)
        except (ValueError, TypeError):
            continue
        saw_json = True
        session_id = _session_id_from_event(ev) or session_id
        if ev.get("type") in {"turn.failed", "error"}:
            return f"[Codex CLI error: {ev.get('message') or ev.get('error') or 'unknown'}]"
        text = _event_text(ev)
        if text:
            last_text = text

    if saw_json:
        _record_session(dialog, info, session_id, content)
        return last_text.strip() or "[Codex CLI: empty response]"
    _record_session(dialog, info, session_id, content)
    return (r.stdout or "").strip() or "[Codex CLI: empty response]"


def stream(dialog: str, content: str, context: str = "", model: str | None = None,
           mode: str | None = None, image_note: str = "", asked: str | None = None):
    """Yield Codex CLI assistant text as it appears in `codex exec --json` output.
    `asked` is the question as its cell has it, when `content` differs (injected values)."""
    info = _build_cmd_info(dialog, content, context, mode, stream=True, model_id=model,
                           image_note=image_note)
    if info is None:
        yield MISSING
        return
    try:
        p = _popen(info.argv, _cli_cwd(), dict(os.environ))
    except Exception as e:  # noqa: BLE001
        yield f"[Codex CLI failed to run: {e}]"
        return
    announce(p)

    last_text = ""
    got_any = False
    session_id = None
    terminal_error = False
    try:
        for line in iter(p.stdout.readline, ""):
            try:
                ev = json.loads(line)
            except (ValueError, TypeError):
                continue
            session_id = _session_id_from_event(ev) or session_id
            if ev.get("type") in {"turn.failed", "error"} and not got_any:
                yield f"[Codex CLI error: {ev.get('message') or ev.get('error') or 'unknown'}]"
                got_any = True
                terminal_error = True
                continue
            if ev.get("type") in {"turn.failed", "error"}:
                terminal_error = True
                continue
            text = _event_text(ev)
            if not text:
                continue
            if text.startswith(last_text):
                delta = text[len(last_text):]
            else:                                    # another message: a new paragraph
                delta = f"\n\n{text}" if got_any else text
            last_text = text
            if delta:
                got_any = True
                yield delta
        try:
            p.wait(timeout=5)
        except Exception:  # noqa: BLE001
            pass
        returncode = getattr(p, "returncode", 0)
        if not got_any and returncode:
            terminal_error = True
            yield f"[Codex CLI error: {_errors(p) or f'exit {p.returncode}'}]"
        if not terminal_error and not returncode:
            _record_session(dialog, info, session_id, content if asked is None else asked)
        else:                                        # failed turn: the next one starts fresh
            CODEX_SESSIONS.pop(dialog, None)
    except GeneratorExit:                        # stopped: its session holds half a turn
        CODEX_SESSIONS.pop(dialog, None)
        raise
    finally:
        poll = getattr(p, "poll", None)
        if poll is not None and poll() is None:
            p.terminate()
            try:
                p.wait(timeout=5)
            except Exception:  # noqa: BLE001
                p.kill()
