"""Walk Dandelion's main flows in a real browser, pressing the buttons.

    uv run --with playwright --with matplotlib --with pandas --with jedi \\
        python scripts/browser_walk.py [--show]

It starts its own kernel and UI on free ports, with their data in a temporary folder and
a stand-in `claude` command, so it touches no notebook of yours and makes no AI call.
Prints one line per step; exits 1 if a step failed. CI runs it (.github/workflows/ci.yml).
Needs a Chromium: `uvx playwright install chromium`.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.request
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parent.parent

# Answers like `claude -p --output-format stream-json`: the question back, in pieces.
FAKE_CLAUDE = r'''#!{python}
import json, sys, time
if "auth" in sys.argv:
    print(json.dumps({{"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "max"}})); sys.exit()
q = sys.stdin.read() if "--input-format" in sys.argv else sys.argv[-1]
out = lambda **k: print(json.dumps(k), flush=True)
if '"control_request"' in q:                    # which models the account has
    e = ["low", "medium", "high", "xhigh", "max"]
    m = lambda v, n: dict(value=v, displayName=n, supportedEffortLevels=e)
    out(type="control_response", response=dict(subtype="success", request_id="models", response=dict(
        account=dict(subscriptionType="max", apiProvider="firstParty"),
        models=[m("default", "Default"), m("opus", "Opus 9.1"), m("haiku", "Haiku 9"),
                m("claude-opus-8-2", "Opus 8.2")])))
    sys.exit()
if "FAIL" in q:
    print("not signed in", file=sys.stderr); sys.exit(1)
def rewrite():                                  # edits the first answer with the real cell tools
    import os, re, subprocess
    c = json.load(open(sys.argv[sys.argv.index("--mcp-config") + 1]))["mcpServers"]["cells"]
    p = subprocess.Popen([c["command"], *c["args"]], env={{**os.environ, **c["env"]}}, text=True,
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    def call(i, method, **params):
        p.stdin.write(json.dumps(dict(jsonrpc="2.0", id=i, method=method, params=params)) + "\n")
        p.stdin.flush()
        return p.stdout.readline()
    call(1, "initialize", protocolVersion="2024-11-05", capabilities={{}}, clientInfo={{}})
    cell = re.search(r"id=(_\w+)  type=prompt", call(2, "tools/call", name="list_cells", arguments={{}}))[1]
    call(3, "tools/call", name="update_cell",
         arguments=dict(cell_id=cell, field="output", content="rewritten by the AI"))
    p.stdin.close(); p.wait(5)
if "REWRITE" in q:
    rewrite()
text = "You asked something. **Answer** with code:\n\n```python\nanswer = 42\n```\n"
if "stream-json" in sys.argv:
    out(type="stream_event", event={{"type": "content_block_start", "content_block": {{"type": "text"}}}})
    for w in text.split(" "):
        out(type="stream_event", event={{"type": "content_block_delta", "delta": {{"type": "text_delta", "text": w + " "}}}})
        time.sleep(0.15)
out(type="result", session_id="fake", is_error=False, result=text, total_cost_usd=0.01, usage={{}})
'''


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Servers:
    def __init__(self, tmp: Path):
        self.kport, self.port = free_port(), free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        (tmp / "bin").mkdir()
        fake = tmp / "bin" / "claude"
        fake.write_text(FAKE_CLAUDE.format(python=sys.executable))
        fake.chmod(0o755)
        cfg = (ROOT / "targets.yaml").read_text().replace("localhost:5055", f"127.0.0.1:{self.kport}")
        cfg = re.sub(r"^default_model: \S+", "default_model: claude-opus-high", cfg, flags=re.M)
        (tmp / "targets.yaml").write_text(cfg)
        self.env = {k: v for k, v in os.environ.items() if not k.endswith("_API_KEY")} | {
            "HOME": str(tmp / "home"), "PATH": f"{tmp / 'bin'}{os.pathsep}{os.environ['PATH']}",
            "DANDELION_DATA": str(tmp / "data"), "DANDELION_PAPERS": str(tmp / "papers"),
            "DANDELION_SECRETS": str(tmp / "secrets.json"), "DANDELION_TOOLS": str(tmp / "tools.json"),
            "DANDELION_SETTINGS": str(tmp / "settings.json"),
            "DANDELION_CONFIG": str(tmp / "targets.yaml"), "DANDELION_TARGET": "kernel",
            "DANDELION_PORT": str(self.port), "DANDELION_NBDEV_SCAFFOLD": "0",
            "MPLCONFIGDIR": str(tmp / "mpl")}
        for d in ("home", "data", "papers"):
            (tmp / d).mkdir()
        (tmp / "data" / ".dandelion-store").touch()          # "yes, this empty folder is it"
        self.tmp = tmp
        self.procs = {}
        self.start("kernel", "server.kernel_server", "--port", str(self.kport))
        self.wait(f"http://127.0.0.1:{self.kport}/test_route")
        self.start("ui", "dandelion.cli", "serve")
        self.wait(f"{self.base}/")

    def start(self, name: str, *args: str) -> None:
        log = open(self.tmp / f"{name}.log", "ab")
        self.procs[name] = subprocess.Popen([sys.executable, "-m", *args], cwd=ROOT, env=self.env,
                                            stdout=log, stderr=log)

    def wait(self, url: str) -> None:
        end = time.monotonic() + 60
        while time.monotonic() < end:
            try:
                urllib.request.urlopen(url, timeout=2).read()
                return
            except OSError:
                time.sleep(0.2)
        raise SystemExit(f"{url} did not come up:\n" + "\n".join(
            p.read_text()[-2000:] for p in self.tmp.glob("*.log")))

    def stop(self, *names: str) -> None:
        for n in names or list(self.procs):
            p = self.procs.pop(n)
            p.terminate()
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()


STEPS = []


def step(f):
    STEPS.append(f)
    return f


# ---- helpers ------------------------------------------------------------------
def dialog_of(pg) -> str:
    return pg.locator("#stream").get_attribute("data-dialog")


def new_dialog(pg, w) -> str:
    pg.goto(f"{w.base}/new")
    return dialog_of(pg)


def send(pg, text: str, mode: str) -> None:
    pg.locator(f"#modeChips .mode[data-val={mode}]").click()
    n = pg.locator("#stream .row").count()
    if mode == "code":
        pg.locator(".composer .CodeMirror").click()
        pg.evaluate("t => window.composerCM.setValue(t)", text)
    else:
        pg.locator("#composerInput").fill(text)
    pg.keyboard.press("Shift+Enter")
    expect(pg.locator("#stream .row:not(#pending-spinner)")).to_have_count(n + 1)


def cell(pg, n: int):
    """The n-th cell (from 0; -1 = last), by its id, so it survives re-renders."""
    rows = pg.locator("#stream .row")
    n = rows.count() + n if n < 0 else n
    return pg.locator("#" + rows.nth(n).get_attribute("id"))


def more(row):
    """Opens the cell's ⋯ menu."""
    row.hover()
    row.locator("summary[title='More actions']").click()
    return row.locator(".more-menu")


