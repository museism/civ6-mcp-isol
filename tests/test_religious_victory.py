"""Replay the turn 90 disagreement between world rankings and the winner."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from ruleset_stubs import GATHERING_STORM, run_lua

from civ_mcp import lua as lq
from civ_mcp import narrate as nr
from civ_mcp.game_state import GameState
from civ_mcp.spectator import CameraController, PopupWatcher

# The game reported (winning team 0, victory index 4). France still had a
# Catholic majority, including Paris with four Catholic and three Confucian
# followers. Neither the GUI nor a test must rewrite France to make it 5/5.
WORLD = """
Game.GetCurrentGameTurn = function() return 90 end
Game.GetWinningTeam = function() return 0, 4 end
GameInfo.Victories[4] = {VictoryType="VICTORY_RELIGIOUS"}
GameInfo.Religions = {
    [2]={ReligionType="RELIGION_CATHOLICISM", Name="天主教"},
    [3]={ReligionType="RELIGION_CONFUCIANISM", Name="儒家思想"},
    [8]={ReligionType="RELIGION_PROTESTANTISM", Name="新教"}
}
local template = Players[0]
local localVis = PlayersVisibility[0]
Players, PlayerConfigurations = {}, {}
local function addPlayer(id, name, team, founded, majority)
    local rel = {
        GetReligionTypeCreated=function() return founded end,
        GetReligionInMajorityOfCities=function() return majority end
    }
    local p = setmetatable({
        GetTeam=function() return team end,
        GetReligion=function() return rel end
    }, {__index=template})
    local city = setmetatable({}, {__index=template:GetCities():GetCapitalCity()})
    city.GetName=function() return name .. "首都" end
    city.GetReligion=function() return {
        GetMajorityReligion=function() return majority end,
        GetReligionsInCity=function() return {} end
    } end
    p.GetCities=function() return {
        Members=function() return ipairs({city}) end,
        GetCapitalCity=function() return city end
    } end
    Players[id] = p
    PlayersVisibility[id] = localVis
    PlayerConfigurations[id] = {
        GetCivilizationShortDescription=function() return name end,
        GetLeaderName=function() return name .. "领袖" end
    }
