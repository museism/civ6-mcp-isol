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
        orders, skips = 0, 0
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
            GetMovesRemaining=function() return 2 end, GetDamage=function() return 0 end
        }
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
                skips=skips+1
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


def test_same_turn_skips_return_original_receipt(world):
    vm, _, skip, batch = world
    result = asyncio.run(skip())
    assert result == (
        "FORTIFIED|1 fortified, 0 healing\nSKIPPED|1 units" if batch else "SKIPPED"
    )
    assert vm.globals().orders == int(batch)
    assert vm.globals().skips == 1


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
    vm, game, skip, batch = world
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
    assert vm.globals().orders == int(batch) and vm.globals().skips == 0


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
def test_failed_fortify_request_prevents_finish_moves(world):
    vm, game, skip, _ = world
    vm.execute("UnitManager.RequestOperation=function() return false end")
    assert "FORTIFY_UNCONFIRMED" in asyncio.run(skip())
    assert game.conn.execute_read.await_count == 1
    assert vm.globals().skips == 0
