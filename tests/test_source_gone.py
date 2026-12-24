"""A source that is missing or empty never touches its backup, and the icon says so."""
import os
import shutil
import time

import pytest

import sync_engine
from ipc import read_status
from tray_app import _icon, _icon_state
from watcher import SyncEvent


@pytest.fixture
def filled(backup):
    backup.write("a.txt", "one", age=60)
    backup.write("sub/b.txt", "two", age=60)
    backup.scan()
    return backup


def _backup_files(backup):
    return {str(p.relative_to(backup.dest)).replace("\\", "/") for p in backup.dest.rglob("*") if p.is_file()}


def _icon_name(running=True):
    return _icon_state(read_status(), running)[0]


ALL = {"a.txt", "sub/b.txt"}


def test_missing_source_is_red_and_the_backup_stays(filled):
    shutil.move(filled.source, filled.source.with_name("elsewhere"))
    filled.scan()
    assert _backup_files(filled) == ALL
    assert len(filled.errors) == 1 and "Source not found" in filled.errors[0]
    assert _icon_name() == "error"


@pytest.mark.parametrize("rest", [None, "desktop.ini"])
def test_empty_source_is_yellow_and_the_backup_stays(filled, rest):
    shutil.rmtree(filled.source)
    filled.source.mkdir()
    if rest:
        filled.write(rest, "[.ShellClassInfo]")
    filled.scan()
    assert _backup_files(filled) == ALL
    assert filled.errors == []
    assert _icon_name() == "warning"
    status = filled.engine._status["pair_status"][filled.pair.id]
    assert status["state"] == "warning" and "2 files" in status["error"]


@pytest.mark.parametrize("trouble", ["leftover copy", "locked folder", "locked folder in the source"])
def test_empty_source_with_other_trouble(filled, monkeypatch, trouble):
    """Whatever else goes wrong there, an empty source moves nothing."""
    shutil.rmtree(filled.source)
    filled.source.mkdir()
    if trouble == "leftover copy":
        (filled.dest / "~bt-0123abcd.part").write_text("half")

        def refuse(path):
            raise PermissionError(13, "in use")

        monkeypatch.setattr(sync_engine, "delete_file", refuse)
    else:
        ((filled.source if "source" in trouble else filled.dest) / "locked").mkdir()
        real = os.scandir

        def scandir(path):
            if str(path).endswith("locked"):
                raise PermissionError(13, "no access")
            return real(path)

        monkeypatch.setattr("file_copy.os.scandir", scandir)
    filled.scan()
    assert ALL <= _backup_files(filled)
    assert filled.binned() == {}
    assert len(filled.errors) == 1
    assert "is empty" in filled.engine._status["warnings"][0]


def test_the_warning_goes_when_the_files_are_back(filled):
    shutil.rmtree(filled.source)
    filled.source.mkdir()
    filled.scan()
    filled.write("a.txt", "one")
    filled.scan()
    assert _icon_name() == "running"
    assert filled.binned() == {"sub/b.txt": "two"}


def test_a_new_pair_with_an_empty_source_is_no_warning(backup):
    backup.scan()
    assert _icon_name() == "running"


def test_a_source_lost_during_the_scan_moves_nothing(filled, monkeypatch):
    real = sync_engine.list_files

    def list_then_lose(root, **kwargs):
        result = real(root, **kwargs)
        if "target" in root.parts:  # the destination is listed last
            shutil.rmtree(filled.source)
        return result

    (filled.source / "a.txt").unlink()  # one real deletion waits
    monkeypatch.setattr(sync_engine, "list_files", list_then_lose)
    filled.scan()
    assert _backup_files(filled) == ALL
    assert "Source not found" in filled.errors[0]


def _delete_event(backup, rel):
    backup.engine._handle_delete(SyncEvent(type="delete", source_path=str(backup.source / rel), pair=backup.pair))


def test_delete_events_of_a_lost_or_emptied_source_move_nothing(filled):
    for path in (filled.source / "a.txt", filled.source / "sub/b.txt"):
        path.unlink()
    _delete_event(filled, "a.txt")
    shutil.rmtree(filled.source)
    _delete_event(filled, "sub/b.txt")
    assert _backup_files(filled) == ALL


def test_a_single_deleted_file_still_goes_to_the_bin(filled):
    (filled.source / "a.txt").unlink()
    _delete_event(filled, "a.txt")
    assert filled.binned() == {"a.txt": "one"}


@pytest.mark.parametrize("lost", ["empty", "missing", "present"])
def test_the_recycle_bin_is_not_purged_while_the_source_is_gone(filled, lost):
    old = filled.dest / filled.config.recycle_bin_subdir / "2020-01-01_000000__only copy.txt"
    old.parent.mkdir()
    old.write_text("x")
    if lost != "present":
        shutil.rmtree(filled.source)
    if lost == "empty":
        filled.source.mkdir()
    filled.engine._purge()
    assert old.exists() == (lost != "present")


def _wait(condition, seconds=10):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.05)
    return False


def test_a_source_that_comes_back_is_watched_again(filled):
    watcher = filled.engine._watcher
    filled.scan()
    away = filled.source.with_name("away")
    assert _wait(lambda: any(e.is_alive() for e in watcher._observer.emitters))
    shutil.rmtree(filled.source)
    assert _wait(lambda: not any(e.is_alive() for e in watcher._observer.emitters)), "the watch did not end"
    filled.scan()
    away.mkdir()
    (away / "new.txt").write_text("x")
    os.rename(away, filled.source)
    filled.scan()
    (filled.source / "later.txt").write_text("y")
    events = filled.engine._event_queue
    assert _wait(lambda: not events.empty() and "later.txt" in events.get().source_path)


def test_icon_colours():
    assert _icon_state({"errors": ["x"], "warnings": ["y"]}, True)[0] == "error"
    assert _icon_state({}, True)[0] == "running"
    assert _icon_state({}, False)[0] == "stopped"
    centre = (32, 32)
    assert len({_icon(s).getpixel(centre) for s in ("running", "stopped", "warning", "error")}) == 4
