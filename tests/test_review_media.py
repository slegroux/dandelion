"""Sound, animations and live windows (December 2026 review). The browser half (a sound that
keeps playing) is checked by scripts/browser_walk.py."""
import base64
import re
import sys
import types

import pytest
from starlette.testclient import TestClient

from dandelion import app
from dandelion.blog import _sanitize
from dandelion.client import _InMemoryBackend
from server import kernel_server as ks

DATA = base64.b64encode(bytes(range(256)) * 40).decode()


@pytest.fixture
def cell(monkeypatch):
    b = _InMemoryBackend()
    b._dialogs.clear()
    m = b.add("d", "x", "code")
    monkeypatch.setitem(app.STATE, "backend", b)
    return m


def page_and_url(c):
    page = c.get("/open", params={"dialog": "d"}).text
    return page, re.search(r'src="(/cell/output[^"]+)"', page)[1].replace("&amp;", "&")


def test_a_sound_is_a_file_of_its_own_and_can_be_read_in_pieces(cell):
    cell.rich = [{"type": "audio/wav", "data": DATA}]
    c = TestClient(app.app, client=("127.0.0.1", 1))
    page, url = page_and_url(c)
    assert DATA[:200] not in page
    r = c.get(url)
    assert r.status_code == 200 and r.content == base64.b64decode(DATA)
    assert r.headers["content-type"] == "audio/wav" and "max-age" in r.headers["cache-control"]
    for want, a, z in (("bytes=0-1", 0, 2), ("bytes=10-", 10, None), ("bytes=-5", -5, None)):
        r = c.get(url, headers={"Range": want})
        assert r.status_code == 206 and r.content == base64.b64decode(DATA)[a:z]
    assert c.get(url, headers={"Range": "bytes=10240-"}).status_code == 416
    # the cell ran again: never the old sound from the browser's cache
    cell.rich = [{"type": "audio/wav", "data": DATA[:40]}]
    assert c.get(url).headers["cache-control"] == "no-store"
    assert page_and_url(c)[1] != url


def test_only_media_and_scripted_pages_are_served(cell):
    cell.rich = [{"type": "text/html", "data": "<b>x</b>"}, {"type": "audio/wav", "data": "A"}]
    c = TestClient(app.app, client=("127.0.0.1", 1))
    for n in (0, 1, 2, -1):
        assert c.get("/cell/output", params={"dialog": "d", "id": cell.id, "n": n}).status_code == 404
    assert c.get("/cell/output", params={"dialog": "d", "id": "nope"}).status_code == 404


def test_a_page_with_scripts_runs_closed_off(cell):
    cell.rich = [{"type": "text/html", "data": "<p>hi</p><script>evil()</script>"}]
    c = TestClient(app.app, client=("127.0.0.1", 1))
    page, url = page_and_url(c)
    assert "evil()" not in page and 'sandbox="allow-scripts"' in page
    csp = c.get(url).headers["content-security-policy"]
    assert "sandbox allow-scripts;" in csp and "default-src 'none'" in csp


def test_media_written_into_html_shows_and_nothing_else_does():
    gif = '<img src="data:image/gif;base64,R0lGOD==">'
    assert _sanitize(gif) == gif
    video = _sanitize('<video controls><source type="video/mp4" src="data:video/mp4;base64,AAAA"></video>')
    assert "data:video/mp4;base64,AAAA" in video and "<source" in video
    for bad in ('<a href="data:text/html;base64,AAAA">x</a>', '<img src="data:text/html;base64,AAAA">',
                '<a href="data:image/png;base64,AAAA">x</a>', '<img src=" DATA:text/html,x">',
                '<audio src="/new"></audio>', '<video src="javascript:x()"></video>'):
        assert "src=" not in _sanitize(bad) and "href=" not in _sanitize(bad), bad
    assert "onerror" not in _sanitize('<video onerror="x()" src="data:video/mp4;base64,AAAA">')


@pytest.mark.parametrize("ffmpeg", [True, False])
def test_an_animation_shows_as_a_video_or_a_gif(ffmpeg, monkeypatch):
    pytest.importorskip("matplotlib").use("Agg")
    from matplotlib import animation
    if ffmpeg and not animation.writers.is_available("ffmpeg"):
        pytest.skip("no ffmpeg here")
    monkeypatch.setattr(animation.writers, "is_available", lambda name: ffmpeg)
    text, rich = ks.run_code("anim", "import matplotlib.pyplot as plt\n"
                             "from matplotlib.animation import FuncAnimation\n"
                             "fig, ax = plt.subplots(figsize=(1, 1)); l, = ax.plot([0, 1])\n"
                             "FuncAnimation(fig, lambda i: l.set_ydata([i, 1]), frames=3)")
    assert [r["type"] for r in rich] == ["video/mp4" if ffmpeg else "image/gif"], text
    assert base64.b64decode(rich[0]["data"])[:3] == (b"\0\0\0" if ffmpeg else b"GIF")


class Window:
    def __init__(self, closed, name):
        self.closed, self.name = closed, name

    def stop(self):
        self.closed.append(self.name)


def test_a_restart_closes_the_windows_its_dialog_opened(monkeypatch):
    closed, nb = [], types.ModuleType("kiln.notebook")
    nb._windows = []
    nb.open = lambda name: nb._windows.append(Window(closed, name))
    monkeypatch.setitem(sys.modules, "kiln.notebook", nb)
    code = "import sys; sys.modules['kiln.notebook'].open({!r})"
    ks.run_code("win/a", code.format("a1"))
    ks.run_code("win/b", code.format("b1"))
    ks.run_code("win/a", code.format("a2") + "; 1/0")        # a cell that then fails
    ks.run_code("win/a", "1 + 1")
    ks.reset_kernel("win/a")
    for _ in range(200):
        if len(closed) == 2:
            break
        ks.time.sleep(0.01)
    assert sorted(closed) == ["a1", "a2"]
    ks.reset_kernel("win/b")
