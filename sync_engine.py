from __future__ import annotations

import copy
import logging
import queue
import shutil
import threading
import time
from collections.abc import Callable
from pathlib import Path

from config import Config, FolderPair, PROGRAMDATA_DIR
from ipc import write_status
from recycle_bin import RecycleBin
from watcher import FolderWatcher, SyncEvent

log = logging.getLogger(__name__)


class SyncEngine:
    START_DELAY = 5  # seconds from the start to the first full scan
    POLL_INTERVAL = 30  # seconds between two looks at what is due

    def __init__(self, config: Config) -> None:
        self._config = config
        self._lock = threading.Lock()
        self._event_queue: queue.Queue[SyncEvent] = queue.Queue()
        self._watcher = FolderWatcher(self._event_queue)
        self._stop_event = threading.Event()
        self._status: dict = {
            "state": "starting",
            "last_full_scan": None,
            "last_purge": None,
            "errors": [],
            "pair_status": {},
        }
        # What went wrong, by the job that reported it: each job replaces only its own entries.
        self._errors: dict[str, list[str]] = {"scan": [], "event": [], "purge": [], "scheduler": []}
        self._status_lock = threading.Lock()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> None:
        self._watcher.update_pairs(self._config.folder_pairs)
        self._worker_thread = threading.Thread(target=self._worker, daemon=True, name="sync-worker")
        self._scheduler_thread = threading.Thread(target=self._scheduler, daemon=True, name="sync-scheduler")
        self._worker_thread.start()
        self._scheduler_thread.start()
        self._set_state("running")
        log.info("SyncEngine started")

    def stop(self) -> None:
        self._stop_event.set()
        self._event_queue.put(SyncEvent(type="_stop", source_path="", pair=None))  # type: ignore[arg-type]
        self._watcher.stop()
        self._worker_thread.join(timeout=10)
        self._scheduler_thread.join(timeout=10)
        self._set_state("stopped")
        log.info("SyncEngine stopped")

    def reload_config(self, new_config: Config) -> None:
        with self._lock:
            self._config = new_config
        self._watcher.update_pairs(new_config.folder_pairs)
        log.info("Config reloaded – scheduling immediate full scan")
        threading.Thread(target=self._full_scan, daemon=True, name="reload-scan").start()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _set_state(self, state: str) -> None:
        with self._status_lock:
            self._status["state"] = state
        self._flush_status()

    def _add_error(self, job: str, msg: str) -> None:
        with self._status_lock:
            self._errors[job] = [*self._errors[job], msg][-50:]
        self._flush_status()

    def _set_errors(self, job: str, messages: list[str]) -> None:
        with self._status_lock:
            self._errors[job] = messages
        self._flush_status()

    def _flush_status(self) -> None:
        # Written under the lock: two threads would get in each other's way with the temp file.
        with self._status_lock:
            self._status["errors"] = [msg for messages in self._errors.values() for msg in messages]
            try:
                write_status(copy.deepcopy(self._status))
            except Exception:
                log.exception("Failed to write status.json")

    def _recycle_bin(self, pair: FolderPair) -> RecycleBin:
        with self._lock:
            cfg = self._config
        bin_root = self._dest_root(pair) / cfg.recycle_bin_subdir
        return RecycleBin(cfg, bin_root)

    def _dest_root(self, pair: FolderPair) -> Path:
        """Destination including source folder name as subfolder."""
        return Path(pair.destination) / Path(pair.source).name

    def _dest_path(self, source_path: str, pair: FolderPair) -> Path:
        try:
            rel = Path(source_path).relative_to(pair.source)
        except ValueError:
            # Fallback: use just the filename if relative_to fails
            rel = Path(Path(source_path).name)
            log.warning("Path %s is not relative to %s, using filename only", source_path, pair.source)
        return self._dest_root(pair) / rel

    # ------------------------------------------------------------------
    # Worker
    # ------------------------------------------------------------------

    def _worker(self) -> None:
        while not self._stop_event.is_set():
            try:
                event: SyncEvent = self._event_queue.get(timeout=1)
            except queue.Empty:
                continue
            if event.type == "_stop":
                break
            try:
                if event.type == "upsert":
                    self._handle_upsert(event)
                elif event.type == "move":
                    self._handle_move(event)
                elif event.type == "delete":
                    self._handle_delete(event)
            except Exception as exc:
                log.exception("Error handling event %s", event)
                self._add_error("event", f"Event {event.type} failed: {exc}")

    def _handle_upsert(self, event: SyncEvent) -> None:
        src = Path(event.source_path)
        if not src.exists() or not src.is_file():
            return
        dest = self._dest_path(event.source_path, event.pair)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            src_stat = src.stat()
            dst_stat = dest.stat()
            if (
                abs(src_stat.st_mtime - dst_stat.st_mtime) < 1
                and src_stat.st_size == dst_stat.st_size
            ):
                return  # Already in sync
        shutil.copy2(str(src), str(dest))
        log.debug("Copied %s → %s", src, dest)

    def _handle_move(self, event: SyncEvent) -> None:
        """Handle rename/move: rename in dest, no recycle bin involved."""
        old_dest = self._dest_path(event.old_path, event.pair)
        new_dest = self._dest_path(event.source_path, event.pair)
        new_dest.parent.mkdir(parents=True, exist_ok=True)

        if old_dest.exists():
            # Rename the old dest file to the new name
            try:
                shutil.move(str(old_dest), str(new_dest))
                log.debug("Renamed %s → %s", old_dest, new_dest)
                return
            except Exception:
                log.warning("Failed to rename %s, will copy instead", old_dest)

        # Fallback: just copy the new file
        src = Path(event.source_path)
        if src.exists() and src.is_file():
            shutil.copy2(str(src), str(new_dest))
            log.debug("Copied (move fallback) %s → %s", src, new_dest)

    def _handle_delete(self, event: SyncEvent) -> None:
        # Only move to recycle bin if source is truly gone
        if Path(event.source_path).exists():
            return
        dest = self._dest_path(event.source_path, event.pair)
        if not dest.exists():
            return
        # Preserve subfolder structure in recycle bin
        try:
            rel_dir = str(Path(event.source_path).relative_to(event.pair.source).parent)
            if rel_dir == ".":
                rel_dir = ""
        except ValueError:
            rel_dir = ""
        rb = self._recycle_bin(event.pair)
        rb.move_to_bin(dest, event.source_path, event.pair.id, rel_dir=rel_dir)

    # ------------------------------------------------------------------
    # Full scan
    # ------------------------------------------------------------------

    def _full_scan(self) -> None:
        with self._lock:
            pairs = list(self._config.folder_pairs)
            recycle_subdir = self._config.recycle_bin_subdir

        log.info("Starting full scan")
        with self._status_lock:
            # The scan looks at every file again, so it also answers for what failed before it.
            # The old messages stay visible until it is done.
            self._errors["scan"] += self._errors["event"]
            self._errors["event"] = []
        errors: list[str] = []
        for pair in pairs:
            if not pair.enabled:
                continue
            try:
                self._scan_pair(pair, recycle_subdir)
            except Exception as exc:
                log.exception("Full scan failed for pair %s", pair.id)
                errors.append(f"Full scan failed for {pair.source}: {exc}")

        import datetime
        with self._status_lock:
            self._status["last_full_scan"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        self._set_errors("scan", errors)
        log.info("Full scan complete")

    def _update_pair_status(self, pair_id: str, **kwargs) -> None:
        import datetime
        with self._status_lock:
            ps = self._status.setdefault("pair_status", {})
            entry = ps.setdefault(pair_id, {})
            entry.update(kwargs)
        self._flush_status()

    def _scan_pair(self, pair: FolderPair, recycle_subdir: str) -> None:
        src_root = Path(pair.source)
        dst_root = self._dest_root(pair)

        if not src_root.exists():
            log.warning("Source not found: %s", src_root)
            self._update_pair_status(pair.id, state="error", error="Source not found")
            return

        self._update_pair_status(pair.id, state="scanning", progress=0, total=0)

        # Build relative path sets
        src_rel: set[str] = set()
        for p in src_root.rglob("*"):
            if p.is_file():
                src_rel.add(str(p.relative_to(src_root)))

        dst_rel: set[str] = set()
        if dst_root.exists():
            for p in dst_root.rglob("*"):
                if p.is_file():
                    rel = str(p.relative_to(dst_root))
                    parts = Path(rel).parts
                    if parts[0] == recycle_subdir:
                        continue
                    if rel.endswith(".meta.json"):
                        continue
                    dst_rel.add(rel)

        total = len(src_rel) + len(dst_rel - src_rel)
        done = 0
        self._update_pair_status(pair.id, total=total)

        # Upsert missing/outdated files
        for rel in src_rel:
            src_file = src_root / rel
            dst_file = dst_root / rel
            if not dst_file.exists():
                dst_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(str(src_file), str(dst_file))
                log.debug("Full-scan copy: %s", rel)
            else:
                src_stat = src_file.stat()
                dst_stat = dst_file.stat()
                if abs(src_stat.st_mtime - dst_stat.st_mtime) >= 1 or src_stat.st_size != dst_stat.st_size:
                    shutil.copy2(str(src_file), str(dst_file))
                    log.debug("Full-scan update: %s", rel)
            done += 1
            if done % 50 == 0 or done == len(src_rel):
                self._update_pair_status(pair.id, progress=done)

        # Move orphans to recycle bin (only if source truly doesn't exist)
        rb = self._recycle_bin(pair)
        orphans = dst_rel - src_rel
        for rel in orphans:
            src_file = src_root / rel
            dst_file = dst_root / rel
            # Double-check: only move if source really doesn't exist
            if dst_file.exists() and not src_file.exists():
                rel_dir = str(Path(rel).parent)
                if rel_dir == ".":
                    rel_dir = ""
                rb.move_to_bin(dst_file, str(src_file), pair.id, rel_dir=rel_dir)
            done += 1

        import datetime
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        self._update_pair_status(pair.id, state="idle", progress=total, last_sync=now)

    # ------------------------------------------------------------------
    # Scheduler
    # ------------------------------------------------------------------

    def _scheduler(self) -> None:
        last_scan: float | None = None
        last_purge: float | None = None

        # Run initial full scan shortly after start
        self._stop_event.wait(timeout=self.START_DELAY)

        while not self._stop_event.is_set():
            now = time.monotonic()

            with self._lock:
                scan_interval = self._config.scan_interval_minutes * 60

            if last_scan is None or now - last_scan >= scan_interval:
                self._run_job("Full scan", self._full_scan)
                last_scan = now

            if last_purge is None or now - last_purge >= 3600:
                self._run_job("Recycle bin purge", self._purge)
                last_purge = now

            self._stop_event.wait(timeout=self.POLL_INTERVAL)

    def _run_job(self, name: str, job: Callable[[], None]) -> None:
        """Run a scheduled job. Whatever goes wrong is reported and must not end the scheduler."""
        try:
            job()
            self._set_errors("scheduler", [msg for msg in self._errors["scheduler"] if not msg.startswith(name)])
        except Exception as exc:
            log.exception("%s failed", name)
            self._set_errors("scheduler", [f"{name} failed: {exc}"])

    def _purge(self) -> None:
        with self._lock:
            pairs = list(self._config.folder_pairs)
            recycle_subdir = self._config.recycle_bin_subdir
            cfg = self._config

        log.info("Running recycle bin purge")
        errors: list[str] = []
        seen_bins: set[str] = set()
        for pair in pairs:
            bin_root = Path(pair.destination) / Path(pair.source).name / recycle_subdir
            key = str(bin_root)
            if key in seen_bins:
                continue
            seen_bins.add(key)
            errors += RecycleBin(cfg, bin_root).purge_expired()

        import datetime
        with self._status_lock:
            self._status["last_purge"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        self._set_errors("purge", errors)
