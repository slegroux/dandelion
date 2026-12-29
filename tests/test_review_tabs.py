"""Two tabs, renamed and deleted dialogs, and text being typed (December 2026 review).
The browser half (drafts.js) is checked by scripts/browser_walk.py."""
import time

import pytest
from starlette.testclient import TestClient

from dandelion import app
from dandelion.client import _InMemoryBackend


@pytest.fixture
def ui(monkeypatch):
    b = _InMemoryBackend()
    b._dialogs.clear()
    for d in ("a", "b"):
        b.add(d, f"note in {d}", "note")
    monkeypatch.setitem(app.STATE, "backend", b)
    monkeypatch.setitem(app.STATE, "dialog", "a")
    monkeypatch.setattr(app, "PAPERS", {})
    monkeypatch.setitem(app.STATE, "warning", None)
    monkeypatch.setattr(app, "_MOVED", {})
    c = TestClient(app.app)
    c.get("/open", params={"dialog": "a"})
    c.get("/open", params={"dialog": "b"})              # the tab opened last
    return b, c


def _from(dialog):
    from urllib.parse import quote
    return {"HX-Request": "true", "HX-Current-URL": f"http://testserver/open?dialog={quote(dialog)}"}


def test_a_request_acts_on_the_dialog_of_its_own_tab(ui):
    b, c = ui
    c.post("/send", data={"content": "typed in a", "msg_type": "note"}, headers=_from("a"))
    assert [m.content for m in b.messages("a")] == ["note in a", "typed in a"]
    assert len(b.messages("b")) == 1
    r = c.get("/export/md", headers={"Referer": "http://testserver/open?dialog=a"})
    assert "note in a" in r.text                             # a plain link says so too
    r = c.get("/export/md", headers={"Referer": "http://elsewhere/open?dialog=a"})
    assert "note in b" in r.text


def test_a_tab_follows_its_dialog_through_renames(ui):
    b, c = ui
    c.post("/rename", data={"old": "a", "new": "x/a1"}, headers=_from("b"))
    c.post("/dialog/rename-to", data={"old": "x/a1", "new": "x/a2"}, headers=_from("b"))
    c.post("/send", data={"content": "more", "msg_type": "note"}, headers=_from("a"))
    assert len(b.messages("x/a2")) == 2 and "a" not in b.list_dialogs()
    assert 'data-dialog="x/a2"' in c.get("/open", params={"dialog": "a"}).text
    assert "a" not in b.list_dialogs()


def test_a_deleted_dialog_does_not_come_back(ui):
    b, c = ui
    c.post("/dialog/delete", data={"dialog": "a"}, headers=_from("b"))
    r = c.post("/send", data={"content": "lost?", "msg_type": "note"}, headers=_from("a"))
    assert r.status_code == 409 and "deleted" in r.text
    assert "was deleted" in c.get("/open", params={"dialog": "a"}).text
    assert b.list_dialogs() == ["b"]
    b.add("a", "a new one", "note")                          # the name is free again
    assert c.post("/send", data={"content": "y", "msg_type": "note"},
                  headers=_from("a")).status_code == 200


def test_saving_a_cell_that_is_gone_says_so(ui):
    b, c = ui
    for route in ("/cell/save", "/cell/run"):
        r = c.post(route, data={"id": "_gone", "content": "my text"}, headers=_from("a"))
        assert r.status_code == 409 and "not saved" in r.text


@pytest.mark.parametrize("route, extra", [("/cell/type", {"msg_type": "note"}), ("/cell/export", {}),
                                          ("/cell/fade", {}), ("/cell/copy", {"target": "b"})])
def test_an_action_on_a_cell_takes_the_text_typed_in_it(ui, route, extra):
    b, c = ui
    m = b.add("a", "old = 1", "code")
    c.post(route, data={"id": m.id, "draft": "new = 2", **extra}, headers=_from("a"))
    assert "new = 2" in next(x for x in b.messages("a") if x.id == m.id).content
    if route == "/cell/copy":
        assert b.messages("b")[-1].content == "new = 2"


def test_a_clashing_rename_is_a_passing_message(ui):
    b, c = ui
    r = c.post("/rename", data={"old": "a", "new": "b"}, headers=_from("a"))
    assert "Not renamed" in r.text and not app.STATE["warning"]
    assert set(b.list_dialogs()) == {"a", "b"}


def test_the_paper_goes_with_its_dialog(ui):
    b, c = ui
    app._record_paper_source("a", {"source": "http://x/p.pdf", "name": "p"})
    app._set_paper({"name": "p", "status": "ready", "md": "", "dialog": "a"})
    c.post("/rename", data={"old": "a", "new": "a2"}, headers=_from("a"))
    assert app._paper_source_for("a2")["name"] == "p" and not app._paper_source_for("a")
    assert app._paper()["dialog"] == "a2"
    c.post("/dialog/delete", data={"dialog": "a2"}, headers=_from("a2"))
    assert not app._paper_source_for("a2") and not app.PAPERS


