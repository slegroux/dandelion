"""Sidebar editing: groups (name prefixes), their arrangement (groups.json),
rename / move / new group, and the all-or-nothing group rename."""
import json
import re

import pytest
from fasthtml.common import to_xml

import dandelion.app as app
from dandelion import groups
from dandelion.client import MockBackend


@pytest.fixture(autouse=True)
def _restore_app_state(monkeypatch):
    """Tests here swap the backend and the open dialog; put them back after."""
    monkeypatch.setitem(app.STATE, "backend", app.STATE.get("backend"))
    monkeypatch.setitem(app.STATE, "dialog", app.STATE.get("dialog"))


@pytest.fixture
def backend():
    b = MockBackend()
    for name in ["speech/tts/fastpitch", "speech/stt/whisper", "speech/intro",
                 "audio/mfcc", "audio/codec/encodec", "scratch"]:
        b.add(name, f"# {name}", "note")
    app.STATE["backend"] = b
    app.STATE["dialog"] = "speech/intro"
    return b


def _body(resp):
    return json.loads(resp.body)


# ---- groups.json -------------------------------------------------------------
def test_layout_roundtrip_and_damaged_file():
    groups.set_order("", ["f:speech", "d:scratch", "x:bad"])
    groups.set_collapsed("audio", False)                        # unfold = remembered
    lay = groups.load()
    assert lay["order"][""] == ["f:speech", "d:scratch"]      # unknown kinds dropped
    assert lay["expanded"] == ["audio"]
    groups.set_collapsed("audio", True)
    assert groups.load()["expanded"] == []
    groups._path().write_text("{not json")
    assert groups.load() == {"order": {}, "expanded": []}     # damaged file = default layout


def test_legacy_collapsed_list_is_ignored():
    groups._path().write_text('{"order": {}, "collapsed": ["audio"]}')
    assert groups.load()["expanded"] == []                     # folded is the default now


def test_sort_children_placed_first_then_default():
    lay = {"order": {"": ["d:scratch", "f:speech"]}, "expanded": []}
    items = [("f", "audio"), ("f", "speech"), ("d", "scratch"), ("d", "alpha")]
    assert groups.sort_children("", items, lay) == [
        ("d", "scratch"), ("f", "speech"),                     # user's order
        ("f", "audio"), ("d", "alpha")]                        # then groups, then dialogs


def test_rename_group_carries_order_and_collapse():
    groups.set_order("", ["f:speech", "f:audio"])
    groups.set_order("speech", ["f:tts", "d:intro"])
    groups.set_order("speech/tts", ["d:fastpitch"])
    groups.set_collapsed("speech/tts", False)
    groups.rename_group("speech", "voice")
    lay = groups.load()
    assert lay["order"][""] == ["f:voice", "f:audio"]
    assert lay["order"]["voice"] == ["f:tts", "d:intro"]
    assert lay["order"]["voice/tts"] == ["d:fastpitch"]
    assert lay["expanded"] == ["voice/tts"]


# ---- rendering ---------------------------------------------------------------
def _folder_tag(h, path):
    i = h.index(f'data-path="{path}"')
    return h[h.rindex("<details", 0, i):h.index(">", i)]


def test_sidebar_follows_saved_order_and_collapse(backend):
    groups.set_order("", ["d:scratch", "f:speech", "f:audio"])
    h = to_xml(app.Sidebar())
    tree = h[h.index('class="tree-root"'):]
    assert tree.index('data-dialog="scratch"') < tree.index('data-path="speech"') < tree.index('data-path="audio"')
    assert " open" not in _folder_tag(tree, "audio")            # groups are folded by default
    assert " open" in _folder_tag(tree, "speech")               # ...except the open dialog's
    groups.set_collapsed("audio", False)                        # the user unfolds one
    assert " open" in _folder_tag(to_xml(app.Sidebar()), "audio")
    assert 'class="grp-new"' in h and 'class="grp-dots"' in h   # new-group + group menu
    assert 'id="groupList"' in h and 'value="speech/tts"' in h  # Move-to suggestions
    assert "conv-rename" in h and "conv-move" in h


