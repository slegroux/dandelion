"""Storage defects found in the December 2026 review: local-only dialogs reaching the
data folder, saves that failed unseen, backups and keys files that were written over."""
import json
import os
import tarfile

import pytest

from dandelion import client, datadir, doctor, secrets_store, tunnel
from dandelion.client import Msg, _InMemoryBackend
from dandelion.targets import Target

KEY = "kernel"


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.setattr(client, "STORE_NOTICES", [])
    monkeypatch.setattr(client, "_SAVE_FAILED", {})
    monkeypatch.setattr(client, "_UNSAVED", set())


def _shared_text(root):
    """Everything in the data folder (which may sync). The tests' HOME, which holds what
    stays on this machine, is inside it: left out."""
    assert datadir.private_root().is_relative_to(root / "home")
    return "\n".join(p.read_text(errors="replace") for p in root.rglob("*")
                     if p.is_file() and not p.is_relative_to(root / "home"))


def _backend(name="diary", text="my secret"):
    b = _InMemoryBackend(KEY)
    b.set_private(name, True)
    b.add(name, text, "note")
    return b


@pytest.mark.parametrize("new", ["#1 diary", 'json:"x"', "json:x", "two\nlines", "~é"])
def test_a_local_only_dialog_stays_so_whatever_its_name(tmp_path, new):
    b = _backend()
    b.rename("diary", new)
    assert b.is_private(new)
    b.add(new, "more secret", "note")
    assert "secret" not in _shared_text(tmp_path)
    assert _InMemoryBackend(KEY).is_private(new)
    b.set_private(new, False)
    assert not b.is_private(new)


def test_an_old_list_of_bare_names_still_reads():
    assert client._parse_private("# header\n\ndiary\n  a b \n\"quoted\"\n") \
        == {"diary", "a b", '"quoted"'}


def test_the_copy_of_a_local_only_dialog_is_local_only(tmp_path):
    b = _backend()
    b.duplicate("diary", "diary copy")
    assert b.is_private("diary copy")
    assert [m.content for m in b.messages("diary copy")] == ["my secret"]
    assert b.messages("diary copy")[0].id != b.messages("diary")[0].id
    assert "secret" not in _shared_text(tmp_path)


def test_duplicate_never_replaces_a_dialog():
    b = _backend()
    with pytest.raises(ValueError):
        b.duplicate("diary", "diary")
    assert b.messages("diary")


def test_going_local_only_takes_damaged_copies_along(tmp_path):
    b = _InMemoryBackend(KEY)
    b.add("med", "my secret", "note")
    f = client._dialog_file(client._dir_path(KEY), "med")
    f.with_name(f"{f.name}.corrupt-20260101-000000-000000").write_text('{"msgs": "my secret')
    b.set_private("med", True)
    assert "secret" not in _shared_text(tmp_path)
    kept = [p for p in datadir.local_dir().rglob("*.corrupt-*")]
    assert len(kept) == 1 and "my secret" in kept[0].read_text()


def test_undo_follows_a_rename():
    b = _InMemoryBackend(KEY)
    m = b.add("a", "gone", "note")
    b.delete("a", m.id)
    b.rename("a", "b")
    assert b.undo("b").content == "gone"


def test_a_failed_save_is_shown_and_kept_until_one_works(tmp_path, monkeypatch):
    b = _InMemoryBackend(KEY)
    b.add("a", "one", "note")
    real = client._write_dialog_store

    def full(*_):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(client, "_write_dialog_store", full)
    b.add("a", "two", "note")
    assert "No space left" in client.save_failure() and KEY in client._UNSAVED
    from dandelion import app
    assert "No space left" in app._oob_banner().decode()       # on the next click, too
    monkeypatch.setattr(client, "_write_dialog_store", real)
    b.add("a", "three", "note")
    assert not client.save_failure() and not app._oob_banner()
    assert [m.content for m in _InMemoryBackend(KEY).messages("a")] == ["one", "two", "three"]