def press(row, name: str) -> None:
    row.hover()
    b = row.locator(".cell-actions").get_by_role("button", name=name, exact=True)
    if not b.count():                                        # hidden until the menu opens
        b = more(row).get_by_role("button", name=name, exact=True)
    b.first.click()


# ---- steps --------------------------------------------------------------------
@step
def code_runs_and_shows_output(pg, w):
    new_dialog(pg, w)
    send(pg, "x = 6\nprint('hello')\nx * 7", "code")
    expect(cell(pg, 0).locator(".out")).to_have_text(re.compile(r"hello\s+42"))
    send(pg, "x + 1", "code")                                # the variables stay
    expect(cell(pg, 1).locator(".out")).to_have_text("7")
    send(pg, "1/0", "code")
    expect(cell(pg, 2).locator(".out")).to_contain_text("ZeroDivisionError")
    expect(cell(pg, 2).locator(".out")).to_contain_text("This cell, line 1")


@step
def a_plot_and_a_table_show(pg, w):
    new_dialog(pg, w)
    send(pg, "import matplotlib.pyplot as plt\nplt.plot([1, 3, 2]);", "code")
    expect(cell(pg, 0).locator("img.cell-img")).to_be_visible(timeout=30000)
    send(pg, "import pandas as pd\npd.DataFrame({'a': [1, 2]})", "code")
    expect(cell(pg, 1).locator(".cell-html table")).to_be_visible(timeout=30000)


@step
def a_sound_keeps_playing_while_cells_run(pg, w):
    new_dialog(pg, w)
    tone = "import numpy as np\nfrom dandelion.audio import play\nplay(0.1 * np.sin(np.arange(44100 * 60) / 20), 44100)"
    send(pg, tone, "code")
    player = cell(pg, 0).locator("audio.cell-audio")
    expect(player).to_be_visible(timeout=30000)
    pg.evaluate("window.__p = document.querySelector('audio.cell-audio'); window.__stops = 0;"
                "__p.muted = true; __p.addEventListener('pause', () => window.__stops++); __p.play()")
    pg.wait_for_function("window.__p.currentTime > 0.3")
    send(pg, "1 + 1", "code")
    expect(cell(pg, 1).locator(".out")).to_have_text("2")
    before = pg.evaluate("window.__p.currentTime")
    pg.wait_for_function("t => window.__p.currentTime > t + 0.3", arg=before)
    assert pg.evaluate("document.contains(window.__p) && !window.__p.paused && !window.__stops")
    assert pg.locator("audio").count() == 1
    press(cell(pg, 0), "Run")                                # its own cell runs again: it stops
    pg.wait_for_function("window.__p.paused && !document.contains(window.__p)")
    expect(player).to_be_visible(timeout=30000)


@step
def animations_show(pg, w):
    new_dialog(pg, w)
    anim = ("import matplotlib.pyplot as plt\nfrom matplotlib.animation import FuncAnimation\n"
            "fig, ax = plt.subplots(figsize=(3, 2)); l, = ax.plot([0, 1])\n"
            "a = FuncAnimation(fig, lambda i: l.set_ydata([i / 9, 1]), frames=5)\n")
    send(pg, anim + "a", "code")
    expect(cell(pg, 0).locator("video.cell-img, img.cell-img")).to_be_visible(timeout=60000)
    send(pg, anim + "class H:\n    def _repr_html_(self): return a.to_jshtml()\nh = H(); h", "code")
    frame = cell(pg, 1).frame_locator("iframe.cell-frame")
    expect(frame.locator("img")).to_be_visible(timeout=60000)
    frame.get_by_title("Pause").click()
    a = frame.locator("img").get_attribute("src")
    frame.get_by_title("Next frame").click()
    assert frame.locator("img").get_attribute("src") != a
    assert cell(pg, 1).locator("iframe").bounding_box()["height"] > 200


@step
def output_streams_and_stop_stops(pg, w):
    new_dialog(pg, w)
    send(pg, "import time\nfor i in range(1000):\n    print('tick', i, flush=True)\n    time.sleep(0.1)", "code")
    live = cell(pg, 0).locator(".exec-live")
    expect(live.locator("pre.out")).to_contain_text("tick 3")
    live.get_by_role("button", name="Stop").click()
    expect(live).to_have_count(0)
    expect(cell(pg, 0).locator(".out")).to_contain_text("KeyboardInterrupt")


