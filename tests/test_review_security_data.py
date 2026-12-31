"""Runs and answers never save the wrong text, and never lose it."""
from __future__ import annotations

import asyncio
import threading
import time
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


def test_a_cell_run_while_another_runs_waits_its_turn(backend):
    a = backend.add("runs", "import time\ntime.sleep(.4)\nprint('from A')", "code")
    b = backend.add("runs", "print('from B')", "code")
    app.cell_exec(a.id)
    html = app.to_xml(app.cell_exec(b.id))
    assert "Waiting to run" in html and app._pending_run_id("runs", b.id) is None
    app.cell_exec(b.id)                                 # pressed twice: still once
    assert app._QUEUES[app._qkey(backend, "runs")].ids == [b.id]
    _wait(lambda: b.output)                             # no page follows either of them
    assert (a.output, b.output) == ("from A", "from B")
    _wait(lambda: not app.STATE["pending_run"] and not app._QUEUES)


def test_a_run_is_saved_with_no_page_open(backend):
    a = backend.add("runs", "print('kept')", "code")
    app.cell_exec(a.id)
    _wait(lambda: a.output == "kept" and not app.STATE["pending_run"])
    assert HttpKernelBackend(backend.target).messages("runs")[0].output == "kept"   # on disk


def test_run_all_goes_in_order_and_stops_at_the_first_error(backend):
    src = ["import time; time.sleep(.5); x = 1", "x += 1; print(x)", "1/0", "print('never')"]
    cells = [backend.add("runs", c, "code") for c in src]
    backend.add("runs", "a note", "note")
    html = app.to_xml(app.cell_run_all())
    assert "of 4" in html and 'hx-post="/run/stop"' in html
    _wait(lambda: not app.STATE["pending_run"])
    assert cells[1].output == "2" and "ZeroDivisionError" in cells[2].output
    assert cells[3].output == "" and not app._QUEUES
    assert "Stopped at cell 3. 1 waiting cell not run." in app.to_xml(app.Stream())
    assert "Stopped at" not in app.to_xml(app.Stream())         # said once


def test_run_all_pressed_twice_runs_once(backend):
    cells = [backend.add("runs", c, "code")
             for c in ("import time; time.sleep(.2); n = globals().get('n', 0) + 1", "print(n)")]
    app.cell_run_all()
    app.cell_run_all()
    _wait(lambda: not app.STATE["pending_run"])
    assert cells[1].output == "1"


def test_stop_drops_the_waiting_cells(backend):
    a = backend.add("runs", "import time\nfor _ in range(500): time.sleep(.01)", "code")
    b, c = (backend.add("runs", f"print({i})", "code") for i in range(2))
    for m in (a, b, c):
        app.cell_exec(m.id)
    app.cell_stop(b.id)                                 # takes only that one out
    assert app._QUEUES[app._qkey(backend, "runs")].ids == [c.id]
    html = app.to_xml(app.cell_stop(a.id))
    assert "Stopping" in html and "1 waiting cell not run" in html
    _wait(lambda: not app.STATE["pending_run"])
    assert "KeyboardInterrupt" in a.output and b.output == c.output == ""


def test_the_queue_follows_a_rename_and_skips_deleted_cells(backend):
    a, b, c = (backend.add("runs", src, "code")
               for src in ("import time; time.sleep(.4)", "print('b')", "print('c')"))
    for m in (a, b, c):
        app.cell_exec(m.id)
    backend.delete("runs", b.id)
    backend.delete("runs", a.id)                        # its run goes on; the page follows it
    assert "hidden" in app.to_xml(app._run_bar()[0])
    threading.Thread(target=app._rename_one, args=("runs", "renamed"), daemon=True).start()
    _wait(lambda: c.output == "c")
    assert b.output == ""


def test_restart_and_delete_empty_the_queue(backend):
    for end in (app.kernel_restart, lambda: app._delete_dialogs(["runs"])):
        a, b = (backend.add("runs", src, "code")
                for src in ("import time\nfor _ in range(500): time.sleep(.01)", "print('b')"))
        app.STATE["dialog"] = "runs"
        app.cell_exec(a.id)
        app.cell_exec(b.id)
        end()
        assert not app._QUEUES
        _wait(lambda: not app._RUN_CODE)
        assert b.output == ""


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


