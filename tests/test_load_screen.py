"""Read-only recognition of a loaded save while FireTuner cannot answer."""

import asyncio
import sys
from unittest.mock import AsyncMock

import pytest

from civ_mcp import load_screen
from civ_mcp.binding import GameKey, SaveScope

SCOPE = SaveScope(
    "chat", GameKey("china", -110223, -110223), "match-a", "2026-12-22-14-20_"
)
OLD = """InGame: CIV6_BIND|CIVILIZATION_CHINA|-110223|-110223
InGame: ---END---
InGame: CIV6_BIND_OK
InGame: QUERY_SENT
InGame: ---END---
InGame: CIV6_BIND_OK
"""
MARK = "InGame: CIV6_MCP_LOAD|match-a|req1\n"
FOUND = "InGame: RESULT|FOUND\nInGame: ---END---\nLoadScreen: true\n"
DONE = "LoadScreen: OnLoadGameViewStateDone\n"


@pytest.fixture
def log(tmp_path, monkeypatch):
    path = tmp_path / "Lua.log"
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(load_screen, "_lua_log", lambda: path)
    return path


def test_existing_turn_57_sequence_even_after_server_restart(log):
    log.write_text(OLD + FOUND + "MapLabelManager: 地图\n" + DONE, encoding="utf8")
    assert load_screen.waiting_for_continue(SCOPE)
    assert not load_screen.waiting_for_continue(None)
    assert not load_screen.waiting_for_continue(SCOPE, request="req1")
    assert not load_screen.waiting_for_continue(
        SaveScope("other", GameKey("china", -110223, 2), "other", "2026-12-22-15-20_")
    )


@pytest.mark.parametrize(
    "text",
    [
        "",
        DONE,
        OLD + DONE,
        OLD + FOUND,
        OLD + MARK + FOUND,
        OLD + FOUND + DONE + "InGame: CIV6_BIND_OK\n",
        OLD + FOUND + DONE + "MainMenu: ready\n",
        OLD + FOUND + DONE + "LoadScreen: true\n",
        OLD + FOUND + DONE + DONE,
        OLD + MARK.replace("match-a", "match-b") + FOUND + DONE,
    ],
)
def test_unconfirmed_other_or_stale_load_cannot_prompt(log, text):
    log.write_text(text, encoding="utf8")
    assert not load_screen.waiting_for_continue(SCOPE)


def test_wait_for_current_request_stops_at_first_positive_signal(log, monkeypatch):
    log.write_text(OLD + MARK + FOUND + DONE, encoding="utf8")
    assert not load_screen.waiting_for_continue(SCOPE, request="req2")
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    assert asyncio.run(load_screen.wait_after_request(SCOPE, "req1"))
    sleep.assert_awaited_once()
    assert not asyncio.run(load_screen.wait_after_request(SCOPE, "req2"))
    assert sleep.await_count == 21
