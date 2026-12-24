from __future__ import annotations

import logging
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path

from config import Config
from file_copy import delete_file, long_path, own_files, remove_empty_folders

log = logging.getLogger(__name__)

# Filename format in recycle bin:
#   YYYY-MM-DD_HHMMSS__originalname.ext
# The double underscore separates timestamp from original filename.
_SEPARATOR = "__"
_TS_FORMAT = "%Y-%m-%d_%H%M%S"
_TS_LEN = 17  # len("2026-03-13_143022")
_OTHER_DRIVE = 17  # ERROR_NOT_SAME_DEVICE


def _time_in(name: str) -> datetime | None:
    if name[_TS_LEN:_TS_LEN + len(_SEPARATOR)] != _SEPARATOR:
        return None  # a photo may be called 2023-05-01_143022.jpg
    try:
        return datetime.strptime(name[:_TS_LEN], _TS_FORMAT).replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _binned_at(rel: Path) -> datetime | None:
    """When a file came into the recycle bin. Older versions moved whole folders, then the folder has the time.

    The latest time counts: a file or folder may have been called like that before.
    """
    return max(filter(None, map(_time_in, rel.parts)), default=None)


class RecycleBin:
    def __init__(self, config: Config, bin_root: Path) -> None:
        self._config = config
        self._bin_root = long_path(bin_root)

    def _unique_name(self, target_dir: Path, base_name: str) -> str:
        candidate = base_name
        counter = 1
        while (target_dir / candidate).exists():
            stem = Path(base_name).stem
            suffix = Path(base_name).suffix
            candidate = f"{stem}_{counter:03d}{suffix}"
            counter += 1
        return candidate

    def move_to_bin(self, source_file: Path, original_path: str, pair_id: str,
                    rel_dir: str = "") -> Path:
        """Move a file to the recycle bin, preserving subfolder structure. Returns its new place.

        Raises OSError if that fails; the file is then still where it was.

        rel_dir: relative directory path within the sync root (e.g. "sub1/sub2").
                 The file will be placed in __RecycleBin__/sub1/sub2/timestamp__file.ext
        """
        target_dir = self._bin_root / rel_dir if rel_dir else self._bin_root
        target_dir.mkdir(parents=True, exist_ok=True)

        ts = datetime.now(timezone.utc).strftime(_TS_FORMAT)
        base_name = f"{ts}{_SEPARATOR}{source_file.name}"
        unique_name = self._unique_name(target_dir, base_name)

        dest = target_dir / unique_name
        # On the same drive a rename either happens completely or not at all.
        try:
            os.rename(source_file, dest)
        except OSError as exc:
            if getattr(exc, "winerror", 0) != _OTHER_DRIVE:
                raise
            shutil.copy2(source_file, dest)  # config.json may name a recycle bin on another drive
            try:
                delete_file(source_file)
            except OSError:
                delete_file(dest)
                raise
        log.info("Moved %s -> recycle bin as %s", source_file, dest.relative_to(self._bin_root))
        return dest

    def purge_expired(self) -> list[str]:
        """Delete expired files. Returns the ones that could not be deleted; they never stop the rest."""
        failed: list[str] = []
        if not self._bin_root.exists():
            return failed
        now = datetime.now(timezone.utc)
        for f in own_files(self._bin_root):
            deleted_at = _binned_at(f.relative_to(self._bin_root))
            if deleted_at is None or (now - deleted_at).days < self._config.retention_days:
                continue
            try:
                delete_file(f)
                log.info("Purged expired file: %s", f.name)
            except OSError as exc:
                log.error("Could not delete %s from the recycle bin: %s", f, exc)
                failed.append(f"Not deleted from the recycle bin: {f.relative_to(self._bin_root)} ({exc.strerror})")

        # Clean up empty subdirectories
        for path in self._bin_root.iterdir():
            if path.is_dir() and not path.is_junction():
                remove_empty_folders(path)
        return failed
