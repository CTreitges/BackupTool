"""Junctions, names that are no Unicode, the tool's own folder, a shared log file."""
import logging
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import file_copy
import logger as logger_module
import tray_app
from config import PROGRAMDATA_DIR, Config, FolderPair
from engine_lock import open_lock_file, try_lock
from ipc import read_status
from logger import setup_logger
from sync_engine import SyncEngine
from tray_app import TrayApp
from watcher import SyncEvent


def _junction(link: Path, target: Path) -> None:
    subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)


@pytest.fixture
def locked_junction(backup, tmp_path, monkeypatch):
    """Windows puts such a junction into the documents: "My Music", listing it is refused."""
    music = tmp_path / "Music"
    music.mkdir()
    _junction(backup.source / "My Music", music)
    real = os.scandir

    def scandir(path):
        if str(path).endswith("My Music") and "source" in str(path):
            raise PermissionError(13, "no access")
        return real(path)

    monkeypatch.setattr(file_copy.os, "scandir", scandir)


def test_a_locked_junction_is_no_error_and_deleting_still_works(backup, locked_junction):
    gone = backup.write("old.txt", "old")
    backup.write("a.txt", "one")
    backup.scan()
    gone.unlink()
    backup.scan()
    assert backup.errors == []
    assert backup.binned() == {"old.txt": "old"}


def test_what_was_saved_behind_such_a_junction_stays(backup, locked_junction):
    """It may lead to a drive that is not there right now."""
    backup.write("a.txt", "one")
    saved = backup.dest / "My Music" / "song.txt"
    saved.parent.mkdir(parents=True)
    saved.write_text("x")
    backup.scan()
    assert saved.exists()
    assert "My Music" in backup.engine._status["warnings"][0]


