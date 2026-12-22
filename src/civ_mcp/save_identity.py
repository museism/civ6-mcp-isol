"""Read the host and seeds from a local Civ VI save without loading the game.

The tagged fields below were checked against Windows saves and the three
CivBench scenarios. They can rule out mismatches. They cannot guarantee
uniqueness because players can choose both seeds when creating a new game.
"""

from __future__ import annotations

import mmap
import os
import re
import stat
import struct
from pathlib import Path

# Only the uncompressed configuration area is relevant. The first compressed
# chunk has a 64 KiB length prefix and a zlib header. A bare zlib signature
# also occurs in embedded images before the configuration records.
_HEADER_LIMIT = 1024 * 1024
_FIRST_CHUNK = b"\x00\x00\x01\x00\x78\x9c"
_HOST_CIV = bytes.fromhex("bb e4 9a af")
_GAME_SEED = bytes.fromhex("8c 54 ee 04")
_MAP_SEED = bytes.fromhex("7c c7 c5 96")
# Both encodings carry a signed 32-bit seed. Custom negative seeds can
# appear with type 2 while randomly assigned seeds commonly use type 3.
_INT_FIELDS = (b"\x02" + bytes(11), b"\x03" + bytes(11))


def _read_header(path: Path) -> bytes | None:
    # Walk from the root so a link or Windows directory junction is rejected
    # before looking at anything under it. Never resolve a save path first.
    for parent in reversed(path.absolute().parents):
        if parent.is_symlink() or parent.is_junction():
            return None
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or not before.st_size:
        return None

    def opener(name: str, flags: int) -> int:
        return os.open(name, flags | getattr(os, "O_NOFOLLOW", 0))

    with open(path, "rb", opener=opener) as save:
        opened = os.fstat(save.fileno())
        if not os.path.samestat(before, opened) or opened.st_size != before.st_size:
            return None
        size = min(opened.st_size, _HEADER_LIMIT)
        with mmap.mmap(save.fileno(), size, access=mmap.ACCESS_READ) as data:
            if data[:8] != b"CIV6\x01\x00\x00\x00":
                return None
            end = data.find(_FIRST_CHUNK)
            if end < 0 or opened.st_size < end + 4 + 65536:
                return None
            header = data[:end]
        after = path.lstat()
        if (
            not os.path.samestat(after, opened)
            or after.st_size != opened.st_size
            or after.st_mtime_ns != opened.st_mtime_ns
        ):
            return None
        return header


def _seed(header: bytes, tag: bytes) -> int:
    # The observed headers store two copies. Never rely on just the first
    # copy or infer the map seed by adding one to the game seed.
    if header.count(tag) != 2:
        raise ValueError("Missing or ambiguous seed records")
    first, second = header.find(tag), header.rfind(tag)
    if not all(header.startswith(_INT_FIELDS, p + 4) for p in (first, second)):
        raise ValueError("Unexpected seed record type")
    seed = struct.unpack_from("<i", header, first + 16)[0]
    if seed != struct.unpack_from("<i", header, second + 16)[0]:
        raise ValueError("Conflicting seed records")
    return seed


def read_save_identity(path: Path) -> tuple[str, int, int | None] | None:
    """Return (lowercase host civ, game seed, optional map seed) or None.

    An entirely absent map seed is unknown. A partial or contradictory pair
    invalidates the identity, as does an unreadable or unsupported header.
    """
    try:
        header = _read_header(path)
        if not header or header.count(_HOST_CIV) != 1:
            return None
        # The save also includes many candidate civilizations. Only the
        # tagged host string identifies the single-player civilization.
        p = header.index(_HOST_CIV)
        if header[p + 4 : p + 8] != b"\x05\0\0\0":
            return None
        if header[p + 11 : p + 16] != b"\x21\x01\0\0\0":
            return None
        length = int.from_bytes(header[p + 8 : p + 11], "little")
        value = header[p + 16 : p + 16 + length]
        match = re.fullmatch(rb"CIVILIZATION_([A-Z][A-Z0-9_]*)\x00", value)
        if not match or len(value) != length:
            return None
        civ = match[1].decode("ascii").lower()
        if civ in {"unknown", "random", "none"}:
            return None
        game = _seed(header, _GAME_SEED)
        map_seed = _seed(header, _MAP_SEED) if _MAP_SEED in header else None
        return civ, game, map_seed
    except (OSError, ValueError, struct.error):
        return None
