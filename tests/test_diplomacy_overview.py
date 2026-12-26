"""Exercise the native overview and its event lock without a live game."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from civ_mcp import end_turn, game_lifecycle, server
from civ_mcp import lua as lq
from civ_mcp.binding import BindingError
from civ_mcp.connection import GameConnection
from civ_mcp.diplomacy_overview import diplomacy_overview
from civ_mcp.game_state import GameState

lua51 = pytest.importorskip("lupa.lua51")


@pytest.fixture
def screen(monkeypatch):
    monkeypatch.setenv("CIV_MCP_LANGUAGE", "zh-Hans")
    monkeypatch.setenv("CIV_MCP_BIND_SESSION", "1")
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    vm = lua51.LuaRuntime()
    lines = []
    vm.globals().print = lambda line: lines.append(str(line))
    vm.execute("""
        me, turn, selected, ms_LocalPlayerID = 0, 71, 5, 0
        shown, portrait, m_LiteMode = true, true, false
        path, actual = "/InGame/Diplomacy/", "DiplomacyActionView"
        clicks, releases, forbidden, sent = 0, 0, 0, false
        function avoid() forbidden=forbidden+1; error("unexpected action") end
        function GetSelectedPlayerID() return selected end
        function control(hidden)
            return {IsHidden=hidden, IsDisabled=function() return disabled or false end,
                    SetHide=avoid}
        end
        m_PopupDialog={IsOpen=function() return confirm or false end}
        Controls={
            OverviewContainer=control(function() return noOverview or false end),
            PlayerContainer=control(function() return noPlayer or false end),
            CloseButton=control(function() return noClose or false end),
            ConversationContainer=control(function() return not conversation end),
            VoiceoverTextContainer=control(function() return not movie end),
            BlackFadeAnim={IsStopped=function() return not transition end},
        }
        Game={GetLocalPlayer=function() return me end,
              GetCurrentGameTurn=function() return turn end}
        local player={IsAlive=function() return true end, IsMajor=function() return true end,
            GetDiplomacy=function() return {HasMet=function() return true end} end,
            IsTurnActive=function() return true end, CanUnreadyTurn=function() return false end}
        Players={[0]=player,[5]=player,[7]=player}
        DiplomacyManager={
            HasQueuedSession=function() return queued or false end,
            FindOpenSessionID=function(_,i) if i==peer then return 21 end end,
            AddResponse=avoid, CloseSession=avoid,
        }
        DealManager={
            HasPendingDeal=function(a,b) return (a==incoming or b==outgoing) end,
            SendWorkingDeal=avoid, GetWorkingDeal=avoid,
        }
        NotificationManager={
            GetList=function() return {42} end,
            Find=function() return {
                IsDismissed=function() return false end,
                GetTypeName=function() return alert or "NOTIFICATION_QUICK_DEAL" end,
            } end,
        }
        ContextPtr={
            GetID=function() return inside and actual or "InGame" end,
            IsHidden=function() return not shown end,
            LookUpControl=function(_,name)
                if name==path.."DiplomacyActionView" then
                    return control(function() return not shown end)
                elseif name==path.."DiplomacyDealView" and not missingDeal then
                    return control(function() return not trade end)
                elseif name==path.."LeaderScene" then
                    return control(function() return not portrait end)
                elseif name==overlay then return control(function() return false end) end
            end,
            SetHide=avoid,
        }
        Events={HideLeaderScreen=avoid}
        LuaEvents={NaturalWonderPopup_Shown=avoid, NaturalWonderPopup_Closed=avoid}
        UI={HasSentTurnComplete=function() return sent end, RequestAction=avoid}
        function OnClose()
            clicks=clicks+1
            assert(inside and actual=="DiplomacyActionView" and not confirm)
            if failure then error("callback failed") end
            if stuck then return end
            shown=false
            if not lingering then portrait=false end
            releases=releases+1
        end
        Close, CloseFocusedState = avoid, avoid
    """)
    conn = AsyncMock()
    conn.lua_states = {
        9: "LeaderScene",
        15: "DiplomacyActionView",
        16: "DiplomacyDealView",
    }

    def run(script, inside=False):
        lines.clear()
        vm.globals().inside = inside
        vm.execute(script)
        assert lines.pop() == lq.SENTINEL
        return lines.copy()

    def in_state(index, script, *, timeout, retry_on_disconnect=True):
        assert index == 15
        if "pcall(OnClose)" in script:
            assert not retry_on_disconnect
            vm.execute(vm.globals().interrupt or "")
        return run(script, True)

    conn.execute_read.side_effect = run
    conn.execute_write.side_effect = run
    conn.execute_in_state.side_effect = in_state
    game = GameState(conn)
    game.check_game_over = AsyncMock(return_value=None)
    yield vm, game
    assert vm.globals().forbidden == 0


@pytest.mark.parametrize("path", ["/InGame/", "/InGame/Diplomacy/"])
def test_read_only_tools_then_close_overview_with_portrait(screen, path, monkeypatch):
    vm, game = screen
    vm.globals().path = path

    async def logged(ctx, tool, params, callback, **kwargs):
        return await callback()

    from civ_mcp.tools import diplomacy, turn

    monkeypatch.setattr(diplomacy, "_logged", logged)
    monkeypatch.setattr(turn, "_logged", logged)
    ctx = SimpleNamespace(
        request_context=SimpleNamespace(lifespan_context=SimpleNamespace(game=game))
    )
    for tool in (server.get_pending_diplomacy, server.get_turn_status):
        report = asyncio.run(tool(ctx))
        assert report.startswith("DIPLOMACY_OVERVIEW |") and "dismiss_popup" in report
        assert vm.eval("shown and portrait and clicks==0")
    result = asyncio.run(server.dismiss_popup(ctx))
    assert result.startswith("DIPLOMACY_OVERVIEW_CLOSED")
    assert vm.eval("not shown and not portrait and clicks==1 and releases==1")


@pytest.mark.parametrize("pending", [True, False])
def test_end_turn_closes_only_overview_and_does_not_submit(screen, pending):
    vm, game = screen
    game._pending_end_turn = pending
    game._pending_end_turn_from = 71 if pending else None
    game._take_snapshot = AsyncMock()
    result = asyncio.run(end_turn.execute_end_turn(game))
    assert "DIPLOMACY_OVERVIEW_CLOSED" in result and "get_turn_status" in result
    assert vm.eval("clicks==1 and not shown")
    assert game._pending_end_turn == pending
    game._take_snapshot.assert_not_called()


@pytest.mark.parametrize("target,closed", [(5, True), (7, False)])
def test_idle_post_send_never_infers_acceptance_or_closes_another_leader(
    screen, target, closed
):
    vm, game = screen
    run = game.conn.execute_write.side_effect
    offer = [{"type": "GOLD", "amount": 3}]
    proposal = lq.build_propose_trade(target, offer, [])
    probe = lq.build_trade_status_query(target)

    def reply(script):
        if script == proposal:
            return ["OK:PROPOSED|Trade proposed"]
        if script == probe:
            return ["TRADE|IDLE"]
        return run(script)

    game.conn.execute_write.side_effect = reply
    result = asyncio.run(game.propose_trade(target, offer, []))
    assert "Acceptance is unconfirmed" in result
    assert ("DIPLOMACY_OVERVIEW_CLOSED" in result) == closed
    assert vm.globals().clicks == int(closed)


@pytest.mark.parametrize(
    "change",
    [
        "shown=false",
        'actual="LeaderScene"',
        "m_LiteMode=true",
        "noOverview=true",
        "noPlayer=true",
        "disabled=true",
        "noClose=true",
        "movie=true",
        "transition=true",
        "conversation=true",
        "confirm=true",
        "trade=true",
        "missingDeal=true",
        "selected=me",
        "ms_LocalPlayerID=3",
        "m_PopupDialog=nil",
        "GetSelectedPlayerID=nil",
        "queued=true",
        "ms_ActiveSessionID=12",
        "incoming=5",
        "outgoing=5",
        "incoming=7",
        "peer=5",
        "peer=7",
        "DealManager=nil",
        "DiplomacyManager=nil",
        'alert="NOTIFICATION_DIPLOMACY_SESSION"',
        'alert="NOTIFICATION_DIPLO_COUNTERDEAL_RECEIVED"',
        'alert="NOTIFICATION_DIPLO_DEAL_RECEIVED"',
        'overlay="/InGame/Diplomacy/DeclareWarPopup"',
        'overlay="/InGame/Screens/qd_dealpopup"',
        'overlay="/InGame/WorldPopups/NaturalWonderPopup"',
        'overlay="/InGame/WorldCongressPopup"',
        'overlay="/InGame/FakePopups/GenericPopup"',
        'overlay="/InGame/DiplomacyDealView"',
    ],
)
def test_unsafe_context_never_invokes_close(screen, change):
    vm, game = screen
    vm.execute(change)
    assert asyncio.run(diplomacy_overview(game.conn, close=True)) is None
    assert vm.globals().clicks == 0


@pytest.mark.parametrize(
    "change",
    [
        "selected=7",
        "turn=72",
        "peer=5",
        "conversation=true",
        "trade=true",
        "confirm=true",
        "outgoing=5",
        "queued=true",
        "OnClose=nil",
        'actual="InvitePopup"',
    ],
)
def test_transition_just_before_callback_is_not_clicked(screen, change):
    vm, game = screen
    vm.globals().interrupt = change
    result = asyncio.run(game.dismiss_popup())
    assert "DIPLOMACY_VIEW_CHANGED" in result and vm.globals().clicks == 0


@pytest.mark.parametrize("change", ["failure=true", "stuck=true", "lingering=true"])
def test_unverified_close_never_retries_or_reports_success(screen, change):
    vm, game = screen
    vm.execute(change)
    result = asyncio.run(game.dismiss_popup())
    assert "WAITING_FOR_USER|DIPLOMACY_OVERVIEW" in result
    assert vm.globals().clicks == 1


def test_automatic_watcher_and_unknown_contexts_leave_view_alone(screen):
    vm, game = screen
    asyncio.run(game_lifecycle.dismiss_popup(game.conn, allow_overview=False))
    game.conn.execute_in_state.assert_not_called()
    for states in ({}, {12: "DiplomacyActionView", 15: "DiplomacyActionView"}):
        game.conn.lua_states = states
        assert "Screen left open" in asyncio.run(game.dismiss_popup())
    game.conn.execute_in_state.assert_not_called()
    assert vm.globals().clicks == 0


def test_mismatched_core_turn_does_not_close(screen):
    vm, game = screen
    game.conn.execute_read.side_effect = None
    game.conn.execute_read.return_value = ["72"]
    assert "Screen left open" in asyncio.run(game.dismiss_popup())
    assert vm.globals().clicks == 0


def test_binding_conflict_is_not_swallowed(screen):
    _, game = screen
    game.conn.execute_in_state.side_effect = BindingError("stop")
    with pytest.raises(BindingError):
        asyncio.run(game.dismiss_popup())


def test_unbound_transport_does_not_replay_close(monkeypatch):
    monkeypatch.delenv("CIV_MCP_BIND_SESSION", raising=False)
    conn = GameConnection()
    conn.ensure_connected = AsyncMock()
    conn._locked_execute = AsyncMock(side_effect=ConnectionResetError("lost reply"))
    conn.reconnect = AsyncMock()
    with pytest.raises(ConnectionError):
        asyncio.run(conn.execute_in_state(15, "OnClose()", retry_on_disconnect=False))
    conn._locked_execute.assert_awaited_once()
    conn.reconnect.assert_not_called()
