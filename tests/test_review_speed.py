"""Page size and repeat loads (December 2026 review)."""
import os

from starlette.testclient import TestClient

from dandelion import app, targets
from dandelion.client import _InMemoryBackend


def test_the_page_does_not_repeat_every_dialog_in_every_cell(monkeypatch):
    b = _InMemoryBackend()
    b._dialogs.clear()
    for i in range(100):
        b.add(f"dialog-{i:03}", "x", "note")
    cells = [b.add("dialog-000", "x", "note") for _ in range(20)]
    monkeypatch.setitem(app.STATE, "backend", b)
    c = TestClient(app.app)
    page = c.get("/open", params={"dialog": "dialog-000"}).text
    assert page.count("dialog-050") < 20
    menu = c.get("/cell/copy-menu", params={"id": cells[0].id}).text
    assert menu.count('hx-post="/cell/copy"') == 99 and "dialog-000" not in menu


def test_an_unchanged_asset_is_not_sent_twice():
    c = TestClient(app.app)
    for url in ("/vendor/htmx.min.js", "/static/js/drafts.js"):
        r = c.get(url)
        again = c.get(url, headers={"If-None-Match": r.headers["etag"]})
        assert r.status_code == 200 and again.status_code == 304 and not again.content
    assert c.get("/static/../app.py").status_code == 404


def test_an_edited_config_is_read_again(tmp_path):
    p = tmp_path / "t.yaml"
    p.write_text("models: [{id: a, label: A}]\n")
    targets.list_models(p)[0]["label"] = "changed by a caller"
    assert targets.list_models(p)[0]["label"] == "A"
    p.write_text("models: [{id: b, label: B}]\n")
    os.utime(p, ns=(1, 1))
    assert targets.list_models(p)[0]["id"] == "b"