def test_a_slow_paper_does_not_replace_the_one_opened_after_it(ui, monkeypatch):
    import threading
    gate = threading.Event()

    def convert(path):
        if path == "slow":
            gate.wait(5)
        return path, "test"
    monkeypatch.setattr(app.paperlib, "convert", convert)
    app._convert_paper_async("slow")
    app._convert_paper_async("fast")
    gate.set()
    end = time.monotonic() + 5
    while (app._paper().get("status") != "ready") and time.monotonic() < end:
        time.sleep(0.01)
    time.sleep(0.05)
    assert app._paper()["md"] == "fast"


def test_deleting_a_dialog_clears_its_variables(ui):
    b, c = ui
    reset = []
    b.reset = reset.append
    c.post("/dialog/delete", data={"dialog": "a"}, headers=_from("b"))
    end = time.monotonic() + 5
    while not reset and time.monotonic() < end:
        time.sleep(0.01)
    assert reset == ["a"]


def test_the_ai_tools_do_not_create_dialogs(ui, monkeypatch):
    b, _ = ui
    monkeypatch.setattr(app, "_mcp_guard", lambda *a: None)
    assert app.internal_cells("nope").status_code == 404
    assert app.internal_cell_insert("nope", "x").status_code == 404
    assert "nope" not in b.list_dialogs()


def test_a_failed_quiz_adds_no_cells(ui, monkeypatch):
    b, c = ui
    monkeypatch.setattr(app, "call_claude", lambda *a, **k: "[Claude (Max plan) error: not signed in]")
    r = c.get("/recall", headers={"Referer": "http://testserver/open?dialog=a"})
    assert "not signed in" in r.text and len(b.messages("a")) == 1


def test_streams_are_ordered_by_when_they_started(ui, monkeypatch):
    b, c = ui
    ids = [b.add("a", "x", "code").id for _ in range(3)]
    monkeypatch.setitem(app.STATE, "pending_run", {("a", i): f"r{i}" for i in reversed(ids)})
    html = c.get("/open", params={"dialog": "a"}).text
    import re
    assert re.findall(r'data-seq="(\d)"', html) == ["2", "1", "0"]


def test_a_page_from_before_a_switch_or_a_restart_makes_no_dialog(ui, monkeypatch):
    """A local-only dialog's name and text would otherwise land in the shared store."""
    b, c = ui
    c.post("/rename", data={"old": "a", "new": "a2"}, headers=_from("b"))
    monkeypatch.setattr(app, "_MOVED", {})                   # a restart forgets the rename
    r = c.post("/send", data={"content": "x", "msg_type": "note"}, headers=_from("a"))
    assert r.status_code == 409 and "not saved" in r.text
    assert "is not among the dialogs" in c.get("/open", params={"dialog": "a"}).text
    assert set(b.list_dialogs()) == {"a2", "b"}

    c.get("/open", params={"dialog": "a2"})
    other = _InMemoryBackend()                               # an empty target
    monkeypatch.setattr(app, "connect", lambda t: (other, None))
    monkeypatch.setattr(app, "SESSIONS", {**app.SESSIONS, "tab2": {"dialog": "a2"}})
    monkeypatch.setitem(app.STATE, "target_name", app.STATE["target_name"])
    c.post("/switch", data={"target": "kernel"}, headers=_from("a2"))
    c.get("/", headers={"Cookie": "sk_sid=tab2"})
    c.get("/open", params={"dialog": "a2"})
    assert c.post("/send", data={"content": "secret", "msg_type": "note"},
                  headers=_from("a2")).status_code == 409
    assert other.list_dialogs() == ["demo/welcome"]


def test_a_local_only_dialogs_name_stays_out_of_the_paper_list(ui, monkeypatch):
    b, c = ui                                                # DANDELION_DATA is a folder that may sync
    app._record_paper_source("a", {"source": "https://x.org/p.pdf"})
    assert "a" in app._load_paper_sources()
    monkeypatch.setattr(b, "is_private", lambda d: d.startswith("secret/"))
    c.post("/rename", data={"old": "a", "new": "secret/a"}, headers=_from("b"))
    app._record_paper_source("secret/a", {"source": "https://x.org/p.pdf"})
    assert app._load_paper_sources() == {}


def test_a_typed_answer_goes_with_split_and_copy(ui):
    b, c = ui
    m = b.add("a", "why?", "prompt")
    c.post("/cell/split", data={"id": m.id, "answer": "```python\nmine = 1\n```"}, headers=_from("a"))
    assert b.messages("a")[-1].content == "mine = 1" and "mine" in m.output
    c.post("/cell/copy", data={"id": m.id, "target": "b", "answer": "mine too"}, headers=_from("a"))
    assert b.messages("b")[-1].output == "mine too"
    r = c.post("/cell/answer/save", data={"id": "_gone", "output": "text"}, headers=_from("a"))
    assert r.status_code == 409