def test_a_junction_to_a_folder_is_followed(backup, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    (other / "b.txt").write_text("two")
    _junction(backup.source / "link", other)
    backup.scan()
    assert (backup.dest / "link/b.txt").read_text() == "two"


def test_a_junction_back_up_ends(backup):
    backup.write("sub/a.txt", "one")
    _junction(backup.source / "sub" / "loop", backup.source)
    backup.scan()
    assert backup.errors == []
    assert [str(p.relative_to(backup.dest)) for p in backup.dest.rglob("*.txt")] == [os.path.join("sub", "a.txt")]


def test_a_circle_behind_a_junction_ends(backup, tmp_path):
    outside = tmp_path / "outside"
    (outside / "sub").mkdir(parents=True)
    (outside / "a.txt").write_text("one")
    _junction(outside / "sub" / "back1", outside)
    _junction(outside / "sub" / "back2", outside)
    _junction(backup.source / "link", outside)
    backup.scan()
    assert [str(p.relative_to(backup.dest)) for p in backup.dest.rglob("*.txt")] == [os.path.join("link", "a.txt")]


@pytest.mark.parametrize("outside", [False, True])
def test_two_folders_that_lead_to_each_other(backup, tmp_path, outside):
    """Two junctions in each: every way round would double the number of copies."""
    home = tmp_path / "outside" if outside else backup.source
    for name, other in (("A", "B"), ("B", "A")):
        (home / name).mkdir(parents=True)
        (home / name / f"{name}.txt").write_text(name)
    for name, other in (("A", "B"), ("B", "A")):
        for number in (1, 2):
            _junction(home / name / f"to{other}{number}", home / other)
    if outside:
        _junction(backup.source / "link", home)
    backup.scan()
    saved = [str(p.relative_to(backup.dest)).replace("\\", "/").removeprefix("link/") for p in backup.dest.rglob("*.txt")]
    assert sorted(saved) == ["A/A.txt", "A/toB1/B.txt", "A/toB2/B.txt", "B/B.txt", "B/toA1/A.txt", "B/toA2/A.txt"]
    assert backup.errors == []


@pytest.mark.parametrize("place", ["folder", "folder/inner"])
def test_what_a_junction_in_the_backup_leads_to_is_left_alone(backup, tmp_path, place):
    """Neither the deleted folder nor the recycle bin may reach through it."""
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    (foreign / "2020-01-01_000000__mine.txt").write_text("not from BackupTool")
    (foreign / "empty").mkdir()
    backup.write("keep.txt", "x")
    backup.scan()
    link = backup.dest / place
    link.parent.mkdir(parents=True, exist_ok=True)
    _junction(link, foreign)
    backup.engine._handle_delete(SyncEvent("delete", str(backup.source / "folder"), backup.pair))
    assert not (backup.dest / "folder").exists()
    for binned in (backup.dest / backup.config.recycle_bin_subdir).rglob("*__*"):
        if binned.is_junction():
            os.rename(binned, binned.with_name("2020-01-01_000000__link"))  # as if it had expired
    backup.engine._purge()
    assert sorted(p.name for p in foreign.iterdir()) == ["2020-01-01_000000__mine.txt", "empty"]
    assert backup.errors == []


def test_the_own_folder_is_never_backed_up(tmp_path):
    """The log line about a saved log would change the log, and so on without end."""
    (PROGRAMDATA_DIR / "backuptool.log").write_text("line")
    (PROGRAMDATA_DIR.parent / "other.txt").write_text("x")
    pair = FolderPair(source=str(PROGRAMDATA_DIR.parent), destination=str(tmp_path / "target"))
    engine = SyncEngine(Config(folder_pairs=[pair]))
    try:
        engine._full_scan()
        saved = {p.name for p in (tmp_path / "target").rglob("*") if p.is_file()}
        assert "other.txt" in saved and "backuptool.log" not in saved
        engine._handle_upsert = lambda event: pytest.fail("an event of the own folder was handled")
        engine._event_queue.put(SyncEvent("upsert", str(PROGRAMDATA_DIR / "backuptool.log"), pair))
        engine._event_queue.put(SyncEvent("_stop", "", None))
        engine._worker()
        assert engine._status["errors"] == []
    finally:
        engine._watcher._observer.stop()
        (PROGRAMDATA_DIR.parent / "other.txt").unlink()


@pytest.fixture
def bad_name(backup, monkeypatch):
    """A file whose name is no valid Unicode, and it cannot be copied."""
    name = "brief\ud800.txt"
    backup.write(name, "x")

    def copy2(src, dst, **kwargs):
        raise PermissionError(13, "in use")

    monkeypatch.setattr(file_copy.shutil, "copy2", copy2)
    return name


def test_a_name_that_is_no_unicode_reaches_the_status_and_the_log(backup, bad_name, clean_logging):
    setup_logger("backuptool", Config())
    backup.scan()
    assert bad_name in read_status()["errors"][0]
    assert "brief\\ud800.txt" in logger_module.LOG_PATH.read_text(encoding="utf-8")


def test_many_files_in_the_bin_that_cannot_be_deleted(backup, monkeypatch):
    backup.write("a.txt", "one")
    folder = backup.dest / backup.config.recycle_bin_subdir
    folder.mkdir(parents=True)
    for i in range(50):
        (folder / f"2020-01-01_000000__{i}.txt").write_text("x")

    def refuse(path):
        raise PermissionError(13, "in use")

    monkeypatch.setattr("recycle_bin.delete_file", refuse)
    backup.engine._purge()
    assert len(backup.errors) == SyncEngine.MAX_NAMED + 1


def test_the_icon_shows_errors_although_the_status_file_cannot_be_written(backup, monkeypatch, caplog):
    def refuse(*args, **kwargs):
        raise PermissionError(13, "no access")

    monkeypatch.setattr("sync_engine.write_status", refuse)
    backup.engine._add_error("event", "disk full")
    backup.engine._add_error("event", "disk full")
    assert caplog.text.count("Failed to write status.json") == 1
    app = object.__new__(TrayApp)
    app._icon = SimpleNamespace()
    app._engine_lock = tray_app.threading.Lock()
    app._engine = backup.engine
    app._start_error = ""
    app._update_icon()
    assert "ERROR" in app._icon.title


WRITER = """
import logging, sys
import logger
from config import Config
handler = logger.LogFile(logger.LOG_PATH, maxBytes=5_000, backupCount=60, encoding="utf-8")
logging.getLogger().addHandler(handler)
logging.getLogger().setLevel(logging.INFO)
print("ready", flush=True); sys.stdin.readline()
for i in range(400):
    logging.info("%s line %04d %s", sys.argv[1], i, "x" * 40)
"""


def test_two_processes_share_the_log_beyond_its_limit(runtime_dir):
    """One of them holds the file while the other one wants to rotate it."""
    for old in runtime_dir.glob("backuptool.log*"):
        old.unlink()
    writers = [
        subprocess.Popen([sys.executable, "-c", WRITER, name], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                         cwd=Path(__file__).resolve().parents[1])
        for name in ("service", "tray")
    ]
    for writer in writers:
        assert writer.stdout.readline().strip() == "ready"
    for writer in writers:
        writer.stdin.write("go\n")
        writer.stdin.flush()
    for writer in writers:
        writer.communicate(timeout=60)
    text = "".join(p.read_text(encoding="utf-8") for p in runtime_dir.glob("backuptool.log*"))
    assert (runtime_dir / "backuptool.log.5").exists(), "hardly rotated"
    assert not (runtime_dir / "backuptool.log.rolling").exists()
    missing = [f"{name} {i}" for name in ("service", "tray") for i in range(400) if f"{name} line {i:04} " not in text]
    assert missing == []


def test_a_rotation_that_was_cut_off_is_finished(runtime_dir):
    path = runtime_dir / "cut.log"
    path.write_text("new\n" + "z" * 300 + "\n")
    (runtime_dir / "cut.log.rolling").write_text("before the crash")
    (runtime_dir / "cut.log.1").write_text("older")
    handler = logger_module.LogFile(path, maxBytes=200, backupCount=3, encoding="utf-8")
    try:
        for i in range(2):
            handler.emit(logging.LogRecord("x", logging.INFO, "", 0, f"line {i}", (), None))
        assert (runtime_dir / "cut.log.3").read_text() == "older"
        assert (runtime_dir / "cut.log.2").read_text() == "before the crash"
        assert (runtime_dir / "cut.log.1").read_text().startswith("new")
        assert "line 1" in path.read_text()
    finally:
        handler.close()
        for old in runtime_dir.glob("cut.log*"):
            old.unlink()


def test_the_log_is_written_although_the_lock_is_stuck(runtime_dir):
    handler = logger_module.LogFile(runtime_dir / "stuck.log", encoding="utf-8")
    other = open_lock_file(runtime_dir / "stuck.log.lock")
    assert try_lock(other)
    try:
        handler.emit(logging.LogRecord("x", logging.INFO, "", 0, "still here", (), None))
        assert "still here" in (runtime_dir / "stuck.log").read_text()
    finally:
        os.close(other)
        handler.close()
        for old in runtime_dir.glob("stuck.log*"):
            old.unlink()


def test_a_log_that_is_open_elsewhere_is_written_on(runtime_dir):
    path = runtime_dir / "held.log"
    handler = logger_module.LogFile(path, maxBytes=200, backupCount=2, encoding="utf-8")
    record = lambda i: logging.LogRecord("x", logging.INFO, "", 0, f"line {i} {'y' * 40}", (), None)  # noqa: E731
    try:
        handler.emit(record(0))
        with open(path, encoding="utf-8"):
            for i in range(1, 20):
                handler.emit(record(i))
        text = path.read_text(encoding="utf-8")
        assert all(f"line {i} " in text for i in range(20))
        handler.emit(record(20))
        assert (runtime_dir / "held.log.1").exists()
    finally:
        handler.close()
        for old in runtime_dir.glob("held.log*"):
            old.unlink()
