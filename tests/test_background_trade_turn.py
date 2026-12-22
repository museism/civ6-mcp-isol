"""Replay the hidden T57 trade state entirely in a local Lua 5.1 VM."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from lupa import lua51

from civ_mcp import lua as lq
from civ_mcp.end_turn import execute_end_turn
from civ_mcp.game_state import GameState


@pytest.fixture
def game(monkeypatch):
    vm = lua51.LuaRuntime()
    lines = []
    vm.globals().print = lines.append
    vm.execute("""
        turn = 57
        me, target, sid = 0, 8, 8
        active, queued, canEnd, open = true, false, true, true
        actionHidden, dealHidden = true, true
        info = {FromPlayer=8, ToPlayer=0}
        sent, received = false, true
        alerts = {"NOTIFICATION_QUICK_DEAL"}
        submissions, responses = 0, 0
        local function response() responses = responses + 1 end
        Game = {
            GetCurrentGameTurn = function() return turn end,
            GetLocalPlayer = function() return me end
        }
        local player = {
            IsAlive = function() return true end,
            IsMajor = function() return true end,
            IsTurnActive = function() return active end,
            GetDiplomacy = function()
                return {HasMet=function() return true end, IsAtWarWith=function() return false end}
            end
        }
        Players = {[0]=player, [8]=player, [9]=player}
        PlayerConfigurations = {[8]={
            GetCivilizationShortDescription=function() return "朝鲜" end,
            GetLeaderName=function() return "善德" end,
        }}
        Locale = { Lookup = function(label) return label end }
        DiplomacyManager = {
            FindOpenSessionID = function(localID, other)
                if other == target then return sid end
                if other == 9 then return extra end
            end,
            IsSessionIDOpen = function(id) return id == sid and open end,
            GetSessionInfo = function(id) return info end,
            HasQueuedSession = function() return queued end,
            AddResponse = response, CloseSession = response, RequestSession = response,
        }
        DealManager = {
            HasPendingDeal = function(a, b)
                if a == me and b == target then return sent end
                if b == me and a == target then return received end
                return false
            end,
            SendWorkingDeal = response,
            ClearWorkingDeal = response,
            GetWorkingDeal = function()
                -- A quote is cached even though no negotiation is visible.
                return {IsValid=function() return true end, GetItemCount=function() return 3 end}
            end,
        }
        ContextPtr = {LookUpControl=function(_, path)
            if path == "/InGame/DiplomacyActionView" then
                return {IsHidden=function() return actionHidden end}
            elseif path == "/InGame/DiplomacyDealView" then
                return {IsHidden=function() return dealHidden end}
            elseif quickDeals and path == "/InGame/Screens/qd_dealpopup" then
                return {IsHidden=function() return false end}
            end
        end}
        NotificationManager = {
            GetList=function() return alerts end,
            Find=function(_, kind)
                return {
                    IsDismissed=function() return false end,
                    GetTypeName=function() return kind end,
                    GetEndTurnBlocking=function() return blocker or 0 end,
                    GetMessage=function() return "指挥单位" end,
                }
            end,
        }
        EndTurnBlockingTypes = {ENDTURN_BLOCKING_UNITS=101}
        ActionTypes = {ACTION_ENDTURN=123}
        UI = {
            CanEndTurn=function() return canEnd end,
            RequestAction=function(action)
                assert(action == 123)
                submissions = submissions + 1
                if not delay then turn = turn + 1 end
            end,
        }
    """)
    conn = AsyncMock()
    state = GameState(conn)
    session = lq.DiplomacySession(8, 8, "朝鲜", "善德", [], phase="WAIT")
    state.get_diplomacy_sessions = AsyncMock(return_value=[session])
    outcome = lq.GameOverStatus(True, False, "中国", "永乐", "VICTORY_RELIGIOUS", True)
    state.check_game_over = AsyncMock(
        side_effect=lambda: outcome if vm.globals().turn > 57 else None
    )
    state.get_world_congress = AsyncMock(
        return_value=SimpleNamespace(turns_until_next=50, is_in_session=False)
    )
    state.dismiss_popup = AsyncMock(return_value="No popups to dismiss.")
    state._take_snapshot = AsyncMock(return_value=lq.TurnSnapshot(57, {}, {}, "", ""))
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())

    def execute(code):
        if code == lq.build_threat_scan_query():
            return []
        lines.clear()
        vm.execute(code)
        assert lines.pop() == lq.SENTINEL
        return lines.copy()

    conn.execute_write.side_effect = execute
    conn.execute_read.side_effect = execute
    yield vm, state, session
    assert vm.globals().responses == 0


@pytest.mark.parametrize(
    "config",
    [
        "",  # reverse pending, cached terms and the Quick Deals indicator
        "alerts = {}",
        "info = {FromPlayer=0, ToPlayer=8}; received=false; sent=true",
        "info = {FromPlayer=0, ToPlayer=8}; received=false; sent=false",
    ],
)
def test_hidden_trade_allows_ordinary_turn_without_a_deal_reply(game, config):
    vm, state, _ = game
    vm.execute(config)
    if vm.globals().received:
        (pending,) = asyncio.run(state.get_pending_deals(include_waiting=True))
        assert pending.awaiting_reply
    result = asyncio.run(execute_end_turn(state))
    assert result.startswith("Turn 57 -> 58")
    assert vm.globals().submissions == 1 and not state._pending_end_turn


@pytest.mark.parametrize(
    "config",
    [
        "active=false",
        "queued=true",
        "info=nil",
        "info.ToPlayer=9",
        "sid=12",
        "open=false",
        "extra=17",
        "received=false",
        "received=nil",
        "dealHidden=false",
        "actionHidden=false",
        "quickDeals=true",
        "ContextPtr.LookUpControl=function() return nil end",
        "DiplomacyManager.HasQueuedSession=nil",
        "NotificationManager.Find=nil",
        'alerts={"NOTIFICATION_DIPLOMACY_SESSION"}',
        'alerts={"NOTIFICATION_DIPLO_DEAL_RECEIVED"}',
        'alerts={"NOTIFICATION_DIPLO_COUNTERDEAL_RECEIVED"}',
        "canEnd=nil",
        "canEnd=false",
    ],
)
def test_uncertain_or_interactive_encounter_stays_blocked(game, config):
    vm, state, _ = game
    vm.execute(config)
    assert asyncio.run(execute_end_turn(state)).startswith("Cannot end turn")
    assert vm.globals().submissions == 0
    state.dismiss_popup.assert_not_awaited()


@pytest.mark.parametrize(
    "field, value",
    [
        ("phase", "DEAL"),
        ("phase", "ACTIVE"),
        ("phase", "OTHER"),
        ("buttons", "再见"),
        ("dialogue_text", "请收下这份礼物"),
        ("deal_summary", "They offer: Tea"),
        ("choices", [lq.DiplomacyChoice("CHOICE_POSITIVE", "同意")]),
    ],
)
def test_confirmed_encounter_never_uses_background_exception(game, field, value):
    vm, state, session = game
    setattr(session, field, value)
    assert "diplomacy encounter pending" in asyncio.run(execute_end_turn(state))
    state.conn.execute_write.assert_not_awaited()
    assert vm.globals().submissions == 0


def test_reports_the_real_unit_blocker(game):
    vm, state, _ = game
    vm.execute("canEnd=false; blocker=101")
    result = asyncio.run(execute_end_turn(state))
    assert "指挥单位" in result and "Move or skip" in result
    assert vm.globals().submissions == 0


def test_failed_trade_query_does_not_authorize_background_exception(game):
    vm, state, _ = game
    state.get_pending_deals = AsyncMock(side_effect=TimeoutError())
    assert "Could not verify" in asyncio.run(execute_end_turn(state))
    assert vm.globals().submissions == 0


@pytest.mark.parametrize(
    "change",
    [
        "sid=9",
        "turn=58",
        "active=false",
        "info={FromPlayer=0, ToPlayer=8}",
        "received=false; sent=true",
        "queued=true",
        "dealHidden=false",
        "actionHidden=false",
        'alerts={"NOTIFICATION_DIPLOMACY_SESSION"}',
        "canEnd=false",
    ],
)
def test_same_frame_recheck_before_submitting(game, change):
    vm, state, _ = game

    async def snapshot():
        vm.execute(change)
        return lq.TurnSnapshot(57, {}, {}, "", "")

    state._take_snapshot.side_effect = snapshot
    assert "Cannot end turn" in asyncio.run(execute_end_turn(state))
    assert vm.globals().submissions == 0 and not state._pending_end_turn


def test_ai_turn_with_no_diplomacy_cannot_be_submitted_again(game):
    vm, state, _ = game
    vm.execute("active=false; sid=nil; received=false")
    state.get_diplomacy_sessions.return_value = []
    assert "inactive" in asyncio.run(execute_end_turn(state))
    assert vm.globals().submissions == 0


def test_no_session_still_advances_normally(game):
    vm, state, _ = game
    vm.execute("sid=nil; received=false")
    state.get_diplomacy_sessions.return_value = []
    assert asyncio.run(execute_end_turn(state)).startswith("Turn 57 -> 58")
    assert vm.globals().submissions == 1


def test_repeat_end_turn_does_not_send_a_second_action(game):
    vm, state, _ = game
    vm.execute("delay=true")
    assert "Turn paused" in asyncio.run(execute_end_turn(state))
    assert state._pending_end_turn and state._pending_end_turn_from == 57
    vm.execute("active=false")
    assert "already requested" in asyncio.run(execute_end_turn(state))
    assert vm.globals().submissions == 1


def test_lost_ack_cannot_reissue_action(game):
    vm, state, _ = game
    vm.execute("delay=true")
    execute = state.conn.execute_write.side_effect

    def interrupted(code):
        reply = execute(code)
        if "OK:TURN_ENDED" in reply:
            raise ConnectionResetError("lost reply")
        return reply

    state.conn.execute_write.side_effect = interrupted
    with pytest.raises(ConnectionResetError):
        asyncio.run(execute_end_turn(state))
    assert state._pending_end_turn and state._pending_end_turn_from == 57
    assert "already requested" in asyncio.run(execute_end_turn(state))
    assert vm.globals().submissions == 1


@pytest.mark.parametrize(
    "change",
    [
        "UI.HasSentTurnComplete=function() return true end",
        "Players[me].CanUnreadyTurn=function() return true end",
        "UI.IsProcessingMessages=function() return true end",
    ],
)
def test_native_turn_status_can_veto_even_after_server_restart(game, change):
    vm, state, _ = game
    vm.execute("sid=nil; received=false; " + change)
    state.get_diplomacy_sessions.return_value = []
    assert "No action submitted" in asyncio.run(execute_end_turn(state))
    assert vm.globals().submissions == 0
    assert not state._pending_end_turn


def _turn_74(game, monkeypatch):
    vm, state, _ = game
    monkeypatch.setenv("CIV_MCP_BIND_SESSION", "1")
    monkeypatch.setenv("CIV_MCP_LANGUAGE", "zh-Hans")
    vm.execute("""
        turn=74; sid=nil; received=false; delay=true
        localActive=true; statusReads=0
        UI.HasSentTurnComplete=function()
            statusReads=statusReads+1
            return submitted or false
        end
        UI.IsGameCoreBusy=function() return busy or false end
        UI.IsProcessingMessages=function() return false end
        Players[me].CanUnreadyTurn=function() return false end
        EndTurnBlockingTypes.NO_ENDTURN_BLOCKING=0
        NotificationManager.GetFirstEndTurnBlocking=function() return 0 end
    """)
    state.get_diplomacy_sessions.return_value = []
    state._last_snapshot = lq.TurnSnapshot(74, {}, {}, "", "")
    state._take_snapshot.return_value = state._last_snapshot
    outcome = lq.GameOverStatus(True, False, "中国", "永乐", "VICTORY_RELIGIOUS", True)
    state.check_game_over.side_effect = lambda: (
        outcome if vm.globals().turn > 74 else None
    )
    return vm, state


def test_turn_74_cancelled_during_persia_can_only_be_resubmitted_on_fresh_call(
    game, monkeypatch
):
    vm, state = _turn_74(game, monkeypatch)
    first_meet = lq.DiplomacySession(
        10, 10, "波斯", "纳迪尔沙阿", [], buttons="很荣幸见到您。", phase="ACTIVE"
    )
    state.get_diplomacy_sessions.side_effect = [[], [first_meet]]
    assert "波斯" in asyncio.run(execute_end_turn(state))
    assert vm.globals().submissions == 1 and state._pending_end_turn
    vm.globals().statusReads = 0
    state.get_diplomacy_sessions.side_effect = None
    state.dismiss_popup.reset_mock()
    result = asyncio.run(execute_end_turn(state))
    assert "TURN_RETURNED" in result and "74" in result
    assert vm.globals().statusReads == 2
    assert vm.globals().submissions == 1 and not state._pending_end_turn
    assert state._pending_end_turn_from is None
    state.dismiss_popup.assert_not_called()
    vm.execute("delay=false")
    assert asyncio.run(execute_end_turn(state)).startswith("Turn 74 -> 75")
    assert vm.globals().submissions == 2


@pytest.mark.parametrize(
    "flag",
    [
        "busy=true",
        "submitted=true",
        "active=false; canEnd=false",
        "UI.IsGameCoreBusy=nil",
    ],
)
def test_long_turn_keeps_request_and_replies_before_client_timeout(
    game, monkeypatch, flag
):
    vm, state = _turn_74(game, monkeypatch)
    vm.execute(flag)
    state._pending_end_turn = True
    state._pending_end_turn_from = 74
    result = asyncio.run(execute_end_turn(state))
    assert "TURN_PROCESSING" in result
    assert state._pending_end_turn and state._pending_end_turn_from == 74
    assert vm.globals().submissions == 0
    state.dismiss_popup.assert_not_called()
    assert sum(call.args[0] for call in asyncio.sleep.await_args_list) < 100


def test_first_frame_local_second_frame_sent_keeps_pending(game, monkeypatch):
    vm, state = _turn_74(game, monkeypatch)
    state._pending_end_turn = True
    state._pending_end_turn_from = 74
    vm.execute("""
        UI.HasSentTurnComplete=function()
            statusReads=statusReads+1
            return statusReads > 1
        end
    """)
    assert "TURN_PROCESSING" in asyncio.run(execute_end_turn(state))
    assert state._pending_end_turn and vm.globals().submissions == 0
