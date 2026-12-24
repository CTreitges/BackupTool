"""A source that Windows does not let us watch or read costs only its own pair the backup."""
from types import SimpleNamespace

import pytest

import file_copy
import tray_app
from config import Config, FolderPair, save_config
from engine_lock import EngineLock
from ipc import read_status
from sync_engine import SyncEngine
from tray_app import TrayApp, _icon_state


@pytest.fixture
def two_sources(tmp_path, monkeypatch):
    """"Locked" exists, but neither watching nor listing it is allowed."""
    monkeypatch.setattr(SyncEngine, "START_DELAY", 0)
    monkeypatch.setattr(SyncEngine, "POLL_INTERVAL", 0.02)
    pairs = []
    for name in ("Locked", "Good"):
        source = tmp_path / name
        source.mkdir()
        (source / "a.txt").write_text(name)
        pairs.append(FolderPair(source=str(source), destination=str(tmp_path / "target")))
    config = Config(folder_pairs=pairs)
    allowed = SimpleNamespace(value=False)
    real_list = file_copy.os.scandir

    def scandir(path):
        if not allowed.value and str(path).rstrip("\\").endswith("Locked"):
            raise PermissionError(5, "Access is denied")
        return real_list(path)

    monkeypatch.setattr(file_copy.os, "scandir", scandir)

    def refuse(engine):
        observer = engine._watcher._observer
        real = observer.schedule

        def schedule(handler, path, **kwargs):
            if not allowed.value and path.endswith("Locked"):
                raise OSError(5, "Access is denied")
            return real(handler, path, **kwargs)

        observer.schedule = schedule
        return engine

    return SimpleNamespace(config=config, allowed=allowed, refuse=refuse, target=tmp_path / "target")


def test_the_other_pair_is_backed_up_and_the_locked_one_is_red(two_sources):
    engine = two_sources.refuse(SyncEngine(two_sources.config))
    try:
        for _ in range(2):
            engine._full_scan()
        assert (two_sources.target / "Good/a.txt").exists()
        assert len(engine._status["errors"]) == 1
        assert "Locked" in engine._status["errors"][0] and "not readable" in engine._status["errors"][0]
        two_sources.allowed.value = True
        engine._full_scan()
        assert (two_sources.target / "Locked/a.txt").exists()
        assert engine._status["errors"] == []
        assert len(engine._watcher._watches) == 2
    finally:
        engine._watcher._observer.stop()


@pytest.fixture
def app():
    made = object.__new__(TrayApp)
    made._icon = SimpleNamespace()
    made._engine = None
    made._start_error = ""
    made._engine_lock = tray_app.threading.Lock()
    made._last_config_mtime = 0.0
    return made


def test_the_tray_app_starts_with_a_locked_source(two_sources, app, monkeypatch):
    save_config(two_sources.config)
    real = SyncEngine.start
    monkeypatch.setattr(SyncEngine, "start", lambda engine: real(two_sources.refuse(engine)))
    app._start_embedded_engine()
    try:
        assert app._engine is not None and app._engine._scheduler_thread.is_alive()
    finally:
        app._stop_embedded_engine()


def test_a_failed_start_is_red_and_gives_the_lock_back(two_sources, app, monkeypatch):
    save_config(two_sources.config)

    def fail(engine, state):
        if state == "running":
            raise RuntimeError("no more threads")

    with monkeypatch.context() as patch:
        patch.setattr(SyncEngine, "_set_state", fail)
        app._start_embedded_engine()
    app._update_icon()
    assert app._engine is None
    assert "ERROR" in app._icon.title
    service = EngineLock()
    assert service.enter(), "the service must be able to go on"
    service.leave()
    app._restart_embedded_engine()
    try:
        assert app._engine is not None and not app._engine.waiting
        app._update_icon()
        assert _icon_state(read_status(), True)[0] != "stopped"
        assert app._start_error == ""
    finally:
        app._stop_embedded_engine()