end
addPlayer(0, "中国", 0, 3, 3)
addPlayer(6, "法国", 6, 2, 2)
addPlayer(7, "刚果", 7, -1, 3)
addPlayer(8, "西班牙", 8, -1, 3)
addPlayer(10, "瑞典", 10, 8, 3)
local paris = Players[6]:GetCities():GetCapitalCity()
paris.GetName = function() return "巴黎" end
paris.GetPopulation = function() return 8 end
paris.GetReligion = function() return {
    GetMajorityReligion = function() return 2 end,
    GetReligionsInCity = function() return {{Religion=2,Followers=4},{Religion=3,Followers=3}} end
} end
"""


def query(build, extra=""):
    lines, _ = run_lua(WORLD + "\n" + extra + "\n" + build(), GATHERING_STORM)
    assert lines[-1] == lq.SENTINEL
    return lines[:-1]


def test_china_turn_90_official_result_wins_over_snapshot_in_both_tools():
    rs = lq.parse_religion_status_response(query(lq.build_religion_status_query))
    vp = lq.parse_victory_progress_response(query(lq.build_victory_progress_query))
    assert vp.game_over == rs.game_over
    assert rs.game_over.victory_type == "VICTORY_RELIGIOUS"
    assert not rs.game_over.is_defeat and rs.game_over.winner_name == "中国"
    assert vp.our_religion_spread == lq.ReligionSummary("儒家思想", 4, 5, True)
    assert vp.religion_majority["法国"] == "RELIGION_CATHOLICISM"
    paris = next(c for c in rs.cities if c.city_name == "巴黎" and c.civ_name == "法国")
    assert paris.followers == {"天主教": 4, "儒家思想": 3}
    for render, data in [
        (nr.narrate_religion_status, rs),
        (nr.narrate_victory_progress, vp),
    ]:
        result = render(data)
        assert result.index("GAME OVER") < result.index("4/5")
        assert "Religious" in result and "IMMINENT" not in result
        assert "RECOMMENDED" not in result and "5/5" not in result
        assert "中国取得宗教胜利" in render(data, zh=True)
    assert not query(lq.build_victory_proximity_query)


@pytest.mark.parametrize(
    "build", [lq.build_gameover_check, lq.build_gameover_check_gamecore]
)
def test_engine_result_is_authoritative_even_for_zero_and_teammates(build):
    result = lq.parse_gameover_response(query(build))
    assert result.victory_type == "VICTORY_RELIGIOUS"
    assert not result.is_defeat and result.player_alive
    # Same 4/5 snapshot, but the game explicitly recorded a different winner.
    result = lq.parse_gameover_response(
        query(build, "Game.GetWinningTeam = function() return 6, 0 end")
    )
    assert result.victory_type == "VICTORY_TECHNOLOGY"
    assert result.is_defeat and result.winner_name == "法国"
    result = lq.parse_gameover_response(
        query(
            build,
            """
        Game.GetLocalPlayer = function() return 7 end
        Players[7].GetTeam = function() return 0 end
    """,
        )
    )
    assert not result.is_defeat


@pytest.mark.parametrize("winner", ["nil", "-1", "nil, 4"])
def test_active_team_progress_is_independent_of_civ_majorities(winner):
    active = f"""
        Game.GetWinningTeam = function() return {winner} end
        Game.GetVictoryProgressForTeam = function(v, t)
            assert(v == "VICTORY_RELIGIOUS" and t == 0)
            return 0.625
        end
    """
    assert lq.parse_gameover_response(query(lq.build_gameover_check, active)) is None
    rs = lq.parse_religion_status_response(
        query(lq.build_religion_status_query, active)
    )
    vp = lq.parse_victory_progress_response(
        query(lq.build_victory_progress_query, active)
    )
    assert rs.team_progress == vp.religion_team_progress == 0.625
    for text in [nr.narrate_religion_status(rs), nr.narrate_victory_progress(vp)]:
        assert "62.5%" in text and "4/5" in text
        assert "VICTORY ACHIEVED" not in text and "GAME OVER" not in text


def test_founded_religion_is_not_domestic_majority_and_counts_unmet_civs():
    extra = """
        Game.GetWinningTeam = function() return nil end
        Game.GetLocalPlayer = function() return 10 end
        Players[10].GetDiplomacy = function()
            return {HasMet=function(_, id) return id ~= 7 end}
        end
    """
    vp = lq.parse_victory_progress_response(
        query(lq.build_victory_progress_query, extra)
    )
    assert vp.local_player_id == 10 and len(vp.players) == 4
    assert vp.our_religion_spread == lq.ReligionSummary("新教", 0, 5, True)
    assert vp.religion_team_progress is None
    text = nr.narrate_victory_progress(vp)
    assert "新教: majority in 0/5" in text
    assert "Religion in 4/4" not in text


def test_even_unanimity_is_not_an_engine_result():
    rs = lq.parse_religion_status_response(["RSUMMARY|儒家思想|5|5"])
    assert "VICTORY ACHIEVED" not in nr.narrate_religion_status(rs)
    assert rs.game_over is None


@pytest.mark.parametrize(
    "method", ["get_religion_status", "get_victory_progress", "check_game_over"]
)
def test_frozen_end_screen_still_reports_official_winner(method):
    conn = AsyncMock()
    conn.execute_write.side_effect = TimeoutError("InGame is unavailable")
    conn.execute_read.return_value = query(lq.build_gameover_check_gamecore)
    result = asyncio.run(getattr(GameState(conn), method)())
    outcome = result if method == "check_game_over" else result.game_over
    assert outcome.victory_type == "VICTORY_RELIGIOUS" and not outcome.is_defeat
    conn.execute_read.assert_awaited_once_with(lq.build_gameover_check_gamecore())


def test_score_victory_is_not_overridden_by_stats_or_religious_majority():
    lines = query(
        lq.build_gameover_check,
        """
        GameInfo.Victories[4] = {VictoryType="VICTORY_SCORE"}
        Game.TestVictory = function() return true end
    """,
    )
    assert lq.parse_gameover_response(lines).victory_type == "VICTORY_SCORE"


def test_disabled_religious_victory_keeps_distribution_but_no_meter():
    rs = lq.parse_religion_status_response(
        query(
            lq.build_religion_status_query,
            """
        Game.GetWinningTeam = function() return nil end
        Game.IsVictoryEnabled = function() return false end
        Game.GetVictoryProgressForTeam = function() return 1 end
    """,
        )
    )
    assert rs.team_progress is None
    text = nr.narrate_religion_status(rs)
    assert "disabled" in text and "4/5" in text
    assert "IMMINENT" not in text


def test_pending_ai_diplomacy_keeps_background_polling_out_of_ingame():
    conn = AsyncMock()
    state = GameState(conn)
    state._pending_end_turn = True
    conn.execute_read.return_value = ["GAME_ACTIVE"]
    camera = CameraController(conn, paused=lambda: state._pending_end_turn)
    popups = PopupWatcher(conn, paused=lambda: state._pending_end_turn)
    assert asyncio.run(camera._is_diplomacy_active())
    assert asyncio.run(popups._poll()) == "CRITICAL"
    assert asyncio.run(state.check_game_over()) is None
    conn.execute_write.assert_not_awaited()
    conn.execute_read.assert_awaited_once_with(lq.build_gameover_check_gamecore())


@pytest.mark.parametrize(
    "probe", [lq.build_gameover_check, lq.build_gameover_check_gamecore]
)
def test_no_defeat_from_turn_limit_while_the_engine_has_no_winner(probe):
    active = query(
        probe,
        """
        Game.GetCurrentGameTurn=function() return 500 end
        Game.GetMaxTurns=function() return 500 end
        Game.GetWinningTeam=function() return nil end
    """,
    )
    assert active == ["GAME_ACTIVE"]
    eliminated = query(
        probe,
        """
        Game.GetWinningTeam=function() return nil end
        Players[0].IsAlive=function()return false end
    """,
    )
    result = lq.parse_gameover_response(eliminated)
    assert result and result.is_defeat and result.victory_type == "Elimination"


def test_missing_victory_index_does_not_guess_a_cause_from_rankings():
    result = lq.parse_gameover_response(
        query(
            lq.build_gameover_check,
            """
        Game.GetWinningTeam=function()return 6,98765 end
        Game.GetMaxTurns=function()return 80 end
        Game.TestVictory=function()return true end
        GameInfo.Victories[98765]=nil
    """,
        )
    )
    assert result and result.is_defeat and result.victory_type == "Unknown"


@pytest.mark.parametrize(
    "rows",
    [
        ["GAME_OVER|not-an-outcome"],
        ["GAME_OVER|VICTORY", "GAME_OVER|DEFEAT"],
        ["GAME_ACTIVE", "GAME_OVER|VICTORY"],
        ["ERR:stale", "GAME_OVER|DEFEAT"],
    ],
)
def test_bad_or_ambiguous_results_never_declare_victory(rows):
    assert lq.parse_gameover_response(rows) is None


def test_missing_team_uses_independent_observation_or_stops():
    from civ_mcp.connection import LuaError

    rows = query(lq.build_gameover_check, "Players[0].GetTeam=function()return nil end")
    assert rows == ["RESULT_UNCONFIRMED"]
    conn = AsyncMock()
    conn.execute_write.return_value = rows
    conn.execute_read.return_value = query(lq.build_gameover_check_gamecore)
    verdict = asyncio.run(GameState(conn).check_game_over())
    assert verdict and not verdict.is_defeat
    conn.execute_read.return_value = rows
    with pytest.raises(LuaError, match="RESULT_UNCONFIRMED"):
        asyncio.run(GameState(conn).check_game_over())
