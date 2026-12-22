"""Check save identity against existing CivBench files and malformed headers."""

import os
import stat
import struct
from pathlib import Path
from types import SimpleNamespace

import pytest

from civ_mcp.save_identity import read_save_identity


@pytest.mark.parametrize(
    "name, expected",
    [
        ("0A_GROUND_CONTROL", ("babylon_stk", -1851106432, -1851106431)),
        ("0B_SNOWFLAKE", ("korea", -821106432, -821106431)),
        ("0C_CRY_HAVOC", ("sumeria", -696073728, -696073727)),
    ],
)
def test_civbench_saves(name, expected):
    path = Path(__file__).resolve().parents[1] / "evals" / "saves" / f"{name}.Civ6Save"
    assert read_save_identity(path) == expected


def _host(value=b"CIVILIZATION_CHINA\0"):
    return struct.pack("<IIII", 0xAF9AE4BB, 5, 0x21000000 + len(value), 1) + value


def _game(seed=452367545):
    return struct.pack("<IIIIi", 0x04EE548C, 3, 0, 0, seed)


def _map(seed=452367546):
    return struct.pack("<IIIIi", 0x96C5C77C, 3, 0, 0, seed)


def _save(header, payload=b""):
    # The preview image can contain an earlier bare zlib signature.
    return (
        b"CIV6\x01\0\0\0preview\x78\x9cCIVILIZATION_KOREA\0"
        + header
        + struct.pack("<I", 65536)
        + (b"\x78\x9c" + payload).ljust(65536, b"\0")
    )


@pytest.mark.parametrize(
    "game, map_seed",
    [(452367545, 452367546), (-2147483648, 2147483647), (0, -15), (-1, 0)],
)
def test_signed_seeds_only_in_configuration(tmp_path, game, map_seed):
    path = tmp_path / "另一局_99.Civ6Save"
    header = _host() + (_map(map_seed) + _game(game)) * 2
    # Contradictory fields outside the header must have no influence.
    data = _save(header, _host(b"CIVILIZATION_FRANCE\0") + _game(1) + _map(2))
    path.write_bytes(data)
    assert read_save_identity(path) == ("china", game, map_seed)
    assert path.read_bytes() == data


def test_absent_map_seed_cannot_be_inferred(tmp_path):
    path = tmp_path / "without_map.Civ6Save"
    path.write_bytes(_save(_host() + _game() * 2))
    assert read_save_identity(path) == ("china", 452367545, None)


def test_type_two_seed_records_from_custom_start(tmp_path):
    path = tmp_path / "AutoSave_0001.Civ6Save"
    game = struct.pack("<IIIIi", 0x04EE548C, 2, 0, 0, -110223)
    world = struct.pack("<IIIIi", 0x96C5C77C, 2, 0, 0, -110223)
    path.write_bytes(_save(_host() + (game + world) * 2))
    assert read_save_identity(path) == ("china", -110223, -110223)
    path.write_bytes(_save(_host() + game + world + game + _map(99)))
    assert read_save_identity(path) is None
    path.write_bytes(_save(_host() + (game + world.replace(b"\x02", b"\x07", 1)) * 2))
    assert read_save_identity(path) is None


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"unsupported" + _save(_host() + _game() * 2),
        _save(_game() * 2),  # the untagged preview civilization does not count
        _save(_host() * 2 + _game() * 2),
        _save(_host(b"CIVILIZATION_../FOO\0") + _game() * 2),
        _save(_host(b"CIVILIZATION_UNKNOWN\0") + _game() * 2),
        _save(_host(b"CIVILIZATION_CHINA") + _game() * 2),
        _save(_host() + _map() * 2),
        _save(_host() + _game()),
        _save(_host() + _game() * 3),
        _save(_host() + _game() + _game(99)),
        _save(_host() + _game() * 2 + _map()),
        _save(_host() + _game() * 2 + _map() + _map(-1)),
        _save(_host() + _game() * 2 + _map() + _map()[:-1]),
        _save(_host() + _game() * 2 + _map()[:4] + bytes(16) + _map()),
        _save(_host(), _game() * 2),  # only in compressed data
        _save(_host() + _game() * 2)[:100],
    ],
)
def test_unrecognized_partial_or_ambiguous_save(tmp_path, data):
    path = tmp_path / "bad.Civ6Save"
    path.write_bytes(data)
    assert read_save_identity(path) is None


def test_header_scan_is_bounded(tmp_path):
    path = tmp_path / "large.Civ6Save"
    path.write_bytes(_save(bytes(1024 * 1024) + _host() + _game() * 2))
    assert read_save_identity(path) is None


def test_missing_file_and_directory(tmp_path):
    assert read_save_identity(tmp_path / "missing") is None
    assert read_save_identity(tmp_path) is None


def test_changed_or_unreadable_file_is_not_identified(tmp_path, monkeypatch):
    path = tmp_path / "current.Civ6Save"
    path.write_bytes(_save(_host() + _game() * 2))
    replacement = tmp_path / "replacement.Civ6Save"
    replacement.write_bytes(_save(_host() + _game(-9) * 2))
    original_open = os.open

    def switched(name, flags):
        return original_open(replacement, flags)

    def denied(name, flags):
        raise PermissionError("busy")

    for opener in (switched, denied):
        monkeypatch.setattr(os, "open", opener)
        assert read_save_identity(path) is None


@pytest.mark.parametrize("link", ["file", "directory", "junction"])
def test_link_rejected_before_open(tmp_path, monkeypatch, link):
    # Windows often denies creating symlinks, so simulate the metadata even
    # on hosts without developer mode. Any attempt to open the file fails.
    path = tmp_path / "linked.Civ6Save"
    if link == "file":
        monkeypatch.setattr(
            Path, "lstat", lambda p: SimpleNamespace(st_mode=stat.S_IFLNK)
        )
    else:
        attr = "is_symlink" if link == "directory" else "is_junction"
        monkeypatch.setattr(Path, attr, lambda p: p == tmp_path)
    monkeypatch.setattr(os, "open", lambda *a, **k: pytest.fail("opened a link"))
    assert read_save_identity(path) is None
