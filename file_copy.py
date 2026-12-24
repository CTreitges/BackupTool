"""File steps of the backup: list a folder, compare two files, replace a file without losing the old one."""
from __future__ import annotations

import filecmp
import os
import shutil
import stat
import uuid
from collections.abc import Callable
from pathlib import Path

# A new copy is written under such a name next to its target.
_TEMP_PREFIX = "~bt-"
_TEMP_SUFFIX = ".part"


def long_path(path: str | Path) -> Path:
    """Absolute path that may be longer than 260 characters (the recycle bin adds a folder and a time)."""
    text = os.path.abspath(path)
    if os.name != "nt" or text.startswith("\\\\?\\"):
        return Path(text)
    return Path("\\\\?\\UNC" + text[1:] if text.startswith("\\\\") else "\\\\?\\" + text)


def is_temp_copy(name: str) -> bool:
    return name.startswith(_TEMP_PREFIX) and name.endswith(_TEMP_SUFFIX)


def delete_file(path: Path) -> None:
    """Delete a file even if it is read-only (copies inherit that from their source)."""
    try:
        path.unlink()
    except PermissionError:
        path.chmod(stat.S_IWRITE)
        path.unlink()


def list_files(root: Path, skip_dir: str = "") -> tuple[set[str], list[str]]:
    """Relative paths of all files below root, and the folders that could not be read.

    skip_dir names a folder directly below root that is left out. Path.rglob is no
    replacement: it leaves out unreadable folders without a word, and their files
    would look deleted.
    """
    files: set[str] = set()
    unreadable: list[str] = []
    todo = [""]
    while todo:
        rel_dir = todo.pop()
        try:
            with os.scandir(root / rel_dir) as entries:
                for entry in entries:
                    rel = os.path.join(rel_dir, entry.name)
                    if entry.is_dir(follow_symlinks=False):
                        if rel != skip_dir:
                            todo.append(rel)
                    elif entry.is_file():
                        files.add(rel)
        except OSError:
            unreadable.append(rel_dir or ".")
    return files, unreadable


def has_files(root: Path, ignore: Callable[[str], bool]) -> bool:
    """True if any file below root is worth a backup. False for a folder that is missing or cannot be read."""
    return any(not ignore(name) for _, _, names in os.walk(root) for name in names)


def is_current(src: Path, dst: Path) -> bool:
    """True if dst already holds the content of src."""
    src_stat, dst_stat = src.stat(), dst.stat()
    if src_stat.st_size != dst_stat.st_size:
        return False
    if abs(src_stat.st_mtime - dst_stat.st_mtime) < 1:
        return True
    # Another time alone is no new version (FAT rounds to 2 seconds, a cloud client may touch files).
    if not filecmp.cmp(src, dst, shallow=False):
        return False
    try:
        os.utime(dst, ns=(src_stat.st_atime_ns, src_stat.st_mtime_ns))
    except OSError:
        pass  # only costs another comparison next time
    return True


def replace_file(src: Path, dst: Path, set_aside: Callable[[], Path]) -> None:
    """Copy src to dst. An existing dst is never overwritten: set_aside moves it away and returns its new place.

    The copy is written next to dst and checked first, so whatever fails, one complete version stays.
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    temp = dst.with_name(f"{_TEMP_PREFIX}{uuid.uuid4().hex[:8]}{_TEMP_SUFFIX}")
    try:
        before = src.stat()
        shutil.copy2(src, temp)
        after = src.stat()
        if (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns):
            if temp.stat().st_size != before.st_size:
                raise OSError("the copy is incomplete")
        else:
            # Written to while it was copied: an older time makes the next look copy it again.
            temp.chmod(stat.S_IWRITE)
            os.utime(temp, (before.st_atime, before.st_mtime - 10))
        old = set_aside() if dst.exists() else None
        try:
            os.rename(temp, dst)
        except OSError:
            if old is not None:
                os.rename(old, dst)
            raise
    except BaseException:
        if temp.exists():
            delete_file(temp)
        raise
