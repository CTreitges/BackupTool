"""Service and tray app never back up at the same time."""
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import file_copy
from config import Config, FolderPair
from engine_lock import EngineLock
from ipc import read_status
from sync_engine import SyncEngine
from tray_app import _icon_state
from watcher import SyncEvent


def _wait(condition, seconds=10):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.01)
    return False


def test_the_lock_is_counted_inside_one_engine(tmp_path):
    mine, other = EngineLock(tmp_path / "x.lock"), EngineLock(tmp_path / "x.lock")
    assert mine.enter() and mine.enter()
    mine.leave()
    assert mine.held and not other.enter()
    mine.leave()
    assert not mine.held and other.enter()
    other.leave()


def test_the_lock_of_a_killed_process_is_free_again(tmp_path):
    path = tmp_path / "x.lock"
    code = (
        "import sys, time; from pathlib import Path; from engine_lock import EngineLock\n"
        "print(EngineLock(Path(sys.argv[1])).enter(), flush=True); time.sleep(60)"
    )
    holder = subprocess.Popen(
        [sys.executable, "-c", code, str(path)], stdout=subprocess.PIPE, text=True,
        cwd=Path(__file__).resolve().parents[1])
    try:
        assert holder.stdout.readline().strip() == "True"
        assert not EngineLock(path).enter()
    finally:
        holder.kill()
        holder.wait()
        holder.stdout.close()
    assert _wait(EngineLock(path).enter), "Windows frees the lock shortly after the end of the process"


def test_a_lock_file_of_the_service_can_only_be_read(tmp_path, monkeypatch):
    path = tmp_path / "x.lock"
    path.write_bytes(b"")
    real = os.open

    def no_writing(name, flags, *args):
        if flags & os.O_RDWR:
            raise PermissionError(13, "no access")
        return real(name, flags, *args)

    monkeypatch.setattr("engine_lock.os.open", no_writing)
    lock = EngineLock(path)
    assert lock.enter()
    assert not EngineLock(path).enter()
    lock.leave()


@pytest.fixture
def engines(tmp_path, monkeypatch):
    """Service and tray app with the same settings, both quick."""
    for name, value in (("START_DELAY", 0), ("POLL_INTERVAL", 0.02), ("TAKEOVER_INTERVAL", 0.01)):
        monkeypatch.setattr(SyncEngine, name, value)
    source = tmp_path / "Docs"
    source.mkdir()
    (source / "a.txt").write_text("one")
    config = Config(folder_pairs=[FolderPair(source=str(source), destination=str(tmp_path / "target"))])
    made = [SyncEngine(config), SyncEngine(config, exclusive=True)]
    yield made
    for engine in made:
        if hasattr(engine, "_scheduler_thread"):
            engine.stop()


def _count_scans(monkeypatch, engine):
    scans = []
    real = engine._scan_all
    monkeypatch.setattr(engine, "_scan_all", lambda config: (scans.append(1), real(config)))
    engine._config.scan_interval_minutes = 0
    return scans


def test_the_service_steps_back_for_the_tray_app_and_returns(engines, monkeypatch):
    service, tray = engines
    by_service, by_tray = _count_scans(monkeypatch, service), _count_scans(monkeypatch, tray)
    service.start()
    assert _wait(lambda: by_service)
    tray.start()
    assert _wait(lambda: by_tray), "the tray app never took over"
    assert _wait(lambda: service._standby)
    before = len(by_service)
    seen = len(by_tray)
    assert _wait(lambda: len(by_tray) > seen + 3)
    assert len(by_service) == before, "both worked"
    tray.stop()
    assert _wait(lambda: len(by_service) > before), "the service did not go on"


def test_a_waiting_engine_neither_copies_nor_writes_the_status(engines, runtime_dir):
    service, tray = engines
    other = EngineLock()
    assert other.enter()
    try:
        (runtime_dir / "status.json").write_text('{"state": "from the other", "errors": []}')
        tray.start()
        service.start()
        time.sleep(0.3)
        assert tray.waiting
        assert read_status()["state"] == "from the other"
        assert not Path(tray._config.folder_pairs[0].destination).exists()
        assert "Another BackupTool process" in _icon_state(read_status(), True, tray.waiting)[1]
    finally:
        other.leave()
    assert _wait(lambda: not tray.waiting)
    assert _wait(lambda: (Path(tray._config.folder_pairs[0].destination) / "Docs/a.txt").exists())
    assert read_status()["state"] == "running"


def test_a_single_change_waits_for_the_other_process_too(engines):
    service, _ = engines
    pair = service._config.folder_pairs[0]
    for other_works in (True, False):
        other = EngineLock()
        assert other.enter()
        if not other_works:
            other.leave()
        service._event_queue.put(SyncEvent("upsert", str(Path(pair.source) / "a.txt"), pair))
        service._event_queue.put(SyncEvent("_stop", "", None))
        service._worker()
        assert (Path(pair.destination) / "Docs/a.txt").exists() != other_works
        if other_works:
            other.leave()


def test_a_running_copy_keeps_the_lock_beyond_stop(engines, monkeypatch):
    """Restart Sync: the new engine must not start next to a copy that is not finished."""
    _, tray = engines
    copying, go_on = threading.Event(), threading.Event()
    real = file_copy.shutil.copy2

    def slow(src, dst, **kwargs):
        copying.set()
        go_on.wait(10)
        return real(src, dst, **kwargs)

    monkeypatch.setattr(file_copy.shutil, "copy2", slow)
    tray.start()
    assert copying.wait(10)
    monkeypatch.setattr(tray._scheduler_thread, "join", lambda timeout=None: None)
    tray.stop()
    del tray._scheduler_thread
    assert not EngineLock().enter()
    go_on.set()
    lock = EngineLock()
    assert _wait(lock.enter)
    lock.leave()


def test_without_a_usable_lock_file_the_backup_still_runs(engines, monkeypatch, caplog):
    service, _ = engines

    def broken(*args):
        raise OSError(5, "disk error")

    monkeypatch.setattr("engine_lock.os.open", broken)
    for _ in range(3):
        assert service._run_job("Full scan", service._full_scan) is True
    assert (Path(service._config.folder_pairs[0].destination) / "Docs/a.txt").exists()
    assert caplog.text.count("Lock file not usable") == 1


def test_new_settings_end_the_running_scan(engines, monkeypatch):
    service, _ = engines
    old = service._config
    source = Path(old.folder_pairs[0].source)
    for i in range(5):
        (source / f"f{i}.txt").write_text("x")
    copied = []
    real = service._sync_file

    def sync_file(src, dest, pair):
        copied.append(src.name)
        real(src, dest, pair)
        service._use_config(Config())

    monkeypatch.setattr(service, "_sync_file", sync_file)
    service._full_scan()
    assert copied == ["a.txt"]
    assert service._status["last_full_scan"] is None
