"""Folder pairs that would clear away each other's backup, or the source itself."""
from __future__ import annotations

import os
from pathlib import Path

from config import Config, FolderPair
from file_copy import is_inside


def dest_root(pair: FolderPair) -> Path:
    """Folder that holds the backup of a pair: the source's name below the destination."""
    return Path(pair.destination) / Path(pair.source).name


def _share_target(a: FolderPair, b: FolderPair, look: bool = False) -> bool:
    """look: also ask the drives whether two names (drive letter and network path) are the same folder."""
    one, two = dest_root(a), dest_root(b)
    if is_inside(one, two) or is_inside(two, one):
        return True
    if not look:
        return False
    try:
        a, b = os.stat(one), os.stat(two)
    except OSError:
        return False
    return a.st_ino != 0 and os.path.samestat(a, b)  # 0: this drive gives its files no numbers


def _holds_source(target: Path, other: FolderPair) -> bool:
    """True if a source lies below a backup folder. The folder itself is fine: a second backup of the backup."""
    return is_inside(other.source, target) and not is_inside(target, other.source)


def _goes_in_circles(pair: FolderPair, pairs: list[FolderPair]) -> bool:
    """True if the backup of a pair is copied on until it reaches its own source again."""
    seen: set[str] = set()
    todo = [pair]
    while todo:
        target = dest_root(todo.pop())
        for other in pairs:
            if is_inside(target, other.source):
                if other is pair:
                    return True
                if other.id not in seen:
                    seen.add(other.id)
                    todo.append(other)
    return False


def _complete(config: Config) -> list[FolderPair]:
    return [p for p in config.folder_pairs if p.source and p.destination]


def pair_conflicts(config: Config, look: bool = False) -> dict[str, str]:
    """Enabled pairs that must not run, by id, with the reason.

    A full scan moves everything out of the backup folder that is not in the source. So no
    other backup and no source may lie in there, and the backup may not lie in its source.
    """
    pairs = [p for p in _complete(config) if p.enabled]
    conflicts: dict[str, str] = {}
    for pair in pairs:
        target = dest_root(pair)
        source = next((p.source for p in pairs if _holds_source(target, p)), None)
        rival = next((p for p in pairs if p is not pair and _share_target(pair, p, look)), None)
        if is_inside(target, pair.source):
            conflicts[pair.id] = f"The backup folder {target} lies in the source. Choose another destination."
        elif source:
            conflicts[pair.id] = f"The source {source} lies in the backup folder {target}. Choose another destination."
        elif rival:
            conflicts[pair.id] = (
                f"{pair.source} and {rival.source} would share the backup folder {target}. "
                "Choose another destination for one of them."
            )
        elif _goes_in_circles(pair, pairs):
            conflicts[pair.id] = f"The backup of {pair.source} ends up in its own source again. Choose another destination."
    return conflicts


def pair_notes(config: Config) -> dict[str, str]:
    """Enabled pairs whose backup folder may hold files of somebody else, by id, with the reason.

    They are copied as before, but nothing is moved out of their backup folder.
    """
    pairs = _complete(config)
    notes: dict[str, str] = {}
    for pair in pairs:
        if not pair.enabled:
            continue
        rival = next((p for p in pairs if not p.enabled and (_share_target(pair, p) or _holds_source(dest_root(pair), p))), None)
        if not Path(os.path.abspath(pair.source)).name:
            notes[pair.id] = (
                f"The source is a whole drive, its files lie directly in {pair.destination}. "
                "Deleted files stay in the backup. Better choose a folder as source."
            )
        elif rival:
            notes[pair.id] = (
                f"The switched-off pair {rival.source} has files in the same backup folder. "
                "Deleted files stay in the backup until you remove that pair or change its destination."
            )
    return notes
