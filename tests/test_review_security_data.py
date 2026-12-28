"""The kernel refuses requests web pages make; runs and answers never save the wrong
text or lose it."""
from __future__ import annotations

import asyncio
import json
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

import dandelion.app as app
from dandelion.client import HttpKernelBackend, MockBackend
from dandelion.targets import Target
from server import kernel_server


@pytest.fixture
def kernel():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), kernel_server.Handler)
    threading.Thread(target=srv.serve_forever, args=(0.01,), daemon=True).start()
    yield f"http://localhost:{srv.server_port}"
    srv.shutdown()
    srv.server_close()


def _exec(base, headers, path="/exec"):
    req = urllib.request.Request(base + path, headers=headers, data=json.dumps(
        {"dialog": "sec", "code": "ran = globals().get('ran', 0) + 1\nprint('ran')"}).encode())
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, None


@pytest.mark.parametrize("headers", [
    {"Origin": "https://evil.example", "Content-Type": "text/plain"},     # no Sec-Fetch-* (older browser)
    {"Origin": "null", "Content-Type": "text/plain"},                     # sandboxed frame
    {"Origin": "http://[bad", "Content-Type": "text/plain"},
    {"Sec-Fetch-Site": "cross-site"},
    {"Sec-Fetch-Site": "same-site", "Origin": "http://localhost:3000"},   # another local server
])
def test_the_kernel_refuses_to_run_code_for_a_web_page(kernel, headers):
    kernel_server._ns("sec").pop("ran", None)
    for path in ("/exec", "/exec_start"):
        assert _exec(kernel, headers, path)[0] == 403
    assert "ran" not in kernel_server._ns("sec")


def test_the_kernel_refuses_cross_site_reads_and_serves_its_own_clients(kernel):
    req = urllib.request.Request(kernel + "/health", headers={"Sec-Fetch-Site": "cross-site"})
    with pytest.raises(urllib.error.HTTPError):
        urllib.request.urlopen(req, timeout=5)
    assert _exec(kernel, {"Content-Type": "application/json"}) == (200, {"output": "ran", "rich": []})
    assert _exec(kernel, {"Sec-Fetch-Site": "none"})[0] == 200


# ---- code cells ---------------------------------------------------------------
@pytest.fixture
def backend(kernel, monkeypatch):
    b = HttpKernelBackend(Target(name="t", url=kernel, token="dummy", ssh=None))
    monkeypatch.setitem(app.STATE, "backend", b)
    monkeypatch.setitem(app.STATE, "dialog", "runs")
    monkeypatch.setitem(app.STATE, "pending_run", {})
    monkeypatch.setitem(app.STATE, "pending_stream", None)
    yield b
    app.STATE.pop("flash", None)


def _drain(resp):
    async def go():
        return "".join([c.decode() if isinstance(c, bytes) else c async for c in resp.body_iterator])
    return asyncio.run(go())


def test_running_a_cell_while_another_runs_leaves_it_alone_and_says_so(backend):
    a = backend.add("runs", "import time\ntime.sleep(.4)\nprint('from A')", "code")
    b = backend.add("runs", "print('from B')", "code")
    backend.update_output("runs", b.id, "earlier B output")
    app.cell_exec(a.id)
    html = app.to_xml(app.cell_exec(b.id))
    assert "still running" in html
    assert app._pending_run_id("runs", b.id) is None and b.output == "earlier B output"
    _drain(app.exec_stream("runs", a.id, app._pending_run_id("runs", a.id)))
    assert a.output == "from A" and b.output == "earlier B output"
    app.cell_exec(b.id)
    _drain(app.exec_stream("runs", b.id, app._pending_run_id("runs", b.id)))
    assert b.output == "from B"


def test_a_cell_edited_while_it_runs_does_not_get_the_old_sources_output(backend):
    a = backend.add("runs", "import time\ntime.sleep(.3)\nprint('old')", "code")
    app.cell_exec(a.id)
    run = app._pending_run_id("runs", a.id)
    app.cell_save(a.id, "print('new')")
    _drain(app.exec_stream("runs", a.id, run))
    assert a.output == "" and app._pending_run_id("runs", a.id) is None


# ---- AI answers ---------------------------------------------------------------
@pytest.fixture
def ask(monkeypatch):
    b = MockBackend()
    monkeypatch.setitem(app.STATE, "backend", b)
    monkeypatch.setitem(app.STATE, "dialog", "ans")
    monkeypatch.setitem(app.STATE, "pending_stream", None)
    m = b.add("ans", "why?", "prompt", model="claude-opus-high")
    yield b, m
    for _ in range(200):
        if not app._ANSWERS:
            break
        time.sleep(.01)
    assert not app._ANSWERS