# ---- found in review ----------------------------------------------------------
def test_two_pages_on_one_run_do_not_save_it_under_newer_code(backend):
    a = backend.add("runs", "print(1)", "code")
    app.cell_exec(a.id)
    run = app._pending_run_id("runs", a.id)
    pages = [app.exec_stream("runs", a.id, run) for _ in range(2)]
    app.cell_save(a.id, "print(2)")
    for page in pages:
        _drain(page)
    assert a.output == ""


def test_a_run_lands_in_the_backend_that_replaced_the_one_it_started_on(backend, monkeypatch):
    a = backend.add("runs", "import time\ntime.sleep(.3)\nprint('out')", "code")
    app.cell_exec(a.id)
    page = app.exec_stream("runs", a.id, app._pending_run_id("runs", a.id))
    new = HttpKernelBackend(backend.target)
    monkeypatch.setitem(app.STATE, "backend", new)
    new.add("runs", "written meanwhile", "note")
    _drain(page)
    cells = HttpKernelBackend(backend.target).messages("runs")
    assert [c.content for c in cells][1:] == ["written meanwhile"] and cells[0].output == "out"


def test_a_blocking_run_is_not_saved_under_code_edited_meanwhile(backend):
    a = backend.add("runs", "print('old')", "code")
    post = backend._post

    def edited_meanwhile(path, body, **k):
        r = post(path, body, **k)
        backend.update("runs", a.id, "print('new')")
        return r
    backend._post = edited_meanwhile
    backend.exec("runs", a.id)
    assert a.output == ""


def test_a_finished_run_is_still_there_after_the_next_one_starts(backend):
    a = backend.add("runs", "print('from A')", "code")
    b = backend.add("runs", "print('from B')", "code")
    app.cell_exec(a.id)
    run = app._pending_run_id("runs", a.id)
    _wait(lambda: backend.exec_poll("runs", run)["done"])
    app.cell_exec(b.id)
    _drain(app.exec_stream("runs", a.id, run))
    assert a.output == "from A"


def test_a_run_the_kernel_forgot_keeps_the_earlier_output(backend):
    a = backend.add("runs", "print('x')", "code")
    for before, after in (("earlier", "earlier"), ("", "[output lost")):
        a.output = before
        app._set_pending_run("runs", a.id, "gone")
        app._RUN_CODE["gone"] = a.content
        _drain(app.exec_stream("runs", a.id, "gone"))
        assert a.output.startswith(after) and app._pending_run_id("runs", a.id) is None


def test_a_dialog_renamed_or_deleted_mid_answer_does_not_come_back(ask, monkeypatch):
    b, m = ask
    go, calls = _slow(monkeypatch, "one ", "two")
    app._set_pending_stream("ans", m.id)
    _leave_after_first_event(m.id)
    app._rename_one("ans", "renamed")
    assert app._answer_pending("renamed", m.id)
    late = app.stream_answer("ans", m.id)               # a page still on the old name
    go.set()
    _drain(late)
    _wait(lambda: m.output == "one two")
    assert "ans" not in b.list_dialogs() and calls == ["why?"]
    go.clear()
    app._set_pending_stream("renamed", m.id)
    page = app.stream_answer("renamed", m.id)
    app._delete_dialogs(["renamed"])
    go.set()
    _drain(page)
    assert "renamed" not in b.list_dialogs()


def test_an_old_answer_that_finishes_after_the_question_changed_is_not_saved(ask, monkeypatch):
    _, m = ask
    go, _ = _slow(monkeypatch, "old ", "end")
    app._set_pending_stream("ans", m.id)
    _leave_after_first_event(m.id)
    app.cell_save(m.id, "why not?")                     # edited, not asked again
    go.set()
    _wait(lambda: not app._ANSWERS)
    assert m.output == "" and not app._answer_pending("ans", m.id)
    _drain(app.stream_answer("ans", m.id))              # a page reconnecting doesn't ask it either
    assert m.output == ""