# ---- rename / move / new -----------------------------------------------------
def test_rename_dialog_from_sidebar_keeps_open_dialog(backend):
    r = _body(app.sidebar_rename_dialog("audio/mfcc", "audio/mfcc-by-hand"))
    assert r == {"ok": True, "name": "audio/mfcc-by-hand", "open": "speech/intro"}
    assert "audio/mfcc-by-hand" in backend.list_dialogs()
    assert app.STATE["dialog"] == "speech/intro"                 # not switched


def test_rename_open_dialog_follows_it(backend):
    app.sidebar_rename_dialog("speech/intro", "speech/overview")
    assert app.STATE["dialog"] == "speech/overview"


def test_rename_dialog_clash_is_reported(backend):
    resp = app.sidebar_rename_dialog("audio/mfcc", "scratch")
    assert resp.status_code == 400 and "already exists" in _body(resp)["error"]
    assert "audio/mfcc" in backend.list_dialogs()


def test_move_dialog_between_groups_and_to_top(backend):
    assert _body(app.sidebar_move_dialog("audio/mfcc", "speech"))["name"] == "speech/mfcc"
    assert _body(app.sidebar_move_dialog("speech/mfcc", ""))["name"] == "mfcc"
    names = backend.list_dialogs()
    assert "mfcc" in names and "audio/mfcc" not in names
    assert backend.messages("mfcc")[0].content == "# audio/mfcc"  # cells travel with it


def test_recent_lists_what_changed_last():
    import os

    from dandelion import client
    bk = client._InMemoryBackend()
    bk._store_key = "kernel"
    names = [f"f{i}/same" for i in range(7)]
    for n in names:
        bk.add(n, "x", "note")
    bk._save()
    for i, n in enumerate(names):
        os.utime(client._dialog_file(client._dir_path("kernel"), n), (1000 - i, 1000 - i))
    app.STATE["backend"], app.STATE["dialog"] = bk, "f0/same"
    recent = to_xml(app.Sidebar()).split('class="recent"')[1].split("tree-root")[0]
    assert re.findall(r'data-dialog="(f\d/same)" data-leaf', recent) == names[:5]
    assert 'class="conv-in">f3<' in recent                       # which "same" it is


def test_move_several_at_once_all_or_nothing(backend):
    before = sorted(backend.list_dialogs())
    backend.add("other/mfcc", "x", "note")
    for names in (["audio/mfcc", "other/mfcc"], ["speech/intro", "gone"]):     # clash; missing
        assert app.sidebar_move_dialog(names=json.dumps(names), group="new").status_code == 400
        assert sorted(set(backend.list_dialogs()) - {"other/mfcc"}) == before
    for bad in ("nope", "[]", "[1]", "3"):
        assert app.sidebar_move_dialog(names=bad, group="new").status_code == 400
    r = _body(app.sidebar_move_dialog(names='["audio/mfcc", "speech/intro", "scratch"]', group="new"))
    assert r["ok"] and r["open"] == "new/intro"                  # the open dialog moved too
    assert {"new/mfcc", "new/intro", "new/scratch"} <= set(backend.list_dialogs())
    assert backend.messages("new/mfcc")[0].content == "# audio/mfcc"


def test_new_group_creates_first_dialog_and_opens_it(backend):
    r = _body(app.sidebar_new_group(" robotics / sim "))
    assert r["name"] == "robotics/sim/untitled"
    assert r["name"] in backend.list_dialogs() and app.STATE["dialog"] == r["name"]
    assert _body(app.sidebar_new_group("robotics/sim"))["name"] == "robotics/sim/untitled-2"


@pytest.mark.parametrize("bad", ["", "  ", "/", "a//b", "a/../b", "."])
def test_invalid_names_rejected(backend, bad):
    assert app.sidebar_new_group(bad).status_code == 400
    assert app.sidebar_rename_dialog("scratch", bad).status_code == 400