@step
def shell_lines_run_and_stop(pg, w):
    new_dialog(pg, w)
    send(pg, "files = !printf 'a\\nb\\n'\n!echo from the shell\nprint(files)", "code")
    expect(cell(pg, 0).locator(".out")).to_have_text(re.compile(r"^\s*from the shell\s+\['a', 'b'\]\s*$"))
    send(pg, "!echo started; sleep 60", "code")
    live = cell(pg, 1).locator(".exec-live")
    expect(live.locator("pre.out")).to_contain_text("started")
    live.get_by_role("button", name="Stop").click()
    expect(live).to_have_count(0)
    expect(cell(pg, 1).locator(".out")).to_contain_text("KeyboardInterrupt")


@step
def notes_render_and_esc_saves(pg, w):
    new_dialog(pg, w)
    send(pg, "# Title\n\nEuler: $e^{i\\pi}$", "note")
    expect(cell(pg, 0).locator("h1")).to_have_text("Title")
    expect(cell(pg, 0).locator(".katex").first).to_be_visible()
    cell(pg, 0).locator("h1").click()
    ta = cell(pg, 0).locator("textarea")
    expect(ta).to_be_focused()
    expect(pg.locator(".htmx-settling, .htmx-added")).to_have_count(0)   # its buttons work from here
    ta.press("End")
    ta.fill("# Changed")
    ta.press("Escape")
    expect(cell(pg, 0).locator("h1")).to_have_text("Changed")


@step
def the_ai_answers_and_its_code_becomes_a_cell(pg, w):
    new_dialog(pg, w)
    send(pg, "Why?", "prompt")
    expect(cell(pg, 0).locator(".answer strong")).to_have_text("Answer")
    expect(cell(pg, 0).locator(".answer .streaming")).to_have_count(0)
    pg.reload()
    expect(cell(pg, 0).locator(".answer")).to_contain_text("answer = 42")      # it was saved
    press(cell(pg, 0), "Add code as cells")
    expect(pg.locator("#stream .row.code")).to_have_count(1)
    send(pg, "FAIL please", "prompt")
    expect(cell(pg, -1).locator(".answer")).to_contain_text("not signed in")


@step
def an_open_editor_survives_a_run_that_ends(pg, w):
    new_dialog(pg, w)
    send(pg, "first note", "note")
    send(pg, "y = 1", "code")
    send(pg, "import time; time.sleep(1.5); print('done')", "code")
    cell(pg, 0).locator(".clickedit").click()
    ta = cell(pg, 0).locator("textarea")
    ta.fill("typed while it runs")
    ta.press("ArrowLeft")
    expect(cell(pg, 2).locator(".exec-live")).to_have_count(0)                  # the page was swapped
    expect(cell(pg, 2).locator(".out")).to_have_text("done")
    expect(ta).to_have_value("typed while it runs")
    expect(ta).to_be_focused()
    pg.keyboard.type("N")                                    # the cursor is where it was
    expect(ta).to_have_value("typed while it runNs")
    press(cell(pg, 1), "Always include")
    expect(cell(pg, 1).locator(".cell-state")).to_have_text("always included")
    expect(ta).to_have_value("typed while it runNs")
    press(cell(pg, 0), "Save")
    expect(cell(pg, 0).locator(".note-view")).to_have_text("typed while it runNs")


@step
def an_open_code_editor_survives_too(pg, w):
    new_dialog(pg, w)
    send(pg, "a = 1", "code")
    send(pg, "b = 1", "code")
    cell(pg, 0).locator(".clickedit").click()
    expect(cell(pg, 0).locator(".CodeMirror-focused")).to_have_count(1)
    pg.keyboard.type(" + 41; print(a)")
    press(cell(pg, 1), "Always include")
    expect(cell(pg, 1).locator(".cell-state")).to_have_text("always included")
    expect(cell(pg, 0).locator(".CodeMirror")).to_have_count(1)
    expect(cell(pg, 0).locator(".CodeMirror-code")).to_contain_text("a = 1 + 41; print(a)")
    cell(pg, 0).locator(".CodeMirror").click()
    pg.keyboard.press("Shift+Enter")
    expect(cell(pg, 0).locator(".out")).to_have_text("42")
    # converting a cell takes what is typed in it
    cell(pg, 1).locator(".clickedit").click()
    expect(cell(pg, 1).locator(".CodeMirror-focused")).to_have_count(1)
    pg.keyboard.type("  # more")
    row = cell(pg, 1)
    more(row)
    row.locator(".type-menu").get_by_role("button", name="Note", exact=True).click()
    expect(cell(pg, 1).locator("textarea.cell-edit:not(.code-edit)")).to_have_value("b = 1  # more")


@step
def an_edited_answer_survives(pg, w):
    new_dialog(pg, w)
    send(pg, "Why?", "prompt")
    send(pg, "z = 1", "code")
    expect(cell(pg, 0).locator(".answer .clickedit")).to_have_count(1)
    cell(pg, 0).locator(".answer .clickedit").click()
    ta = cell(pg, 0).locator(".answer textarea")
    ta.fill("my own answer")
    press(cell(pg, 1), "Always include")
    expect(cell(pg, 1).locator(".cell-state")).to_have_text("always included")
    expect(ta).to_have_value("my own answer")
    ta.press("Escape")
    expect(cell(pg, 0).locator(".answer .bubble")).to_have_text("my own answer")
    cell(pg, 0).locator(".answer .clickedit").click()
    cell(pg, 0).locator(".answer textarea").fill("```python\nmine = 1\n```")
    press(cell(pg, 0), "Add code as cells")                      # works on what is typed
    expect(pg.locator("#stream .row")).to_have_count(3)
    expect(cell(pg, 1)).to_contain_text("mine = 1")


