"""Pairs whose backup folders overlap must not clear away each other's files."""
import os
import subprocess
from types import SimpleNamespace

import pytest

import settings_gui
from config import Config, FolderPair, load_config, save_config
from ipc import read_status
from pair_check import pair_conflicts, pair_notes
from settings_gui import SettingsWindow
from sync_engine import SyncEngine
from tray_app import _icon_state
from watcher import SyncEvent


def _pair(source, destination, enabled=True):
    return FolderPair(source=str(source), destination=str(destination), enabled=enabled)


def _judge(*pairs):
    """'conflict', 'note' or 'ok' for each pair."""
    config = Config(folder_pairs=list(pairs))
    conflicts, notes = pair_conflicts(config), pair_notes(config)
    return ["conflict" if p.id in conflicts else "note" if p.id in notes else "ok" for p in pairs]


@pytest.mark.parametrize(
    "pairs, expected",
    [
        ([("C:/A/Docs", "X:/Bak"), ("C:/A/Pics", "X:/Bak")], ["ok", "ok"]),
        ([("C:/A/Docs", "X:/Bak"), ("C:/B/Docs", "X:/Bak2")], ["ok", "ok"]),
        ([("C:/A/Docs", "X:/Bak"), ("C:/B/Docs", "X:/Bak")], ["conflict", "conflict"]),
        ([("C:/A/Docs", "X:/Bak"), ("C:/B/docs/", "x:/bak/")], ["conflict", "conflict"]),
        ([("C:/A/Docs", "X:/Bak"), ("C:/B/Sub", "X:/Bak/Docs")], ["conflict", "conflict"]),
        ([("C:/A/Docs", "X:/Bak"), ("C:/A/Docs", "Y:/Bak")], ["ok", "ok"]),
        ([("D:/", "X:/Bak")], ["note"]),
        ([("//nas/share", "X:/Bak")], ["note"]),
        ([("D:/", "X:/Bak"), ("C:/Docs", "X:/Bak")], ["conflict", "conflict"]),
        ([("D:/", "D:/Bak")], ["conflict"]),
        ([("C:/Docs", "C:/")], ["conflict"]),
        ([("C:/Docs", "C:/Docs/Backup")], ["conflict"]),
        ([("C:/Docs/Docs", "C:/")], ["conflict"]),
        ([("C:/A/Docs", "D:/"), ("D:/Docs/Mine", "E:/Bak")], ["conflict", "ok"]),
        ([("C:/A/Docs", "X:/Bak"), ("X:/Bak", "Y:/Second")], ["ok", "ok"]),
        ([("C:/A/Docs", "X:/Bak"), ("X:/Bak/Docs", "Y:/Second")], ["ok", "ok"]),
        ([("C:/A", "X:/"), ("X:/", "C:/A")], ["conflict", "conflict"]),
        ([("C:/A", "D:/B"), ("D:/B", "E:/C"), ("E:/C", "C:/A")], ["conflict"] * 3),
    ],
)
def test_which_pairs_get_in_each_others_way(pairs, expected):
    assert _judge(*(_pair(s, d) for s, d in pairs)) == expected


def test_a_switched_off_pair_with_the_same_folder():
    old, new = _pair("C:/A/Docs", "X:/Bak", enabled=False), _pair("D:/Docs", "X:/Bak")
    assert _judge(old, new) == ["ok", "note"]


def test_a_switched_off_pair_whose_source_lies_in_the_backup():
    """Its files are not ours, so nothing may be cleared there."""
    assert _judge(_pair("C:/A/Docs", "D:/"), _pair("D:/Docs/Mine", "E:/Bak", enabled=False)) == ["note", "ok"]
    assert _judge(_pair("C:/A/Docs", "D:/"), _pair("D:/Docs", "E:/Bak", enabled=False)) == ["ok", "ok"]


def test_the_backup_of_a_backup(tmp_path):
    source = tmp_path / "Docs"
    source.mkdir()
    (source / "a.txt").write_text("one")
    pairs = [_pair(source, tmp_path / "disk"), _pair(tmp_path / "disk/Docs", tmp_path / "nas")]
    engine = SyncEngine(Config(folder_pairs=pairs))
    try:
        engine._full_scan()
        engine._full_scan()
        assert (tmp_path / "nas/Docs/a.txt").read_text() == "one"
        assert engine._status["errors"] == []
    finally:
        engine._watcher._observer.stop()


@pytest.fixture
def two(tmp_path):
    """Two sources named Docs with the same destination."""
    pairs = []
    for name in ("A", "B"):
        source = tmp_path / name / "Docs"
        source.mkdir(parents=True)
        (source / f"{name}.txt").write_text(name)
        pairs.append(_pair(source, tmp_path / "target"))
    engine = SyncEngine(Config(folder_pairs=pairs))
    yield SimpleNamespace(engine=engine, pairs=pairs, dest=tmp_path / "target" / "Docs", root=tmp_path)
    engine._watcher._observer.stop()


def _files(folder):
    return {str(p.relative_to(folder)).replace("\\", "/") for p in folder.rglob("*") if p.is_file()}


def test_colliding_pairs_are_refused_and_nothing_is_touched(two):
    two.dest.mkdir(parents=True)
    (two.dest / "A.txt").write_text("backup of A")
    (two.dest / "B.txt").write_text("backup of B")
    two.engine._full_scan()
    assert _files(two.dest) == {"A.txt", "B.txt"}
    assert (two.dest / "A.txt").read_text() == "backup of A"
    assert len(two.engine._status["errors"]) == 2
    assert _icon_state(read_status(), True)[0] == "error"