# ---- group rename: all or nothing --------------------------------------------
def test_rename_group_moves_every_member(backend):
    assert _body(app.sidebar_rename_group("speech", "voice"))["ok"]
    names = set(backend.list_dialogs())
    assert {"voice/tts/fastpitch", "voice/stt/whisper", "voice/intro"} <= names
    assert not any(n.startswith("speech/") for n in names)
    assert app.STATE["dialog"] == "voice/intro"                  # open dialog followed


def test_rename_nested_group(backend):
    assert _body(app.sidebar_rename_group("audio/codec", "audio/codecs"))["ok"]
    assert "audio/codecs/encodec" in backend.list_dialogs()


def test_rename_group_rolls_back_on_failure(backend, monkeypatch):
    before = sorted(backend.list_dialogs())
    real, calls = backend.rename, []

    def flaky(old, new):
        calls.append(old)
        if len(calls) == 2 and new.startswith("voice/"):
            raise RuntimeError("disk full")
        real(old, new)

    monkeypatch.setattr(backend, "rename", flaky)
    with pytest.raises(RuntimeError):
        app._rename_group("speech", "voice")
    assert sorted(backend.list_dialogs()) == before              # nothing half-moved


def test_rename_group_refuses_clash_and_self_nesting(backend):
    backend.add("voice/intro", "x", "note")
    assert "already exists" in _body(app.sidebar_rename_group("speech", "voice"))["error"]
    assert "inside itself" in _body(app.sidebar_rename_group("speech", "speech/old"))["error"]
    assert "No folder" in _body(app.sidebar_rename_group("nope", "x"))["error"]
    assert "speech/intro" in backend.list_dialogs()


# ---- order + collapse routes -------------------------------------------------
def test_order_and_collapse_routes(backend):
    assert _body(app.sidebar_order("speech", json.dumps(["d:intro", "f:tts"])))["ok"]
    assert groups.load()["order"]["speech"] == ["d:intro", "f:tts"]
    assert app.sidebar_order("", "not json").status_code == 400
    assert app.sidebar_order("", json.dumps([1, 2])).status_code == 400
    app.sidebar_collapse("audio", 0)
    assert groups.load()["expanded"] == ["audio"]
    app.sidebar_collapse("audio", 1)
    assert groups.load()["expanded"] == []


# ---- regressions found in the browser ----------------------------------------
def test_concurrent_layout_writes_lose_nothing():
    """Browsers fired a toggle per open group on load; parallel writes used to
    race on one temp file (500s) and could drop each other's updates."""
    import threading
    paths = [f"g{i}" for i in range(24)]
    ts = [threading.Thread(target=groups.set_collapsed, args=(p, False)) for p in paths]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert groups.load()["expanded"] == sorted(paths)


def test_new_group_survives_a_restart():
    from dandelion.client import _InMemoryBackend
    app.STATE["backend"] = _InMemoryBackend(store_key="kernel")
    name = _body(app.sidebar_new_group("robotics"))["name"]
    assert name in _InMemoryBackend(store_key="kernel").list_dialogs()   # reloaded from disk



# ---- review findings ---------------------------------------------------------
def test_renaming_the_open_dialog_never_resurrects_its_old_name(backend):
    """The page used to reload /open?dialog=<old>, recreating <old> empty."""
    res = _body(app.sidebar_rename_dialog("speech/intro", "speech/overview"))
    assert res["open"] == "speech/overview"                     # client navigates here
    app.open_dialog(res["open"])
    app.Page()
    assert "speech/intro" not in backend.list_dialogs()
    res = _body(app.sidebar_rename_group("speech", "voice"))
    assert res["open"] == "voice/overview"


def test_other_tabs_follow_a_rename(backend):
    app.SESSIONS["tab-b"] = {"dialog": "speech/tts/fastpitch"}
    try:
        app.sidebar_rename_group("speech", "voice")
        assert app.SESSIONS["tab-b"]["dialog"] == "voice/tts/fastpitch"
    finally:
        app.SESSIONS.pop("tab-b", None)


