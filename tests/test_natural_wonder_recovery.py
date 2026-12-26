"""Replay turn interruptions in Lua 5.1, without FireTuner or real saves."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from civ_mcp import end_turn, game_lifecycle, narrate
from civ_mcp import lua as lq
from civ_mcp.game_state import GameState
from civ_mcp.lua.popup import PROTECTED_POPUPS
from civ_mcp.lua.turn_diplomacy import build_checked_end_turn, build_turn_probe
from civ_mcp.lua.turn_status import build_turn_status_query, parse_turn_status
from civ_mcp.natural_wonder import handle_natural_wonder

lua51 = pytest.importorskip("lupa.lua51")


@pytest.fixture
def world(monkeypatch):
    monkeypatch.setenv("CIV_MCP_BIND_SESSION", "1")
    monkeypatch.setenv("CIV_MCP_LANGUAGE", "zh-Hans")
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    vm = lua51.LuaRuntime()
    lines = []
    vm.globals().print = lines.append
    vm.execute("""
        turn, active, sent, visible = 78, true, false, false
        clicks, releases, submissions = 0, 0, 0
        title, queue = "张掖丹霞", {}
        realID, path = "NaturalWonderPopup", "/InGame/WorldPopups/NaturalWonderPopup"
        Game = {GetLocalPlayer=function() return 0 end, GetCurrentGameTurn=function() return turn end}
        Players = {[0]={
            IsTurnActive=function() return active end,
            CanUnreadyTurn=function() return false end,
            IsAlive=function() return true end
        }}
        DiplomacyManager={HasQueuedSession=function() return false end}
        NotificationManager={GetFirstEndTurnBlocking=function() return 0 end}
        EndTurnBlockingTypes={NO_ENDTURN_BLOCKING=0}
        ActionTypes={ACTION_ENDTURN=12}
        UI = {
            HasSentTurnComplete=function() return sent end,
            CanEndTurn=function() return true end,
            IsProcessingMessages=function() return false end,
            IsGameCoreBusy=function() return false end,
            RequestAction=function(action)
                assert(action==12)
                submissions=submissions+1
                -- Captured flags from T78: false, false, false, false, false, true, NONE.
                active=false
                visible=not late
            end
        }
        ContextPtr={
            GetID=function() return inPopup and realID or "InGame" end,
            IsHidden=function() return not visible end,
            LookUpControl=function(_,key)
                if key==path then return {IsHidden=function() return not visible end} end
                if key==overlay then return {IsHidden=function() return false end} end
            end
        }
        Controls={
            WonderName={GetText=function() return title end},
            Close={IsHidden=function() return false end, IsDisabled=function() return disabled or false end}
        }
        function OnClose()
            assert(inPopup and realID=="NaturalWonderPopup" and visible)
            clicks=clicks+1
            if fail then error("callback failed") end
            if stuck then return end
            if #queue>0 then title=table.remove(queue,1); return end
            visible=false
            releases=releases+1
            if advance then turn=turn+1 end
            active=true
        end
        function Close() error("never retry a failed callback") end
    """)
    conn = AsyncMock()
    conn.lua_states = {17: "InvitePopup", 48: "NaturalWonderPopup", 123: "InGame"}
    game = GameState(conn)
    game.check_game_over = AsyncMock(
        side_effect=lambda: (
            lq.GameOverStatus(True, False, "中国", "永乐", "VICTORY_RELIGIOUS", True)
            if vm.globals().turn > 78
            else None
        )
    )
    game.get_diplomacy_sessions = AsyncMock(return_value=[])
    game.get_pending_deals = AsyncMock(return_value=[])
    game._take_snapshot = AsyncMock(return_value=lq.TurnSnapshot(78, {}, {}, "", ""))
    monkeypatch.setattr(
        end_turn, "_resolve_local_blockers", AsyncMock(return_value=None)
    )

    def execute(script, *, popup=False, **kwargs):
        if script == lq.build_threat_scan_query():
            return []
        vm.globals().inPopup = popup
        lines.clear()
        vm.execute(script)
        assert lines.pop() == lq.SENTINEL
        return lines.copy()

    def in_state(index, script, **kwargs):
        assert index == 48
        return execute(script, popup=True)

    conn.execute_write.side_effect = execute
    conn.execute_read.side_effect = execute
    conn.execute_in_state.side_effect = in_state
    return vm, game


@pytest.mark.parametrize("advance", [True, False])
def test_t78_closes_on_inactive_turn_then_reconciles_without_resend(world, advance):
    vm, game = world
    vm.globals().advance = advance
    result = asyncio.run(end_turn.execute_end_turn(game))
    assert "张掖丹霞" in result
    assert ("Turn 78 -> 79" if advance else "TURN_RETURNED") in result
    assert vm.eval("submissions==1 and clicks==1 and releases==1")
    assert not game._pending_end_turn
    assert sum(c.args[0] for c in asyncio.sleep.await_args_list) < 15


def test_arrival_after_quick_probe_is_not_reported_as_generic_processing(
    world, monkeypatch
):
    vm, game = world
    vm.execute("late=true")

    async def during_checkpoint(*args):
        vm.execute("visible=true")
        return None, None

    monkeypatch.setattr(end_turn, "_check_mid_turn_diplomacy", during_checkpoint)
    result = asyncio.run(end_turn.execute_end_turn(game))
    assert "TURN_RETURNED" in result and "张掖丹霞" in result
    assert vm.eval("submissions==1 and clicks==1 and releases==1")


@pytest.mark.parametrize("name", list(PROTECTED_POPUPS))
@pytest.mark.parametrize("direct", [False, True])
def test_decision_takes_precedence_over_discovery_in_all_preflights(
    world, name, direct
):
    vm, game = world
    parent = "" if direct else PROTECTED_POPUPS[name] + "/"
    vm.globals().overlay = f"/InGame/{parent}{name}"
    vm.execute("visible=true")
    status = asyncio.run(game.conn.execute_write(build_turn_status_query()))
    assert parse_turn_status(status, 78) == "PANEL|" + name
    guard = "DIPLOMACY_VIEW" if name == "DiplomacyActionView" else "DECISION"
    for script in (
        build_turn_probe(78, None),
        build_checked_end_turn(78, None, "CLEAR"),
    ):
        assert asyncio.run(game.conn.execute_write(script)) == ["TURN_BLOCKED|" + guard]

    notice = asyncio.run(game_lifecycle.dismiss_popup(game.conn))
    assert ("Trade view active" if name == "DiplomacyDealView" else name) in notice
    assert vm.eval("visible and submissions==0 and clicks==0 and releases==0")


@pytest.mark.parametrize("covered", [False, True])
def test_t233_discovery_appears_during_extended_core_wait(world, monkeypatch, covered):
    """Pantanal was initially absent even on the first pending-turn probe."""
    from civ_mcp import autosave
    from civ_mcp.turn_recovery import recover_turn

    vm, game = world
    vm.execute('turn=233; title="潘塔纳尔湿地"; late=true; advance=true')
    game.check_game_over = AsyncMock(return_value=None)
    game._take_snapshot.side_effect = [
        lq.TurnSnapshot(t, {}, {}, "", "") for t in (233, 234)
    ]
    monkeypatch.setattr(autosave, "saves_work_on_this_platform", lambda: False)
    monkeypatch.setattr(
        end_turn, "_check_victory_proximity", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        end_turn, "_check_empire_warnings", AsyncMock(return_value=([], 128))
    )
    follow = end_turn._follow_pending

    async def after_probe(gs, turn, status):
        assert status == "UNKNOWN" and turn == 233
        assert vm.eval("submissions==1 and not visible")

        async def reveal(delay):
            if delay and vm.eval("turn==233 and clicks==0"):
                vm.execute("visible=true")
                if covered:
                    vm.globals().overlay = "/InGame/Diplomacy/DiplomacyActionView"

        monkeypatch.setattr(asyncio, "sleep", reveal)
        return await follow(gs, turn, status)

    monkeypatch.setattr(end_turn, "_follow_pending", after_probe)
    message = asyncio.run(end_turn.execute_end_turn(game))
    assert vm.eval("submissions==1 and clicks==0 and visible")
    assert game._pending_end_turn and game._pending_end_turn_from == 233
    if covered:
        assert "PANEL|DiplomacyActionView" in message
        assert "NATURAL_WONDER" not in message
        return

    assert "NATURAL_WONDER" in message and "recover_turn" in message
    recovery = asyncio.run(recover_turn(game))
    assert "TURN_ADVANCED" in recovery and "潘塔纳尔湿地" in recovery
    assert vm.eval("submissions==1 and clicks==1 and releases==1 and turn==234")
    receipt = asyncio.run(end_turn.execute_end_turn(game))
    assert receipt.startswith("Turn 233 -> 234")
    assert vm.eval("submissions==1 and clicks==1 and releases==1")
    assert game._last_snapshot.turn == 234 and not game._pending_end_turn


@pytest.mark.parametrize(
    "path", ["/InGame/NaturalWonderPopup", "/InGame/WorldPopups/NaturalWonderPopup"]
)
def test_manual_dismiss_handles_multiple_distinct_discoveries_while_waiting(
    world, path
):
    vm, game = world
    vm.globals().path = path
    vm.execute('active=false; sent=true; visible=true; queue={"下龙湾", "大蓝洞"}')
    lines = asyncio.run(game.conn.execute_write(build_turn_status_query()))
    assert parse_turn_status(lines, 78) == "NATURAL_WONDER"
    result = asyncio.run(game_lifecycle.dismiss_popup(game.conn))
    assert "张掖丹霞, 下龙湾, 大蓝洞" in result
    assert vm.eval("submissions==0 and clicks==3 and releases==1")


@pytest.mark.parametrize(
    "condition",
    [
        'realID="InvitePopup"',
        'overlay="/InGame/Diplomacy/DiplomacyDealView"',
        'overlay="/InGame/DiplomacyActionView"',
        'overlay="/InGame/FakePopups/InGamePopup"',
        'overlay="/InGame/WorldCrisisPopup"',
        'overlay="/InGame/Screens/qd_dealpopup"',
        'overlay="/InGame/WorldCongressPopup"',
        "disabled=true",
        "turn=79",
        "Controls.WonderName=nil",
        "Close=nil;OnClose=nil",
        "title=''",
    ],
)
def test_unknown_or_protected_screen_is_never_closed(world, condition):
    vm, game = world
    vm.execute("visible=true;" + condition)
    result = asyncio.run(handle_natural_wonder(game.conn, 78, visible_hint=True))
    assert result and not result.verified
    assert vm.eval("clicks+submissions+releases==0")


@pytest.mark.parametrize("change", ["stuck=true", "fail=true", "queue={title}"])
def test_same_title_or_failure_only_attempted_once_and_never_claimed_as_success(
    world, change
):
    vm, game = world
    vm.execute(change)
    result = asyncio.run(end_turn.execute_end_turn(game))
    assert "WAITING_FOR_USER|NATURAL_WONDER" in result
    assert vm.eval("clicks==1 and submissions==1 and releases==0 and visible")
    assert game._pending_end_turn


@pytest.mark.parametrize(
    "ids", [{}, {25: "NaturalWonderPopup", 48: "NaturalWonderPopup"}]
)
def test_missing_or_ambiguous_state_reports_the_specific_screen(world, ids):
    vm, game = world
    game.conn.lua_states = ids
    vm.execute("visible=true; active=false")
    result = asyncio.run(end_turn.execute_end_turn(game))
    assert "WAITING_FOR_USER|NATURAL_WONDER" in result
    game.conn.execute_in_state.assert_not_awaited()
    assert vm.globals().submissions == 0


def test_pending_reentry_finishes_old_turn_before_any_new_diplomacy_or_orders(world):
    vm, game = world
    game._pending_end_turn = True
    game._pending_end_turn_from = 78
    vm.execute("turn=79")
    game.check_game_over = AsyncMock(
        side_effect=[
            None,
            lq.GameOverStatus(True, False, "中国", "永乐", "VICTORY_RELIGIOUS", True),
        ]
    )
    result = asyncio.run(end_turn.execute_end_turn(game))
    assert result.startswith("Turn 78 -> 79")
    game.get_diplomacy_sessions.assert_not_called()
    end_turn._resolve_local_blockers.assert_not_called()
    assert vm.globals().submissions == 0 and not game._pending_end_turn


def test_rewind_never_waits_for_a_future_turn_or_submits(world):
    vm, game = world
    game._pending_end_turn = True
    game._pending_end_turn_from = 78
    vm.execute("turn=74")
    result = asyncio.run(end_turn.execute_end_turn(game))
    assert "TURN_REGRESSED" in result
    assert not game._pending_end_turn and game._pending_end_turn_from is None
    assert vm.globals().submissions == 0


def test_manual_advance_during_diary_capture_cannot_skip_a_turn(world):
    vm, game = world
    result = asyncio.run(end_turn.execute_end_turn(game, expected_turn=77))
    assert "TURN_CHANGED" in result and "expected=77" in result
    assert "GameCore=78" in result and "InGame=78" in result
    assert vm.globals().submissions == 0
    end_turn._resolve_local_blockers.assert_not_called()


def test_overview_exposes_wonder_even_when_turn_status_is_ambiguous():
    ov = lq.parse_overview_response(
        [
            "78|0|中国|永乐|178|13|28|17|36|天文导航|封建主义|4|7|128",
            "NATURAL_WONDER_VISIBLE",
        ]
    )
    assert "自然奇观" in narrate.narrate_overview(ov, zh=True)
    assert "dismiss_popup" in narrate.narrate_overview(ov)


def test_t78_reentry_after_timeout_closes_existing_lock_without_reissuing(world):
    vm, game = world
    vm.execute("active=false; visible=true; submissions=1")
    game._pending_end_turn = True
    game._pending_end_turn_from = 78
    result = asyncio.run(end_turn.execute_end_turn(game))
    assert "TURN_RETURNED" in result
    assert vm.eval("submissions==1 and clicks==1 and releases==1")
    end_turn._resolve_local_blockers.assert_not_called()


def test_decision_opened_during_snapshot_prevents_submission(world):
    vm, game = world

    async def changed():
        vm.execute('overlay="/InGame/Diplomacy/WorldCongressPopup"')
        return lq.TurnSnapshot(78, {}, {}, "", "")

    game._take_snapshot.side_effect = changed
    result = asyncio.run(end_turn.execute_end_turn(game))
    assert "decision screen" in result
    assert vm.eval("submissions==0 and clicks==0")
    assert not game._pending_end_turn


@pytest.mark.parametrize(
    "path",
    [
        "/InGame/WorldPopups/TechCivicCompletedPopup",
        "/InGame/WorldPopups/NaturalDisasterPopup",
        "/InGame/Diplomacy/WorldCongressPopup",
        "/InGame/WorldCrisisPopup",
        "/InGame/FakePopups/InGamePopup",
    ],
)
def test_other_visible_panels_are_identified_without_manipulating_decisions(
    world, path
):
    vm, game = world
    vm.globals().overlay = path
    game._pending_end_turn = True
    game._pending_end_turn_from = 78
    result = asyncio.run(end_turn.execute_end_turn(game))
    assert "PANEL|" + path.split("/")[-1] in result
    assert vm.eval("submissions==0 and clicks==0")
    assert game._pending_end_turn


def test_normal_turn_report_after_unlock_with_no_winner_or_second_submission(
    world, monkeypatch
):
    from civ_mcp import autosave

    vm, game = world
    vm.execute("advance=true")
    game.check_game_over = AsyncMock(return_value=None)
    game._take_snapshot.side_effect = [
        lq.TurnSnapshot(78, {}, {}, "", ""),
        lq.TurnSnapshot(79, {}, {}, "", ""),
    ]
    monkeypatch.setattr(autosave, "saves_work_on_this_platform", lambda: False)
    monkeypatch.setattr(
        end_turn, "_check_victory_proximity", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        end_turn, "_check_empire_warnings", AsyncMock(return_value=([], 128))
    )
    result = asyncio.run(end_turn.execute_end_turn(game))
    assert result.startswith("Turn 78 -> 79") and "张掖丹霞" in result
    assert "GAME OVER" not in result and "TURN_PROCESSING" not in result
    assert vm.eval("submissions==1 and clicks==1 and releases==1")
    assert game._last_snapshot.turn == 79 and not game._pending_end_turn


@pytest.fixture
def eruption(world):
    vm, game = world
    vm.execute("""
        realID, path = "NaturalDisasterPopup", "/InGame/WorldPopups/NaturalDisasterPopup"
        title = "灾难性火山喷发"
        Controls.DisasterName, Controls.WonderName = Controls.WonderName, nil
        function OnClose()
            assert(inPopup and realID=="NaturalDisasterPopup" and visible)
            clicks=clicks+1
            if stuck then return end
            visible=false
            releases=releases+1
            if advance then turn=turn+1 end
            if not busy then active=true; sent=false end
        end
    """)
    game.conn.lua_states[48] = "NaturalDisasterPopup"
    return vm, game


@pytest.mark.parametrize("advance", [True, False])
def test_eruption_during_end_turn_unlocks_without_another_submission(eruption, advance):
    vm, game = eruption
    vm.globals().advance = advance
    result = asyncio.run(end_turn.execute_end_turn(game))
    assert "灾难性火山喷发" in result
    assert ("Turn 78 -> 79" if advance else "TURN_RETURNED") in result
    assert vm.eval("submissions==1 and clicks==1 and releases==1")
    assert not game._pending_end_turn


def test_report_before_turn_or_at_dispatch_never_submits(eruption):
    vm, game = eruption
    vm.execute("visible=true; active=false")
    result = asyncio.run(end_turn.execute_end_turn(game))
    assert "NATURAL_DISASTER_CLOSED" in result
    assert vm.eval("clicks==1 and submissions==0")
    end_turn._resolve_local_blockers.assert_not_called()

    async def interrupt():
        vm.execute("visible=true")
        return lq.TurnSnapshot(78, {}, {}, "", "")

    game._take_snapshot.side_effect = interrupt
    result = asyncio.run(end_turn.execute_end_turn(game))
    assert "NATURAL_DISASTER_CLOSED" in result
    assert vm.eval("clicks==2 and submissions==0")
    assert not game._pending_end_turn


def test_disaster_on_reentry_preserves_in_flight_request(eruption):
    vm, game = eruption
    vm.execute("submissions=1; visible=true; active=false; sent=true; busy=true")
    game._pending_end_turn = True
    game._pending_end_turn_from = 78
    result = asyncio.run(end_turn.execute_end_turn(game))
    assert "NATURAL_DISASTER_CLOSED" in result and "TURN_RETURNED" not in result
    assert vm.eval("clicks==1 and submissions==1")
    assert game._pending_end_turn and game._pending_end_turn_from == 78


@pytest.mark.parametrize("expected", [78, 79])
def test_core_ahead_of_ui_disaster_does_not_end_the_new_turn(eruption, expected):
    vm, game = eruption
    vm.execute("visible=true; active=false; advance=true")
    game.conn.execute_read.side_effect = lambda code: ["79"]
    result = asyncio.run(end_turn.execute_end_turn(game, expected_turn=expected))
    assert (
        "TURN_CHANGED" in result and "InGame=78" in result and "GameCore=79" in result
    )
    assert "灾难性火山喷发" in result and "get_game_overview" in result
    assert vm.eval("turn==79 and clicks==1 and submissions==0")
    end_turn._resolve_local_blockers.assert_not_called()


def test_core_advance_with_report_preserves_request_until_ui_catches_up(eruption):
    vm, game = eruption
    vm.execute("submissions=1; visible=true; active=false")
    game._pending_end_turn = True
    game._pending_end_turn_from = 78
    game.conn.execute_read.side_effect = lambda code: ["79"]
    result = asyncio.run(end_turn.execute_end_turn(game))
    assert "TURN_PROCESSING" in result and "灾难性火山喷发" in result
    assert game._pending_end_turn and vm.eval("clicks==1 and submissions==1")
    game._take_snapshot.assert_not_called()
    vm.execute("turn=79")
    game.check_game_over = AsyncMock(
        side_effect=[
            None,
            lq.GameOverStatus(True, False, "中国", "永乐", "VICTORY_RELIGIOUS", True),
        ]
    )
    result = asyncio.run(end_turn.execute_end_turn(game))
    assert result.startswith("Turn 78 -> 79")
    assert not game._pending_end_turn and vm.eval("clicks==1 and submissions==1")


def test_unverified_eruption_stops_instead_of_guessing_or_looping(eruption):
    vm, game = eruption
    vm.execute("stuck=true")
    result = asyncio.run(end_turn.execute_end_turn(game))
    assert "WAITING_FOR_USER|NATURAL_DISASTER" in result
    assert game._pending_end_turn and vm.eval("clicks==1 and submissions==1")


def test_manual_dismiss_during_processing_does_not_touch_a_decision(eruption):
    vm, game = eruption
    vm.execute(
        'visible=true; sent=true; active=false; overlay="/InGame/DiplomacyActionView"'
    )
    assert "Screen left open for review: DiplomacyActionView" in asyncio.run(
        game_lifecycle.dismiss_popup(game.conn)
    )
    assert vm.eval("clicks==0")
    vm.execute('overlay=nil; path="/InGame/NaturalDisasterPopup"')
    assert "灾难性火山喷发" in asyncio.run(game_lifecycle.dismiss_popup(game.conn))
    assert vm.eval("clicks==1 and submissions==0")


def test_reported_disaster_requires_a_visible_screen():
    lines = ["78|0|中国|永乐|178|13|28|17|36|天文导航|封建主义|4|7|128"]
    note = lq.parse_overview_response(lines + ["NOTIFICATION|灾难性火山喷发"])
    assert not note.natural_disaster_visible
    ov = lq.parse_overview_response(lines + ["NATURAL_DISASTER_VISIBLE"])
    assert "自然灾害报告" in narrate.narrate_overview(ov, zh=True)
    assert "dismiss_popup" in narrate.narrate_overview(ov)


def test_failed_snapshot_does_not_lock_the_turn_to_an_old_cache(world):
    vm, game = world
    game._last_snapshot = lq.TurnSnapshot(77, {}, {}, "", "")
    game._take_snapshot.side_effect = ValueError("snapshot unavailable")
    result = asyncio.run(end_turn.execute_end_turn(game, expected_turn=78))
    assert "TURN_RETURNED" in result and "TURN_CHANGED" not in result
    assert game._last_snapshot is None and vm.eval("submissions==1")


def test_stale_cache_never_allows_action_after_real_advance(world):
    vm, game = world
    game._last_snapshot = lq.TurnSnapshot(78, {}, {}, "", "")

    async def interrupted():
        vm.execute("turn=79")
        raise ValueError("snapshot unavailable")

    game._take_snapshot.side_effect = interrupted
    result = asyncio.run(end_turn.execute_end_turn(game, expected_turn=78))
    assert "TURN_CHANGED" in result and "GameCore=79" in result
    assert vm.eval("submissions==0 and clicks==0") and not game._pending_end_turn


@pytest.mark.parametrize("has_report", [True, False])
def test_turn_23_does_not_report_24_until_the_ui_advances(
    eruption, has_report, monkeypatch
):
    vm, game = eruption
    vm.execute("""
        turn, core = 23, 23
        UI.RequestAction = function()
            submissions=submissions+1
            active, sent, core, visible = false, true, 24, report
        end
    """)
    vm.globals().report = has_report
    game.check_game_over = AsyncMock(return_value=None)
    game._take_snapshot.side_effect = [
        lq.TurnSnapshot(23, {}, {}, "", ""),
        lq.TurnSnapshot(24, {}, {}, "", ""),
    ]
    original = game.conn.execute_read.side_effect

    def core_query(script):
        if script.startswith("print(Game.GetCurrentGameTurn())"):
            return [str(vm.globals().core)]
        return original(script)

    game.conn.execute_read.side_effect = core_query
    save = AsyncMock(return_value="Saved: test")
    monkeypatch.setattr(end_turn, "save_game", save)
    monkeypatch.setattr(end_turn, "cleanup_old_autosaves", lambda **kw: None)
    monkeypatch.setattr("civ_mcp.autosave.saves_work_on_this_platform", lambda: True)
    monkeypatch.setattr("civ_mcp.autosave.get_autosave_for_turn", lambda n: f"test_{n}")
    monkeypatch.setattr(
        end_turn, "_check_victory_proximity", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        end_turn, "_check_empire_warnings", AsyncMock(return_value=([], 37))
    )

    first = asyncio.run(end_turn.execute_end_turn(game, expected_turn=23))
    assert "TURN_PROCESSING" in first and "Turn 23 -> 24" not in first
    assert "GameCore=24" in first and "InGame=23" in first
    assert ("灾难性火山喷发" in first) == has_report
    assert game._pending_end_turn_from == 23 and game._last_snapshot.turn == 23
    for _ in range(2):
        again = asyncio.run(end_turn.execute_end_turn(game, expected_turn=23))
        assert "TURN_PROCESSING" in again
    assert vm.globals().clicks == int(has_report) and vm.globals().submissions == 1
    assert "TURN_PROCESSING" in asyncio.run(game.skip_remaining_units())
    save.assert_not_called()
    vm.execute("turn=24; active=true; sent=false")
    final = asyncio.run(end_turn.execute_end_turn(game, expected_turn=24))
    assert final.startswith("Turn 23 -> 24") and vm.globals().submissions == 1
    assert not game._pending_end_turn and game._last_snapshot.turn == 24
    save.assert_awaited_once_with(game.conn, "test_24")
