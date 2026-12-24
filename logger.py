from __future__ import annotations

import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path

from config import PROGRAMDATA_DIR, Config

LOG_PATH = PROGRAMDATA_DIR / "backuptool.log"
_LEVEL_MAP = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}


class LogFile(RotatingFileHandler):
    """Opens the file for each line only, because service and tray app share it.

    Windows does not let a file be renamed that is open elsewhere. RotatingFileHandler
    would then lose every further line and push the older logs out.
    """

    def emit(self, record: logging.LogRecord) -> None:
        super().emit(record)
        if self.stream:
            self.stream.close()
            self.stream = None

    def doRollover(self) -> None:
        if self.stream:
            self.stream.close()
            self.stream = None
        probe = self.baseFilename + ".rolling"
        try:
            os.rename(self.baseFilename, probe)
            os.rename(probe, self.baseFilename)
        except OSError:
            return  # open in another program: go on in this file, the next line tries again
        super().doRollover()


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
