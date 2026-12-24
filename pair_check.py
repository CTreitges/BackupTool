"""Folder pairs that would clear away each other's backup, or the source itself."""
from __future__ import annotations

import os
from pathlib import Path

from config import Config, FolderPair


def dest_root(pair: FolderPair) -> Path:
    """Folder that holds the backup of a pair: the source's name below the destination."""
    return Path(pair.destination) / Path(pair.source).name


def _parts(path: str | Path) -> tuple[str, ...]:
    return Path(os.path.normcase(os.path.abspath(path))).parts


def _inside(path: str | Path, folder: str | Path) -> bool:
    """True if path is folder itself or lies somewhere below it."""
    return _parts(path)[:len(_parts(folder))] == _parts(folder)


def _share_target(a: FolderPair, b: FolderPair) -> bool:
    return _inside(dest_root(a), dest_root(b)) or _inside(dest_root(b), dest_root(a))


def _complete(config: Config) -> list[FolderPair]:
    return [p for p in config.folder_pairs if p.source and p.destination]


def pair_conflicts(config: Config) -> dict[str, str]:
    """Enabled pairs that must not run, by id, with the reason.

    A full scan moves everything out of the backup folder that is not in the source. So no
    other backup and no source may lie in there, and the backup may not lie in its source.
    """
    pairs = _complete(config)
    conflicts: dict[str, str] = {}
    for pair in pairs:
        if not pair.enabled:
            continue
        target = dest_root(pair)
        source = next((p.source for p in pairs if _inside(p.source, target)), None)
        rival = next((p for p in pairs if p is not pair and p.enabled and _share_target(pair, p)), None)
        if _inside(target, pair.source):
            conflicts[pair.id] = f"The backup folder {target} lies in the source. Choose another destination."
        elif source:
            conflicts[pair.id] = f"The source {source} lies in the backup folder {target}. Choose another destination."
        elif rival:
            conflicts[pair.id] = (
                f"{pair.source} and {rival.source} would share the backup folder {target}. "
                "Choose another destination for one of them."
            )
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
        rival = next((p for p in pairs if p is not pair and not p.enabled and _share_target(pair, p)), None)
        if not Path(os.path.abspath(pair.source)).name:
            notes[pair.id] = (
                f"The source is a whole drive, its files lie directly in {pair.destination}. "
                "Deleted files stay in the backup. Better choose a folder as source."
            )
        elif rival:
            notes[pair.id] = (
                f"The switched-off pair {rival.source} uses the same backup folder. "
                "Deleted files stay in the backup until you remove that pair or change its destination."
            )
    return notes
