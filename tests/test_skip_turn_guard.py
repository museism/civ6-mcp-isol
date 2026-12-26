"""Replay the separate InGame and GameCore turn clocks without a live game."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from civ_mcp import lua as lq
from civ_mcp.game_state import GameState

lua51 = pytest.importorskip("lupa.lua51")


@pytest.fixture(params=["batch", "single"])
def world(request):
    vm = lua51.LuaRuntime()
    lines = []
    vm.globals().print = lambda value: lines.append(str(value))
    vm.execute("""
        uiTurn, coreTurn, uiActive, coreActive = 23, 23, true, true
        sent, unready, processing, busy = false, false, false, false
        orders, skips, remaining = 0, 0, 2
        Game = {
            GetLocalPlayer=function() return 0 end,
            GetCurrentGameTurn=function() return inUI and uiTurn or coreTurn end
        }
        UI = {
            HasSentTurnComplete=function() return sent end,
            IsProcessingMessages=function() return processing end,
            IsGameCoreBusy=function() return busy end
        }
        ContextPtr = {LookUpControl=function(_, path)
            if path == panel then return {IsHidden=function() return false end} end
        end}
        local unit = {
            GetX=function() return 8 end, GetType=function() return 1 end,
            GetMovesRemaining=function() return remaining end, GetDamage=function() return 0 end
        }
        current = unit
        local units = {
            FindID=function(_, idx) assert(idx == 7); return unit end,
            Members=function() return ipairs({unit}) end
        }
        Players = {[0]={
            IsTurnActive=function() if inUI then return uiActive end; return coreActive end,
            CanUnreadyTurn=function() return unready end, GetUnits=function() return units end,
        }}
        GameInfo = {UnitOperations={}, Units={[1]={Combat=20}}}
        UnitOperationTypes = {FORTIFY=42}
        UnitManager = {
            CanStartOperation=function() return true end,
            RequestOperation=function(u, op)
                assert(inUI and u==unit and op==42)
                orders=orders+1
                return true
            end,
            FinishMoves=function(u)
                assert(not inUI and u==unit)
                skips=skips+1; remaining=0
            end
        }
    """)
    conn = AsyncMock()
    game = GameState(conn)

    def execute(script, ui):
        lines.clear()
        vm.globals().inUI = ui
        vm.execute(script)
        assert lines.pop() == lq.SENTINEL
        return lines.copy()

    conn.execute_read.side_effect = lambda script: execute(script, False)
    conn.execute_write.side_effect = lambda script: execute(script, True)
    batch = request.param == "batch"
    skip = game.skip_remaining_units if batch else lambda: game.skip_unit(7)
    return vm, game, skip, batch


def test_skip_only_consumes_this_turn_movement(world):
    vm, _, skip, batch = world
    result = asyncio.run(skip())
    assert result == ("SKIPPED|1 units" if batch else "SKIPPED")
    assert vm.eval("orders==0 and skips==1 and remaining==0")


@pytest.mark.parametrize(
    "state,reason",
    [
        (
            'coreTurn=24; panel="/InGame/WorldPopups/NaturalDisasterPopup"',
            "TURN_CHANGED",
        ),
        ("uiTurn=24", "TURN_CHANGED"),
        ("uiActive=false", "TURN_INACTIVE"),
        ("sent=true", "TURN_PROCESSING"),
        ("unready=true", "TURN_PROCESSING"),
        ("processing=true", "TURN_PROCESSING"),
        ("busy=true", "TURN_PROCESSING"),
        ("ContextPtr=nil", "TURN_UNCONFIRMED"),
        ('panel="/InGame/WorldPopups/NaturalDisasterPopup"', "NaturalDisasterPopup"),
        ('panel="/InGame/NaturalWonderPopup"', "NATURAL_WONDER"),
        ('panel="/InGame/Diplomacy/DiplomacyDealView"', "DiplomacyDealView"),
        ('panel="/InGame/FakePopups/GenericPopup"', "GenericPopup"),
    ],
)
def test_stale_or_busy_ui_never_issues_orders(world, state, reason):
    vm, game, skip, _ = world
    vm.execute(state)
    result = asyncio.run(skip())
    assert reason in result and "get_game_overview" in result
    assert vm.eval("orders==0 and skips==0")
    assert game.conn.execute_read.await_count == 1  # turn lookup only


@pytest.mark.parametrize("state", ["coreTurn=24", "coreActive=false", "pending"])
def test_change_between_phases_preserves_new_turn_movement(world, state):
    vm, game, skip, _ = world
    execute = game.conn.execute_write.side_effect

    def advance(script):
        reply = execute(script)
        if state == "pending":
            game._pending_end_turn = True
        else:
            vm.execute(state)
        return reply

    game.conn.execute_write.side_effect = advance
    result = asyncio.run(skip())
    assert "Error: TURN_" in result and "SKIPPED" not in result
    assert vm.eval("orders==0 and skips==0 and remaining==2")


@pytest.mark.parametrize("pending", [True, False])
def test_unknown_or_pending_turn_does_not_touch_ui(world, pending):
    _, game, skip, _ = world
    game._pending_end_turn = pending
    game.conn.execute_read.side_effect = None
    game.conn.execute_read.return_value = ["23", "24"]
    assert "Error: TURN_" in asyncio.run(skip())
    game.conn.execute_write.assert_not_awaited()
    assert game.conn.execute_read.await_count == int(not pending)


@pytest.mark.parametrize(
    "response", [[], ["ERR:BLOCKED"], ["OK:WRONG"], TimeoutError()]
)
def test_unconfirmed_first_phase_never_runs_finish_moves(world, response):
    vm, game, skip, _ = world
    game.conn.execute_write = AsyncMock(side_effect=[response])
    assert "Error:" in asyncio.run(skip())
    assert game.conn.execute_read.await_count == 1
    assert vm.globals().skips == 0


@pytest.mark.parametrize("world", ["batch"], indirect=True)
def test_damaged_unit_never_receives_implicit_healing_or_fortify(world):
    vm, _, skip, _ = world
    vm.execute("""
        GameInfo.UnitOperations.UNITOPERATION_HEAL={Hash=17}
        current.GetDamage=function() return 60 end
        UnitManager.RequestOperation=function() error("unexpected operation") end
    """)
    assert asyncio.run(skip()) == "SKIPPED|1 units"
    assert vm.eval("orders==0 and skips==1 and remaining==0")


@pytest.mark.parametrize(
    "result",
    [
        "skips=skips+1; return false",
        "skips=skips+1; error('failed')",
        "skips=skips+1; return true",
        "skips=skips+1; coreTurn=24; remaining=3",
    ],
)
def test_no_false_receipt_or_replay_for_unconfirmed_finish(world, result):
    vm, _, skip, batch = world
    vm.execute("UnitManager.FinishMoves=function() " + result + " end")
    reply = asyncio.run(skip())
    assert "SKIP_UNCONFIRMED" in reply and "SKIPPED" not in reply
    if batch:
        assert "confirmed=0" in reply
    assert vm.eval("orders==0 and skips==1")


def test_exhausted_unit_is_untouched(world):
    vm, _, skip, batch = world
    vm.execute("remaining=0")
    assert asyncio.run(skip()) == ("SKIPPED|0 units" if batch else "NO_MOVES")
    assert vm.eval("orders==0 and skips==0")


@pytest.mark.parametrize("world", ["batch"], indirect=True)
def test_skip_stops_at_first_unknown_result_and_reports_partial_count(world):
    vm, _, skip, _ = world
    vm.execute("""
        local function make(moves)
            return {GetX=function() return 5 end, GetMovesRemaining=function(self) return self.moves end, moves=moves}
        end
        exhausted, first, second, third = make(0), make(2), make(3), make(1)
        Players[0]:GetUnits().Members=function() return ipairs({exhausted, first, second, third}) end
        UnitManager.FinishMoves=function(unit)
            skips=skips+1
            if unit==second then return false end
            unit.moves=0
        end
    """)
    assert "SKIP_UNCONFIRMED|confirmed=1" in asyncio.run(skip())
    assert vm.eval(
        "orders==0 and skips==2 and first.moves==0 and second.moves==3 and third.moves==1"
    )