def test_the_same_destination_under_two_names(two):
    """A drive letter and a network path, here a junction."""
    target = two.root / "target"
    (target / "Docs").mkdir(parents=True)
    subprocess.run(["cmd", "/c", "mklink", "/J", str(two.root / "Z"), str(target)], check=True, capture_output=True)
    two.pairs[1].destination = str(two.root / "Z")
    two.engine._use_config(Config(folder_pairs=two.pairs))
    two.engine._full_scan()
    assert _files(two.dest) == set()
    assert len(two.engine._status["errors"]) == 2


def test_a_drive_that_numbers_no_files_makes_no_conflict(two, monkeypatch):
    two.pairs[1].destination = str(two.root / "second")
    for name in ("target", "second"):
        (two.root / name / "Docs").mkdir(parents=True)
    monkeypatch.setattr("pair_check.os.stat", lambda path: os.stat_result((0o40777, 0, 0, 1, 0, 0, 0, 0, 0, 0)))
    config = Config(folder_pairs=two.pairs)
    assert pair_conflicts(config, look=True) == {}


def test_events_and_purge_of_refused_pairs_do_nothing(two):
    old = two.dest / "__RecycleBin__" / "2020-01-01_000000__of the other.txt"
    old.parent.mkdir(parents=True)
    old.write_text("x")
    assert not two.engine._is_active(two.pairs[0])
    two.engine._purge()
    assert old.exists()


def test_switching_one_off_keeps_the_backup_of_the_other(two):
    two.pairs[0].enabled = False
    two.dest.mkdir(parents=True)
    (two.dest / "A.txt").write_text("backup of A")
    two.engine._use_config(Config(folder_pairs=two.pairs))
    two.engine._full_scan()
    assert _files(two.dest) == {"A.txt", "B.txt"}
    assert two.engine._status["errors"] == []
    assert _icon_state(read_status(), True)[0] == "warning"


def test_a_whole_drive_is_copied_but_nothing_is_cleared(backup, monkeypatch):
    """The backup folder is the destination itself, other files may lie there."""
    monkeypatch.setitem(backup.engine._notes, backup.pair.id, "whole drive")
    backup.write("a.txt", "one")
    backup.dest.mkdir(parents=True)
    (backup.dest / "foreign.txt").write_text("not from BackupTool")
    backup.scan()
    backup.engine._handle_delete(
        SyncEvent(type="delete", source_path=str(backup.source / "foreign.txt"), pair=backup.pair))
    assert _files(backup.dest) == {"a.txt", "foreign.txt"}
    status = backup.engine._status["pair_status"][backup.pair.id]
    assert status["state"] == "warning" and status["last_sync"]


def test_events_of_a_changed_pair_are_dropped(backup):
    assert backup.engine._is_active(backup.pair)
    backup.engine._use_config(Config(folder_pairs=[_pair(backup.source, backup.target / "new")]))
    assert not backup.engine._is_active(backup.pair)


def test_the_watcher_follows_a_new_destination(backup):
    watcher = backup.engine._watcher
    watcher.update_pairs([backup.pair])
    changed = _pair(backup.source, backup.target / "new")
    watcher.update_pairs([changed])
    backup.write("a.txt", "one")
    assert backup.engine._event_queue.get(timeout=10).pair == changed


def test_an_existing_settings_file_still_works(runtime_dir):
    """Written by the released version, no new fields needed."""
    text = '{"folder_pairs": [{"source": "C:/A/Docs", "destination": "X:/Bak", "id": "1", "enabled": true}],' \
           ' "retention_days": 7, "scan_interval_minutes": 5, "recycle_bin_subdir": "__RecycleBin__", "log_level": "INFO"}'
    (runtime_dir / "config.json").write_text(text)
    config = load_config()
    assert (config.retention_days, config.folder_pairs[0].destination) == (7, "X:/Bak")
    assert pair_conflicts(config) == {} and pair_notes(config) == {}


@pytest.fixture
def window(monkeypatch):
    """The settings window without a screen: choose() answers the two folder dialogs."""
    made = object.__new__(SettingsWindow)
    made._config = Config(folder_pairs=[_pair("C:/A/Docs", "X:/Bak")])
    made._refresh_pairs_list = lambda: None
    made.shown = []
    monkeypatch.setattr(settings_gui.messagebox, "showerror", lambda title, text: made.shown.append(text))
    made.choose = lambda *paths: monkeypatch.setattr(
        settings_gui.filedialog, "askdirectory", lambda title, _next=iter(paths): next(_next))
    return made


@pytest.mark.parametrize("source, destination", [("C:/B/Docs", "X:/Bak"), ("D:/", "X:/Bak3"), ("C:/Q", "C:/Q/Bak")])
def test_the_window_refuses_such_a_pair_with_a_reason(window, runtime_dir, source, destination):
    window.choose(source, destination)
    window._add_pair()
    assert len(window._config.folder_pairs) == 1
    assert len(window.shown) == 1
    assert not (runtime_dir / "config.json").exists()


def test_the_window_saves_a_good_pair(window):
    window.choose("C:/B/Pics", "X:/Bak")
    window._add_pair()
    assert window.shown == []
    assert [p.source for p in load_config().folder_pairs] == ["C:/A/Docs", "C:/B/Pics"]
