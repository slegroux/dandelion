"""Kernel and AI-route defects found in the December 2026 review."""
import json
import sys
import threading
import time
import types

import pytest

from dandelion import claude_cli as cc, client, codex_cli as cx
from dandelion.client import Msg, build_context
from server import kernel_server as ks


@pytest.fixture(autouse=True)
def _clean():
    yield
    for d in list(ks.KERNELS):
        ks.reset_kernel(d)


def _wait(dialog, run_id, timeout=10):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        snap = ks.exec_poll(dialog, run_id)
        if snap["done"]:
            return snap
        time.sleep(0.01)
    raise AssertionError("the run did not finish")


# ---- output ---------------------------------------------------------------------
def test_two_dialogs_printing_at_once_keep_their_own_output():
    out, err = sys.stdout, sys.stderr
    code = ("import sys, time\nfor i in range(20):\n    print('{0}', i)\n"
            "    print('{0}!', file=sys.stderr)\n    time.sleep(0.005)")
    runs = {d: ks.exec_start(d, code.format(d)) for d in ("A", "B", "C")}
    for d, r in runs.items():
        lines = _wait(d, r)["output"].splitlines()
        assert lines == [x for i in range(20) for x in (f"{d} {i}", f"{d}!")]
    assert sys.stdout is out and sys.stderr is err


def test_a_thread_started_by_a_cell_prints_into_it():
    text, _ = ks.run_code("t", "import threading\nt = threading.Thread(target=print, "
                               "args=('from thread',))\nt.start(); t.join()")
    assert text == "from thread"


def test_a_cell_can_capture_its_own_output():
    text, _ = ks.run_code("t", "import io, contextlib\nb = io.StringIO()\n"
                               "with contextlib.redirect_stdout(b): print('in')\nprint(b.getvalue(), 'out')")
    assert text == "in\n out"


@pytest.mark.parametrize("last, shown", [
    ("class R:\n    def _repr_html_(self): return '<b>x</b>'\nR", "<class"),
    ("from unittest.mock import MagicMock\nMagicMock()", "<MagicMock"),
    ("class B:\n    def _repr_html_(self): 1/0\n    def __repr__(self): return 'plain'\nB()", "plain"),
    ("import sys\nsys.exit('bad')", "SystemExit: bad"),
])
def test_an_odd_last_line_still_shows_something(last, shown):
    text, rich = ks.run_code("odd", last)
    assert text.startswith(shown) and rich == []
    json.dumps([text, rich])


def test_annotations_are_objects_as_in_a_script():
    text, _ = ks.run_code("ann", "def f(x: int) -> str: ...\nf.__annotations__['x'] is int")
    assert text == "True"


# ---- restart --------------------------------------------------------------------
def test_restart_stops_a_running_cell():
    ks.run_code("r", "x = 1")
    run = ks.exec_start("r", "while True: pass")
    time.sleep(0.05)
    t = time.monotonic()
    ks.reset_kernel("r")
    assert time.monotonic() - t < 2
    assert _wait("r", run)["interrupted"]
    assert ks.run_code("r", "'x' in globals()")[0] == "False"


def test_restart_leaves_a_stuck_cell_behind(monkeypatch):
    """A cell inside a C call can't be interrupted: the dialog gets a fresh kernel anyway."""
    monkeypatch.setattr(ks, "RESET_WAIT_S", 0.05)
    gate = threading.Event()
    ks._ns("s")["gate"] = gate
    monkeypatch.setattr(ks, "_async_raise", lambda *_: False)        # never delivered
    run = ks.exec_start("s", "print('before'); gate.wait(10); y = 2; print('late')")
    time.sleep(0.05)
    ks.reset_kernel("s")
    snap = ks.exec_poll("s", run)
    assert snap["done"] and "before" in snap["output"] and "restarted" in snap["output"]
    new = ks.exec_start("s", "z = 3; print('y' in globals())")
    assert new is not None and _wait("s", new)["output"] == "False"
    gate.set()
    time.sleep(0.1)
    assert ks.run_code("s", "('y' in globals(), z)")[0] == "(False, 3)"


def test_completion_and_injection_do_not_wait_for_a_running_cell(monkeypatch):
    run = ks.exec_start("busy", "while True: pass")
    time.sleep(0.05)
    t = time.monotonic()
    assert ks.complete_code("busy", "pri", 1, 3) == []
    assert time.monotonic() - t < 2
    ks.exec_stop("busy", run)
    _wait("busy", run)


# ---- sessions -------------------------------------------------------------------
CLIS = [(cc, cc.CLI_SESSIONS, "claude_bin", {"model": None, "effort": None}),
        (cx, cx.CODEX_SESSIONS, "codex_bin",
         {"model": None, "effort": "high", "tools": False, "version": cx._SESSION_VERSION})]