@step
def the_ai_rewrites_an_answer(pg, w):
    new_dialog(pg, w)
    send(pg, "Why?", "prompt")
    answer = cell(pg, 0).locator(".answer")
    expect(answer.locator(".clickedit")).to_have_count(1)
    answer.locator(".clickedit").click()                     # open, but nothing typed
    expect(answer.locator("textarea")).to_be_focused()
    send(pg, "REWRITE cell 1's answer", "prompt")
    expect(answer.locator(".bubble")).to_have_text("rewritten by the AI")
    expect(answer.locator(".ai-edited")).to_have_text("edited by AI")
    answer.locator(".clickedit").click()
    answer.locator("textarea").fill("my words")
    send(pg, "REWRITE it again", "prompt")
    expect(cell(pg, -1).locator(".answer .clickedit")).to_have_count(1)
    expect(answer.locator("textarea")).to_have_value("my words")     # typed text wins
    answer.get_by_role("button", name="Save").click()
    expect(answer.locator(".bubble")).to_have_text("my words")
    expect(answer.locator(".ai-edited")).to_have_count(0)


@step
def leaving_with_unsaved_text_asks_first(pg, w):
    new_dialog(pg, w)
    send(pg, "note", "note")
    cell(pg, 0).locator(".clickedit").click()
    cell(pg, 0).locator("textarea").press_sequentially(" more")
    asked = []
    pg.once("dialog", lambda d: (asked.append(d.type), d.dismiss()))
    pg.locator(".top-brand").click(no_wait_after=True)
    pg.wait_for_timeout(300)
    assert asked == ["beforeunload"], asked
    expect(cell(pg, 0).locator("textarea")).to_have_value("note more")
    press(cell(pg, 0), "Save")
    expect(cell(pg, 0).locator("textarea")).to_have_count(0)
    # an unsent message waits in the box
    name = dialog_of(pg)
    pg.locator("#modeChips .mode[data-val=prompt]").click()
    pg.locator("#composerInput").fill("half a question")
    new_dialog(pg, w)
    expect(pg.locator("#composerInput")).to_have_value("")
    pg.goto(f"{w.base}/open?dialog={name}")
    expect(pg.locator("#composerInput")).to_have_value("half a question")
    pg.locator("#composerInput").fill("")


@step
def a_long_run_does_not_freeze_the_page(pg, w):
    new_dialog(pg, w)
    send(pg, "aside", "note")
    send(pg, "import time\nfor i in range(400): time.sleep(0.05)", "code")
    for i in range(8):                                       # each re-render reconnects the stream
        press(cell(pg, 0), "Stop always including" if i % 2 else "Always include")
        expect(cell(pg, 0).locator(".cell-state")).to_have_text("" if i % 2 else "always included")
    assert pg.evaluate("() => window.__streams.length") == 1
    t = time.monotonic()
    pg.evaluate("() => fetch('/lease/status').then(r => r.text())")
    assert time.monotonic() - t < 2, "a request waited for the running cell"
    send(pg, "1", "code")                                    # one run at a time: it waits
    expect(cell(pg, 2)).to_contain_text("Waiting to run")
    cell(pg, 1).get_by_role("button", name="Stop").click()
    expect(pg.locator("#runNote")).to_contain_text("1 waiting cell not run")
    expect(pg.locator(".exec-live")).to_have_count(0)


@step
def cells_wait_their_turn_and_run_all_can_be_stopped(pg, w):
    new_dialog(pg, w)
    send(pg, "import time; time.sleep(1.5); print('fir' + 'st')", "code")
    send(pg, "print('sec' + 'ond')", "code")
    send(pg, "print('thi' + 'rd')", "code")
    cell(pg, 1).get_by_role("button", name="Don't run").click()
    expect(cell(pg, 2).locator(".out")).to_have_text("third")
    expect(cell(pg, 0).locator(".out")).to_have_text("first")
    expect(cell(pg, 1).locator(".out")).to_have_count(0)
    run_all = pg.get_by_role("button", name="Run all")
    run_all.click()
    expect(pg.locator("#runBar")).to_contain_text("Running cell 1 of 3")
    expect(cell(pg, 1).locator(".out")).to_have_text("second")
    expect(pg.locator("#runBar")).to_have_count(0)
    run_all.click()                                          # and again, stopped on the way
    pg.locator("#runBar").get_by_role("button", name="Stop").click()
    expect(pg.locator(".exec-live")).to_have_count(0)
    expect(cell(pg, 0).locator(".out")).to_contain_text("KeyboardInterrupt")
    send(pg, "1/0", "code")
    expect(cell(pg, 3).locator(".out")).to_contain_text("ZeroDivisionError")
    expect(pg.locator(".exec-live")).to_have_count(0)
    send(pg, "print('nev' + 'er')", "code")
    expect(cell(pg, 4).locator(".out")).to_have_text("never")
    pg.wait_for_timeout(300)
    run_all.click()
    expect(pg.locator("#runNote")).to_have_text("Stopped at cell 4. 1 waiting cell not run.")


@step
def a_run_is_saved_with_the_page_closed(pg, w):
    other = pg.context.new_page()
    new_dialog(other, w)
    send(other, "import time; time.sleep(1); print('ke' + 'pt')", "code")
    url = other.url
    other.close()
    end = time.monotonic() + 8
    while not any('"output": "kept"' in f.read_text() for f in (w.tmp / "data").rglob("*.json")):
        assert time.monotonic() < end, "the result was not saved"
        time.sleep(0.2)
    pg.goto(url)
    expect(cell(pg, 0).locator(".out")).to_have_text("kept")


@step
def an_answer_can_be_stopped(pg, w):
    new_dialog(pg, w)
    send(pg, "Explain", "prompt")
    answer = cell(pg, 0)
    expect(answer.locator(".bubble")).to_contain_text("asked")
    answer.get_by_role("button", name="Stop").click()
    expect(answer.locator(".answer")).to_contain_text("[stopped]")
    expect(answer.locator(".answer")).not_to_contain_text("42")
    expect(answer.get_by_role("button", name="Stop")).to_have_count(0)


