"""Platform-aware autosave helpers and save resolution for a bound game.

Only unbound clients may fall back to the game's shared autosave directory.
"""

from __future__ import annotations

import glob
import logging
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .binding import GameKey, SaveScope

log = logging.getLogger(__name__)

_IS_LINUX = sys.platform == "linux"


def first_turn_time(game: GameKey) -> datetime | None:
    """Use only a matching opening autosave. A later save dates a turn, not a game."""
    from .game_launcher import SAVE_DIR, SAVE_EXT
    from .save_identity import read_save_identity

    if SAVE_DIR:
        for name in ("AutoSave_0000", "AutoSave_0001"):
            path = Path(SAVE_DIR) / (name + SAVE_EXT)
            if read_save_identity(path) == (game.civ, game.game_seed, game.map_seed):
                try:
                    return datetime.fromtimestamp(path.stat().st_mtime)
                except (OSError, ValueError, OverflowError):
                    pass
    return None


def bound_save_name(name: str, scope: SaveScope) -> str:
    """Canonical name for writing or reading. Never strip a foreign prefix."""
    from .binding import SAVE_PREFIX
    from .game_launcher import bare_save_name, save_name_error

    name = bare_save_name(name)
    if name.casefold().startswith(scope.prefix.casefold()):
        name = name[len(scope.prefix) :]
    # Old turn references are aliases only, never paths to shared saves.
    legacy = re.fullmatch(r"0_MCP_([0-9]{4,})", name, re.IGNORECASE)
    if legacy:
        name = legacy[1]
    if (
        save_name_error(name)
        or SAVE_PREFIX.match(name)
        or name != name.strip()
        or name.endswith(".")
        or bare_save_name(name) != name
        or re.search(r'[<>:"|?*\x00-\x1f]', name)
    ):
        raise ValueError("Invalid save name or a different game prefix.")
    return scope.prefix + name


def _bound_path(name: str, scope: SaveScope, *, writing: bool = False) -> Path:
    """Keep regular saves distinct from identically named engine autosaves."""
    from .game_launcher import SAVE_DIR, SAVE_EXT, SINGLE_SAVE_DIR

    path = Path(SINGLE_SAVE_DIR) / (name + SAVE_EXT)
    if not SINGLE_SAVE_DIR or os.path.lexists(Path(SAVE_DIR) / path.name):
        raise ValueError("Save location is unavailable or ambiguous.")
    try:
        try:
            metadata = path.lstat()
        except FileNotFoundError:
            if writing:
                return path
            raise
        if (
            metadata.st_nlink == 1
            and not path.is_symlink()
            and path.is_file()
            and scope.owns_file(path)
        ):
            return path
    except OSError:
        pass
    raise ValueError("Save is missing or does not belong to the bound game.")


def bound_save_paths(scope: SaveScope, *, autosaves_only: bool = False) -> list[Path]:
    """Verified files in the bound game, newest first. Never enumerate other runs."""
    from .game_launcher import SAVE_EXT, SINGLE_SAVE_DIR

    if not SINGLE_SAVE_DIR:
        return []
    found: list[tuple[int, Path]] = []
    for path in Path(SINGLE_SAVE_DIR).glob(f"{scope.prefix}*{SAVE_EXT}"):
        if autosaves_only and not re.fullmatch(
            r"[0-9]{4,}", path.stem[len(scope.prefix) :]
        ):
            continue
        try:
            name = bound_save_name(path.stem, scope)
            if name != path.stem:
                continue
            checked = _bound_path(name, scope)
            found.append((checked.stat().st_mtime_ns, checked))
        except (OSError, ValueError):
            continue
    return [path for _, path in sorted(found, reverse=True)]


def resolve_bound_save(
    name: str | None, scope: SaveScope, *, writing: bool = False
) -> str:
    """Resolve to a full save stem, checking ownership before load or overwrite."""
    if name is None:
        if writing:
            raise ValueError("A name is required to save this game.")
        files = bound_save_paths(scope, autosaves_only=True)
        if not files:
            raise ValueError("No verified autosaves for this game.")
        return files[0].stem
    return _bound_path(bound_save_name(name, scope), scope, writing=writing).stem


def get_latest_autosave() -> str | None:
    """Return the name of the latest autosave (no extension).

    On Windows: latest 0_MCP_NNNN in Single/ dir.
    On Linux: latest AutoSave_NNNN in Single/auto/ dir.
    Returns None if no saves found.
    """
    from .binding import current_scope
    from .game_launcher import SAVE_DIR, SINGLE_SAVE_DIR

    if (scope := current_scope()) is not None:
        files = bound_save_paths(scope, autosaves_only=True)
        return files[0].stem if files else None

    if _IS_LINUX:
        # Game's own autosaves: auto/AutoSave_NNNN.Civ6Save
        pattern = os.path.join(SAVE_DIR, "AutoSave_*.Civ6Save")
    else:
        # MCP autosaves: 0_MCP_NNNN.Civ6Save
        pattern = os.path.join(SINGLE_SAVE_DIR, "0_MCP_*.Civ6Save")

    saves = glob.glob(pattern)
    if not saves:
        # Cross-platform fallback
        alt_pattern = os.path.join(
            SAVE_DIR if not _IS_LINUX else SINGLE_SAVE_DIR,
            ("0_MCP_*.Civ6Save" if _IS_LINUX else "AutoSave_*.Civ6Save"),
        )
        saves = glob.glob(alt_pattern)

    if not saves:
        return None

    # Sort by modification time, newest first
    saves.sort(key=os.path.getmtime, reverse=True)
    # Return name without extension
    return os.path.splitext(os.path.basename(saves[0]))[0]


def get_autosave_for_turn(turn: int) -> str:
    """Return the expected autosave name for a specific turn.

    On Windows: 0_MCP_NNNN
    On Linux: AutoSave_NNNN (game's own, may not be exact turn match)
    """
    from .binding import current_scope

    if (scope := current_scope()) is not None:
        return f"{scope.prefix}{turn:04d}"
    if _IS_LINUX:
        return f"AutoSave_{turn:04d}"
    return f"0_MCP_{turn:04d}"


def saves_work_on_this_platform() -> bool:
    """Whether Network.SaveGame writes custom saves reliably."""
    return not _IS_LINUX