def _resumes(cli, dialog, ctx):
    cmd = cli._build_cmd(dialog, "next", ctx, **({"stream": True} if cli is cc else {}))
    return "resume" in (cmd[0] if cli is cc else cmd) or "--resume" in (cmd[0] if cli is cc else cmd)


@pytest.mark.parametrize("cli, sessions, binary, extra", CLIS, ids=["claude", "codex"])
def test_a_session_ends_when_its_question_leaves_the_notebook(monkeypatch, cli, sessions,
                                                              binary, extra):
    monkeypatch.setattr(cli, binary, lambda: "/bin/x")
    monkeypatch.setenv("DANDELION_CELL_TOOLS", "0")
    monkeypatch.delenv("DANDELION_CLAUDE_CLI_MODEL", raising=False)
    monkeypatch.delenv("DANDELION_CODEX_CLI_MODEL", raising=False)
    note, q = Msg("n", "note", "A"), Msg("q", "prompt", "why?\nreally", output="because")
    new = Msg("z", "prompt", "next")
    sessions["w"] = {"id": "S", "sent": build_context([note]), "mode": None,
                     "asked": q.content, **extra}
    ctx = lambda *m: build_context([*m, new], upto_id="z")
    assert _resumes(cli, "w", ctx(note, q))
    assert _resumes(cli, "w", ctx(note, q, Msg("c", "code", "1")))
    assert not _resumes(cli, "w", ctx(note))                              # deleted
    q.muted = True
    assert not _resumes(cli, "w", ctx(note, q))
    q.muted, q.content = False, "why not?"
    assert not _resumes(cli, "w", ctx(note, q))                           # edited
    sessions.pop("w")


def test_a_failed_turn_drops_its_session(monkeypatch):
    bad = types.SimpleNamespace(returncode=1, stdout="", stderr="No conversation found")
    monkeypatch.setattr(cc, "claude_bin", lambda: "/bin/x")
    monkeypatch.setattr(cx, "codex_bin", lambda: "/bin/x")
    monkeypatch.setattr(cc, "_run_cli", lambda *a: bad)
    monkeypatch.setattr(cx, "_run_cli", lambda *a: bad)
    monkeypatch.setattr(cx, "_popen", lambda *a: types.SimpleNamespace(
        stdout=types.SimpleNamespace(readline=lambda: ""), returncode=1, wait=lambda timeout: 1))
    for sessions, ask in ((cc.CLI_SESSIONS, cc.call), (cx.CODEX_SESSIONS, cx.call),
                          (cx.CODEX_SESSIONS, lambda d, q: list(cx.stream(d, q)))):
        sessions["dead"] = {"id": "gone", "sent": ""}
        ask("dead", "q")
        assert "dead" not in sessions


def test_a_session_follows_a_rename():
    cc.CLI_SESSIONS["old"], cc.CLI_COST["old"] = {"id": "S"}, {"usd": 1}
    cc.rename("old", "new")
    assert "old" not in cc.CLI_SESSIONS and "old" not in cc.CLI_COST
    assert cc.CLI_SESSIONS.pop("new") == {"id": "S"} and cc.CLI_COST.pop("new")


# ---- answers --------------------------------------------------------------------
def _lines(events):
    it = iter([json.dumps(e) + "\n" for e in events])
    return types.SimpleNamespace(stdout=types.SimpleNamespace(readline=lambda: next(it, "")),
                                 returncode=0, wait=lambda timeout: 0)


def test_text_after_a_tool_call_starts_a_new_paragraph(monkeypatch):
    start = {"type": "stream_event", "event": {"type": "content_block_start",
                                               "content_block": {"type": "text"}}}
    delta = lambda t: {"type": "stream_event", "event": {"type": "content_block_delta",
                                                         "delta": {"text": t}}}
    monkeypatch.setattr(cc, "claude_bin", lambda: "/bin/x")
    monkeypatch.setattr(cc, "_popen", lambda *a: _lines(
        [start, delta("```py\nx\n"), delta("```"), start, delta("Done."), {"type": "result"}]))
    assert "".join(cc.stream("p", "q")) == "```py\nx\n```\n\nDone."
    said = lambda t: {"type": "item.completed", "item": {"type": "agent_message", "text": t}}
    monkeypatch.setattr(cx, "codex_bin", lambda: "/bin/x")
    monkeypatch.setattr(cx, "_popen", lambda *a: _lines([said("One."), said("Two.")]))
    assert "".join(cx.stream("p", "q")) == "One.\n\nTwo."
    cc.drop("p")
    cx.drop("p")


