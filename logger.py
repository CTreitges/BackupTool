from __future__ import annotations

import contextlib
import logging
import os
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

from config import PROGRAMDATA_DIR, Config
from engine_lock import open_lock_file, try_lock, unlock

LOG_PATH = PROGRAMDATA_DIR / "backuptool.log"
_LEVEL_MAP = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}


class LogFile(RotatingFileHandler):
    """A log file that service and tray app write together.

    Two processes that append at the same moment overwrite each other's line, and Windows
    does not let a file be renamed that is open elsewhere. So each line is written under a
    lock, and the file is open only for that long.
    """

    _lock_file: int | None = None

    @contextlib.contextmanager
    def _alone(self):
        """Wait for the other process, but not longer than half a second: a line late is better than none."""
        locked = False
        try:
            if self._lock_file is None:
                self._lock_file = open_lock_file(Path(self.baseFilename + ".lock"))
            for _ in range(250):
                if locked := try_lock(self._lock_file):
                    break
                time.sleep(0.002)
        except OSError:
            pass  # no lock file possible: write without it
        try:
            yield
        finally:
            if locked:
                unlock(self._lock_file)

    def emit(self, record: logging.LogRecord) -> None:
        with self._alone():
            super().emit(record)
            if self.stream:
                self.stream.close()
                self.stream = None

    def doRollover(self) -> None:
        if self.stream:
            self.stream.close()
            self.stream = None
        base, rolling = self.baseFilename, self.baseFilename + ".rolling"
        # OSError: another program has the file open. It goes on then and the next line tries again.
        with contextlib.suppress(OSError):
            if not os.path.exists(rolling):  # it does when a process was killed halfway
                os.rename(base, rolling)
            for number in range(self.backupCount - 1, 0, -1):
                if os.path.exists(f"{base}.{number}"):
                    os.replace(f"{base}.{number}", f"{base}.{number + 1}")
            os.replace(rolling, f"{base}.1")

    def close(self) -> None:
        if self._lock_file is not None:
            os.close(self._lock_file)
            self._lock_file = None
        super().close()


def setup_logger(name: str, config: Config | None = None) -> logging.Logger:
    """Write every module's messages to the log file and return the logger `name`.

    The handlers hang on the root logger: sync_engine, recycle_bin and watcher log under
    their own names, on a named logger their messages would never reach the file.
    """
    log_level_str = (config.log_level if config else "INFO").upper()
    log_level = _LEVEL_MAP.get(log_level_str, logging.INFO)

    logger = logging.getLogger(name)
    root = logging.getLogger()
    root.setLevel(log_level)

    if any(isinstance(h, RotatingFileHandler) for h in root.handlers):
        return logger

    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)

    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")

    # backslashreplace: Windows allows file names that are no valid Unicode
    fh = LogFile(LOG_PATH, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8", errors="backslashreplace")
    fh.setLevel(log_level)
    fh.setFormatter(fmt)
    root.addHandler(fh)

    ch = logging.StreamHandler()
    ch.setLevel(log_level)
    ch.setFormatter(fmt)
    root.addHandler(ch)

    return logger
