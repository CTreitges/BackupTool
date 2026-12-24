"""File steps of the backup: list a folder, compare two files, replace a file without losing the old one."""
from __future__ import annotations

import contextlib
import filecmp
import os
import shutil
import stat
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import NamedTuple

# A new copy is written under such a name next to its target.
_TEMP_PREFIX = "~bt-"
_TEMP_SUFFIX = ".part"
# Windows keeps these two in the root of a drive, locked or with the rubbish of all users.
_DRIVE_FOLDERS = {"system volume information", "$recycle.bin"}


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
        if path.is_symlink() or path.is_junction():
            raise  # chmod would change what the link leads to
        path.chmod(stat.S_IWRITE)
        path.unlink()


def is_inside(path: str | Path, folder: str | Path) -> bool:
    """True if path is folder itself or lies somewhere below it."""
    path_parts, folder_parts = (long_path(os.path.normcase(long_path(p))).parts for p in (path, folder))
    return path_parts[:len(folder_parts)] == folder_parts


class Listing(NamedTuple):
    """Relative paths below a folder."""

    files: set[str]
    unreadable: list[str]  # folders that could not be read
    skipped: list[str]  # junctions that cannot be followed

    def may_hold(self, rel: str) -> bool:
        """True if this file may exist although it is not in the list."""
        return any(rel.startswith(folder + os.sep) for folder in (*self.unreadable, *self.skipped))


def _walk(root: Path, skip: Path | None, follow: bool = True) -> Iterator[tuple[str, str]]:
    """("files" | "unreadable" | "skipped", relative path) for everything below root.

    Path.rglob is no replacement: it leaves out unreadable folders without a word, and
    their files would look deleted. Junctions are followed as rglob does, except those that
    lead back up. Windows itself puts some into the user folders that nobody may read ("My
    Music" in the documents). follow=False: a junction or link counts as a file.
    """
    # came_from: the real folders whose junctions led here. A junction to one of them, or to
    # a folder above it, would go round in circles.
    todo: list[tuple[str, bool, tuple[str, ...]]] = [("", False, ())]
    while todo:
        rel_dir, is_junction, came_from = todo.pop()
        folder = root / rel_dir
        if skip is not None and os.path.normcase(folder) == os.path.normcase(skip):
            continue
        try:
            if is_junction:
                came_from = (*came_from, os.path.realpath(folder.parent))
                target = os.path.realpath(folder)
                if any(is_inside(path, target) for path in came_from):
                    continue
            with os.scandir(folder) as entries:
                for entry in entries:
                    rel = os.path.join(rel_dir, entry.name)
                    if rel.lower() in _DRIVE_FOLDERS:
                        continue
                    if not follow and (entry.is_junction() or entry.is_symlink()):
                        yield "files", rel
                    elif entry.is_dir(follow_symlinks=False):
                        todo.append((rel, entry.is_junction(), came_from))
                    elif entry.is_file():
                        yield "files", rel
        except OSError:
            yield ("skipped" if is_junction else "unreadable"), rel_dir or "."


def list_files(root: Path, skip: Path | None = None) -> Listing:
    """All files below root. The folder skip is left out."""
    found = Listing(set(), [], [])
    for kind, rel in _walk(root, skip):
        found.files.add(rel) if kind == "files" else getattr(found, kind).append(rel)
    return found


def own_files(root: Path) -> list[Path]:
    """All files below root and the junctions themselves, not what they lead to."""
    return [root / rel for kind, rel in _walk(root, None, follow=False) if kind == "files"]


def remove_empty_folders(folder: Path) -> None:
    """Remove folder if it holds nothing but empty folders."""
    with contextlib.suppress(OSError):
        with os.scandir(folder) as entries:
            inner = [Path(e.path) for e in entries if e.is_dir(follow_symlinks=False) and not e.is_junction()]
        for path in inner:
            remove_empty_folders(path)
        os.rmdir(folder)


def has_files(root: Path, ignore: Callable[[str], bool]) -> bool:
    """True if any file below root is worth a backup. False for a folder that is missing or cannot be read."""
    return any(kind == "files" and not ignore(rel) for kind, rel in _walk(root, None))


def is_current(src: Path, dst: Path, just_changed: bool = False) -> bool:
    """True if dst already holds the content of src. just_changed: do not trust a time that is only nearly the same."""
    src_stat, dst_stat = src.stat(), dst.stat()
    if src_stat.st_size != dst_stat.st_size:
        return False
    apart = abs(src_stat.st_mtime - dst_stat.st_mtime)
    is_coarse = dst_stat.st_mtime_ns % 1_000_000_000 == 0  # some drives keep whole seconds, FAT every second one
    if apart < 0.01 or (is_coarse and apart < 2 and not just_changed):
        return True
    # Another time alone is no new version (a cloud client may touch files).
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
                shutil.move(old, dst)
            raise
    except BaseException:
        if temp.exists():
            delete_file(temp)
        raise
