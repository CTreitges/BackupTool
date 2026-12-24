"""Only one process backs up at a time: the tray app, the service or headless mode."""
from __future__ import annotations

import logging
import msvcrt
import os
import threading
from pathlib import Path

from config import PROGRAMDATA_DIR

log = logging.getLogger(__name__)

LOCK_PATH = PROGRAMDATA_DIR / "engine.lock"


def open_lock_file(path: Path) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        return os.open(path, os.O_RDWR | os.O_CREAT)
    except PermissionError:
        # Created by the service: a normal user may only read it, that is enough for a lock.
        return os.open(path, os.O_RDONLY)


def try_lock(handle: int) -> bool:
    os.lseek(handle, 0, os.SEEK_SET)
    try:
        msvcrt.locking(handle, msvcrt.LK_NBLCK, 1)
        return True
    except OSError:
        return False


def unlock(handle: int) -> None:
    os.lseek(handle, 0, os.SEEK_SET)
    msvcrt.locking(handle, msvcrt.LK_UNLCK, 1)


class EngineLock:
    """A lock on a file. Windows releases it when the process ends, also after a crash.

    enter() and leave() are counted, so the threads of one engine share the lock.
    """

    def __init__(self, path: Path = LOCK_PATH) -> None:
        self._path = path
        self._mutex = threading.Lock()
        self._users = 0
        self._handle: int | None = None
        self._unusable = False

    @property
    def held(self) -> bool:
        return self._users > 0

    def enter(self) -> bool:
        """True if this process may work now. Every True needs a leave()."""
        with self._mutex:
            if self._users == 0 and not self._acquire():
                return False
            self._users += 1
            return True

    def leave(self) -> None:
        with self._mutex:
            self._users -= 1
            if self._users == 0 and self._handle is not None:
                os.close(self._handle)  # gives the lock back
                self._handle = None

    def _acquire(self) -> bool:
        try:
            handle = open_lock_file(self._path)
        except OSError:
            if not self._unusable:
                log.exception("Lock file not usable, backing up without it: %s", self._path)
            self._unusable = True
            return True  # two backups at a time are better than none
        if not try_lock(handle):
            os.close(handle)
            return False
        self._handle = handle
        return True
