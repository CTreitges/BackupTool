"""One file that cannot be handled does not stop the folder pair, and it is named."""
import file_copy
import sync_engine
from sync_engine import SyncEngine


def _block(monkeypatch, *names):
    """copy2 fails for these file names, as for a file another program has locked."""
    real = file_copy.shutil.copy2

    def copy2(src, dst, **kwargs):
        if src.name in names:
            raise PermissionError(13, "file is in use")
        return real(src, dst, **kwargs)

    monkeypatch.setattr(file_copy.shutil, "copy2", copy2)


def test_the_other_files_are_copied_and_the_bad_one_is_named(backup, monkeypatch, caplog):
    for i in range(10):
        backup.write(f"f{i}.txt", str(i))
    _block(monkeypatch, "f3.txt")
    backup.scan()
    copied = {p.name for p in backup.dest.glob("*.txt")}
    assert copied == {f"f{i}.txt" for i in range(10)} - {"f3.txt"}
    assert len(backup.errors) == 1
    assert "f3.txt" in backup.errors[0] and "file is in use" in backup.errors[0]
    assert "f3.txt" in caplog.text
    status = backup.engine._status["pair_status"][backup.pair.id]
    assert status["state"] == "error" and "last_sync" not in status


def test_the_message_goes_when_the_file_is_copied(backup, monkeypatch):
    backup.write("a.txt", "one")
    with monkeypatch.context() as patch:
        _block(patch, "a.txt")
        backup.scan()
    assert backup.errors
    backup.scan()
    assert backup.errors == []
    status = backup.engine._status["pair_status"][backup.pair.id]
    assert status["state"] == "idle" and status["error"] == "" and status["last_sync"]


def test_many_bad_files_are_counted_not_all_listed(backup, monkeypatch, caplog):
    names = [f"f{i:03}.txt" for i in range(SyncEngine.MAX_NAMED + 7)]
    for name in names:
        backup.write(name, "x")
    _block(monkeypatch, *names)
    backup.scan()
    assert len(backup.errors) == SyncEngine.MAX_NAMED + 1
    assert "7 more" in backup.errors[-1]
    assert all(name in caplog.text for name in names)


def test_deleted_files_are_still_handled_after_a_bad_file(backup, monkeypatch):
    gone = backup.write("gone.txt", "text")
    backup.write("keep.txt", "text")
    backup.scan()
    gone.unlink()
    backup.write("bad.txt", "x")
    _block(monkeypatch, "bad.txt")
    backup.scan()
    assert backup.binned() == {"gone.txt": "text"}


def test_a_file_deleted_during_the_scan_is_no_error(backup, monkeypatch):
    source = backup.write("a.txt", "one")

    def vanish(src, dst, **kwargs):
        source.unlink()
        raise FileNotFoundError(2, "not found")

    monkeypatch.setattr(file_copy.shutil, "copy2", vanish)
    backup.scan()
    assert backup.errors == []


def test_an_unreadable_folder_is_reported_and_its_backup_stays(backup, monkeypatch):
    backup.write("private/a.txt", "text")
    backup.write("b.txt", "text")
    backup.scan()
    real = sync_engine.list_files

    def without_private(root, **kwargs):
        found = real(root, **kwargs)
        if root == file_copy.long_path(backup.source):
            return file_copy.Listing({f for f in found.files if not f.startswith("private")}, ["private"], [])
        return found

    monkeypatch.setattr(sync_engine, "list_files", without_private)
    # Even the second look says the file is gone.
    real_exists = sync_engine.Path.exists
    lost = file_copy.long_path(backup.source / "private")
    monkeypatch.setattr(sync_engine.Path, "exists", lambda p, **k: p.parent != lost and real_exists(p, **k))
    backup.scan()
    assert (backup.dest / "private/a.txt").is_file()
    assert any("private" in msg for msg in backup.errors)


def test_list_files_names_folders_it_cannot_read(tmp_path, monkeypatch):
    (tmp_path / "ok").mkdir()
    (tmp_path / "ok/a.txt").write_text("a")
    (tmp_path / "locked").mkdir()
    real = file_copy.os.scandir

    def scandir(path):
        if str(path).endswith("locked"):
            raise PermissionError(13, "no access")
        return real(path)

    monkeypatch.setattr(file_copy.os, "scandir", scandir)
    found = file_copy.list_files(tmp_path)
    assert {f.replace("\\", "/") for f in found.files} == {"ok/a.txt"}
    assert found.unreadable == ["locked"] and found.skipped == []


def test_a_cut_off_copy_is_cleaned_up(backup):
    backup.write("a.txt", "one")
    backup.dest.mkdir(parents=True)
    (backup.dest / "~bt-0123abcd.part").write_text("half")
    backup.scan()
    assert [p.name for p in backup.dest.iterdir()] == ["a.txt"]


def test_a_destination_that_is_gone_is_one_message(backup, monkeypatch):
    for i in range(5):
        backup.write(f"f{i}.txt", "x")
    backup.target.write_text("a file, no folder")  # mkdir below it fails, like on a drive that is not there
    backup.scan()
    assert len(backup.errors) == 1 and "Destination not reachable" in backup.errors[0]


def test_a_destination_lost_during_the_scan_ends_the_pair(backup, monkeypatch):
    for i in range(5):
        backup.write(f"f{i}.txt", "x")
    tries = []

    def lose(src, dst, **kwargs):
        tries.append(src.name)
        backup.dest.rmdir()
        raise OSError(64, "network name no longer available")

    monkeypatch.setattr(file_copy.shutil, "copy2", lose)
    backup.scan()
    assert tries == ["f0.txt"]
    assert len(backup.errors) == 1 and "Destination not reachable" in backup.errors[0]
