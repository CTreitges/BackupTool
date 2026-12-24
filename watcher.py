from __future__ import annotations

import contextlib
import fnmatch
import logging
import queue
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from watchdog.events import FileSystemEventHandler, FileSystemEvent
from watchdog.observers import Observer
from watchdog.observers.api import ObservedWatch

from config import FolderPair

log = logging.getLogger(__name__)

_IGNORE_PATTERNS = ["~$*", "*.tmp", "*.part", "desktop.ini", "thumbs.db"]
_DEBOUNCE_SECONDS = 0.5


def should_ignore(path: str) -> bool:
    name = Path(path).name
    return any(fnmatch.fnmatch(name.lower(), pat.lower()) for pat in _IGNORE_PATTERNS)


@dataclass
class SyncEvent:
    type: str  # 'upsert' | 'delete' | 'move'
    source_path: str
    pair: FolderPair
    old_path: str = ""  # only set for 'move' events


class SyncEventHandler(FileSystemEventHandler):
    def __init__(self, pair: FolderPair, event_queue: queue.Queue[SyncEvent]) -> None:
        super().__init__()
        self._pair = pair
        self._queue = event_queue
        self._pending: dict[str, threading.Timer] = {}
        self._lock = threading.Lock()

    def _schedule(self, event_type: str, path: str) -> None:
        if should_ignore(path):
            return
        with self._lock:
            existing = self._pending.pop(path, None)
            if existing:
                existing.cancel()
            t = threading.Timer(_DEBOUNCE_SECONDS, self._emit, args=(event_type, path))
            self._pending[path] = t
            t.start()

    def _emit(self, event_type: str, path: str, old_path: str = "") -> None:
        with self._lock:
            self._pending.pop(path, None)
        self._queue.put(SyncEvent(type=event_type, source_path=path, pair=self._pair, old_path=old_path))

    def _schedule_move(self, old_path: str, new_path: str) -> None:
        if should_ignore(new_path):
            return
        with self._lock:
            # Cancel any pending events for old or new path
            for p in (old_path, new_path):
                existing = self._pending.pop(p, None)
                if existing:
                    existing.cancel()
            t = threading.Timer(_DEBOUNCE_SECONDS, self._emit, args=("move", new_path, old_path))
            self._pending[new_path] = t
            t.start()

    def on_created(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self._schedule("upsert", event.src_path)

    def on_modified(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self._schedule("upsert", event.src_path)

    def on_deleted(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self._schedule("delete", event.src_path)

    def on_moved(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self._schedule_move(event.src_path, event.dest_path)


class FolderWatcher:
    def __init__(self, event_queue: queue.Queue[SyncEvent]) -> None:
        self._queue = event_queue
        self._observer = Observer()
        self._watches: dict[str, tuple[object, FolderPair]] = {}
        self._lock = threading.Lock()
        self._observer.start()

    def update_pairs(self, pairs: list[FolderPair]) -> None:
        wanted: dict[str, FolderPair] = {}
        for pair in pairs:
            if pair.enabled:
                wanted.setdefault(pair.source, pair)

        with self._lock:
            # Remove watches for pairs no longer active or changed. A watch also ends by itself when its
            # drive goes away; it is dropped here and set up again once the source is back.
            alive = {emitter.watch for emitter in self._observer.emitters if emitter.is_alive()}
            for src, (watch, pair) in list(self._watches.items()):
                if wanted.get(src) != pair or watch not in alive:
                    del self._watches[src]
                    self._observer.unschedule(watch)
                    log.info("Stopped watching: %s", src)

            # Add watches for new pairs
            for pair in wanted.values():
                if pair.source in self._watches:
                    continue
                src_path = Path(pair.source)
                if not src_path.exists():
                    log.warning("Source path does not exist, skipping: %s", pair.source)
                    continue
                handler = SyncEventHandler(pair, self._queue)
                try:
                    watch = self._observer.schedule(handler, str(src_path), recursive=True)
                except Exception:  # watchdog raises more than OSError here
                    # No access, for example. One such source must not cost the other pairs their backup;
                    # the full scan reports it, and the next one tries again.
                    log.exception("Cannot watch %s", pair.source)
                    with contextlib.suppress(KeyError):
                        self._observer.remove_handler_for_watch(handler, ObservedWatch(str(src_path), recursive=True))
                    continue
                self._watches[pair.source] = (watch, pair)
                log.info("Watching: %s", pair.source)

    def stop(self) -> None:
        self._observer.stop()
        self._observer.join()
