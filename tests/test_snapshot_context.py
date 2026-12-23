"""Turn snapshots must use the same InGame unit query as get_units."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from civ_mcp import lua as lq
from civ_mcp.game_state import GameState
from civ_mcp.narrate import narrate_overview


@pytest.mark.parametrize("bootstrap", [True, False])
def test_snapshot_reads_ranged_targets_in_game(bootstrap):
    conn = AsyncMock()
    replies = {
        lq.build_overview_query(): [
            "79|0|中国|永乐|178|13|28|17|36|天文导航|封建主义|0|1|128"
        ],
        lq.build_units_query(): [
            "7|7|弓箭手|UNIT_ARCHER|9,24|2/2|85/100|15|25|0|UNIT_WARRIOR@9,26(100hp)"
        ],
        lq.build_cities_query(): [],
        lq.build_stockpile_query(): [],
    }
    conn.execute_write.side_effect = replies.__getitem__
    conn.execute_read.side_effect = {
        'print(Game.GetCurrentGameTurn()); print("---END---")': ["79"]
    }.__getitem__
    game = GameState(conn)
    if bootstrap:
        asyncio.run(game.get_game_overview())
        snapshot = game._last_snapshot
    else:
        snapshot = asyncio.run(game._take_snapshot())

    assert snapshot is not None and snapshot.turn == 79
    assert snapshot.units[7].targets == ["UNIT_WARRIOR@9,26(100hp)"]
    conn.execute_write.assert_any_await(lq.build_units_query())


def test_overview_discloses_different_turns_without_assuming_a_popup():
    conn = AsyncMock()
    conn.execute_write.return_value = ["23|0|测试|测试|50|8|3|1|0|None|None|1|4|37"]
    conn.execute_read.return_value = ["24"]
    game = GameState(conn)
    overview = asyncio.run(game.get_game_overview())
    for zh in (False, True):
        text = narrate_overview(overview, zh=zh)
        assert text.startswith("TURN_CHANGED | InGame=23, GameCore=24")
        assert "dismiss_popup" in text and "NATURAL_DISASTER_VISIBLE" not in text
    assert game._last_snapshot is None
    conn.execute_write.assert_awaited_once()
