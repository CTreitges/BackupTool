"""A changed file never costs the only backup: the old version goes to the recycle bin first."""
import os
import shutil
import stat

import pytest

import file_copy
from watcher import SyncEvent


def _event(backup, kind, rel, old=""):
    return SyncEvent(
        type=kind,
        source_path=str(backup.source / rel),
        pair=backup.pair,
        old_path=str(backup.source / old) if old else "",
    )


def _leftovers(backup):
    return [p.name for p in backup.dest.rglob("~bt-*")]


@pytest.fixture(params=["scan", "event"])
def update(request, backup):
    """Bring the backup up to date, by the full scan or by a watcher event."""
    if request.param == "scan":
        return lambda rel: backup.scan()
    return lambda rel: backup.engine._handle_upsert(_event(backup, "upsert", rel))


def test_the_old_version_is_kept(backup, update):
    backup.write("sub/a.txt", "good text", age=60)
    update("sub/a.txt")
    backup.write("sub/a.txt", "")  # emptied by mistake
    update("sub/a.txt")
    assert (backup.dest / "sub/a.txt").read_text() == ""
    assert backup.binned() == {"sub/a.txt": "good text"}
    assert _leftovers(backup) == []


def test_read_only_files_are_updated_too(backup, update):
    source = backup.write("a.txt", "one", age=60)
    source.chmod(stat.S_IREAD)
    update("a.txt")
    source.chmod(stat.S_IWRITE)
    backup.write("a.txt", "two!").chmod(stat.S_IREAD)
    update("a.txt")
    assert (backup.dest / "a.txt").read_text() == "two!"
    assert backup.binned() == {"a.txt": "one"}
    assert backup.errors == []


def test_same_content_with_a_new_time_makes_no_version(backup, update):
    source = backup.write("a.txt", "one", age=3600)
    update("a.txt")
    os.utime(source)
    update("a.txt")
    assert backup.binned() == {}
    assert abs((backup.dest / "a.txt").stat().st_mtime - source.stat().st_mtime) < 1


def _copy_that(monkeypatch, action):
    real = shutil.copy2

    def copy2(src, dst, **kwargs):
        real(src, dst, **kwargs)
        action(src, dst)

    monkeypatch.setattr(file_copy.shutil, "copy2", copy2)


def _cut_off(src, dst):
    with open(dst, "r+b") as handle:
        handle.truncate(1)


def _connection_lost(src, dst):
    raise OSError(64, "network name no longer available")


@pytest.mark.parametrize("trouble", [_cut_off, _connection_lost])
def test_a_failed_copy_leaves_the_old_backup_in_place(backup, monkeypatch, trouble):
    backup.write("a.txt", "good text", age=60)
    backup.scan()
    backup.write("a.txt", "new text!!")
    _copy_that(monkeypatch, trouble)
    backup.scan()
    assert (backup.dest / "a.txt").read_text() == "good text"
    assert backup.binned() == {}
    assert _leftovers(backup) == []
    assert backup.errors


def test_the_old_backup_comes_back_if_the_last_step_fails(backup, monkeypatch):
    backup.write("a.txt", "good text", age=60)
    backup.scan()
    backup.write("a.txt", "new text!!")
    real = os.rename

    def rename(src, dst):
        if "~bt-" in str(src):
            raise PermissionError(13, "in use")
        real(src, dst)

    monkeypatch.setattr(file_copy.os, "rename", rename)
    backup.scan()
    assert (backup.dest / "a.txt").read_text() == "good text"
    assert backup.binned() == {}
    assert _leftovers(backup) == []


def test_a_file_written_to_while_it_is_copied_is_copied_again(backup, monkeypatch):
    source = backup.write("a.txt", "one", age=60)
    changes = ["two"]

    def change_once(src, dst):
        if changes:
            source.write_text(changes.pop())

    _copy_that(monkeypatch, change_once)
    backup.scan()
    backup.scan()
    assert (backup.dest / "a.txt").read_text() == "two"


def test_rename_onto_an_existing_name_keeps_both(backup):
    backup.write("new.txt", "new", age=60)
    backup.write("report.txt", "old report", age=60)
    backup.scan()
    os.replace(backup.source / "new.txt", backup.source / "report.txt")
    backup.engine._handle_move(_event(backup, "move", "report.txt", old="new.txt"))
    assert (backup.dest / "report.txt").read_text() == "new"
    assert not (backup.dest / "new.txt").exists()
    assert backup.binned() == {"report.txt": "old report"}


def test_rename_that_only_changes_the_case_makes_no_version(backup):
    backup.write("report.txt", "text", age=60)
    backup.scan()
    os.rename(backup.source / "report.txt", backup.source / "Report.txt")
    backup.engine._handle_move(_event(backup, "move", "Report.txt", old="report.txt"))
    assert [p.name for p in backup.dest.iterdir()] == ["Report.txt"]
    assert backup.binned() == {}


def test_saving_through_a_temp_file_keeps_the_old_version(backup):
    """Office writes ~x.tmp and renames it to the document."""
    backup.write("doc.txt", "yesterday", age=60)
    backup.scan()
    backup.write("~x.tmp", "today")
    os.replace(backup.source / "~x.tmp", backup.source / "doc.txt")
    backup.engine._handle_move(_event(backup, "move", "doc.txt", old="~x.tmp"))
    assert (backup.dest / "doc.txt").read_text() == "today"
    assert backup.binned() == {"doc.txt": "yesterday"}


def test_long_paths_still_fit_into_the_recycle_bin(backup):
    folder = file_copy.long_path(backup.source / ("d" * 60) / ("e" * 60))
    folder.mkdir(parents=True)
    name = "f" * (250 - len(str(backup.dest / ("d" * 60) / ("e" * 60)))) + ".txt"
    for text in ("one", "second"):
        (folder / name).write_text(text)
        backup.scan()
        assert backup.errors == []
    root = file_copy.long_path(backup.dest / backup.config.recycle_bin_subdir)
    assert [p.read_text() for p in root.rglob("*.txt")] == ["one"]