def _slow(monkeypatch, *parts):
    """A model that says parts[0], then waits for `go` before the rest."""
    go, calls = threading.Event(), []

    def fake(dialog, content, context, **_):
        calls.append(content)
        yield parts[0]
        assert go.wait(5)
        yield from parts[1:]
    monkeypatch.setattr(app, "stream_claude", fake)
    return go, calls


def _leave_after_first_event(mid):
    async def go():
        it = app.stream_answer("ans", mid).body_iterator
        first = await it.__anext__()
        await it.aclose()
        return first
    return asyncio.run(go())


def _wait(cond):
    for _ in range(500):
        if cond():
            return
        time.sleep(.01)
    raise AssertionError("timed out")


def test_saving_an_unchanged_prompt_keeps_its_answer(ask):
    b, m = ask
    b.update("ans", m.id, "a\nb")
    b.update_output("ans", m.id, "the answer")
    app.cell_save(m.id, "a\r\nb")                 # what a browser form sends
    assert m.output == "the answer" and m.content == "a\nb"
    app.cell_save(m.id, "changed")
    assert m.output == ""


def test_an_answer_is_finished_and_saved_after_the_page_is_left(ask, monkeypatch):
    _, m = ask
    go, calls = _slow(monkeypatch, "one ", "two")
    app._set_pending_stream("ans", m.id)
    assert "one" in _leave_after_first_event(m.id)
    go.set()
    _wait(lambda: m.output == "one two")
    _wait(lambda: not app._answer_pending("ans", m.id))
    assert "one two" in _drain(app.stream_answer("ans", m.id))      # a page that arrives late
    assert calls == ["why?"]


def test_a_reload_rejoins_the_running_answer_instead_of_asking_again(ask, monkeypatch):
    _, m = ask
    go, calls = _slow(monkeypatch, "one ", "two")
    app._set_pending_stream("ans", m.id)
    _leave_after_first_event(m.id)
    app._set_pending_stream("ans", "_another")          # a later question elsewhere
    assert "data-stream-url" in app.to_xml(app.MsgRow(m))
    assert "one" in _leave_after_first_event(m.id)
    go.set()
    assert "one two" in _drain(app.stream_answer("ans", m.id))
    assert calls == ["why?"] and app.STATE["pending_stream"] == ("ans", "_another")


def test_asking_again_with_other_words_replaces_the_running_answer(ask, monkeypatch):
    _, m = ask
    go, calls = _slow(monkeypatch, "old ", "old end")
    app._set_pending_stream("ans", m.id)
    _leave_after_first_event(m.id)
    app.STATE["model"], model = m.model, app.STATE["model"]
    try:
        app.cell_run(m.id, "why not?")
    finally:
        app.STATE["model"] = model
    monkeypatch.setattr(app, "stream_claude", lambda *a, **k: iter(["new answer"]))
    assert "new answer" in _drain(app.stream_answer("ans", m.id))
    go.set()
    time.sleep(.1)
    assert m.output == "new answer" and app.STATE["pending_stream"] is None


def test_a_failed_re_ask_keeps_the_earlier_answer_and_ends_the_stream(ask, monkeypatch):
    b, m = ask
    b.update_output("ans", m.id, "earlier answer")

    def boom(*a, **k):
        raise RuntimeError("no model")
        yield
    monkeypatch.setattr(app, "stream_claude", boom)
    app.STATE["model"], model = m.model, app.STATE["model"]
    try:
        app.cell_exec(m.id)
    finally:
        app.STATE["model"] = model
    assert "event: done" in _drain(app.stream_answer("ans", m.id))
    assert m.output == "earlier answer" and app.STATE["pending_stream"] is None


def test_an_answer_lands_in_the_backend_that_replaced_the_one_it_started_on(kernel, monkeypatch):
    t = Target(name="t", url=kernel, token="dummy", ssh=None)
    old = HttpKernelBackend(t)
    m = old.add("ans", "why?", "prompt", model="claude-opus-high")
    monkeypatch.setitem(app.STATE, "backend", old)
    go, _ = _slow(monkeypatch, "one ", "two")
    app._set_pending_stream("ans", m.id)
    _leave_after_first_event(m.id)
    new = HttpKernelBackend(t)                          # Settings saved: rebuilt from disk
    monkeypatch.setitem(app.STATE, "backend", new)
    new.add("ans", "written meanwhile", "note")
    go.set()
    _wait(lambda: not app._answer_pending("ans", m.id))
    cells = HttpKernelBackend(t).messages("ans")        # what is on disk
    assert [c.content for c in cells] == ["why?", "written meanwhile"]
    assert cells[0].output == "one two"
