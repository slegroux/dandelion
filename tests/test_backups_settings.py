"""Settings > Backups: the button, what it refuses, and what the page says."""
import tarfile

import pytest
from starlette.testclient import TestClient

from dandelion import datadir


@pytest.fixture
def tc(tmp_path, monkeypatch):
    from dandelion import app
    data = tmp_path / "store"
    data.mkdir()
    (data / datadir.MARKER).write_text("")
    (data / "dialogs-kernel.json").write_text('{"d": []}')
    monkeypatch.setenv("DANDELION_DATA", str(data))
    monkeypatch.setenv("DANDELION_SECRETS", str(data / "secrets.json"))
    (data / "secrets.json").write_text('{"K": "sk"}')
    (tmp_path / "home").mkdir(exist_ok=True)
    return TestClient(app.app)


def _press(tc, path):
    return tc.post("/settings/backup", data={"path": str(path)}).text


def test_the_button_makes_a_backup_and_the_page_says_so(tc, tmp_path):
    assert "No full backup recorded" in tc.get("/settings").text
    page = _press(tc, tmp_path / "copies")
    arc, = (tmp_path / "copies").iterdir()
    names = tarfile.open(arc).getnames()
    assert "data/dialogs-kernel.json" in names and not any("secrets" in n for n in names)
    assert not any("last-backup" in n for n in names)
    assert "Backed up" in page and "Last backup today" in page and str(arc) in page
    assert f'value="{tmp_path / "copies"}"' in tc.get("/settings").text      # offered next time


def test_a_backup_from_the_terminal_shows_too_and_a_lost_one_is_said(tc, tmp_path):
    arc, _ = datadir.backup(tmp_path)
    assert str(arc) in tc.get("/settings").text
    arc.unlink()
    assert "found now" in tc.get("/settings").text


def test_refused_folders_make_nothing(tc, tmp_path):
    empty = tmp_path / "drive"                       # an unmounted drive looks empty
    empty.mkdir()
    (tmp_path / "file").write_text("")
    for path, says in [("", "full folder path"), ("rel/x", "full folder path"),
                       (tmp_path / "store" / "in", "own folder"),
                       (datadir.REPO_DATA.parent / "x", "own folder"),
                       (tmp_path / "file", "not a folder"),
                       (tmp_path / "no" / "such", "is not there"), (empty / "Backups", "is not there")]:
        assert says in _press(tc, path), path
    assert datadir.last_backup() is None and not list(empty.iterdir())


def test_the_usual_folder_is_not_recreated_when_it_is_gone(tc, tmp_path):
    folder = tmp_path / "usual"
    _press(tc, folder)
    for f in folder.iterdir():
        f.unlink()
    folder.rmdir()
    assert "is not there" in _press(tc, folder) and not folder.exists()


def test_a_read_only_store_or_a_full_disk_is_reported(tc, tmp_path, monkeypatch):
    def full(*a, **k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(datadir, "backup", full)
    assert "No space left" in _press(tc, tmp_path / "a")
    monkeypatch.setattr(datadir, "store_refusal", lambda: "in use by another Mac")
    assert "in use by another Mac" in _press(tc, tmp_path / "b") and not (tmp_path / "b").exists()


def test_an_empty_install_has_nothing_to_back_up(tc, tmp_path):
    (tmp_path / "store" / "dialogs-kernel.json").unlink()
    assert "nothing to back up yet" in _press(tc, tmp_path / "copies")
    assert not (tmp_path / "copies").exists()


def test_a_folder_in_the_home_folder_is_shown_with_a_tilde(tc, tmp_path):
    (tmp_path / "home" / "Cloud").mkdir()
    page = _press(tc, "~/Cloud")
    assert 'value="~/Cloud"' in page and "~/Cloud/dandelion-backup-" in page
