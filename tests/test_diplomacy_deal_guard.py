"""Exercise the incoming trade checks in InGame Lua without a running game."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from lupa import lua51

from civ_mcp import lua as lq
from civ_mcp import narrate
from civ_mcp.end_turn import _check_mid_turn_diplomacy
from civ_mcp.game_state import GameState


@pytest.fixture
def game():
    lua = lua51.LuaRuntime()
    lines = []
    lua.globals().print = lines.append
    lua.execute("""
        Game = {GetLocalPlayer=function() return 0 end}
        local diplo = {HasMet=function() return true end, IsAtWarWith=function() return false end}
        Players = {
            [0]={GetDiplomacy=function() return diplo end},
            [6]={IsAlive=function() return true end, IsMajor=function() return true end}
        }
        PlayerConfigurations = {[6]={
            GetCivilizationShortDescription=function() return "法国" end,
            GetLeaderName=function() return "埃莉诺" end
        }}
        Locale = {
            Lookup=function(key, leader)
                if key == "LOC_DIPLOMACY_DEAL_OTHER_PLAYER_SAYS" then return leader .. "说" end
                return key
            end,
            ToUpper=string.upper
        }
        sid = 7
        info = {FromPlayer=6, ToPlayer=0}
        DiplomacyManager = {
            FindOpenSessionID=function(me, other)
                assert(me == 0 and other == 6)
                return sid
            end,
            GetSessionInfo=function(id) assert(id == sid); return info end,
            CloseSession=function() error("Unexpected forced close") end,
            AddResponse=function() error("Unexpected diplomatic reply") end
        }
        local function label(s) return {GetText=function() return s end} end
        view = {IsHidden=function() return false end}
        heading = label("埃莉诺说")
        ContextPtr = {LookUpControl=function(_, path)
            if path == "/InGame/DiplomacyDealView" then return view end
            if path == "/InGame/DiplomacyDealView/OtherPlayerBubbleName" then return heading end
            if path == "/InGame/DiplomacyDealView/LeaderDialog" then return label("一笔交易") end
            if path == "/InGame/DiplomacyActionView/LeaderResponseText" then
                return label("请收下我的礼物吧")
            end
        end}
        DealItemTypes = {AGREEMENTS=1}
        DealAgreementTypes = {OPEN_BORDERS=2}
        DealDirection = {INCOMING=0}
        DealProposalAction = {ACCEPTED="accepted", REJECTED="rejected"}
        local border = {
            GetFromPlayerID=function() return 6 end,
            GetType=function() return DealItemTypes.AGREEMENTS end,
            GetSubType=function() return DealAgreementTypes.OPEN_BORDERS end,
            GetSubTypeID=function() return "DIPLOACTION_OPEN_BORDERS" end,
            GetValueType=function() return -1 end,
            GetAmount=function() return 0 end,
            GetDuration=function() return 30 end
        }
        offer = {
            GetItemCount=function() return 1 end,
            IsValid=function() return true end,
            Items=function()
                local sent = false
                return function() if not sent then sent = true; return border end end
            end
        }
        reads = 0
        DealManager = {
            HasPendingDeal=function() return false end,
            GetWorkingDeal=function(direction, me, other)
                assert(direction == DealDirection.INCOMING and me == 0 and other == 6)
                reads = reads + 1
                return offer
            end,
            SendWorkingDeal=function(action, me, other)
                assert(reply == nil and me == 0 and other == 6)
                reply = action
                sid = 8  -- the next session with this leader must stay untouched
            end
        }
    """)

    def run(script):
        lines.clear()
        lua.execute(script)
        assert lines.pop() == lq.SENTINEL
        return lines.copy()

    return lua, run


@pytest.mark.parametrize("accept", [True, False])
def test_delegation_after_open_borders_is_not_a_trade(game, accept):
    lua, run = game
    # A deal that was actionable during the previous query remains in memory.
    assert lq.parse_pending_deals_response(run(lq.build_pending_deals_query()))
    lua.execute("view.IsHidden = function() return true end; reads = 0")
    sessions = lq.parse_diplomacy_sessions(run(lq.build_diplomacy_session_query()))
    assert sessions[0].dialogue_text == "请收下我的礼物吧"
    assert not sessions[0].deal_summary
    assert "respond_to_trade" not in narrate.narrate_diplomacy_sessions(sessions)
    assert not lq.parse_pending_deals_response(run(lq.build_pending_deals_query()))
    assert run(lq.build_respond_to_deal(6, accept))[0].startswith("ERR:NO_DEAL|")
    assert lua.globals().reads == 0
    assert lua.globals().reply is None


@pytest.mark.parametrize("accept", [True, False])
def test_visible_incoming_offer_can_be_answered_once(game, accept):
    lua, run = game
    (session,) = lq.parse_diplomacy_sessions(run(lq.build_diplomacy_session_query()))
    assert session.dialogue_text == "一笔交易"
    assert "Open Borders" in session.deal_summary
    (deal,) = lq.parse_pending_deals_response(run(lq.build_pending_deals_query()))
    assert deal.other_player_id == 6
    assert deal.items_from_them[0].name == "Open Borders"
    action = "accepted" if accept else "rejected"
    assert run(lq.build_respond_to_deal(6, accept)) == [
        f"OK:DEAL_{action.upper()}|法国"
    ]
    assert lua.globals().reply == action


def test_missing_optional_labels_do_not_hide_a_valid_offer(game):
    lua, run = game
    lua.execute("""
        local lookup = ContextPtr.LookUpControl
        ContextPtr.LookUpControl = function(self, path)
            if path:find("/DiplomacyDealView/") then return nil end
            return lookup(self, path)
        end
    """)
    (session,) = lq.parse_diplomacy_sessions(run(lq.build_diplomacy_session_query()))
    assert "Open Borders" in session.deal_summary
    assert not session.dialogue_text
    assert run(lq.build_respond_to_deal(6, True)) == ["OK:DEAL_ACCEPTED|法国"]


@pytest.mark.parametrize(
    "change",
    [
        "view = nil",
        "sid = -1",
        "info = nil",
        "info = {FromPlayer=0, ToPlayer=6}",
        "info.ToPlayer = 1",
        "heading.GetText = function() return '他人说' end",
        "offer = nil",
        "offer.GetItemCount = function() return 0 end",
        "offer.IsValid = function() return false end",
        "DealManager.GetWorkingDeal = function() error('unavailable') end",
    ],
)
def test_unconfirmed_offers_are_not_actionable(game, change):
    lua, run = game
    lua.execute(change)
    sessions = lq.parse_diplomacy_sessions(run(lq.build_diplomacy_session_query()))
    assert not any(s.deal_summary for s in sessions)
    assert not lq.parse_pending_deals_response(run(lq.build_pending_deals_query()))
    assert run(lq.build_respond_to_deal(6, True))[0].startswith("ERR:NO_DEAL|")
    assert lua.globals().reply is None


def test_delegation_after_trade_pauses_for_diplomacy_instead_of_trade(game):
    lua, run = game
    lua.execute("view.IsHidden = function() return true end")
    conn = AsyncMock()
    conn.execute_write.side_effect = run
    state = GameState(conn)
    state._pending_end_turn = True
    state._pending_end_turn_from = 63
    message, advanced = asyncio.run(_check_mid_turn_diplomacy(state, 63))
    assert not advanced and state._pending_end_turn
    assert "法国" in message and "respond_to_diplomacy" in message
    assert "respond_to_trade" not in message
    assert lua.globals().reply is None


def test_unchanged_text_alone_does_not_close_the_ongoing_session(monkeypatch):
    conn = AsyncMock()
    state = GameState(conn)
    encounter = lq.DiplomacySession(
        6, 6, "法国", "埃莉诺", [], dialogue_text="请收下我的礼物吧"
    )
    state.get_diplomacy_sessions = AsyncMock(return_value=[encounter])
    conn.execute_write.side_effect = [["OK:RESPONSE_SENT|POSITIVE"], ["SESSION_OPEN|6"]]
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    result = asyncio.run(state.diplomacy_respond(6, "POSITIVE"))
    assert "SESSION_CONTINUES" in result
    assert conn.execute_write.await_count == 2


@pytest.mark.parametrize(
    "change",
    [
        "sid=8",
        "turn=64",
        "term.GetDuration=function() return 10 end",
        "term.GetAmount=function() return 100 end",
        "term.GetValueType=function() return 3 end",
        "term.GetFromPlayerID=function() return 0 end",
        "term.GetSubType=function() return 5 end",
    ],
)
@pytest.mark.parametrize("accept", [True, False])
def test_reviewed_offer_must_match_in_reply_frame(game, change, accept):
    vm, run = game
    vm.execute("""
        turn=63
        Game.GetCurrentGameTurn=function() return turn end
        term=offer:Items()()
    """)
    conn = AsyncMock()
    conn.execute_write.side_effect = run
    gs = GameState(conn)
    assert asyncio.run(gs.get_pending_deals(review=True))
    vm.execute(change)
    # Internal blocking scans must not replace what the agent reviewed.
    asyncio.run(gs.get_pending_deals())
    result = asyncio.run(gs.respond_to_deal(6, accept))
    assert "OFFER_CHANGED" in result
    assert vm.globals().reply is None


def test_lost_reply_cannot_authorize_the_same_offer_twice(game):
    vm, run = game
    vm.execute("""
        Game.GetCurrentGameTurn=function() return 63 end
        replies=0
        DealManager.SendWorkingDeal=function() replies=replies+1 end
    """)

    def lose_reply(script):
        rows = run(script)
        return [] if "DealManager.SendWorkingDeal(" in script else rows

    conn = AsyncMock()
    conn.execute_write.side_effect = lose_reply
    gs = GameState(conn)
    assert asyncio.run(gs.respond_to_deal(6, True)).startswith("PENDING|")
    conn.execute_write.assert_not_awaited()
    assert asyncio.run(gs.get_pending_deals(review=True))
    assert asyncio.run(gs.respond_to_deal(6, True)).startswith("PENDING|")
    assert asyncio.run(gs.get_pending_deals(review=True))[0].awaiting_reply
    assert asyncio.run(gs.respond_to_deal(6, False)).startswith("PENDING|")
    assert vm.globals().replies == 1
    vm.execute("sid=8")
    conn.execute_write.side_effect = run
    assert asyncio.run(gs.get_pending_deals(review=True))
    assert asyncio.run(gs.respond_to_deal(6, False)).startswith("DEAL_REJECTED|")
    assert vm.globals().replies == 2
