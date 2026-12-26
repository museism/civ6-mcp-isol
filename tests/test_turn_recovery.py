"""Replay interrupted turns through the foreground recovery path only."""

import asyncio
from unittest.mock import AsyncMock

import pytest
import test_background_trade_turn as trade_cases
import test_diplomacy_overview as overview_cases
import test_natural_wonder_recovery as wonder_cases
import test_unit_turn_blocker as unit_cases
from test_background_trade_turn import _turn_74

from civ_mcp import lua as lq
from civ_mcp import turn_recovery as recovery
from civ_mcp.binding import BindingError
from civ_mcp.end_turn import TurnReading, describe_turn_status
from civ_mcp.game_state import GameState

# Reuse the actual local Lua worlds used by the individual incident tests.
game = trade_cases.game
screen = overview_cases.screen
world, eruption = wonder_cases.world, wonder_cases.eruption
unit_turn = unit_cases.unit_turn


def test_turn_23_disaster_while_ui_one_turn_behind(eruption):
    vm, gs = eruption
    vm.execute("turn=23; visible=true; active=false; advance=true")
    gs.get_core_turn = AsyncMock(return_value=24)
    gs.begin_turn_request(23)
    result = asyncio.run(recovery.recover_turn(gs))
    assert result.startswith("TURN_ADVANCED")
    assert "NATURAL_DISASTER_CLOSED" in result and "灾难性火山喷发" in result
    assert vm.eval("clicks==1 and releases==1 and turn==24 and submissions==0")
    assert gs._pending_end_turn_from == 23  # report still due


@pytest.mark.parametrize("busy", [True, False])
def test_turn_28_mixed_moves_report_native_ready_unit_only(unit_turn, busy):
    vm, run = unit_turn
    vm.globals().busy = busy
    gs = GameState(AsyncMock())
    gs.conn.execute_write.side_effect = run
    gs.get_core_turn = AsyncMock(return_value=28)
    gs.check_game_over = AsyncMock(return_value=None)
    gs.begin_turn_request(28)
    result = asyncio.run(recovery.recover_turn(gs))
    if busy:
        assert "TURN_PROCESSING" in result and gs._pending_end_turn
        assert "ready_unit_id" not in result
    else:
        assert "TURN_RETURNED" in result and "UNITS_NEED_ORDERS" in result
        assert (
            "ready_unit_id=11 (1,8)" in result
            and "decision=ENDTURN_BLOCKING_UNITS" in result
        )
        assert not gs._pending_end_turn
    assert vm.eval("commands==0 and submissions==0")


def test_named_blocker_points_to_the_exact_tool(unit_turn):
    vm, run = unit_turn
    vm.execute(
        "canEnd=false; first=201; EndTurnBlockingTypes.ENDTURN_BLOCKING_CIVIC=201"
    )
    gs = GameState(AsyncMock())
    gs.conn.execute_write.side_effect = run
    gs.get_core_turn = AsyncMock(return_value=28)
    result = asyncio.run(describe_turn_status(gs))
    assert result.startswith("LOCAL_CONTROL") and "ENDTURN_BLOCKING_CIVIC" in result
    assert "set_research(category='civic')" in result
    assert "ready_unit_id" not in result


def test_turn_57_hidden_quote_is_not_a_decision(game, monkeypatch):
    vm, gs = _turn_74(game, monkeypatch)
    vm.execute("turn=57; sid=8; received=true; submitted=true; canEnd=false")
    gs.begin_turn_request(57)
    result = asyncio.run(recovery.recover_turn(gs))
    assert "TURN_PROCESSING" in result and gs._pending_end_turn
    assert vm.eval("responses==0 and submissions==0 and sid==8")
    gs.get_diplomacy_sessions.assert_not_awaited()
    assert sum(c.args[0] for c in asyncio.sleep.await_args_list) <= 10


def test_turn_74_brief_local_sample_followed_by_sent_does_not_clear(game, monkeypatch):
    vm, gs = _turn_74(game, monkeypatch)
    vm.execute("""
        UI.HasSentTurnComplete=function()
            statusReads=statusReads+1
            return statusReads > 1
        end
    """)
    gs.begin_turn_request(74)
    result = asyncio.run(recovery.recover_turn(gs))
    assert result.startswith("TURN_PROCESSING") and gs._pending_end_turn
    assert vm.eval("responses==0 and submissions==0")


