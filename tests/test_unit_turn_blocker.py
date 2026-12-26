"""End-turn readiness at the boundary between outstanding orders and settlement."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from civ_mcp import end_turn
from civ_mcp import lua as lq
from civ_mcp.game_state import GameState
from civ_mcp.lua.turn_diplomacy import build_checked_end_turn, build_turn_probe

lua51 = pytest.importorskip("lupa.lua51")


@pytest.fixture
def unit_turn(monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    vm = lua51.LuaRuntime()
    rows = []
    vm.globals().print = rows.append
    vm.execute("""
        turn, first, canEnd = 28, 101, true
        commands, submissions, ready = 0, 0, 1
        Game = {GetLocalPlayer=function() return 0 end,
                GetCurrentGameTurn=function() return turn end}
        ContextPtr = {LookUpControl=function() end}
        UI = {CanEndTurn=function() return canEnd end,
              HasSentTurnComplete=function() return sent or false end,
              IsProcessingMessages=function() return false end,
              IsGameCoreBusy=function() return busy or false end,
              RequestAction=function() submissions=submissions+1 end}
        DiplomacyManager = {HasQueuedSession=function() return false end}
        ActionTypes = {ACTION_ENDTURN=1}
        ActivityTypes = {ACTIVITY_AWAKE=1}
        UnitManager = {
            FinishMoves=function() commands=commands+1 end,
            GetActivityType=function(unit) return unit.activity end,
        }
        units = {}
        for i, moves in ipairs({3, 2, 2, 0}) do
            units[i] = {
                activity=1, moves=moves, x=i,
                GetX=function(u) return u.x end,
                GetY=function() return 8 end,
                GetID=function(u) return 10+u.x end,
                GetMovesRemaining=function(u) return u.moves end,
                IsReadyToMove=function(u) return u==units[ready] end,
            }
        end
        roster = {GetFirstReadyUnit=function() return units[ready] end,
                  Members=function() return ipairs(units) end}
        Players = {[0]={IsTurnActive=function() return true end,
                        CanUnreadyTurn=function() return false end,
                        GetUnits=function() return roster end}}
        EndTurnBlockingTypes = {NO_ENDTURN_BLOCKING=0,
            ENDTURN_BLOCKING_UNITS=101, ENDTURN_BLOCKING_UNIT_NEEDS_ORDERS=102,
            ENDTURN_BLOCKING_STACKED_UNITS=103}
        note = {GetEndTurnBlocking=function() return noteType or first end,
                IsDismissed=function() return dismissed or false end,
                GetMessage=function() return "指挥单位" end}
        NotificationManager = {
            GetFirstEndTurnBlocking=function(me) assert(me==0); return first end,
            FindEndTurnBlocking=function(kind, me)
                assert(kind==first and me==0)
                return note
            end,
            GetList=function() return {9} end,
            Find=function() return note end,
        }
    """)

    def run(script):
        rows.clear()
        vm.execute(script)
        assert rows.pop() == lq.SENTINEL
        return rows.copy()

    yield vm, run
    assert vm.globals().commands == 0


@pytest.mark.parametrize("kind", [101, 102, 103])
@pytest.mark.parametrize("can_end", [False, True])
def test_live_unit_orders_veto_preflight_and_dispatch(unit_turn, kind, can_end):
    vm, run = unit_turn
    vm.globals().first = kind
    vm.globals().canEnd = can_end
    assert run(build_turn_probe(28, None)) == ["TURN_BLOCKED|UNITS"]
    assert run(build_checked_end_turn(28, None, "CLEAR")) == ["TURN_BLOCKED|UNITS"]
    assert vm.globals().submissions == 0


def test_unit_becoming_ready_after_preflight_prevents_dispatch(unit_turn):
    vm, run = unit_turn
    vm.execute("ready=nil")
    assert run(build_turn_probe(28, None)) == ["BACKGROUND|CLEAR"]
    vm.execute("ready=3")
    assert run(build_checked_end_turn(28, None, "CLEAR")) == ["TURN_BLOCKED|UNITS"]
    assert vm.globals().submissions == 0


@pytest.mark.parametrize(
    "change",
    [
        "first=0; noteType=101",
        "first=902; noteType=101",
        "dismissed=true",
        "noteType=102",
        "note=nil",
        "ready=nil",  # Units have movement left but all have standing orders.
        "ready=4",
        "units[1].x=-9999",
        "units[1].IsReadyToMove=function() return false end",
        "roster.GetFirstReadyUnit=nil; units[1].activity=3",
        "roster.GetFirstReadyUnit=nil; ready=nil",
    ],
)
def test_only_verified_primary_blocker_and_ready_unit_veto(unit_turn, change):
    vm, run = unit_turn
    vm.execute(change)
    assert run(build_turn_probe(28, None)) == ["BACKGROUND|CLEAR"]
    assert run(build_checked_end_turn(28, None, "CLEAR")) == ["OK:TURN_ENDED"]
    assert vm.globals().submissions == 1


def test_legacy_roster_can_verify_readiness_per_unit(unit_turn):
    vm, run = unit_turn
    vm.execute("roster.GetFirstReadyUnit=nil; ready=2")
    assert run(build_turn_probe(28, None)) == ["TURN_BLOCKED|UNITS"]


@pytest.mark.parametrize(
    "change",
    [
        "NotificationManager=nil",
        "EndTurnBlockingTypes=nil",
        "NotificationManager.GetFirstEndTurnBlocking=nil",
        "NotificationManager.FindEndTurnBlocking=nil",
        "roster.GetFirstReadyUnit=function() error('missing') end",
        "roster.GetFirstReadyUnit=nil; UnitManager.GetActivityType=nil",
    ],
)
def test_missing_optional_api_preserves_original_dispatch_guards(unit_turn, change):
    vm, run = unit_turn
    vm.execute(change + "; canEnd=false")
    assert run(build_checked_end_turn(28, None, "CLEAR")) == ["TURN_BLOCKED|NOT_READY"]
    vm.execute("canEnd=true; turn=29")
    assert run(build_checked_end_turn(28, None, "CLEAR")) == [
        "TURN_BLOCKED|TURN_CHANGED"
    ]
    assert vm.globals().submissions == 0


@pytest.mark.parametrize("bound", ["0", "1"])
def test_mixed_moves_exit_before_snapshot_or_poll(unit_turn, monkeypatch, bound):
    monkeypatch.setenv("CIV_MCP_BIND_SESSION", bound)
    vm, run = unit_turn
    gs = GameState(AsyncMock())
    gs.conn.execute_write.side_effect = run
    gs.get_core_turn = AsyncMock(return_value=28)
    gs.get_pending_deals = AsyncMock(return_value=[])
    gs.get_diplomacy_sessions = AsyncMock(return_value=[])
    gs.check_game_over = AsyncMock(return_value=None)
    gs._take_snapshot = AsyncMock()
    result = asyncio.run(end_turn.execute_end_turn(gs))
    assert "UNITS_NEED_ORDERS" in result and "get_units" in result
    assert not gs._pending_end_turn and vm.globals().submissions == 0
    gs._take_snapshot.assert_not_awaited()
    asyncio.sleep.assert_not_awaited()


@pytest.mark.parametrize(
    "change, expected",
    [
        ("", "UNITS"),
        ("busy=true", "BUSY"),
        ("sent=true", "IN_FLIGHT"),
        ("ready=nil", "UNKNOWN"),
    ],
)
def test_reentry_after_timeout_does_not_resend_or_clear_busy_turns(
    unit_turn, change, expected
):
    vm, run = unit_turn
    vm.execute(change)
    gs = GameState(AsyncMock())
    gs._pending_end_turn = True
    gs._pending_end_turn_from = 28
    gs.conn.execute_write.side_effect = run
    gs.get_core_turn = AsyncMock(return_value=28)
    status, message = asyncio.run(end_turn._pending_decision(gs, 28))
    assert status == expected
    if expected == "UNITS":
        assert "TURN_RETURNED" in message and "UNITS_NEED_ORDERS" in message
        assert gs.conn.execute_write.await_count == 2 and not gs._pending_end_turn
    else:
        assert gs._pending_end_turn and gs._pending_end_turn_from == 28
    assert vm.globals().submissions == 0


def test_zero_movement_does_not_trigger_auto_skip(unit_turn):
    vm, run = unit_turn
    vm.execute("for _,u in ipairs(units) do u.moves=0 end; ready=nil")
    gs = GameState(AsyncMock())
    gs.conn.execute_write.side_effect = run
    gs.conn.execute_read.side_effect = run
    gs.get_world_congress = AsyncMock(
        return_value=SimpleNamespace(turns_until_next=90, is_in_session=False)
    )
    gs.dismiss_popup = AsyncMock(return_value="No popups to dismiss.")
    assert asyncio.run(end_turn._resolve_local_blockers(gs, 28)) is None
    assert vm.globals().commands == 0


@pytest.mark.parametrize("can_end", [True, False])
@pytest.mark.parametrize("pending", [True, False])
def test_timeout_probe_is_read_only_with_ready_units(unit_turn, pending, can_end):
    vm, run = unit_turn
    vm.globals().canEnd = can_end
    game = GameState(AsyncMock())
    game._pending_end_turn = pending
    game._pending_end_turn_from = 28 if pending else None
    game._turn_acknowledged = pending
    game.get_core_turn = AsyncMock(return_value=28)
    game.conn.execute_write.side_effect = run
    result = asyncio.run(end_turn.describe_turn_status(game))
    assert "GameCore=28, InGame=28" in result and "native=UNITS" in result
    assert "ready_unit_id=11 (1,8) moves=3" in result
    assert ("TURN_RECHECK" if pending else "UNITS_NEED_ORDERS") in result
    assert ("LUA_REPLIED(28)" if pending else "NO_PENDING") in result
    assert game._pending_end_turn == pending
    assert vm.eval("submissions==0 and commands==0")
    if pending:
        game.get_diplomacy_sessions = AsyncMock(return_value=[])
        game.get_pending_deals = AsyncMock(return_value=[])
        game.check_game_over = AsyncMock(return_value=None)
        result = asyncio.run(end_turn.execute_end_turn(game))
        assert "TURN_RETURNED" in result and "UNITS_NEED_ORDERS" in result
        assert not game._pending_end_turn
        assert vm.eval("submissions==0 and commands==0")


@pytest.mark.parametrize("bound", ["0", "1"])
@pytest.mark.parametrize(
    "change,native", [("sent=true", "IN_FLIGHT"), ("busy=true", "BUSY")]
)
def test_turn_28_ongoing_after_submit_replies_before_client_deadline(
    unit_turn, monkeypatch, bound, change, native
):
    monkeypatch.setenv("CIV_MCP_BIND_SESSION", bound)
    monkeypatch.delenv("CIV_MCP_AUTO_RECOVER", raising=False)
    vm, run = unit_turn
    vm.execute(
        "first=0; UI.RequestAction=function() submissions=submissions+1; first=101; "
        + change
        + " end"
    )
    game = GameState(AsyncMock())
    game.conn.execute_write.side_effect = run
    game.conn.execute_read.return_value = []
    game.get_core_turn = AsyncMock(return_value=28)
    game.get_pending_deals = AsyncMock(return_value=[])
    game.get_diplomacy_sessions = AsyncMock(return_value=[])
    game.check_game_over = AsyncMock(return_value=None)
    game._take_snapshot = AsyncMock(return_value=lq.TurnSnapshot(28, {}, {}, "", ""))
    monkeypatch.setattr(
        end_turn, "_resolve_local_blockers", AsyncMock(return_value=None)
    )
    for _ in range(2):
        result = asyncio.run(end_turn.execute_end_turn(game))
        assert "TURN_PROCESSING" in result and native in result
        assert "get_turn_status" in result
        status = asyncio.run(end_turn.describe_turn_status(game))
        assert native in status and "LUA_REPLIED(28)" in status
        assert game._pending_end_turn and vm.eval("submissions==1 and commands==0")
    assert sum(call.args[0] for call in asyncio.sleep.await_args_list) <= 5


def test_turn_status_rejects_mismatched_clocks_and_unverified_dispatch(unit_turn):
    vm, run = unit_turn
    game = GameState(AsyncMock())
    game.conn.execute_write.side_effect = run
    game.get_core_turn = AsyncMock(return_value=29)
    game._pending_end_turn = True
    game._pending_end_turn_from = 28
    result = asyncio.run(end_turn.describe_turn_status(game))
    assert "TURN_CHANGED" in result and "DISPATCH_UNCONFIRMED(28)" in result
    assert vm.eval("submissions==0 and commands==0") and game._pending_end_turn


def test_t182_production_wins_over_can_end_at_dispatch(unit_turn):
    vm, run = unit_turn
    vm.execute(
        "turn=182;first=0;canEnd=true;EndTurnBlockingTypes.ENDTURN_BLOCKING_PRODUCTION=201"
    )
    assert run(build_turn_probe(182, None)) == ["BACKGROUND|CLEAR"]
    vm.execute("first=201")
    assert run(build_checked_end_turn(182, None, "CLEAR")) == [
        "TURN_BLOCKED|ENDTURN_BLOCKING_PRODUCTION"
    ]
    assert vm.globals().submissions == 0
    vm.execute("dismissed=true")
    assert run(build_checked_end_turn(182, None, "CLEAR")) == ["OK:TURN_ENDED"]
    assert vm.globals().submissions == 1


@pytest.mark.parametrize(
    "kind",
    [
        "RESEARCH",
        "CIVIC",
        "PRODUCTION",
        "GIVE_INFLUENCE_TOKEN",
        "GOVERNOR_APPOINTMENT",
        "GOVERNOR_PROMOTION",
        "GOVERNOR_OPPORTUNITY",
        "CLAIM_GREAT_PERSON",
        "BELIEF",
        "RELIGION",
        "FILL_CIVIC_SLOT",
        "PANTHEON",
        "CONSIDER_RAZE_CITY",
        "CONSIDER_DISLOYAL_CITY",
        "COMMEMORATION_AVAILABLE",
        "EMERGENCY_NEEDS_ATTENTION",
        "ARTIFACT",
        "SPY_CHOOSE_DRAGNET_PRIORITY",
        "SPY_CHOOSE_ESCAPE_ROUTE",
        "WORLD_CONGRESS_SESSION",
        "WORLD_CONGRESS_LOOK",
        "WORLD_CONGRESS_SPECIAL_SESSION",
        "UNIT_PROMOTION",
    ],
)
def test_new_decision_after_the_snapshot_prevents_native_submission(unit_turn, kind):
    vm, run = unit_turn
    vm.execute("first=0;canEnd=true")
    assert run(build_turn_probe(28, None)) == ["BACKGROUND|CLEAR"]
    key = "ENDTURN_BLOCKING_" + kind
    vm.globals().kind = key
    vm.execute("""
        first=218
        EndTurnBlockingTypes=setmetatable({NO_ENDTURN_BLOCKING=0},{__index={[kind]=first}})
    """)
    assert run(lq.build_end_turn_blocking_query())[0].startswith(
        "BLOCKING|" + key + "|"
    )
    assert run(build_checked_end_turn(28, None, "CLEAR")) == ["TURN_BLOCKED|" + key]
    assert vm.globals().submissions == 0
    vm.execute("dismissed=true")
    assert run(build_checked_end_turn(28, None, "CLEAR")) == ["OK:TURN_ENDED"]
    assert vm.globals().submissions == 1


@pytest.mark.parametrize("kind", ["RESEARCH", "CIVIC"])
def test_selected_research_is_not_mistaken_for_a_new_choice(unit_turn, kind):
    vm, run = unit_turn
    vm.globals().kind = "ENDTURN_BLOCKING_" + kind
    vm.execute("""
        first=201; EndTurnBlockingTypes[kind]=first
        Players[0].GetTechs=function()return {GetResearchingTech=function()return 0 end} end
        Players[0].GetCulture=function()return {GetProgressingCivic=function()return 0 end} end
    """)
    assert run(build_checked_end_turn(28, None, "CLEAR")) == ["OK:TURN_ENDED"]


@pytest.mark.parametrize(
    "change",
    ["turn=29", "busy=true", "sent=true", "first=0", "dismissed=true", "selected=-1"],
)
def test_research_reminder_cannot_be_acknowledged_out_of_context(unit_turn, change):
    from civ_mcp.lua.turn_prompts import verify_prompt

    vm, run = unit_turn
    vm.execute("""
        first=201; EndTurnBlockingTypes.ENDTURN_BLOCKING_RESEARCH=first
        selected=33; cleared=0
        Players[0].GetTechs=function()return {GetResearchingTech=function()return selected end} end
        NotificationManager.Dismiss=function()cleared=cleared+1 end
    """)
    vm.execute(change)
    rows = run(verify_prompt(28, "ENDTURN_BLOCKING_RESEARCH"))
    assert rows in (["NOT_CURRENT"], ["PROMPT_CHANGED"])
    assert vm.eval("cleared==0 and commands==0 and submissions==0")


def test_screen_currently_requires_research_not_the_old_advisory(unit_turn):
    vm, run = unit_turn
    vm.execute("""
        first=201; EndTurnBlockingTypes.ENDTURN_BLOCKING_RESEARCH=201
        EndTurnBlockingTypes.ENDTURN_BLOCKING_CONSIDER_GOVERNMENT_CHANGE=212
        Players[0].GetTechs=function()return {GetResearchingTech=function()return -1 end} end
        Players[0].GetCulture=function()return {SetGovernmentChangeConsidered=function()commands=commands+1 end} end
        NotificationManager.GetList=function()return {7,9} end
        NotificationManager.Find=function(_,id)
            if id==9 then return note end
            return {GetEndTurnBlocking=function()return 212 end, IsDismissed=function()return false end,
                    GetMessage=function()return "change government" end}
        end
    """)
    gs = GameState(AsyncMock())
    gs.conn.execute_write.side_effect = run
    gs.conn.execute_read.side_effect = run
    gs.dismiss_popup = AsyncMock(return_value="No popups to dismiss.")
    gs.get_world_congress = AsyncMock(return_value=SimpleNamespace(is_in_session=False))
    report = asyncio.run(end_turn._resolve_local_blockers(gs, 28))
    assert "ENDTURN_BLOCKING_RESEARCH" in report and "set_research" in report
    assert vm.eval("commands==0 and submissions==0")


def test_persistent_reminder_is_only_handled_once(unit_turn):
    vm, run = unit_turn
    vm.execute("""
        first=201;EndTurnBlockingTypes.ENDTURN_BLOCKING_RESEARCH=201
        cleared=0
        Players[0].GetTechs=function()return {GetResearchingTech=function()return 10 end} end
        NotificationManager.Dismiss=function()cleared=cleared+1 end
    """)
    gs = GameState(AsyncMock())
    gs.conn.execute_write.side_effect = run
    gs.get_core_turn = AsyncMock(return_value=28)
    gs.dismiss_popup = AsyncMock(return_value="No popups to dismiss.")
    gs.get_world_congress = AsyncMock(return_value=SimpleNamespace(is_in_session=False))
    asyncio.run(end_turn._resolve_local_blockers(gs, 28))
    assert vm.eval("cleared==1 and submissions==0")


def test_official_winner_after_preflight_stops_end_turn(unit_turn):
    vm, run = unit_turn
    vm.execute("first=0;canEnd=true")
    assert run(build_turn_probe(28, None)) == ["BACKGROUND|CLEAR"]
    vm.execute("Game.GetWinningTeam=function()return 0,4 end")
    assert run(build_checked_end_turn(28, None, "CLEAR")) == ["TURN_BLOCKED|GAME_OVER"]
    assert vm.globals().submissions == 0


def _notice(vm):
    vm.execute("""
        first=307; EndTurnBlockingTypes.ENDTURN_BLOCKING_WORLD_CONGRESS_LOOK=307
        EndTurnBlockingTypes.ENDTURN_BLOCKING_WORLD_CONGRESS_SESSION=308
        PlayerOperations={WORLD_CONGRESS_LOOKED_AT_AVAILABLE=93}
        GameConfiguration={GetValue=function()return 14 end}
        MapConfiguration={GetValue=function()return 29 end}
        DB={MakeHash=function()return -20 end}
        viewed,segment=0,0
        Game.GetWorldCongress=function()
            return {IsInSession=function()return meeting or false end}
        end
        Game.GetCurrentTurnSegment=function()return segment end
        UI.RequestPlayerOperation=function(id,op,params)
            assert(op==93 and id==0 and next(params)==nil)
            viewed=viewed+1
            if not slow then first=0 end
        end
    """)


@pytest.mark.parametrize(
    "change",
    [
        "meeting=true",
        "turn=29",
        "segment=-20",
        "first=308",
        "dismissed=true",
        "busy=true",
        "PlayerOperations.WORLD_CONGRESS_LOOKED_AT_AVAILABLE=nil",
        'ContextPtr.LookUpControl=function(_,p)if p=="/InGame/WorldCrisisPopup" then return {IsHidden=function()return false end} end end',
        'ContextPtr.LookUpControl=function(_,p)if p=="/InGame/WorldCongressPopup" then return {IsHidden=function()return false end} end end',
    ],
)
def test_agenda_review_cannot_run_during_a_decision(unit_turn, change):
    from civ_mcp.lua.turn_prompts import verify_prompt

    vm, run = unit_turn
    _notice(vm)
    vm.execute(change)
    reply = run(verify_prompt(28, "ENDTURN_BLOCKING_WORLD_CONGRESS_LOOK"))
    assert reply in (["PROMPT_CHANGED"], ["NOT_CURRENT"])
    assert vm.eval("viewed==0 and submissions==0")


@pytest.mark.parametrize("slow", [True, False])
def test_agenda_review_is_single_use_and_requires_readback(unit_turn, slow):
    vm, run = unit_turn
    _notice(vm)
    vm.globals().slow = slow
    gs = GameState(AsyncMock())
    gs.conn.execute_write.side_effect = run
    gs.get_core_turn = AsyncMock(return_value=28)
    gs.dismiss_popup = AsyncMock(return_value="No popups to dismiss.")
    gs.get_world_congress = AsyncMock(return_value=SimpleNamespace(is_in_session=False))
    result = asyncio.run(end_turn._resolve_local_blockers(gs, 28))
    if slow:
        assert result
        assert "WC_LOOK_UNCONFIRMED" in asyncio.run(
            end_turn._resolve_local_blockers(gs, 28)
        )
    else:
        assert result is None
    assert vm.eval("viewed==1 and submissions==0")


@pytest.mark.parametrize(
    "change,expected,signal",
    [
        ("canEnd=false;first=0", "TURN_PROCESSING", "canEnd=false"),
        ("first=101;dismissed=true", "TURN_PROCESSING", "probe=STALE_BLOCKER"),
        ("first=101;ready=nil", "TURN_PROCESSING", "blocker=BLOCKED"),
        (
            "first=0;Players[0].CanUnreadyTurn=function()return true end",
            "TURN_PROCESSING",
            "unready=true",
        ),
        (
            "first=0;NotificationManager.GetFirstEndTurnBlocking=nil",
            "TURN_PROCESSING",
            "probe=BLOCKER_INDEX",
        ),
        ("first=0;sent=true", "TURN_PROCESSING", "IN_FLIGHT"),
        ("first=0", "TURN_RECHECK", "canEnd=true"),
        ("first=101", "TURN_RECHECK", "ready_unit_id=11"),
        (
            'ContextPtr.LookUpControl=function(_,p)if p=="/InGame/DiplomacyActionView" then return {IsHidden=function()return false end}end end',
            "PANEL|DiplomacyActionView",
            "get_pending_diplomacy",
        ),
    ],
)
def test_t233_uncertain_receipt_preserves_orders_and_reports_flags(
    unit_turn, change, expected, signal
):
    vm, run = unit_turn
    vm.execute("turn=233;" + change)
    game = GameState(AsyncMock())
    game._pending_end_turn = True
    game._pending_end_turn_from = 233
    game._turn_acknowledged = True
    game.get_core_turn = AsyncMock(return_value=233)
    game.conn.execute_write.side_effect = run
    game.dismiss_popup = AsyncMock()
    msg = asyncio.run(end_turn._follow_pending(game, 233, "UNKNOWN"))
    assert expected in msg and signal in msg and "LUA_REPLIED(233)" in msg, msg
    assert game._pending_end_turn and game._pending_end_turn_from == 233
    assert "dismiss_popup" not in msg
    assert vm.eval("submissions==0 and commands==0")
    game.dismiss_popup.assert_not_awaited()
    game.conn.execute_write.assert_awaited_once()


def test_late_advance_does_not_need_a_second_ui_probe(unit_turn):
    vm, _ = unit_turn
    game = GameState(AsyncMock())
    game._pending_end_turn = True
    game._pending_end_turn_from = 233
    game.get_core_turn = AsyncMock(side_effect=[233, None, 233, 234])
    assert asyncio.run(end_turn._follow_pending(game, 233, "UNKNOWN")) == 234
    assert game._pending_end_turn and vm.eval("submissions==0 and commands==0")
    game.conn.execute_write.assert_not_awaited()


@pytest.mark.parametrize("moves", ["3.5", "2.75", "3.25", "0.5", "0.33333333333333"])
@pytest.mark.parametrize("goal", ["NONE", "104,44"])
def test_t238_ready_apostle_reports_its_own_queue(unit_turn, moves, goal):
    vm, run = unit_turn
    vm.execute("""
        turn=238
        units[1].x=102
        units[1].GetY=function() return 44 end
        units[1].GetID=function() return 6553603 end
        UnitManager.GetQueuedDestination=function() return target end
        Map={GetPlotByIndex=function()return {GetX=function()return 104 end,GetY=function()return 44 end}end}
    """)
    vm.execute("units[1].moves=" + moves)
    if goal != "NONE":
        vm.execute("target=90")
    game = GameState(AsyncMock())
    game.conn.execute_write.side_effect = run
    game.get_core_turn = AsyncMock(return_value=238)
    msg = asyncio.run(end_turn.describe_turn_status(game))
    assert f"ready_unit_id=6553603 (102,44) moves={moves}" in msg
    assert (
        "ready_unit_queue=" + ("NONE" if goal == "NONE" else "ROUTE_QUEUED(104,44)")
        in msg
    )
    assert vm.eval("commands==0 and submissions==0")