def test_only_the_dialog_that_changed_is_written(monkeypatch):
    b = _InMemoryBackend(KEY)
    for n in "abc":
        b.add(n, n, "note")
    b = _InMemoryBackend(KEY)                          # digests as read from disk
    wrote, real = [], client._write_dialog_store
    monkeypatch.setattr(client, "_write_dialog_store",
                        lambda p, raw: (wrote.append(p.name), real(p, raw)))
    b.add("b", "x", "note")
    assert wrote == [client._dialog_file(client._dir_path(KEY), "b").name]


def test_one_malformed_cell_affects_only_its_dialog():
    b = _InMemoryBackend(KEY)
    b.add("good", "fine", "note")
    b.add("bad", "v1", "note")
    b.add("bad", "v2", "note")                         # so there is a .bak
    f = client._dialog_file(client._dir_path(KEY), "bad")
    f.write_text(json.dumps({"name": "bad", "msgs": [{"content": "no id"}]}))
    b = _InMemoryBackend(KEY)
    assert b.messages("good")[0].content == "fine"
    assert b.messages("bad")[0].content == "v1"
    assert any("restored" in n for n in client.STORE_NOTICES)


def test_an_export_tag_is_saved_and_keeps_the_output(monkeypatch):
    from dandelion import app
    b = _InMemoryBackend(KEY)
    m = b.add("d", "x = 1", "code")
    b.store_result("d", m.id, "x = 1", "out")
    monkeypatch.setitem(app.STATE, "backend", b)
    monkeypatch.setitem(app.STATE, "dialog", "d")
    app.cell_export(m.id)
    saved = _InMemoryBackend(KEY).messages("d")[0]
    assert "#| export" in saved.content and saved.output == "out"
    app.cell_export_to(m.id, "lib", "mod")
    assert "lib:mod" in _InMemoryBackend(KEY).messages("d")[0].content


def test_backup_replaces_an_archive_only_once_complete(tmp_path, monkeypatch):
    _InMemoryBackend(KEY).add("a", "one", "note")
    dest = tmp_path.parent / f"{tmp_path.name}-b.tar.gz"
    dest.write_text("earlier")
    os.chmod(dest, 0o644)
    real = tarfile.TarFile.add

    def boom(*a, **k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(tarfile.TarFile, "add", boom)
    with pytest.raises(OSError):
        datadir.backup(dest)
    assert dest.read_text() == "earlier" and not list(dest.parent.glob(f".{dest.name}*"))
    monkeypatch.setattr(tarfile.TarFile, "add", real)
    ghost = tmp_path / "gone.json"                     # deleted by the app while listing
    members = datadir._members(False)
    monkeypatch.setattr(datadir, "_members", lambda s: [(ghost, "data/gone.json"), *members])
    _, n = datadir.backup(dest)
    assert n == len(members) and dest.stat().st_mode & 0o777 == 0o600
    with tarfile.open(dest) as t:
        assert any("dialogs-kernel.d" in m for m in t.getnames())


def test_a_keys_file_that_does_not_parse_is_kept(tmp_path):
    p = secrets_store.secrets_path(write=True)
    p.write_text('{"ANTHROPIC_API_KEY": "sk-old",}')
    secrets_store.save("ZHIPU_API_KEY", "z")
    assert json.loads(p.read_text()) == {"ZHIPU_API_KEY": "z"}
    kept, = p.parent.glob("secrets.json.corrupt-*")
    assert "sk-old" in kept.read_text() and kept.stat().st_mode & 0o777 == 0o600


def test_doctor_reports_a_name_that_does_not_resolve(monkeypatch):
    def nope(*_):
        raise tunnel.socket.gaierror(8, "not known")
    monkeypatch.setattr(tunnel.socket.socket, "connect_ex", nope)
    monkeypatch.setattr(doctor.socket, "gethostbyname", nope)
    checks = doctor.run_checks(Target(name="x", url="http://nosuch.invalid:80", token="t"))
    assert [(ok, label) for ok, label, _ in checks] == [(False, "DNS"), (False, "PORT")]


def test_msg_fields_are_all_saved():
    m = Msg("a", "note", "c")
    assert set(client._raw_msg(m)) == set(Msg.__dataclass_fields__)