@step
def each_tab_acts_on_its_own_dialog(pg, w):
    a = new_dialog(pg, w)
    send(pg, "in a", "note")
    other = pg.context.new_page()
    b = new_dialog(other, w)
    assert a != b
    send(other, "in b", "note")
    send(pg, "a again", "note")
    assert dialog_of(pg) == a
    pg.reload()
    assert dialog_of(pg) == a and pg.locator("#stream .row").count() == 2
    other.reload()
    assert dialog_of(other) == b and other.locator("#stream .row").count() == 1
    # renamed in one tab, still written to from the other
    title = other.locator(".title-edit")
    title.click()
    title.blur()                                             # unchanged: nothing happens
    title.fill("walk/renamed")
    title.press("Enter")
    expect(other.locator("#stream")).to_have_attribute("data-dialog", "walk/renamed")
    other.close()


@step
def reloading_a_new_dialog_does_not_make_another(pg, w):
    new_dialog(pg, w)
    n = pg.locator(".tree-root .conv-row").count()
    pg.reload()
    pg.reload()
    assert pg.locator(".tree-root .conv-row").count() == n


@step
def copy_menu_insert_delete_undo(pg, w):
    target = new_dialog(pg, w)
    send(pg, "target", "note")
    new_dialog(pg, w)
    send(pg, "copy me", "note")
    row = cell(pg, 0)
    row.hover()
    more(row).locator("summary[title^='Copy this cell']").click()
    row.locator(".copy-menu").get_by_role("button", name=target, exact=True).click()
    expect(pg.locator("#flash")).to_contain_text("Copied")
    cell(pg, 0).locator(".who .tag").click()                 # select it, then the shortcuts
    pg.keyboard.press("b")
    expect(pg.locator("#stream .row")).to_have_count(2)
    pg.keyboard.press("Escape")
    cell(pg, 0).locator(".who .tag").click()
    pg.keyboard.press("d")
    pg.keyboard.press("d")
    expect(pg.locator("#stream .row")).to_have_count(1)
    pg.keyboard.press("z")
    expect(pg.locator("#stream .row")).to_have_count(2)
    expect(cell(pg, 0)).to_contain_text("copy me")
    pg.goto(f"{w.base}/open?dialog={target}")
    expect(cell(pg, 1)).to_contain_text("copy me")


@step
def restart_clears_the_variables(pg, w):
    new_dialog(pg, w)
    send(pg, "q = 1", "code")
    pg.once("dialog", lambda d: d.accept())
    pg.locator("summary[title=More]").click()
    pg.locator("button[title^='Restart the kernel']").click()
    expect(pg.locator("#flash")).to_contain_text("restarted")
    send(pg, "'q' in globals()", "code")
    expect(cell(pg, 1).locator(".out")).to_have_text("False")
    pg.locator("button[title^='Run all']").click()
    expect(cell(pg, 1).locator(".out")).to_have_text("True")


@step
def exports_download(pg, w):
    new_dialog(pg, w)
    send(pg, "#| export\ndef f(): return 1", "code")
    title = pg.locator(".title-edit")
    title.fill("walk/学习 🚀")
    title.press("Enter")
    expect(pg.locator("#stream")).to_have_attribute("data-dialog", "walk/学习 🚀")
    for label, end in (("Jupyter notebook", ".ipynb"), ("Markdown", ".md"), ("Python package", ".zip")):
        pg.locator("summary[title='Export this dialog']").click()
        with pg.expect_download() as d:
            pg.locator(".export-menu").get_by_role("link", name=label).click()
        assert d.value.suggested_filename.endswith(end), d.value.suggested_filename
        assert Path(d.value.path()).stat().st_size > 20
        pg.reload()
    pg.locator("summary[title='Export this dialog']").click()
    pg.get_by_role("link", name="Recall / Quiz me").click()
    expect(pg.locator("#stream")).to_contain_text("Recall quiz")


@step
def settings_and_libraries(pg, w):
    new_dialog(pg, w)
    send(pg, "#| export walk:core\ndef g(): return 2", "code")
    pg.goto(f"{w.base}/settings")
    expect(pg.get_by_text("Claude subscription")).to_be_visible()
    labels = pg.locator("select[name=default_model] option").all_text_contents()
    assert "Claude · Haiku 9 high" in labels and not any("Fable" in t for t in labels), labels  # what the account has
    pg.locator("#default_model").select_option("claude-opus-medium")
    pg.get_by_role("button", name=re.compile("^Save")).first.click()
    expect(pg.locator(".saved").first).to_be_visible()
    w.stop("ui")                                    # the default outlives a restart
    w.start("ui", "dandelion.cli", "serve")
    w.wait(f"{w.base}/")
    pg.goto(f"{w.base}/settings")
    expect(pg.locator("#default_model")).to_have_value("claude-opus-medium")
    pg.goto(w.base)
    expect(pg.locator("#modelPicker select")).to_have_value("claude-opus-medium")
    pg.goto(f"{w.base}/settings")
    backups = pg.locator("#backups")
    backups.get_by_label("Backup folder").fill(str(w.tmp / "my backups"))
    backups.get_by_role("button", name="Back up now").click()
    expect(backups.locator(".saved")).to_contain_text("Backed up")
    expect(backups).to_contain_text("Last backup today")
    assert list((w.tmp / "my backups").glob("dandelion-backup-*.tar.gz"))
    expect(backups.locator(".saved")).to_be_in_viewport()      # the answer is where you pressed
    pg.goto(f"{w.base}/libraries")
    pg.locator("form[action='/library/add'] input[name=name]").fill("walk")
    pg.locator("form[action='/library/add'] input[name=path]").fill(str(w.tmp / "lib"))
    pg.locator("form[action='/library/add'] button").click()
    pg.locator("form[action='/library/build'] button").first.click()
    assert "def g()" in json.dumps(json.loads((w.tmp / "lib/nbs/core.ipynb").read_text()))