def test_turn_74_control_back_without_a_submission(game, monkeypatch):
    vm, gs = _turn_74(game, monkeypatch)
    gs.begin_turn_request(74)
    result = asyncio.run(recovery.recover_turn(gs))
    assert "TURN_RETURNED" in result and "LOCAL_CONTROL" in result
    assert not gs._pending_end_turn
    assert vm.eval("responses==0 and submissions==0")


@pytest.mark.parametrize("stuck", [True, False])
def test_turn_78_wonder_then_return_control_once(world, stuck):
    vm, gs = world
    vm.execute("visible=true; active=false")
    vm.globals().stuck = stuck
    gs.begin_turn_request(78)
    result = asyncio.run(recovery.recover_turn(gs))
    if stuck:
        assert result.startswith("WAITING_FOR_USER|NATURAL_WONDER")
        assert gs._pending_end_turn
    else:
        assert "NATURAL_WONDER_CLOSED" in result and "TURN_RETURNED" in result
        assert not gs._pending_end_turn
    assert vm.eval("clicks==1 and submissions==0")


def test_idle_leader_overview_is_closed_on_its_own_screen(screen):
    vm, gs = screen
    vm.execute("""
        UI.CanEndTurn=function() return true end
        UI.IsProcessingMessages=function() return false end
        UI.IsGameCoreBusy=function() return false end
        NotificationManager.GetFirstEndTurnBlocking=function() return 0 end
        EndTurnBlockingTypes={NO_ENDTURN_BLOCKING=0}
    """)
    gs.begin_turn_request(vm.globals().turn)
    result = asyncio.run(recovery.recover_turn(gs))
    assert "DIPLOMACY_OVERVIEW_CLOSED" in result and "TURN_RETURNED" in result
    assert vm.eval("clicks==1 and forbidden==0 and releases==1")


def fake_game():
    gs = GameState(AsyncMock())
    gs.get_core_turn = AsyncMock(return_value=28)
    gs.check_game_over = AsyncMock(return_value=None)
    gs.get_diplomacy_sessions = AsyncMock(return_value=[])
    gs.get_pending_deals = AsyncMock(return_value=[])
    return gs


@pytest.mark.parametrize(
    "panel",
    [
        "DeclareWarPopup",
        "InGamePopup",
        "PopupDialog",
        "WorldCongressPopup",
        "qd_dealpopup",
        "DiplomacyDealView",
    ],
)
def test_never_answer_a_decision_or_click_quick_deals(panel):
    gs = fake_game()
    gs.begin_turn_request(28)
    gs.conn.execute_write.return_value = ["TURN_STATUS|28|PANEL|" + panel]
    result = asyncio.run(recovery.recover_turn(gs))
    assert result.startswith("PANEL|" + panel) and gs._pending_end_turn
    gs.conn.execute_in_state.assert_not_called()
    assert all(
        "RequestAction" not in c.args[0] and "CloseSession" not in c.args[0]
        for c in gs.conn.execute_write.await_args_list
    )


