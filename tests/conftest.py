"""Every test runs in temp folders. PROGRAMDATA is redirected before the first import of config,
so no test can read or write the settings, status or log of an installed BackupTool."""
import logging
import os
import sys
import tempfile
import threading
from pathlib import Path

import pytest

REAL_PROGRAMDATA = os.environ.get("PROGRAMDATA", "")
os.environ["PROGRAMDATA"] = tempfile.mkdtemp(prefix="backuptool-tests-")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import config  # noqa: E402
from config import Config, FolderPair  # noqa: E402
from sync_engine import SyncEngine  # noqa: E402


@pytest.fixture(autouse=True)
def runtime_dir():
    """The redirected runtime folder, emptied before each test."""
    assert str(config.PROGRAMDATA_DIR).startswith(os.environ["PROGRAMDATA"])
    assert os.environ["PROGRAMDATA"] != REAL_PROGRAMDATA
    config.PROGRAMDATA_DIR.mkdir(parents=True, exist_ok=True)
    for name in ("config.json", "status.json"):
        (config.PROGRAMDATA_DIR / name).unlink(missing_ok=True)
    yield config.PROGRAMDATA_DIR


class Backup:
    """One folder pair with an engine whose threads are not started: tests call the steps directly."""

    def __init__(self, root: Path) -> None:
        self.source = root / "source" / "Docs"
        self.source.mkdir(parents=True)
        self.target = root / "target"
        self.dest = self.target / "Docs"
        self.pair = FolderPair(source=str(self.source), destination=str(self.target))
        self.config = Config(folder_pairs=[self.pair])
        self.engine = SyncEngine(self.config)

    def write(self, rel: str, text: str, age: int = 0) -> Path:
        """Write a source file; age = seconds its time lies in the past."""
        path = self.source / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        if age:
            stamp = path.stat().st_mtime - age
            os.utime(path, (stamp, stamp))
        return path

    def scan(self) -> None:
        self.engine._full_scan()

    def binned(self) -> dict[str, str]:
        """Files in the recycle bin: original relative path -> text."""
        root = self.dest / self.config.recycle_bin_subdir
        return {
            str(p.relative_to(root).parent / p.name.split("__", 1)[1]).replace("\\", "/"): p.read_text(encoding="utf-8")
            for p in root.rglob("*") if p.is_file()
        }

    @property
    def errors(self) -> list[str]:
        return self.engine._status["errors"]


@pytest.fixture
def backup(tmp_path):
    made = Backup(tmp_path)
    yield made
    threading.Thread(target=made.engine._watcher.stop, daemon=True).start()  # takes a second, nobody waits


@pytest.fixture
def clean_logging():
    """Give the root logger back as it was."""
    root = logging.getLogger()
    before, level = list(root.handlers), root.level
    yield root
    for handler in list(root.handlers):
        if handler not in before:
            root.removeHandler(handler)
            handler.close()
    root.setLevel(level)
