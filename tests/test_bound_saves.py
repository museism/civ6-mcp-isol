"""Strict save isolation. All files, the game connection and OCR are fakes."""

import asyncio
import os
import re
from datetime import datetime
from unittest.mock import AsyncMock

import pytest
from test_save_identity import _game, _host, _map, _save

from civ_mcp import autosave, binding, game_launcher, game_lifecycle, load_screen

PREFIX = "2026-12-21-23-41_"
OTHER = "2026-12-21-23-41-56_"


GAME = binding.GameKey("china", 452367545, 452367546)
VALID_SAVE = _save(_host() + (_game() + _map()) * 2)
WRONG_SAVE = _save(_host() + (_game() + _map(1234)) * 2)


@pytest.fixture
def saves(tmp_path, monkeypatch):
    (tmp_path / "auto").mkdir()
    monkeypatch.setattr(game_launcher, "SINGLE_SAVE_DIR", str(tmp_path))
    monkeypatch.setattr(game_launcher, "SAVE_DIR", str(tmp_path / "auto"))
    monkeypatch.setattr(game_lifecycle, "_saves_requested", {})
    monkeypatch.setenv("CIV_MCP_BIND_SESSION", "1")
    monkeypatch.delenv("CIV_MCP_PRUNE_OLD_SAVES", raising=False)
    monkeypatch.delenv("CIV_MCP_LANGUAGE", raising=False)
    monkeypatch.delenv("CIV_MCP_LINUX_SKIP_LUA_LOAD", raising=False)

    def no_game(*args, **kwargs):
        pytest.fail("unexpected game control")

    for attr in (
        "_navigate_to_save_sync",
        "launch_game",
        "kill_game",
        "dismiss_crash_dialogs",
    ):
        monkeypatch.setattr(game_launcher, attr, no_game)

    def write(name, *, mtime=1000, data=VALID_SAVE):
        path = tmp_path / f"{name}.Civ6Save"
        path.write_bytes(data)
        os.utime(path, (mtime, mtime))
        return path

    write("0_MCP_0064", mtime=3000)
    write("auto/AutoSave_0064", mtime=4000)
    write(OTHER + "0064", mtime=5000)
    write(PREFIX + "0065", mtime=6000, data=WRONG_SAVE)
    with binding.use_scope(binding.SaveScope("thread", GAME, "run", PREFIX)):
        yield write


class Conn:
    gamecore_index = 1
    ingame_index = 2

    def __init__(self):
        self.sent = []

    async def execute_write(self, lua, **kwargs):
        self.sent.append(lua)
        if "QuerySaveGameList" in lua:
            return ["QUERY_SENT"]
        if "Network.SaveGame" in lua:
            return ["OK|saved"]
        return ["RESULT|FOUND"]


def test_creation_time_uses_only_a_verified_opening_save(saves):
    start = datetime(2026, 12, 21, 23, 41, 36)
    saves("auto/AutoSave_0000", data=WRONG_SAVE)
    saves("auto/AutoSave_0010", mtime=start.timestamp() + 600)
    assert autosave.first_turn_time(GAME) is None
    saves("auto/AutoSave_0001", mtime=start.timestamp())
    assert autosave.first_turn_time(GAME) == start


def test_empty_scope_never_falls_back_to_global_files_or_lua(saves):
    conn = Conn()
    assert "No verified saves" in asyncio.run(game_lifecycle.list_saves(conn))
    assert autosave.get_latest_autosave() is None
    assert game_launcher.get_latest_autosave() is None
    assert game_launcher.list_autosaves() == []
    assert game_launcher._resolve_menu_save(None).startswith("Error:")
    assert asyncio.run(game_lifecycle.load_save(conn, 1)).startswith("Error:")
    assert conn.sent == []


def test_strict_mode_without_a_binding_never_uses_legacy_paths(monkeypatch):
    monkeypatch.setenv("CIV_MCP_BIND_SESSION", "1")
    conn = Conn()
    with pytest.raises(binding.BindingError):
        asyncio.run(game_lifecycle.list_saves(conn))
    with pytest.raises(binding.BindingError):
        asyncio.run(game_lifecycle.save_game(conn, "0064"))
    with pytest.raises(binding.BindingError):
        game_launcher._resolve_menu_save(None)
    assert not conn.sent


@pytest.mark.parametrize("name", ["0064", "0_MCP_0064", PREFIX + "0064.Civ6Save"])
def test_load_canonical_name_only(saves, name, monkeypatch):
    monkeypatch.setattr("sys.platform", "win32")
    saves(PREFIX + "0064")
    conn = Conn()
    result = asyncio.run(game_lifecycle.load_game_save(conn, name))
    assert result.startswith("Loading save: " + PREFIX + "0064.")
    assert f's.Name == "{PREFIX}0064"' in conn.sent[0]
    assert "SaveLocationOptions.AUTOSAVE" not in conn.sent[0]
    assert game_launcher._resolve_menu_save(name) == (PREFIX + "0064", None)


def test_turn_names_and_manual_saves_are_scoped_once(saves):
    conn = Conn()
    turn = autosave.get_autosave_for_turn(64)
    assert turn == PREFIX + "0064"
    for name in (turn, "长安.Civ6Save", PREFIX + "长安"):
        result = asyncio.run(game_lifecycle.save_game(conn, name))
        expected = turn if name == turn else PREFIX + "长安"
        assert result == f"Saved: {expected}"
        assert f'gf.Name = "{expected}"' in conn.sent[-1]