@step
def duplicate_and_delete_a_dialog(pg, w):
    name = new_dialog(pg, w)
    send(pg, "keep", "note")
    row = pg.locator(f".tree-root .conv-row[data-dialog='{name}']")
    row.hover()
    row.locator(".conv-actions summary, .conv-actions .conv-dots").first.click()
    row.locator("form[action='/dialog/duplicate'] button").click()
    expect(pg.locator("#stream")).to_have_attribute("data-dialog", f"{name} copy")
    row = pg.locator(f".tree-root .conv-row[data-dialog='{name} copy']")
    row.hover()
    row.locator(".conv-actions summary, .conv-actions .conv-dots").first.click()
    pg.on("dialog", lambda d: d.accept())
    row.locator(".conv-del").click()
    expect(pg.locator(f".tree-root .conv-row[data-dialog='{name} copy']")).to_have_count(0)
    notice = pg.locator("#undo-notice")
    expect(notice).to_contain_text(f"{name} copy")
    pg.goto(f"{w.base}/open?dialog={name}")                  # still offered on the next page
    notice.get_by_role("button", name="Undo", exact=True).click()
    expect(pg.locator("#stream")).to_have_attribute("data-dialog", f"{name} copy")
    expect(cell(pg, 0)).to_contain_text("keep")
    expect(notice).to_have_count(0)


@step
def cmd_backspace_deletes_the_highlighted_dialog(pg, w):
    asked, answer = [], {"yes": False}

    def on_dialog(d):
        asked.append(d.message)
        d.accept() if answer["yes"] else d.dismiss()
    pg.on("dialog", on_dialog)
    row = lambda n: pg.locator(f".tree-root .conv-row[data-dialog='{n}']")  # noqa: E731
    names = []
    for text in ("one", "two", "three"):
        names.append(new_dialog(pg, w))
        send(pg, text, "note")
    one, two, three = names
    pg.goto(f"{w.base}/open?dialog={three}")
    box = pg.locator("#composerInput")
    box.click()
    pg.keyboard.type("unsent words")
    for _ in range(2):                                           # erases text, and only text
        pg.keyboard.press("ControlOrMeta+Backspace")
    box.fill("unsent words")
    pg.wait_for_timeout(2100)
    pg.keyboard.press("ControlOrMeta+Backspace")
    assert not asked, asked
    box.fill("")
    pg.locator("#stream .row").first.click()                     # a cell is highlighted instead
    expect(pg.locator("#stream .row.selected")).to_have_count(1)
    pg.keyboard.press("ControlOrMeta+Backspace")
    assert not asked, asked
    pg.goto(f"{w.base}/open?dialog={three}")                     # just opened: it is highlighted
    pg.keyboard.press("ControlOrMeta+Backspace")
    assert len(asked) == 1 and three.split("/")[-1] in asked[0], asked
    expect(row(three)).to_have_count(1)                          # answered no
    row(one).locator("a.conv").click(modifiers=["ControlOrMeta"])
    row(two).locator("a.conv").click(modifiers=["ControlOrMeta"])
    answer["yes"] = True
    pg.keyboard.press("ControlOrMeta+Backspace")
    expect(row(one)).to_have_count(0)
    expect(row(two)).to_have_count(0)
    expect(row(three)).to_have_count(1)
    assert "2 dialogs" in asked[1], asked
    pg.locator("#undo-notice").get_by_role("button", name="Undo", exact=True).click()
    expect(row(one)).to_have_count(1)


def drag(pg, src, dst) -> None:
    """Drags like a hand: the list only starts a drag once the mouse has moved a little."""
    a, b = src.bounding_box(), dst.bounding_box()
    pg.mouse.move(a["x"] + 40, a["y"] + a["height"] / 2)
    pg.mouse.down()
    pg.mouse.move(a["x"] + 46, a["y"] + a["height"] / 2 + 6, steps=4)
    pg.mouse.move(b["x"] + 60, b["y"] + b["height"] / 2, steps=15)
    expect(dst).to_have_class(re.compile("drop-into"))
    pg.mouse.up()


@step
def folders_are_made_filled_moved_and_deleted(pg, w):
    a, b = new_dialog(pg, w), new_dialog(pg, w)
    la, lb = a.split("/")[-1], b.split("/")[-1]
    row = lambda name: pg.locator(f".tree-root .conv-row[data-dialog='{name}']")  # noqa: E731
    head = lambda path: pg.locator(f".folder[data-path='{path}'] > summary")  # noqa: E731
    pick = pg.locator(".folder-pick")
    expect(pg.locator(".recent .conv-row").first).to_contain_text(lb)
    row(a).hover()                                              # Select several, then plain clicks
    row(a).locator(".conv-dots").click()
    menu = row(a).locator(".conv-menu")
    expect(menu.locator(".conv-del")).to_be_in_viewport(ratio=1)     # the menu is not cut off
    menu.get_by_role("button", name="Select several").click()
    row(b).locator("a.conv").click()
    expect(pg.locator("#selCount")).to_have_text("2 selected")
    pg.locator(".sel-move").click()
    pick.locator("input").fill("Walk folder")
    expect(pick.locator("button.on")).to_have_text("New folder “Walk folder”")
    pg.keyboard.press("Enter")
    expect(row(f"Walk folder/{la}")).to_have_count(1)
    expect(row(f"Walk folder/{lb}")).to_have_count(1)
    expect(row(a)).to_have_count(0)
    pg.get_by_role("button", name="New folder").click()
    pg.locator(".side-edit").fill("Second folder")
    pg.keyboard.press("Enter")
    expect(row("Second folder/untitled")).to_be_visible()
    head("Second folder").hover()                               # its + makes another one there
    head("Second folder").locator(".grp-add").click()
    expect(row("Second folder/untitled-2")).to_be_visible()
    drag(pg, row("Second folder/untitled").locator("a.conv"), head("Walk folder"))
    expect(row("Walk folder/untitled")).to_have_count(1)
    drag(pg, head("Second folder"), head("Walk folder"))        # a folder, by dragging
    expect(row("Walk folder/Second folder/untitled-2")).to_have_count(1)
    head("Walk folder/Second folder").hover()                   # and back out, by its menu
    head("Walk folder/Second folder").locator(".grp-dots").click()
    pg.get_by_role("menuitem", name="Move folder…").click()
    pick.get_by_role("button", name="Top level").click()
    expect(row("Second folder/untitled-2")).to_have_count(1)
    pg.once("dialog", lambda d: d.accept())
    head("Walk folder").hover()
    head("Walk folder").locator(".grp-dots").click()
    pg.get_by_role("menuitem", name="Delete folder").click()
    expect(head("Walk folder")).to_have_count(0)
    pg.locator("#undo-notice").get_by_role("button", name="Undo", exact=True).click()
    expect(row(f"Walk folder/{la}")).to_have_count(1)


