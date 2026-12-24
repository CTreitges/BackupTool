"""The scheduler survives every failure, and a failure is visible."""
import stat
import time

import pytest

import recycle_bin
from config import Config
from recycle_bin import RecycleBin
from sync_engine import SyncEngine

EXPIRED = "2020-01-01_000000__old.txt"


def _bin_file(backup, name=EXPIRED, read_only=False):
    backup.write("still there.txt", "x")  # an empty source keeps its recycle bin
    folder = backup.dest / backup.config.recycle_bin_subdir
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text("old")
    if read_only:
        path.chmod(stat.S_IREAD)
    return path


def test_expired_read_only_file_is_deleted(backup):
    expired = _bin_file(backup, read_only=True)
    young = _bin_file(backup, name="2999-01-01_000000__young.txt")
    backup.engine._purge()
    assert not expired.exists()
    assert young.exists()
    assert backup.errors == []


def test_a_file_that_cannot_be_deleted_is_named_and_the_rest_goes(backup, monkeypatch):
    locked = _bin_file(backup, name="2020-01-01_000000__locked.txt")
    other = _bin_file(backup, name="2020-01-02_000000__other.txt")
    real = recycle_bin.delete_file

    def refuse(path):
        if path.name == locked.name:
            raise PermissionError(13, "in use")
        real(path)

    monkeypatch.setattr(recycle_bin, "delete_file", refuse)
    backup.engine._purge()
    assert not other.exists()
    assert len(backup.errors) == 1 and "locked.txt" in backup.errors[0]

    monkeypatch.setattr(recycle_bin, "delete_file", real)
    backup.engine._purge()
    assert backup.errors == [], "the message goes once the file is gone"


@pytest.fixture
def quick_engine(monkeypatch):
    monkeypatch.setattr(SyncEngine, "START_DELAY", 0, raising=False)
    monkeypatch.setattr(SyncEngine, "POLL_INTERVAL", 0.01, raising=False)
    monkeypatch.setattr("sync_engine.time.sleep", lambda seconds: None)
    engine = SyncEngine(Config(scan_interval_minutes=0))
    yield engine
    engine.stop()


def _wait(condition, seconds=5):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.01)
    return False


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
@pytest.mark.parametrize("job", ["_purge", "_full_scan"])
def test_the_scheduler_goes_on_after_a_failed_job(quick_engine, monkeypatch, job):
    calls = []

    def fail():
        calls.append(1)
        raise PermissionError(13, "no access")

    monkeypatch.setattr(quick_engine, job, fail)
    scans = []
    if job == "_purge":
        monkeypatch.setattr(quick_engine, "_full_scan", lambda: scans.append(1))
    quick_engine.start()
    assert _wait(lambda: calls), "the failing job never ran"
    assert _wait(lambda: len(scans) > 3 or len(calls) > 3), "no further scan after the failure"
    assert quick_engine._scheduler_thread.is_alive()
    assert any("no access" in msg for msg in quick_engine._status["errors"])


def test_event_errors_stay_until_the_next_scan_is_done(backup, monkeypatch):
    backup.write("a.txt", "one")
    backup.engine._add_error("event", "Event upsert failed: a.txt")
    seen = []
    real = backup.engine._scan_pair

    def scan_pair(*args):
        backup.engine._flush_status()
        seen.append(list(backup.errors))
        return real(*args)

    monkeypatch.setattr(backup.engine, "_scan_pair", scan_pair)
    backup.scan()
    assert seen == [["Event upsert failed: a.txt"]]
    assert backup.errors == []


def test_purge_keeps_files_without_a_time_in_the_name(tmp_path):
    foreign = tmp_path / "notes from the user.txt"
    foreign.write_text("mine")
    assert RecycleBin(Config(), tmp_path).purge_expired() == []
    assert foreign.exists()