def test_a_question_asked_again_is_answered_even_if_the_old_answer_ends_first(ask, monkeypatch):
    _, m = ask
    go, _ = _slow(monkeypatch, "old ", "end")
    app._set_pending_stream("ans", m.id)
    _leave_after_first_event(m.id)
    app.STATE["backend"].update("ans", m.id, "why not?")
    app._set_pending_stream("ans", m.id)                # /cell/run, its page not connected yet
    go.set()
    _wait(lambda: not app._ANSWERS)
    assert m.output == "" and app._answer_pending("ans", m.id)
    monkeypatch.setattr(app, "stream_claude", lambda *a, **k: iter(["new answer"]))
    _drain(app.stream_answer("ans", m.id))
    assert m.output == "new answer"


def test_an_older_kernel_that_answers_with_the_active_runs_id_counts_as_busy(backend, monkeypatch):
    a = backend.add("runs", "import time\ntime.sleep(.3)\nprint('from A')", "code")
    b = backend.add("runs", "print('from B')", "code")
    app.cell_exec(a.id)
    run = app._pending_run_id("runs", a.id)
    monkeypatch.setitem(app.STATE, "pending_run", {})   # this page lost track of it
    backend.exec_start = lambda dialog, mid: run
    assert "still running" in app.to_xml(app.cell_exec(b.id))
    _drain(app.exec_stream("runs", a.id, run))
    assert a.output == "from A" and b.output == "" and app._pending_run_id("runs", b.id) is None


def test_code_sent_from_the_composer_while_a_cell_runs_runs_next(backend):
    app.send("import time\ntime.sleep(1)\nprint('from A')", "code")
    html = app.to_xml(app.send("print('from B')", "code"))
    a, b = backend.messages("runs")
    assert "Waiting to run" in html
    _wait(lambda: b.output == "from B")
    assert a.output == "from A"


# ---- Stop for an answer -------------------------------------------------------
def test_stopping_an_answer_keeps_what_arrived(ask, monkeypatch):
    _, m = ask
    go, _ = _slow(monkeypatch, "```python\nx = 1", " and the rest")
    app._set_pending_stream("ans", m.id)
    assert 'hx-post="/cell/stop"' in app.to_xml(app.Stream())
    _leave_after_first_event(m.id)
    app.cell_stop(m.id)
    go.set()
    _wait(lambda: not app._answer_pending("ans", m.id))
    assert m.output == "```python\nx = 1\n```\n\n_[stopped]_"


def test_stopping_before_the_first_word_keeps_the_earlier_answer(ask, monkeypatch):
    _, m = ask
    m.output = "earlier"
    app._set_pending_stream("ans", m.id)
    app.cell_stop(m.id)                                 # before its page connected
    assert not app._answer_pending("ans", m.id) and m.output == "earlier"


@pytest.mark.parametrize("cli", ["claude_cli", "codex_cli"])
def test_stop_ends_a_silent_cli_and_forgets_its_session(ask, monkeypatch, cli):
    """The model may think for minutes without a word: Stop can't wait for one."""
    import subprocess
    import sys
    from dandelion import claude_cli, codex_cli
    _, m = ask
    mod = {"claude_cli": claude_cli, "codex_cli": codex_cli}[cli]
    m.model = "claude-opus-high" if cli == "claude_cli" else "codex-default-high"
    procs = []

    def popen(*a, **k):
        procs.append(subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                      stdout=subprocess.PIPE, text=True))
        return procs[0]
    monkeypatch.setattr(mod, "_popen", popen)
    monkeypatch.setattr(claude_cli, "_build_cmd", lambda *a, **k: (claude_cli._Argv(["claude"]), "sid"))
    monkeypatch.setattr(codex_cli, "codex_bin", lambda: "codex")
    monkeypatch.setattr(app, "stream_claude", claude_cli.stream)
    monkeypatch.setattr(app, "stream_codex", codex_cli.stream)
    monkeypatch.setitem(mod.CLI_SESSIONS if cli == "claude_cli" else mod.CODEX_SESSIONS, "ans", {})
    app._set_pending_stream("ans", m.id)
    threading.Thread(target=lambda: _drain(app.stream_answer("ans", m.id)), daemon=True).start()
    _wait(lambda: procs)
    t = time.monotonic()
    app.cell_stop(m.id)
    _wait(lambda: not app._ANSWERS)
    assert time.monotonic() - t < 3 and procs[0].poll() is not None and m.output == ""
    assert "ans" not in (mod.CLI_SESSIONS if cli == "claude_cli" else mod.CODEX_SESSIONS)