def test_dialogs_differing_only_in_empty_segments_all_render(backend):
    backend.add("lab//note", "x", "note")
    backend.add("lab/note", "y", "note")
    h = to_xml(app.Sidebar())
    assert 'data-dialog="lab//note"' in h and 'data-dialog="lab/note"' in h


def test_rename_or_move_of_a_missing_dialog_is_refused(backend):
    assert app.sidebar_rename_dialog("gone/away", "ghost").status_code == 400
    assert app.sidebar_move_dialog("gone/away", "speech").status_code == 400
    assert "ghost" not in backend.list_dialogs()


def test_renamed_dialog_keeps_its_place(backend):
    groups.set_order("speech", ["d:intro", "f:tts", "f:stt"])
    app.sidebar_rename_dialog("speech/intro", "speech/overview")
    assert groups.load()["order"]["speech"] == ["d:overview", "f:tts", "f:stt"]
    app.sidebar_move_dialog("speech/overview", "audio")
    assert groups.load()["order"]["speech"] == ["f:tts", "f:stt"]


def test_merging_into_an_existing_group_combines_orders(backend):
    backend.add("Audio/clap", "c", "note")
    groups.set_order("", ["f:Audio", "f:audio", "f:speech"])
    groups.set_order("Audio", ["d:clap"])
    groups.set_order("audio", ["d:mfcc", "f:codec"])
    assert _body(app.sidebar_rename_group("Audio", "audio"))["ok"]
    lay = groups.load()
    assert lay["order"][""] == ["f:audio", "f:speech"]            # no duplicate entry
    assert lay["order"]["audio"] == ["d:clap", "d:mfcc", "f:codec"]
    assert {"audio/clap", "audio/mfcc"} <= set(backend.list_dialogs())


@pytest.mark.parametrize("bad", ["a\u200bb", "tab\tname", "nul\x00"])
def test_invisible_or_control_characters_rejected(backend, bad):
    assert app.sidebar_new_group(bad).status_code == 400


def test_names_are_nfc_normalised(backend):
    name = _body(app.sidebar_new_group("cafe\u0301"))["name"]        # e + combining accent
    assert name == "caf\u00e9/untitled"


def test_groups_json_never_names_local_only_dialogs():
    from dandelion.client import _InMemoryBackend
    b = _InMemoryBackend(store_key="kernel")
    app.STATE["backend"] = b
    for name in ("work/a", "work/secret", "hidden/deep/x", "pub"):
        b.add(name, "x", "note")
    groups.set_order("", ["f:hidden", "d:pub", "f:work"])
    groups.set_order("work", ["d:secret", "d:a"])
    groups.set_order("hidden/deep", ["d:x"])
    groups.set_collapsed("hidden/deep", False)
    before = groups.load()
    app.dialog_private("work/secret")
    app.dialog_private("hidden/deep/x")
    shared = groups._path().read_text()
    assert "secret" not in shared and "hidden" not in shared and "f:work" in shared
    assert groups.load() == before                              # the arrangement is kept here
    groups._path().write_text('{"order": {"": ["d:pub"]}, "expanded": []}')
    assert groups.load()["order"] == {"": ["d:pub"]}            # another machine's change wins


# ---- new dialogs name themselves ---------------------------------------------
@pytest.fixture
def fresh(backend, monkeypatch):
    """A new, empty dialog in a folder, as the page's own requests see it."""
    for store in ("_MOVED", "_NAME_LATER"):
        monkeypatch.setattr(app, store, type(getattr(app, store))())
    monkeypatch.setitem(app.STATE, "pending_run", {})
    monkeypatch.setitem(app.STATE, "pending_stream", None)
    backend.messages("speech/untitled")
    app.STATE["dialog"] = "speech/untitled"
    return backend