@pytest.mark.parametrize("ready", [True, False])
def test_lua_save_load_signals_once_without_pressing_continue(
    saves, monkeypatch, ready
):
    monkeypatch.setattr("sys.platform", "win32")
    saves(PREFIX + "0057")
    waiter = AsyncMock(return_value=ready)
    monkeypatch.setattr(load_screen, "wait_after_request", waiter)

    class TrackedConn(Conn):
        async def execute_write(self, lua, **kwargs):
            lines = await super().execute_write(lua, **kwargs)
            if lines == ["RESULT|FOUND"]:
                marker = re.search(
                    r'print\("(CIV6_MCP_LOAD\|run\|[0-9a-f]{32})"\)', lua
                )
                assert marker and lua.index(marker[0]) < lua.index(
                    "Network.LeaveGame()"
                )
                self.request = marker[1].split("|")[-1]
                return [marker[1], *lines]
            return lines

    conn = TrackedConn()
    result = asyncio.run(game_lifecycle.load_game_save(conn, "0057"))
    waiter.assert_awaited_once_with(binding.current_scope(), conn.request)
    assert len(conn.sent) == 2
    assert (result == load_screen.WAITING_FOR_USER) is ready
    assert "继续游戏" in result and "get_game_overview" in result


@pytest.mark.parametrize(
    "name", [OTHER + "0064", "0065", "../x", PREFIX + "../x", "x:y"]
)
def test_foreign_and_unsafe_targets_rejected_before_any_action(
    saves, name, monkeypatch
):
    conn = Conn()
    kill = AsyncMock()
    monkeypatch.setattr(game_launcher, "kill_game", kill)
    monkeypatch.setattr(game_launcher, "dismiss_crash_dialogs", AsyncMock())
    assert asyncio.run(game_lifecycle.save_game(conn, name)).startswith("Error:")
    assert asyncio.run(game_lifecycle.load_game_save(conn, name)).startswith("Error:")
    assert asyncio.run(game_launcher.restart_and_load(name)).startswith("Error:")
    menu_error = asyncio.run(game_launcher.load_save_from_menu(name))
    assert menu_error.startswith("Error:") and OTHER not in menu_error
    kill.assert_not_awaited()
    assert conn.sent == []


def test_indices_use_the_last_filtered_list_then_revalidate(saves, monkeypatch):
    monkeypatch.setattr("sys.platform", "win32")
    conn = Conn()
    first = saves(PREFIX + "长安", mtime=2000)
    saves(PREFIX + "0064")
    listing = asyncio.run(game_lifecycle.list_saves(conn))
    assert listing.splitlines()[1:] == [f"  1. {PREFIX}长安", f"  2. {PREFIX}0064"]
    saves(PREFIX + "0066", mtime=2500)
    assert PREFIX + "长安" in asyncio.run(game_lifecycle.load_save(conn, 1))
    assert f's.Name == "{PREFIX}长安"' in conn.sent[0]
    first.write_bytes(WRONG_SAVE)
    for i in (0, 1, 3):
        assert asyncio.run(game_lifecycle.load_save(conn, i)).startswith("Error:")
    assert len(conn.sent) == 2


def test_menu_worker_inherits_scope_and_resolves_latest_save(saves, monkeypatch):
    saves(PREFIX + "0064")

    def navigate(name, tab):
        assert binding.current_scope().prefix == PREFIX
        assert tab is None
        return name

    monkeypatch.setattr(game_launcher, "_navigate_to_save_sync", navigate)
    assert asyncio.run(game_launcher.load_save_from_menu()) == PREFIX + "0064"


def test_latest_and_cleanup_only_consider_verified_turn_saves(saves, monkeypatch):
    monkeypatch.setenv("CIV_MCP_PRUNE_OLD_SAVES", "1")
    old = saves(PREFIX + "0063")
    latest = saves(PREFIX + "0064", mtime=1100)
    manual = saves(PREFIX + "手动存档", mtime=2000)
    untouched = {p for p in old.parent.rglob("*.Civ6Save")} - {old, latest}
    assert autosave.get_latest_autosave() == PREFIX + "0064"
    assert game_launcher._resolve_menu_save(None) == (PREFIX + "0064", None)
    assert game_launcher.list_autosaves() == [PREFIX + "0064", PREFIX + "0063"]
    game_lifecycle.cleanup_old_autosaves(keep=1)
    assert not old.exists() and latest.exists()
    assert game_lifecycle.clear_mcp_autosaves() == 1
    assert set(old.parent.rglob("*.Civ6Save")) == untouched
    assert manual.exists()


def test_duplicate_in_autosave_directory_is_ambiguous(saves):
    saves(PREFIX + "0064")
    saves("auto/" + PREFIX + "0064", data=WRONG_SAVE)
    assert game_launcher._resolve_menu_save("0064").startswith("Error:")
    assert autosave.get_latest_autosave() is None


def test_ocr_requires_a_unique_full_scoped_name(saves, monkeypatch):
    target = PREFIX + "0064"
    exact = (target, 1, 2, 3, 4)
    other = (OTHER + "0064", 1, 2, 3, 4)
    partial = ("old_" + target, 1, 2, 3, 4)
    monkeypatch.setattr(game_launcher, "_last_rejected_ocr", [other])
    assert game_launcher._find_save_text([other, partial], target) is None
    assert game_launcher._find_save_text([other], OTHER + "0064") is None
    assert game_launcher._find_save_text([exact, exact], target) is None
    assert game_launcher._find_save_text([other, exact], target) == exact