@step
def a_new_dialog_names_itself(pg, w):
    old = new_dialog(pg, w)
    send(pg, "x_named = 41", "code")
    expect(pg.locator("#stream .row").first).to_contain_text("x_named")
    assert dialog_of(pg) == old
    send(pg, "Why is the sky blue at noon?", "prompt")
    name = "untitled/why-is-the-sky-blue-at-noon"
    expect(pg.locator("#stream")).to_have_attribute("data-dialog", name)
    expect(cell(pg, -1)).to_contain_text("answer = 42")          # the answer still comes
    expect(pg.locator(".title-edit")).to_have_value(name)
    rows = pg.locator(f".side .conv-row[data-dialog='{name}']")
    expect(rows.last.locator("a.conv")).to_contain_text("why-is-the-sky-blue")
    expect(pg.locator(f".side .conv-row[data-dialog='{old}']")).to_have_count(0)
    send(pg, "print(x_named + 1)", "code")                       # its variables came along
    expect(cell(pg, -1).locator(".out")).to_contain_text("42")
    pg.reload()
    assert dialog_of(pg) == name
    expect(pg.locator("#stream .row")).to_have_count(3)


@step
def a_page_opened_to_read_stays_beside_its_dialog(pg, w):
    a = new_dialog(pg, w)
    other = pg.context.new_page()
    b = new_dialog(other, w)
    pg.locator("summary[title^='Open a source']").click()
    pg.locator(".src-form input[name=path]").fill("~/gone.pdf")     # opens the reader, offline
    pg.get_by_role("button", name="Open file").click()
    expect(pg.locator("#paperPanel .paper-name")).to_have_text("gone.pdf")
    assert dialog_of(pg) == a
    other.reload()
    assert dialog_of(other) == b
    expect(other.locator("#paperPanel .paper-name")).to_have_count(0)
    other.locator("summary[title^='Open a source']").click()
    other.locator(".src-form input[name=path]").fill("~/other.pdf")
    other.get_by_role("button", name="Open file").click()
    expect(other.locator("#paperPanel .paper-name")).to_have_text("other.pdf")
    pg.reload()
    expect(pg.locator("#paperPanel .paper-name")).to_have_text("gone.pdf")
    pg.locator("#paperPanel a[title='Close paper']").click()
    expect(pg.locator("#paperPanel .paper-name")).to_have_count(0)
    other.reload()
    expect(other.locator("#paperPanel .paper-name")).to_have_text("other.pdf")
    other.close()


@step
def a_lost_connection_loses_no_text(pg, w):
    name = new_dialog(pg, w)
    send(pg, "saved", "note")
    cell(pg, 0).locator(".clickedit").click()
    cell(pg, 0).locator("textarea").fill("not saved yet")
    w.stop("ui")
    press(cell(pg, 0), "Save")
    expect(pg.locator("#toast")).to_contain_text("not answering")
    expect(cell(pg, 0).locator("textarea")).to_have_value("not saved yet")
    pg.locator("#modeChips .mode[data-val=prompt]").click()
    pg.locator("#composerInput").fill("my question")
    pg.keyboard.press("Shift+Enter")
    expect(pg.locator("#composerInput")).to_have_value("my question")
    expect(pg.locator("#pending-spinner")).to_have_count(0)
    w.start("ui", "dandelion.cli", "serve")
    w.wait(f"{w.base}/")
    press(cell(pg, 0), "Save")                               # and it goes on where it was
    expect(cell(pg, 0).locator(".note-view")).to_have_text("not saved yet")
    pg.locator("#composerInput").fill("")
    pg.goto(f"{w.base}/open?dialog={name}")
    expect(cell(pg, 0).locator(".note-view")).to_have_text("not saved yet")


@step
def the_picker_lists_what_the_account_has(pg, w):
    new_dialog(pg, w)
    picker = pg.locator("#modelPicker select")
    expect(picker.locator("option", has_text="Claude · Opus 9.1 high")).to_have_count(1)
    assert "Sonnet" not in picker.inner_text() and "Haiku 9 high" in picker.inner_text()
    with pg.expect_response("**/model/select"):
        picker.select_option("claude-opus-8-2-high")
    send(pg, "which one are you?", "prompt")
    expect(cell(pg, 0)).to_contain_text("Claude · Opus 8.2 high")
    expect(cell(pg, 0).locator(".answer strong")).to_have_text("Answer")
    with pg.expect_response("**/model/select"):
        pg.locator("#modelPicker select").select_option("claude-opus-high")