@pytest.mark.parametrize("phase", ["ACTIVE", "GOODBYE", "WAIT"])
def test_farewell_only_on_matching_turn_and_session(phase, monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    gs = fake_game()
    gs.begin_turn_request(28)
    gs.get_diplomacy_sessions.return_value = [
        lq.DiplomacySession(7, 3, "France", "Catherine", [], phase=phase, buttons=phase)
    ]
    gs.conn.execute_write.return_value = ["OK:SESSION_CLOSED"]
    panel = TurnReading(28, 28, "PANEL|DiplomacyActionView", "")
    monkeypatch.setattr(recovery, "inspect_turn", AsyncMock(return_value=panel))
    result = asyncio.run(recovery.recover_turn(gs))
    if phase == "GOODBYE":
        gs.conn.execute_write.assert_awaited_once_with(
            lq.build_diplomacy_respond(
                3, "EXIT", expected_session_id=7, expected_turn=28
            )
        )
        assert result.startswith("RECOVERY_UNCONFIRMED")
    else:
        gs.conn.execute_write.assert_not_awaited()
        assert "get_pending_diplomacy" in result


def test_turn_backwards_stops_before_touching_popup():
    gs = fake_game()
    gs.begin_turn_request(30)
    gs.conn.execute_write.return_value = ["TURN_STATUS|28|NATURAL_WONDER"]
    result = asyncio.run(recovery.recover_turn(gs))
    assert result.startswith("TURN_REGRESSED")
    assert gs._pending_end_turn_from == 30
    gs.conn.execute_in_state.assert_not_awaited()


def test_game_over_and_failed_reads_cannot_trigger_a_move():
    gs = fake_game()
    gs.check_game_over.return_value = lq.GameOverStatus(
        True, False, "中国", "永乐", "VICTORY_RELIGIOUS", True
    )
    assert asyncio.run(recovery.recover_turn(gs)).startswith("GAME OVER")
    gs.conn.execute_write.assert_not_called()
    gs = fake_game()
    gs.begin_turn_request(28)
    gs.conn.execute_write.side_effect = ConnectionResetError()
    assert asyncio.run(recovery.recover_turn(gs)).startswith("TURN_UNCONFIRMED")
    assert gs._pending_end_turn
    gs.conn.execute_write.side_effect = BindingError("different map")
    with pytest.raises(BindingError):
        asyncio.run(recovery.recover_turn(gs))


@pytest.mark.parametrize("pending", [False, True])
@pytest.mark.parametrize("can_end", [False, True])
@pytest.mark.parametrize(
    "key,hint",
    [
        ("PRODUCTION", "set_city_production"),
        ("CIVIC", "set_research"),
        ("RESEARCH", "set_research"),
        ("GOVERNOR_APPOINTMENT", "get_governors"),
        ("FILL_CIVIC_SLOT", "get_policies"),
        ("COMMEMORATION_AVAILABLE", "get_dedications"),
    ],
)
def test_t182_confirmed_decisions_are_not_unknown(
    unit_turn, pending, can_end, key, hint
):
    vm, run = unit_turn
    vm.execute(f"turn=182;first=201;EndTurnBlockingTypes.ENDTURN_BLOCKING_{key}=201")
    vm.globals().canEnd = can_end
    gs = GameState(AsyncMock())
    gs.check_game_over = AsyncMock(return_value=None)
    gs.conn.execute_write.side_effect = run
    gs.get_core_turn = AsyncMock(return_value=182)
    if pending:
        gs.begin_turn_request(182)
    reading = asyncio.run(describe_turn_status(gs))
    assert reading.startswith("TURN_RECHECK" if pending else "LOCAL_CONTROL")
    assert f"decision=ENDTURN_BLOCKING_{key}" in reading
    assert gs._pending_end_turn == pending
    report = asyncio.run(recovery.recover_turn(gs))
    assert (
        "TURN_UNCONFIRMED" not in report
        and "LOCAL_CONTROL" in report
        and hint in report
    )
    assert not gs._pending_end_turn
    assert vm.eval("submissions==0 and commands==0")


def test_t182_results_close_followed_by_production(unit_turn, monkeypatch):
    vm, run = unit_turn
    vm.execute("""
        turn=182; first=201; canEnd=true
        EndTurnBlockingTypes=setmetatable({NO_ENDTURN_BLOCKING=0},{__index={ENDTURN_BLOCKING_PRODUCTION=201}})
        visible=true
        ContextPtr.LookUpControl=function(_,path)
            if path=="/InGame/WorldCongressPopup" then return {IsHidden=function() return not visible end} end
        end
    """)
    gs = GameState(AsyncMock())
    gs.check_game_over = AsyncMock(return_value=None)
    gs.conn.execute_write.side_effect = run
    gs.get_core_turn = AsyncMock(return_value=182)

    async def close_notice(game, turn, panel, *, recover):
        assert game is gs and turn == 182 and panel == "WorldCongressPopup" and recover
        vm.execute("visible=false")
        return "WC_NOTICE_CLOSED | WorldCongressPopup closed."

    close = AsyncMock(side_effect=close_notice)
    monkeypatch.setattr(recovery.congress, "handle_panel", close)
    report = asyncio.run(recovery.recover_turn(gs))
    assert report.startswith("LOCAL_CONTROL")
    assert all(
        s in report
        for s in (
            "GameCore=182, InGame=182",
            "WC_NOTICE_CLOSED",
            "get_cities",
            "set_city_production",
            "ENDTURN_BLOCKING_PRODUCTION",
        )
    )
    close.assert_awaited_once()
    assert vm.eval("submissions==0 and commands==0")


def test_unnamed_task_does_not_clear_a_pending_receipt(unit_turn):
    vm, run = unit_turn
    vm.execute("turn=182;first=917;canEnd=true")
    gs = GameState(AsyncMock())
    gs.conn.execute_write.side_effect = run
    gs.get_core_turn = AsyncMock(return_value=182)
    report = asyncio.run(describe_turn_status(gs))
    assert report.startswith("LOCAL_CONTROL") and "get_notifications" in report
    gs.begin_turn_request(182)
    assert asyncio.run(describe_turn_status(gs)).startswith("TURN_UNCONFIRMED")
    assert gs._pending_end_turn
    assert vm.eval("submissions==0 and commands==0")