def test_the_edited_by_ai_badge_follows_the_answer_not_the_name(ui):
    b, c = ui
    m = b.add("a", "why?", "prompt")
    b.update_output("a", m.id, "by the AI")
    app._AI_EDITED[m.id] = "by the AI"
    c.post("/rename", data={"old": "a", "new": "a9"}, headers=_from("a"))
    assert "edited by AI" in c.get("/open", params={"dialog": "a9"}).text
    c.post("/cell/copy", data={"id": m.id, "target": "b", "answer": "mine"}, headers=_from("a9"))
    assert "edited by AI" not in c.get("/open", params={"dialog": "a9"}).text


def test_a_paper_stays_beside_the_dialog_it_was_opened_in(ui, monkeypatch):
    b, c = ui
    app._set_paper({"name": "p", "status": "ready", "md": "# T\n\nbody of p"}, "a")
    assert "body of p" in c.get("/paper/status", headers=_from("a")).text
    assert "body of p" not in c.get("/paper/status", headers=_from("b")).text
    c.post("/paper/step", headers=_from("b"))                # nothing open here: nothing added
    assert set(b.list_dialogs()) == {"a", "b"}
    c.post("/paper/step", headers=_from("a"))                # goes on to the dialog it makes
    assert "body of p" in c.get("/paper/status", headers=_from("paper/t")).text
    app._set_paper({"name": "q", "status": "ready", "md": "body of q"}, "b")
    c.get("/paper/close", headers={"Referer": "http://testserver/open?dialog=a"})
    assert not app._paper("a") and app._paper("b")["name"] == "q" and app._paper("paper/t")
    monkeypatch.setitem(app.STATE, "target_name", "another")
    assert not app._paper("b")                               # same name, another target


def test_a_deleted_dialog_can_be_undone(ui, monkeypatch):
    import json
    import re
    b, c = ui
    monkeypatch.setattr(app, "_DELETED", [])
    b.add("c", "note in c", "note")
    app._record_paper_source("a", {"source": "http://x/p.pdf", "name": "p"})
    job = {"name": "p", "status": "converting", "source": "s"}
    app._set_paper(job, "a")

    def undo(page):
        return {"id": re.search(r'name="id" value="(\d+)"|value="(\d+)" name="id"', page)[0]
                .split('value="')[1].split('"')[0]}
    r = c.post("/dialog/delete-bulk", data={"names": json.dumps(["a", "b"])}, headers=_from("a"))
    assert "Deleted 2 dialogs" in r.text and b.list_dialogs() == ["c"]
    app._finish_paper(job, {"name": "p", "status": "ready", "md": "done", "source": "s"})
    r = c.post("/dialog/undelete", data=undo(r.text), headers=_from("c"))
    assert b.list_dialogs() == ["a", "b", "c"] and b.messages("a")[0].content == "note in a"
    assert 'data-dialog="a"' in r.text and "undo-notice" not in r.text
    assert app._paper("a")["md"] == "done" and app._paper_source_for("a")["name"] == "p"
    assert c.post("/send", data={"content": "y", "msg_type": "note"},
                  headers=_from("a")).status_code == 200     # its tab works again
    r = c.post("/dialog/delete", data={"dialog": "b"}, headers=_from("a"))
    b.add("b", "another b", "note")                          # the name was used again
    c.post("/dialog/undelete", data=undo(r.text), headers=_from("a"))
    assert b.messages("b")[0].content == "another b"
    assert b.messages("b (restored)")[0].content == "note in b"
    r = c.post("/dialog/delete", data={"dialog": "c"}, headers=_from("a"))
    r = c.post("/dialog/undelete/dismiss", data=undo(r.text), headers=_from("a"))
    assert "undo-notice" not in r.text and "c" not in b.list_dialogs()
    c.post("/dialog/delete", data={"dialog": "b"}, headers=_from("a"))
    monkeypatch.setattr(app, "UNDELETE_SECS", 0)
    assert "undo-notice" not in c.get("/open", params={"dialog": "a"}).text


def test_undoing_a_local_only_dialog_never_shares_it(monkeypatch, tmp_path):
    from dandelion import client
    b = _InMemoryBackend("undo-test")
    b.add("open", "x", "note")
    b.add("secret", "private words", "note")
    b.set_private("secret", True)
    b.delete_dialog("secret")
    b.messages("secret")                                     # an empty one took the name
    seen = []
    write = client._write_dir
    monkeypatch.setattr(client, "_write_dir",
                        lambda key, local, part: (seen.append((local, set(part))), write(key, local, part)))
    assert b.restore_dialog("secret") == "secret" and b.is_private("secret")
    assert all(local or "secret" not in names for local, names in seen) and seen
    again = _InMemoryBackend("undo-test")                    # and it is on disk
    assert again.messages("secret")[0].content == "private words" and again.is_private("secret")
    assert b.restore_dialog("secret") is None