def test_an_emoji_in_a_name_is_valid_toml():
    tomllib = pytest.importorskip("tomllib")
    assert tomllib.loads(f"v = {cx._toml('🚀 plan')}")["v"] == "🚀 plan"


@pytest.mark.parametrize("model, api", [("claude", "claude-sonnet-5-6"),
                                        ("claude-api-opus", "claude-opus-5-6"),
                                        ("claude-api-fable", "claude-fable-5-2")])
def test_claude_api_models_use_the_key(monkeypatch, model, api):
    seen = {}
    fake = types.ModuleType("anthropic")
    reply = types.SimpleNamespace(stop_reason="end_turn", content=[
        types.SimpleNamespace(type="text", text="ok")])
    fake.Anthropic = lambda api_key=None: types.SimpleNamespace(messages=types.SimpleNamespace(
        create=lambda **kw: seen.update(kw, key=api_key) or reply))
    monkeypatch.setitem(sys.modules, "anthropic", fake)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk")
    assert ks.run_prompt("d", "q", model) == "ok"
    assert (seen["model"], seen["key"]) == (ks.MODEL_NAMES[model], "sk")
    if model != "claude":                      # ANTHROPIC_MODEL may name another
        assert seen["model"] == api


# ---- the app's side of a run ------------------------------------------------------
class _Flaky:
    """A kernel that goes silent for a while in the middle of a run."""
    target = types.SimpleNamespace(is_remote=True)

    def __init__(self, silent):
        self.silent, self.stored, self.m = silent, None, Msg("m", "code", "x")

    def messages(self, _):
        return [self.m]

    def exec_poll(self, *_):
        self.silent -= 1
        if self.silent >= 0:
            return {"output": "[kernel error: down]", "done": True, "error": "down",
                    "unreachable": True}
        return {"output": "all of it", "done": True, "rich": []}

    def store_result(self, dialog, mid, code, out, rich):
        self.stored = out


@pytest.mark.parametrize("silent, grace, stored", [(3, 60, "all of it"),
                                                   (99, 0, "[kernel error: down]")])
def test_a_run_survives_a_kernel_that_is_away_for_a_moment(monkeypatch, silent, grace, stored):
    import asyncio
    from dandelion import app
    b = _Flaky(silent)
    monkeypatch.setitem(app.STATE, "backend", b)
    monkeypatch.setattr(app, "POLL_GRACE_S", grace)
    monkeypatch.setattr(time, "sleep", lambda s: None)
    app._RUN_CODE["r"] = "x"

    async def drain():
        return [c async for c in app.exec_stream("d", "m", "r").body_iterator]
    asyncio.run(drain())
    assert b.stored == stored


def test_a_failed_ai_call_leaves_a_message_not_an_error(monkeypatch):
    b = client.HttpKernelBackend(types.SimpleNamespace(name="k", url="http://x", token=""))
    m = b.add("d", "why?", "prompt", model="claude")

    def down(*a, **k):
        raise OSError("connection refused")
    monkeypatch.setattr(b, "_post", down)
    assert "did not respond" in b.exec("d", m.id).output
    m.output = "an earlier answer"
    assert b.exec("d", m.id).output == "an earlier answer"


@pytest.mark.parametrize("ok, says", [(True, "variables cleared"), (False, "not restarted")])
def test_restart_reports_what_happened(monkeypatch, ok, says):
    from dandelion import app
    b = client._InMemoryBackend()
    b.reset = lambda d: ok
    monkeypatch.setitem(app.STATE, "backend", b)
    said = {}
    monkeypatch.setattr(app, "set_cur", lambda k, v: said.update({k: v}))
    monkeypatch.setattr(app, "Stream", lambda: None)
    app.kernel_restart()
    assert says in said["flash"]


def test_run_all_is_not_overwritten_by_the_run_it_replaces(monkeypatch):
    """The earlier run ended, but its stream had not saved it yet when Run all ran."""
    import asyncio
    from dandelion import app
    b = client._InMemoryBackend()
    m = b.add("d", "x", "code")
    b.exec = lambda d, i: b.store_result(d, i, "x", "new")
    b.exec_poll = lambda *_: {"output": "old", "rich": [], "done": True}
    monkeypatch.setitem(app.STATE, "backend", b)
    monkeypatch.setitem(app.STATE, "pending_run", {("d", m.id): "r"})
    monkeypatch.setitem(app._RUN_CODE, "r", "x")
    monkeypatch.setattr(app, "cur", lambda k: "d")
    monkeypatch.setattr(app, "Stream", lambda: None)
    app.cell_run_all()

    async def drain():
        return [c async for c in app.exec_stream("d", m.id, "r").body_iterator]
    asyncio.run(drain())
    assert m.output == "new"