@pytest.mark.parametrize("kind, text, name", [
    ("prompt", "Why does attention scale by √d_k?", "why-does-attention-scale-by-d_k"),
    ("prompt", "What's `np.dot`?\nmore", "whats-np-dot"),
    ("prompt", "```python\nx = 1\n```\nWhat does this print?", "what-does-this-print"),
    ("prompt", "Summarize https://example.com/a?token=s3cret please", "summarize-please"),
    ("prompt", "a/b ../ testing", "a-b-testing"),
    ("prompt", "Pourquoi l’été est chaud", "pourquoi-lété-est-chaud"),
    ("prompt", "word " * 30, "word-word-word-word-word-word-word-word"),
    ("prompt", "x" * 90, "x" * 40),
    ("prompt", "hi", ""),
    ("note", "Some text\r\n## Mel *spectrograms*\r\nmore", "mel-spectrograms"),
    ("note", "no heading here", ""),
    ("note", "# Untitled", ""),
    ("code", "# not a heading", ""),
])
def test_the_name_a_cell_suggests(kind, text, name):
    b = MockBackend()
    assert app._name_from(b.add("d", text, kind)) == name


def test_a_new_dialog_is_named_after_its_first_question(fresh):
    app.send("x = 1", "code")
    assert app.cur("dialog") == "speech/untitled"               # code says nothing yet
    html = to_xml(app.send("What is a mel filterbank?", "prompt"))
    assert app.cur("dialog") == "speech/what-is-a-mel-filterbank"
    assert 'data-was="speech/untitled"' in html
    assert "speech/untitled" not in fresh.list_dialogs()
    assert len(fresh.messages("speech/what-is-a-mel-filterbank")) == 2
    assert app._live_name("speech/untitled") == "speech/what-is-a-mel-filterbank"
    assert "data-was" not in to_xml(app.send("And why is it log scaled?", "prompt"))
    assert app.cur("dialog") == "speech/what-is-a-mel-filterbank"  # once


def test_a_heading_saved_in_a_cell_names_it_and_a_taken_name_gets_a_number(fresh):
    fresh.add("speech/mel-scale", "x", "note")
    m = fresh.add("speech/untitled", "", "note")
    app.cell_save(m.id, "# Mel scale")
    assert app.cur("dialog") == "speech/mel-scale-2"


def test_names_already_settled_are_left_alone(fresh):
    app.STATE["dialog"] = "scratch"                             # chosen by the user
    app.send("What is a mel filterbank?", "prompt")
    assert app.cur("dialog") == "scratch"
    fresh.add("untitled/dialog-4", "An older question here", "prompt")
    app.STATE["dialog"] = "untitled/dialog-4"                   # used before names were automatic
    app.send("What is a mel filterbank?", "prompt")
    assert app.cur("dialog") == "untitled/dialog-4"


def test_naming_waits_for_a_running_cell(fresh, monkeypatch):
    monkeypatch.setitem(app.STATE, "pending_run", {("speech/untitled", "_c"): "r1"})
    app.send("What is a mel filterbank?", "prompt")
    assert app.cur("dialog") == "speech/untitled"
    monkeypatch.setitem(app.STATE, "pending_run", {})
    app.send("And why is it log scaled?", "prompt")
    assert app.cur("dialog") == "speech/and-why-is-it-log-scaled"


def test_a_failed_naming_keeps_the_question(fresh, monkeypatch):
    def fail(*_a):
        raise OSError("disk")
    monkeypatch.setattr(app, "_rename_one", fail)
    app.send("What is a mel filterbank?", "prompt")
    assert [m.content for m in fresh.messages("speech/untitled")] == ["What is a mel filterbank?"]


def test_new_never_reuses_a_number_another_tab_may_still_show(fresh):
    app.new_dialog()
    assert app.cur("dialog") == "untitled/dialog-1"
    app.send("What is a mel filterbank?", "prompt")
    app.new_dialog()
    assert app.cur("dialog") == "untitled/dialog-2"
