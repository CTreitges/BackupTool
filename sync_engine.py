from __future__ import annotations

import copy
import logging
import os
import queue
import threading
import time
from collections.abc import Callable
from pathlib import Path

from config import Config, FolderPair, PROGRAMDATA_DIR
from engine_lock import EngineLock
from file_copy import (
    delete_file, has_files, is_current, is_inside, is_temp_copy, list_files, long_path, own_files, remove_empty_folders,
    replace_file,
)
from ipc import write_status
from pair_check import dest_root, pair_conflicts, pair_notes
from recycle_bin import RecycleBin
from watcher import FolderWatcher, SyncEvent, should_ignore

log = logging.getLogger(__name__)


def _reason(exc: OSError) -> str:
    return exc.strerror or str(exc)


SOURCE_MISSING = "Source not found, its backup is left alone"


class PairError(Exception):
    """The whole folder pair cannot be backed up right now."""


class SyncEngine:
    """Backs up the folder pairs. Only one engine on the computer works at a time (engine_lock).

    exclusive: keep the lock from start to stop. The tray app does, it runs as the user and
    reaches all drives. Service and headless mode take the lock for each job, so they step
    back as soon as the tray app runs and go on when it is closed.
    """

    MAX_NAMED = 20  # files named per pair in the status, the log names all of them
    START_DELAY = 5  # seconds from the start to the first full scan
    POLL_INTERVAL = 30  # seconds between two looks at what is due
    TAKEOVER_INTERVAL = 1  # seconds between two tries of an exclusive engine to get the lock

    def __init__(self, config: Config, exclusive: bool = False) -> None:
        self._exclusive = exclusive
        self._engine_lock = EngineLock()
        self._keeps_lock = False
        self._standby = False  # another process is backing up
        self._lock = threading.Lock()
        self._use_config(config)
        self._scan_lock = threading.Lock()  # one full scan at a time
        self._worker_thread: threading.Thread | None = None
        self._scheduler_thread: threading.Thread | None = None
        # Full scan and watcher may reach the same file at the same time.
        self._file_lock = threading.Lock()
        self._event_queue: queue.Queue[SyncEvent] = queue.Queue()
        self._watcher = FolderWatcher(self._event_queue)
        self._stop_event = threading.Event()
        self._status: dict = {
            "state": "starting",
            "last_full_scan": None,
            "last_purge": None,
            "errors": [],
            "warnings": [],
            "pair_status": {},
        }
        # What went wrong, by the job that reported it: each job replaces only its own entries.
        self._errors: dict[str, list[str]] = {"scan": [], "event": [], "purge": [], "scheduler": []}
        self._status_lock = threading.Lock()
        self._status_unwritable = False

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    @property
    def waiting(self) -> bool:
        """True while an exclusive engine waits for another process to finish."""
        return self._exclusive and not self._keeps_lock

    def _enter(self) -> bool:
        """Take the engine lock for one job. Every True needs a leave()."""
        got = self._engine_lock.enter()
        if got == self._standby:
            log.info("This process backs up now" if got else "Another BackupTool process is backing up, this one waits")
        self._standby = not got
        return got

    def start(self) -> None:
        self._watcher.update_pairs(self._config.folder_pairs)
        if self._enter():
            self._keeps_lock = self._exclusive
            if not self._exclusive:
                self._engine_lock.leave()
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
        for thread in (self._worker_thread, self._scheduler_thread):
            if thread is not None:
                thread.join(timeout=10)
        self._set_state("stopped")
        if self._keeps_lock:
            self._keeps_lock = False
            self._engine_lock.leave()
        log.info("SyncEngine stopped")

    def _use_config(self, config: Config) -> None:
        with self._lock:
            self._config = config
            self._conflicts = pair_conflicts(config)
            self._notes = pair_notes(config)

    def reload_config(self, new_config: Config) -> None:
        self._use_config(new_config)
        self._watcher.update_pairs(new_config.folder_pairs)
        log.info("Config reloaded – scheduling immediate full scan")
        threading.Thread(
            target=self._run_job, args=("Full scan", self._full_scan), daemon=True, name="reload-scan").start()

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
        if self._standby:
            return  # status.json belongs to the process that is backing up
        # Written under the lock: two threads would get in each other's way with the temp file.
        with self._status_lock:
            self._status["errors"] = [msg for messages in self._errors.values() for msg in messages]
            try:
                write_status(self._status, tries=1 if self._status_unwritable else 10)
                self._status_unwritable = False
            except Exception:
                if not self._status_unwritable:
                    log.exception("Failed to write status.json")
                self._status_unwritable = True

    def snapshot(self) -> dict:
        """The status as it is, also when status.json cannot be written."""
        with self._status_lock:
            return copy.deepcopy(self._status)

    def _shorten(self, messages: list[str]) -> list[str]:
        """The first messages for the status; the log holds all of them."""
        if len(messages) <= self.MAX_NAMED:
            return messages
        return [*messages[:self.MAX_NAMED], f"... and {len(messages) - self.MAX_NAMED} more, see the log"]

    def _recycle_bin(self, pair: FolderPair) -> RecycleBin:
        with self._lock:
            cfg = self._config
        bin_root = self._dest_root(pair) / cfg.recycle_bin_subdir
        return RecycleBin(cfg, bin_root)

    def _dest_root(self, pair: FolderPair) -> Path:
        """Destination including source folder name as subfolder."""
        return long_path(dest_root(pair))

    def _dest_path(self, source_path: str, pair: FolderPair) -> Path:
        try:
            rel = Path(source_path).relative_to(pair.source)
        except ValueError:
            # Fallback: use just the filename if relative_to fails
            rel = Path(Path(source_path).name)
            log.warning("Path %s is not relative to %s, using filename only", source_path, pair.source)
        return self._dest_root(pair) / rel

    def _move_to_bin(self, dest: Path, pair: FolderPair) -> Path:
        """Move a backup file to the recycle bin, into the same subfolder."""
        rel_dir = str(dest.relative_to(self._dest_root(pair)).parent)
        return self._recycle_bin(pair).move_to_bin(dest, str(dest), pair.id, rel_dir="" if rel_dir == "." else rel_dir)

    def _move_folder_to_bin(self, folder: Path, pair: FolderPair) -> None:
        """Move the files of a backup folder one by one: each needs its own time in the recycle bin.

        A junction is moved as such, what it leads to is not ours.
        """
        if folder.is_junction():
            self._move_to_bin(folder, pair)
            return
        for path in own_files(folder):
            self._move_to_bin(path, pair)
        remove_empty_folders(folder)

    def _sync_file(self, src: Path, dest: Path, pair: FolderPair, just_changed: bool = False) -> None:
        """Bring one backup file up to date. Its old version goes to the recycle bin."""
        if dest.is_dir():
            self._move_folder_to_bin(dest, pair)  # the source has a file of this name now
        elif dest.exists():
            if is_current(src, dest, just_changed):
                return
        elif not dest.parent.is_dir():
            root = self._dest_root(pair)
            for parent in dest.relative_to(root).parents:
                if (root / parent).is_file():  # the source has a folder of this name now
                    self._move_to_bin(root / parent, pair)
        replace_file(src, dest, set_aside=lambda: self._move_to_bin(dest, pair))
        log.debug("Copied %s → %s", src, dest)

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
            if not self._is_active(event.pair) or is_inside(event.source_path, PROGRAMDATA_DIR):
                continue  # our own log and status: a backup of them would change them again
            if not self._enter():
                continue  # the other process sees the same change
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
            finally:
                self._engine_lock.leave()

    def _is_active(self, pair: FolderPair) -> bool:
        """False if the pair was changed, removed or switched off since the event, or must not run."""
        with self._lock:
            return pair.enabled and pair in self._config.folder_pairs and pair.id not in self._conflicts

    def _handle_upsert(self, event: SyncEvent) -> None:
        src = long_path(event.source_path)
        if not src.is_file():
            return
        with self._file_lock:
            self._sync_file(src, self._dest_path(event.source_path, event.pair), event.pair, just_changed=True)

    def _handle_move(self, event: SyncEvent) -> None:
        """Handle rename/move: rename in dest. A backup that already has the new name goes to the recycle bin."""
        old_dest = self._dest_path(event.old_path, event.pair)
        new_dest = self._dest_path(event.source_path, event.pair)
        with self._file_lock:
            if old_dest.is_file():
                same_file = os.path.normcase(old_dest) == os.path.normcase(new_dest)  # only upper/lower case changed
                if new_dest.exists() and not same_file:
                    self._move_to_bin(new_dest, event.pair)
                new_dest.parent.mkdir(parents=True, exist_ok=True)
                try:
                    os.rename(old_dest, new_dest)
                    log.debug("Renamed %s → %s", old_dest, new_dest)
                except OSError:
                    log.warning("Failed to rename %s, will copy instead", old_dest)
            src = long_path(event.source_path)
            if src.is_file():
                self._sync_file(src, new_dest, event.pair, just_changed=True)

    def _handle_delete(self, event: SyncEvent) -> None:
        # Only move to recycle bin if source is truly gone
        if Path(event.source_path).exists() or event.pair.id in self._notes:
            return
        dest = self._dest_path(event.source_path, event.pair)
        if not dest.exists():
            return
        # Nothing left at all: more likely a lost drive or a signed-out cloud folder than a clean-up.
        if not has_files(long_path(event.pair.source), should_ignore):
            return
        with self._file_lock:
            if dest.is_dir():  # Windows does not say whether a file or a folder was deleted
                self._move_folder_to_bin(dest, event.pair)
            else:
                self._move_to_bin(dest, event.pair)

    # ------------------------------------------------------------------
    # Full scan
    # ------------------------------------------------------------------

    def _full_scan(self) -> None:
        with self._scan_lock:
            with self._lock:
                config = self._config
            conflicts = pair_conflicts(config, look=True)
            with self._lock:
                if self._config is config:
                    self._conflicts = conflicts
            self._scan_all(config)

    def _is_outdated(self, config: Config) -> bool:
        """True if a scan with this config should end: the engine stops or has new settings."""
        return self._stop_event.is_set() or self._config is not config

    def _scan_all(self, config: Config) -> None:
        pairs = list(config.folder_pairs)
        log.info("Starting full scan")
        with self._status_lock:
            # The scan looks at every file again, so it also answers for what failed before it.
            # The old messages stay visible until it is done.
            self._errors["scan"] += self._errors["event"]
            self._errors["event"] = []
        self._watcher.update_pairs(pairs)
        errors: list[str] = []
        warnings: list[str] = []
        for pair in pairs:
            if not pair.enabled:
                continue
            try:
                errors += self._scan_pair(pair, config, warnings)
            except PairError as exc:
                log.error("%s: %s", pair.source, exc)
                self._update_pair_status(pair.id, state="error", error=str(exc))
                errors.append(f"{pair.source}: {exc}")
            except Exception as exc:
                log.exception("Full scan failed for pair %s", pair.id)
                self._update_pair_status(pair.id, state="error", error=str(exc))
                errors.append(f"Full scan failed for {pair.source}: {exc}")

        if self._is_outdated(config):
            return
        import datetime
        with self._status_lock:
            self._status["warnings"] = warnings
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

    def _scan_pair(self, pair: FolderPair, config: Config, warnings: list[str]) -> list[str]:
        """Bring one pair up to date. Returns a message for every file that could not be handled."""
        if pair.id in self._conflicts:
            raise PairError(self._conflicts[pair.id])
        note = self._notes.get(pair.id, "")
        src_root = long_path(pair.source)
        dst_root = self._dest_root(pair)

        if not src_root.is_dir():
            raise PairError(SOURCE_MISSING)

        self._update_pair_status(pair.id, state="scanning", progress=0, total=0)

        # Build relative path sets
        failed: list[str] = []
        source = list_files(src_root, skip=long_path(PROGRAMDATA_DIR))
        src_rel = source.files
        if "." in source.unreadable:
            raise PairError("Source not readable, its backup is left alone")
        failed += [f"Folder not readable: {rel}" for rel in source.unreadable]
        try:
            dst_root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise PairError(f"Destination not reachable: {pair.destination} ({_reason(exc)})") from exc
        dest = list_files(dst_root, skip=dst_root / config.recycle_bin_subdir)
        dst_rel = dest.files
        failed += [f"Folder not readable in the destination: {rel}" for rel in dest.unreadable]

        for rel in [r for r in dst_rel if is_temp_copy(os.path.basename(r))]:
            # Left over from a copy that was cut off; under the lock no copy is running.
            dst_rel.discard(rel)
            with self._file_lock:
                try:
                    delete_file(dst_root / rel)
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    failed.append(f"Not deleted: {rel} ({_reason(exc)})")
        dst_rel = {rel for rel in dst_rel if not rel.endswith(".meta.json")}

        backed_up = sum(not should_ignore(rel) for rel in dst_rel)
        if backed_up and all(should_ignore(rel) for rel in src_rel):
            msg = f"Source is empty, its backup ({backed_up} files) is left alone"
            log.warning("%s: %s", pair.source, msg)
            warnings.append(f"{pair.source}: {msg}")
            self._update_pair_status(pair.id, state="warning", error=msg)
            return [f"{pair.source}: {problem}" for problem in self._shorten(failed)]

        for link in source.skipped:
            if any(rel.startswith(link + os.sep) for rel in dst_rel):
                msg = f"{link} leads to a folder that cannot be read, its backup is left alone"
                log.warning("%s: %s", pair.source, msg)
                warnings.append(f"{pair.source}: {msg}")

        total = len(src_rel) + len(dst_rel - src_rel)
        done = 0
        self._update_pair_status(pair.id, total=total)

        # Upsert missing/outdated files
        for rel in sorted(src_rel):
            if self._is_outdated(config):
                return failed
            src_file = src_root / rel
            try:
                with self._file_lock:
                    self._sync_file(src_file, dst_root / rel, pair)
            except OSError as exc:
                self._check_reachable(pair, src_root, dst_root)
                if src_file.exists():  # otherwise it was deleted since the list was made
                    failed.append(f"Not copied: {rel} ({_reason(exc)})")
            done += 1
            if done % 50 == 0 or done == len(src_rel):
                self._update_pair_status(pair.id, progress=done)

        # Move orphans to recycle bin (only if source truly doesn't exist)
        # A folder that cannot be read may still hold the file, then its backup stays.
        orphans = set() if note else {rel for rel in dst_rel - src_rel if not source.may_hold(rel)}
        for rel in sorted(orphans):
            if self._is_outdated(config):
                return failed
            src_file = src_root / rel
            dst_file = dst_root / rel
            # Double-check: only move if source really doesn't exist
            if dst_file.exists() and not src_file.exists():
                if not src_root.is_dir():
                    raise PairError(SOURCE_MISSING)
                try:
                    with self._file_lock:
                        self._move_to_bin(dst_file, pair)
                except OSError as exc:
                    failed.append(f"Not moved to the recycle bin: {rel} ({_reason(exc)})")
            done += 1

        if note:
            log.warning("%s: %s", pair.source, note)
            warnings.append(f"{pair.source}: {note}")
        if failed:
            for msg in failed:
                log.error("%s: %s", pair.source, msg)
            self._update_pair_status(pair.id, state="error", error=f"{len(failed)} problem(s), see Status and log")
            return [f"{pair.source}: {msg}" for msg in self._shorten(failed)]

        import datetime
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        self._update_pair_status(
            pair.id, state="warning" if note else "idle", error=note, progress=total, last_sync=now)
        return []

    @staticmethod
    def _check_reachable(pair: FolderPair, src_root: Path, dst_root: Path) -> None:
        """After a failed file: stop the pair if a whole side is gone, instead of trying every file."""
        if not src_root.is_dir():
            raise PairError(SOURCE_MISSING)
        if not dst_root.is_dir():
            raise PairError(f"Destination not reachable: {pair.destination}")

    # ------------------------------------------------------------------
    # Scheduler
    # ------------------------------------------------------------------

    def _scheduler(self) -> None:
        last_scan: float | None = None
        last_purge: float | None = None

        # Run initial full scan shortly after start
        self._stop_event.wait(timeout=self.START_DELAY)

        while not self._stop_event.is_set():
            if self.waiting and not self._take_over():
                self._stop_event.wait(timeout=self.TAKEOVER_INTERVAL)
                continue
            now = time.monotonic()

            with self._lock:
                scan_interval = self._config.scan_interval_minutes * 60

            # A job that had to leave the work to another process stays due.
            if last_scan is None or now - last_scan >= scan_interval:
                if self._run_job("Full scan", self._full_scan):
                    last_scan = now

            if last_purge is None or now - last_purge >= 3600:
                if self._run_job("Recycle bin purge", self._purge):
                    last_purge = now

            self._stop_event.wait(timeout=self.POLL_INTERVAL)

    def _take_over(self) -> bool:
        """Get the lock for an exclusive engine once the other process has finished its job."""
        self._keeps_lock = self._enter()
        if self._keeps_lock:
            self._set_state("running")
        return self._keeps_lock

    def _run_job(self, name: str, job: Callable[[], None]) -> bool:
        """Run a job unless another process is backing up; False = not run.

        Whatever goes wrong is reported and must not end the scheduler.
        """
        if not self._enter():
            return False
        try:
            job()
            self._set_errors("scheduler", [msg for msg in self._errors["scheduler"] if not msg.startswith(name)])
        except Exception as exc:
            log.exception("%s failed", name)
            self._set_errors("scheduler", [f"{name} failed: {exc}"])
        finally:
            self._engine_lock.leave()
        return True

    def _purge(self) -> None:
        with self._lock:
            pairs = list(self._config.folder_pairs)
            recycle_subdir = self._config.recycle_bin_subdir
            cfg = self._config
            # Their recycle bin may hold files of another pair.
            shared = {**self._conflicts, **self._notes}

        log.info("Running recycle bin purge")
        errors: list[str] = []
        seen_bins: set[str] = set()
        for pair in pairs:
            if pair.id in shared:
                continue
            bin_root = dest_root(pair) / recycle_subdir
            key = str(bin_root)
            if key in seen_bins:
                continue
            seen_bins.add(key)
            if not has_files(long_path(pair.source), should_ignore):
                # The recycle bin may hold the only copy of what was in the source.
                log.warning("Source missing or empty, recycle bin not purged: %s", pair.source)
                continue
            errors += RecycleBin(cfg, bin_root).purge_expired()

        import datetime
        with self._status_lock:
            self._status["last_purge"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        self._set_errors("purge", self._shorten(errors))
