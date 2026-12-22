"""Simulate Civ VI's ActionPanel in Lua 5.1 without a live game."""

import pytest

from civ_mcp.lua._helpers import SENTINEL
from civ_mcp.lua.turn_status import build_turn_status_query, parse_turn_status

lua51 = pytest.importorskip("lupa.lua51")
RETURNED_ROW = "TURN_STATUS|74|true|false|false|false|false|true|NONE"


@pytest.fixture
def probe():
    lua = lua51.LuaRuntime()
    output = []
    lua.globals().print = output.append
    lua.execute("""
        turn, me = 74, 0
        active, sent, unready = true, false, false
        processing, busy, canEnd = false, false, true
        first, dismissed, blocker = 0, false, 73
        actions = 0
        function forbidden() actions = actions + 1 end
        Game = {
            GetCurrentGameTurn = function() return turn end,
            GetLocalPlayer = function() return me end,
        }
        Players = {[0] = {
            IsTurnActive = function() return active end,
            CanUnreadyTurn = function() return unready end,
        }}
        UI = {
            HasSentTurnComplete = function() return sent end,
            IsProcessingMessages = function() return processing end,
            IsGameCoreBusy = function() return busy end,
            CanEndTurn = function() return canEnd end,
            RequestAction = forbidden,
        }
        Events = {LocalPlayerTurnUnready = {Add = forbidden, Remove = forbidden}}
        EndTurnBlockingTypes = {NO_ENDTURN_BLOCKING = 0}
        NotificationManager = {
            GetFirstEndTurnBlocking = function(player)
                assert(player == 0)
                return first
            end,
            FindEndTurnBlocking = function(id, player)
                assert(player == 0 and id == first)
                return {
                    IsDismissed = function() return dismissed end,
                    GetEndTurnBlocking = function() return blocker end,
                }
            end,
            Dismiss = forbidden,
            SendActivated = forbidden,
        }
    """)

    def run(change=""):
        output.clear()
        lua.execute(change)
        lua.execute(build_turn_status_query())
        assert output.pop() == SENTINEL
        assert len(output) == 1
        assert lua.globals().actions == 0
        return parse_turn_status(output, 74)

    return run


def test_turn_74_unready_after_first_meet(probe):
    assert probe("sent=true; unready=true; canEnd=false") == "IN_FLIGHT"
    assert probe("sent=false; unready=false; processing=true") == "BUSY"
    assert probe("processing=false; canEnd=true") == "RETURNED"
    assert probe() == "RETURNED"
    assert probe("turn=75") == "ADVANCED"


def test_local_blocker_requires_a_matching_live_notification(probe):
    assert probe("canEnd=false; first=73") == "RETURNED"
    assert probe("dismissed=true") == "UNKNOWN"
    assert probe("dismissed=false; blocker=72") == "UNKNOWN"
    assert probe("NotificationManager.FindEndTurnBlocking=function() end") == "UNKNOWN"


@pytest.mark.parametrize(
    "change, expected",
    [
        ("active=false; canEnd=false", "INACTIVE"),
        ("active=false; canEnd=false; sent=true", "IN_FLIGHT"),
        ("sent=true; canEnd=false", "IN_FLIGHT"),
        ("busy=true", "BUSY"),
        ("processing=true", "BUSY"),
        ("processing=true; first=73; canEnd=false", "BUSY"),
        ("turn=73", "UNKNOWN"),
        ("turn=75; active=false; canEnd=false", "ADVANCED"),
        ("active=false; canEnd=true", "UNKNOWN"),
        ("sent=false; unready=true", "UNKNOWN"),
        ("first=73; canEnd=true", "UNKNOWN"),
        ("canEnd=false; first=0", "UNKNOWN"),
    ],
)
def test_states(probe, change, expected):
    assert probe(change) == expected


@pytest.mark.parametrize(
    "change",
    [
        "Game=nil",
        "me=-1",
        "me=2",
        "active=nil",
        "unready=nil",
        "sent=0",
        "busy='false'",
        "processing=nil",
        "canEnd=nil",
        "first=nil",
        "EndTurnBlockingTypes.NO_ENDTURN_BLOCKING=nil",
        "UI.HasSentTurnComplete=nil",
        "UI.IsGameCoreBusy=function() error('no game') end",
        "NotificationManager=nil",
        "UI.CanEndTurn=function() turn=75; return true end",
        "UI.CanEndTurn=function() me=1; return true end",
    ],
)
def test_unknown_api_and_context_changes_never_clear_pending(probe, change):
    assert probe(change) == "UNKNOWN"


@pytest.mark.parametrize(
    "lines",
    [
        [],
        ["TURN_STATUS|UNKNOWN"],
        [RETURNED_ROW, RETURNED_ROW],
        [RETURNED_ROW, "TURN_STATUS|UNKNOWN"],
        [RETURNED_ROW.rsplit("|", 1)[0]],
        [RETURNED_ROW + "|extra"],
        [RETURNED_ROW.replace("74", "7_4")],
        [RETURNED_ROW.replace("74", "七十四")],
        [RETURNED_ROW.replace("false", "nil")],
        [RETURNED_ROW.replace("NONE", "?")],
    ],
)
def test_bad_or_ambiguous_status_lines(lines):
    assert parse_turn_status(lines, 74) == "UNKNOWN"


def test_unrelated_debug_lines_are_ignored():
    assert parse_turn_status(["loading", RETURNED_ROW, "74"], 74) == "RETURNED"
    assert parse_turn_status([RETURNED_ROW], None) == "UNKNOWN"
