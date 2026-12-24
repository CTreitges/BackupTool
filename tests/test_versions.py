"""A changed file never costs the only backup: the old version goes to the recycle bin first."""
import os
import shutil
import stat
import threading
import time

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
    """The copy holds the old content and already the new time, as copy2 reads the time last."""
    source = backup.write("a.txt", "one", age=60)
    changes = ["two"]

    def change_once(src, dst):
        if changes:
            soon = source.stat().st_mtime_ns + 5_000_000
            source.write_text(changes.pop())
            os.utime(source, ns=(soon, soon))
            shutil.copystat(src, dst)

    _copy_that(monkeypatch, change_once)
    backup.scan()
    backup.scan()
    assert (backup.dest / "a.txt").read_text() == "two"


@pytest.mark.parametrize("by_rename", [False, True])
@pytest.mark.parametrize("whole_seconds", [False, True])
def test_two_saves_within_a_second(backup, whole_seconds, by_rename):
    """Same size, nearly the same time: the second one was never saved. A NAS may keep whole seconds only."""
    source = backup.write("a.txt", "AAAA", age=60)
    backup.engine._handle_upsert(_event(backup, "upsert", "a.txt"))
    if by_rename:
        backup.write("a.new", "BBBB")
    start = source.stat().st_mtime_ns // 1_000_000_000 * 1_000_000_000
    dest = backup.dest / "a.txt"
    os.utime(dest, ns=(start, start if whole_seconds else start + 100_000_000))
    if by_rename:
        os.replace(backup.source / "a.new", source)
    else:
        source.write_text("BBBB")
    os.utime(source, ns=(start, start + 600_000_000))
    if by_rename:
        backup.engine._handle_move(_event(backup, "move", "a.txt", old="a.new"))
    else:
        backup.engine._handle_upsert(_event(backup, "upsert", "a.txt"))
    assert dest.read_text() == "BBBB"


def test_a_drive_with_whole_seconds_is_not_read_again_on_every_scan(backup, monkeypatch):
    source = backup.write("a.txt", "AAAA", age=60)
    backup.scan()
    start = source.stat().st_mtime_ns // 1_000_000_000 * 1_000_000_000
    os.utime(source, ns=(start, start + 600_000_000))
    os.utime(backup.dest / "a.txt", ns=(start, start))
    monkeypatch.setattr(file_copy.filecmp, "cmp", lambda *a, **k: pytest.fail("compared the content"))
    backup.scan()


def test_versions_of_the_same_second_are_all_kept(backup):
    for i in range(4):
        backup.write("a.txt", "x" * (i + 1))
        backup.engine._handle_upsert(_event(backup, "upsert", "a.txt"))
    texts = sorted(p.read_text() for p in (backup.dest / "__RecycleBin__").rglob("*") if p.is_file())
    assert texts == ["x", "xx", "xxx"]


def test_scan_and_event_at_once_make_one_version(backup, monkeypatch):
    backup.write("a.txt", "old", age=60)
    backup.scan()
    backup.write("a.txt", "newer")
    copying = threading.Event()
    _copy_that(monkeypatch, lambda src, dst: (copying.set(), time.sleep(0.3)))
    scan = threading.Thread(target=backup.scan)
    scan.start()
    assert copying.wait(10)
    backup.engine._handle_upsert(_event(backup, "upsert", "a.txt"))
    scan.join()
    assert [p.read_text() for p in (backup.dest / "__RecycleBin__").rglob("*") if p.is_file()] == ["old"]


def test_only_one_full_scan_at_a_time(backup, monkeypatch):
    """New settings start one while the scheduler may be busy with another."""
    running, most = [], []

    def scan_all(config):
        running.append(1)
        most.append(len(running))
        time.sleep(0.1)
        running.pop()

    monkeypatch.setattr(backup.engine, "_scan_all", scan_all)
    scans = [threading.Thread(target=backup.scan) for _ in range(3)]
    for scan in scans:
        scan.start()
    for scan in scans:
        scan.join()
    assert most == [1, 1, 1]


def test_a_version_named_meta_json_stays_for_its_time(backup):
    backup.write("photo.meta.json", "one", age=60)
    backup.scan()
    backup.write("photo.meta.json", "second")
    backup.scan()
    backup.engine._purge()
    assert backup.binned() == {"photo.meta.json": "one"}


PHOTO = "2020-05-01_143022.jpg"


def test_photos_of_a_deleted_folder_are_not_purged_at_once(backup):
    """Their names look like the time the recycle bin puts in front."""
    backup.write("keep.txt", "x")
    photo = backup.write(f"trip/day1/{PHOTO}", "photo")
    backup.scan()
    shutil.rmtree(photo.parents[1])
    backup.engine._handle_delete(_event(backup, "delete", "trip"))  # Windows reports the folder, not its files
    backup.engine._purge()
    assert backup.binned() == {f"trip/day1/{PHOTO}": "photo"}
    assert not (backup.dest / "trip").exists()


def test_a_folder_moved_to_the_bin_by_an_older_version(backup):
    backup.write("keep.txt", "x")
    recycle = backup.dest / "__RecycleBin__"
    young = "2999-01-01_000000__young"
    stay = {f"{young}/{PHOTO}", f"{young}/2020-01-01_000000__a.jpg", "2020-01-01_000000__album/2999-01-01_000000__b.jpg"}
    for rel in {f"2020-01-01_000000__old/{PHOTO}", *stay}:
        (recycle / rel).parent.mkdir(parents=True, exist_ok=True)
        (recycle / rel).write_text("photo")
    backup.engine._purge()
    assert {str(p.relative_to(recycle)).replace("\\", "/") for p in recycle.rglob("*.jpg")} == stay


@pytest.mark.parametrize("way", ["scan", "event"])
def test_folder_becomes_file_and_back(backup, way):
    backup.write("keep.txt", "x")

    def update(rel):
        backup.scan() if way == "scan" else backup.engine._handle_upsert(_event(backup, "upsert", rel))

    backup.write("thing/a.txt", "inside")
    update("thing/a.txt")
    shutil.rmtree(backup.source / "thing")
    backup.write("thing", "a file")
    update("thing")
    assert (backup.dest / "thing").read_text() == "a file"
    (backup.source / "thing").unlink()
    backup.write("thing/b.txt", "again")
    update("thing/b.txt")
    assert (backup.dest / "thing/b.txt").read_text() == "again"
    assert backup.binned() == {"thing/a.txt": "inside", "thing": "a file"}
    assert backup.errors == []


def test_a_recycle_bin_on_another_drive(backup, monkeypatch, tmp_path):
    """Only possible by hand in config.json, but it worked before."""
    backup.config.recycle_bin_subdir = str(tmp_path / "other drive")
    real = os.rename

    def rename(src, dst):
        if "other drive" in str(dst):
            exc = OSError(17, "other drive")
            exc.winerror = 17
            raise exc
        real(src, dst)

    monkeypatch.setattr("recycle_bin.os.rename", rename)
    backup.write("a.txt", "one", age=60)
    backup.scan()
    (backup.dest / "a.txt").chmod(stat.S_IREAD)
    backup.write("a.txt", "second")
    backup.scan()
    assert backup.errors == []
    assert [p.read_text() for p in (tmp_path / "other drive").rglob("*") if p.is_file()] == ["one"]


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