@step
def a_newcomer_tries_an_example_and_the_menus(pg, w):
    new_dialog(pg, w)
    pg.get_by_role("button", name="Understand attention").click()
    expect(pg.locator("#composerInput")).to_have_value(re.compile("attention"))
    pg.get_by_role("button", name="Plot a wave").click()
    expect(pg.locator("#msgType")).to_have_value("code")
    expect(pg.locator("#stream .row")).to_have_count(0)      # only filled in, not sent
    pg.locator(".composer .send").click()
    expect(cell(pg, 0).locator("img.cell-img")).to_be_visible(timeout=90000)   # the first plot builds a font cache
    press(cell(pg, 0), "Hide from AI")
    expect(cell(pg, 0).locator(".cell-state")).to_have_text("hidden from AI")
    press(cell(pg, 0), "Show to AI")
    expect(cell(pg, 0).locator(".cell-state")).to_have_text("")
    menu = more(cell(pg, 0))
    expect(menu).to_be_in_viewport()
    pg.keyboard.press("Escape")                              # closed by Esc, and by a click elsewhere
    expect(menu).to_be_hidden()
    more(cell(pg, 0))
    pg.locator(".topbar .title-form").click()
    expect(menu).to_be_hidden()


@step
def a_phone_shows_every_control(pg, w):
    name = new_dialog(pg, w)
    ctx = pg.context.browser.new_context(viewport={"width": 375, "height": 700}, has_touch=True, is_mobile=True)
    ctx.set_default_timeout(8000)
    ph = ctx.new_page()

    def fits(where: str) -> None:
        cut = ph.evaluate("""() => { const w = document.documentElement.clientWidth;
            const bad = [...document.querySelectorAll('.topbar *, .composer *, .export[open] *')].filter(e => {
                if (e.closest('.CodeMirror') && !e.matches('.CodeMirror')) return false;    // it scrolls inside
                const b = e.getBoundingClientRect();
                return b.width && b.height && (b.right > w + 1 || b.left < -1); });
            if (document.documentElement.scrollWidth > w) bad.push(document.documentElement);
            return bad.map(e => e.tagName + '.' + (e.getAttribute('class') || '')); }""")
        assert not cut, f"past the edge of the screen ({where}): {cut}"

    try:
        for width in (320, 375, 430, 768):
            ph.set_viewport_size({"width": width, "height": 700})
            ph.goto(f"{w.base}/open?dialog={name}")
            expect(ph.locator(".composer .send")).to_be_in_viewport(ratio=1)
            expect(ph.locator(".target select")).to_be_in_viewport(ratio=1)
            fits(f"{width} px")
        ph.set_viewport_size({"width": 375, "height": 700})
        ph.goto(f"{w.base}/open?dialog={name}")
        for title in ("Open a source", "Export this dialog", "More"):
            menu = ph.locator(f"summary[title^='{title}']")
            menu.tap()
            fits(title)
            menu.tap()
        ph.locator("#tgl-side").tap()                        # the dialogs list, and back
        expect(ph.locator(".side")).to_be_visible()
        expect(ph.locator(".main")).to_be_hidden()
        ph.locator("#tgl-side").tap()
        ph.locator("#modeChips .mode[data-val=prompt]").tap()
        ph.locator("#composerInput").tap()
        fits("writing")
        ph.locator("#modeChips .mode[data-val=note]").tap()
        ph.locator("#composerInput").fill("from my phone")
        ph.locator(".composer .send").tap()
        expect(cell(ph, 0).locator(".note-view")).to_have_text("from my phone")
        send_from = ph.locator(".composer .send")
        for i in range(4):                                   # the last cell sits low on the screen
            ph.locator("#composerInput").fill(f"note {i}")
            send_from.tap()
            expect(ph.locator("#stream .row:not(#pending-spinner)")).to_have_count(i + 2)
        cell(ph, -1).locator(".tag").tap()
        cell(ph, -1).locator("summary[title='More actions']").tap()
        expect(cell(ph, -1).locator(".more-menu").get_by_role("button", name="Delete")).to_be_in_viewport(ratio=1)
        ph.goto(f"{w.base}/settings")
        fits("settings")
    finally:
        ctx.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--show", action="store_true", help="open a visible browser")
    ap.add_argument("--chrome", help="path of a Chromium or Chrome to use instead of playwright's own")
    ap.add_argument("only", nargs="*", help="step names (default: all)")
    a = ap.parse_args()
    failed = []
    with tempfile.TemporaryDirectory(prefix="dandelion-walk-") as tmp, sync_playwright() as p:
        browser = p.chromium.launch(headless=not a.show, executable_path=a.chrome)
        w = Servers(Path(tmp))
        try:
            for f in STEPS:
                if a.only and f.__name__ not in a.only:
                    continue
                ctx = browser.new_context(viewport={"width": 1400, "height": 900}, accept_downloads=True)
                ctx.set_default_timeout(8000)
                pg, errors = ctx.new_page(), []
                pg.on("pageerror", lambda e: errors.append(str(e)))
                t = time.monotonic()
                try:
                    f(pg, w)
                    assert not errors, f"JavaScript errors: {errors}"
                    print(f"ok    {f.__name__}  ({time.monotonic() - t:.1f} s)", flush=True)
                except Exception:  # noqa: BLE001 — report it and walk on
                    failed.append(f.__name__)
                    print(f"FAIL  {f.__name__}\n{traceback.format_exc()[-1800:]}\n{errors}", flush=True)
                    if os.environ.get("WALK_SHOTS"):
                        pg.screenshot(path=f"{os.environ['WALK_SHOTS']}/{f.__name__}.png")
                    if "ui" not in w.procs:
                        w.start("ui", "dandelion.cli", "serve")
                        w.wait(f"{w.base}/")
                ctx.close()
        finally:
            browser.close()
            w.stop()
    print(f"{len(failed)} failed: {', '.join(failed)}" if failed else "All steps passed.")
    return 1 if failed else 0


if __name__ == "__main__":
    expect.set_options(timeout=8000)
    sys.exit(main())
