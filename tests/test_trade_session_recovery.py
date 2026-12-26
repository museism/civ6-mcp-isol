"""Run the actual trade Lua across the frame boundary seen on China turn 64."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from civ_mcp import lua as lq
from civ_mcp import narrate
from civ_mcp.end_turn import _check_mid_turn_diplomacy
from civ_mcp.game_state import GameState

lua51 = pytest.importorskip("lupa.lua51")

BORDER = {"type": "AGREEMENT", "subtype": "OPEN_BORDERS"}
OFFER = [
    {"type": "GOLD", "amount": 4},
    {"type": "GOLD", "amount": 1, "duration": 30},
    BORDER,
]


@pytest.fixture
def game():
    lua = lua51.LuaRuntime()
    lines = []
    lua.globals().print = lines.append
    lua.execute("""
        Game = {GetLocalPlayer = function() return 0 end, GetCurrentGameTurn = function() return 57 end}
        local player = {
            IsMajor = function() return true end,
            IsAlive = function() return true end,
            GetDiplomacy = function() return {
                HasMet = function() return true end,
                IsAtWarWith = function() return false end,
                HasOpenBordersFrom = function() return false end,
            } end,
        }
        Players = {[0] = player, [6] = player}
        PlayerConfigurations = {[6] = {
            GetCivilizationShortDescription = function() return "法国" end,
            GetLeaderName = function() return "阿基坦的埃莉诺（法国）" end,
        }}
        Locale = {
            Lookup = function(key, leader) return leader and leader .. "说：" or key end,
            ToUpper = string.upper,
        }
        heading = "阿基坦的埃莉诺（法国）说："
        ContextPtr = {LookUpControl = function(_, path)
            if path == "/InGame/DiplomacyDealView" then
                return {IsHidden = function() return not visible end}
            elseif path:match("/OtherPlayerBubbleName$") then
                return {GetText = function() return heading end}
            elseif path:match("/AcceptDeal$") then
                return {
                    IsHidden = function() return not acceptVisible end,
                    IsDisabled = function() return disabled end,
                }
            end
        end}
        DealDirection = {INCOMING = 0, OUTGOING = 1}
        DealItemTypes = {AGREEMENTS = -1950382900, GOLD = 99290615}
        DealAgreementTypes = {OPEN_BORDERS = -242352742}
        DealProposalAction = {ACCEPTED=1, REJECTED=2, PROPOSED=4, EQUALIZE=6, EQUALIZE_FAILED=7}
        Events = {
            DiplomacyStatement = {
                Add=function(fn) statement = fn end,
                Remove=function(fn) if fn == statement then statement = nil end end,
            },
            DiplomacySessionClosed = {
                Add=function(fn) closed = fn end,
                Remove=function(fn) if fn == closed then closed = nil end end,
            },
        }
        function reply(action, id, kind, sub, from)
            statement(from or 6,0,{SessionID=id or sid, StatementType=kind or "MAKE_DEAL",
                StatementSubType=sub or "NONE", RespondingToDealAction=action, DealAction=action})
        end
        function draft()
            local rows = {}
            return {
                AddItemOfType = function(_, kind, owner)
                    local amount, duration, sub = 0, 0, 0
                    local item = {
                        SetAmount = function(_, a) amount = a end,
                        SetDuration = function(_, d) duration = d end,
                        SetSubType = function(_, s) sub = s end,
                        GetType = function() return kind end,
                        GetFromPlayerID = function() return owner end,
                        GetAmount = function() return amount end,
                        GetDuration = function() return duration end,
                        GetSubType = function() return sub end,
                        GetSubTypeID = function()
                            if sub == -242352742 then return "DIPLOACTION_OPEN_BORDERS" end
                        end,
                        GetValueType = function() return 0 end,
                    }
                    rows[#rows+1] = item
                    return item
                end,
                GetItemCount = function() return #rows end,
                IsValid = function() return true end,
                Items = function()
                    local i = 0
                    return function() i=i+1; return rows[i] end
                end,
            }
        end
        outgoing, incoming = draft(), draft()
        info = {FromPlayer=0, ToPlayer=6}
        sent, closes, clears, negatives = {}, 0, 0, 0
        DiplomacyManager = {
            GetKeyName = function(key) return key end,
            FindOpenSessionID = function() return sid end,
            GetSessionInfo = function() return info end,
            RequestSession = function()
                assert(outgoing:GetItemCount() == 0, "would auto-INSPECT the draft")
                sid = 6
                if statement and not delayOpen then reply(0) end
            end,
            CloseSession = function(id)
                assert(id==sid); closes=closes+1
                if not delayClose then sid=nil; if closed then closed(id) end end
            end,
            AddResponse = function() negatives = negatives+1 end,
        }
        DealManager = {
            HasPendingDeal = function(owner) return owner == 6 and theirPending or ourPending end,
            AreWorkingDealsEqual = function() return equal end,
            ClearWorkingDeal = function(direction)
                assert(direction == 1)
                outgoing = draft()
                clears = clears + 1
            end,
            GetWorkingDeal = function(direction)
                return direction == 0 and incoming or outgoing
            end,
            SendWorkingDeal = function(action)
                sent[#sent+1] = action
                if action == 6 and not stale then
                    incoming = outgoing
                    incoming:AddItemOfType(99290615, 0):SetAmount(4)
                    local gpt = incoming:AddItemOfType(99290615, 0)
                    gpt:SetAmount(1)
                    gpt:SetDuration(30)
                end
                if onSend then onSend() end
                if action == 6 and statement and not delayReply then reply(6) end
            end,
        }
    """)

    def run(script):
        lines.clear()
        lua.execute(script)
        assert lines.pop() == lq.SENTINEL
        return lines.copy()

    return lua, run


def test_preview_then_submission_does_not_accept_cached_terms_or_force_close(game):
    lua, run = game
    conn = AsyncMock()
    conn.execute_write.side_effect = run
    state = GameState(conn)
    quote = asyncio.run(state.test_trade(6, [BORDER], [BORDER]))
    assert "4 gold, 1 gold/turn (30 turns)" in quote
    # Old quote still present after submitting. No current offer or open
    # session, reverse pending flag only, neither border grant active.
    lua.execute("onSend = function() sid=nil; theirPending=true end")
    result = asyncio.run(state.propose_trade(6, OFFER, [BORDER]))
    assert "pending" in result and "ACCEPTED" not in result
    assert "by us: false, by them: false" in result
    inbox = run(lq.build_pending_deals_query())
    assert not lq.parse_pending_deals_response(inbox)
    (waiting,) = lq.parse_pending_deals_response(inbox, include_waiting=True)
    assert waiting.awaiting_reply and waiting.other_player_id == 6
    text = narrate.narrate_pending_deals([waiting])
    assert "PENDING" in text and "respond_to_trade" not in text
    assert run(lq.build_respond_to_deal(6, True))[0].startswith("ERR:NO_DEAL")
    assert lua.eval("table.concat(sent, ',')") == "6,4"
    assert lua.globals().closes == 1  # only our completed preview
    assert lua.globals().negatives == 0
    assert conn.execute_write.await_count == 7


def test_delayed_quote_waits_for_both_matching_events_and_verified_close(game):
    lua, run = game
    lua.execute("delayOpen=true; delayReply=true; delayClose=true")
    poll = lq.build_trade_preview_poll("a")
    assert run(lq.build_test_trade(6, OFFER, [BORDER], token="a")) == [
        "PREVIEW|OPENING"
    ]
    assert run(poll) == ["PREVIEW|OPENING"]
    assert lua.eval("#sent + outgoing:GetItemCount()") == 0
    lua.execute("reply(0,6,'MAKE_DEAL','NONE',4)")  # unrelated leader
    assert run(poll) == ["PREVIEW|OPENING"]
    lua.execute("reply(0)")
    assert run(poll) == ["PREVIEW|PRICING"]
    # The draft changed synchronously but the AI response hasn't arrived.
    assert run(poll) == ["PREVIEW|PRICING"]
    lua.execute("theirPending=true; reply(6)")
    assert run(poll) == ["PREVIEW|WAITING"]
    assert lua.globals().closes == 0
    lua.execute("theirPending=false")
    assert run(poll) == ["PREVIEW|CLOSING"]
    assert run(poll) == ["PREVIEW|CLOSING"]
    lua.execute("closed(sid); sid=nil")
    assert run(poll) == ["PREVIEW|VERIFYING"]
    assert "PREVIEW_DONE" in run(poll)
    assert lua.eval("statement==nil and closed==nil and __civmcp_quote==nil")
    assert lua.eval("#sent==1 and sent[1]==6 and closes==1 and negatives==0")


def test_turn_57_reverse_session_after_close_never_authorizes_a_send(game):
    lua, run = game
    poll = lq.build_trade_preview_poll("tea")
    run(lq.build_test_trade(6, OFFER, [BORDER], token="tea"))
    assert run(poll) == ["PREVIEW|PRICING"]
    assert run(poll) == ["PREVIEW|CLOSING"]
    assert run(poll) == ["PREVIEW|VERIFYING"]
    lua.execute("sid=8; info={FromPlayer=6,ToPlayer=0}; theirPending=true")
    assert run(poll)[0].startswith("ERR:ACTIVE_SESSION")
    assert run(lq.build_propose_trade(6, OFFER, [BORDER]))[0].startswith(
        "ERR:ACTIVE_SESSION"
    )
    assert lua.eval("sid==8 and closes==1 and negatives==0 and #sent==1 and sent[1]==6")
    assert lua.eval("statement==nil and closed==nil")


def test_equalize_event_before_updated_terms_reads_only_later_draft(game):
    lua, run = game
    lua.execute("stale=true; incoming:AddItemOfType(99290615,6):SetAmount(145)")
    run(lq.build_test_trade(6, OFFER, [BORDER]))
    poll = lq.build_trade_preview_poll("")
    assert run(poll) == ["PREVIEW|PRICING"]
    lua.execute("""
        incoming=draft()
        incoming:AddItemOfType(99290615,6):SetAmount(128)
        local gpt = incoming:AddItemOfType(99290615,6)
        gpt:SetAmount(3)
        gpt:SetDuration(30)
    """)
    assert run(poll) == ["PREVIEW|CLOSING"]
    assert run(poll) == ["PREVIEW|VERIFYING"]
    quote = lq.parse_test_trade_response(run(poll))
    assert [(item.amount, item.duration) for item in quote.counter] == [
        (128, 0),
        (3, 30),
    ]
    assert lua.eval("closes==1 and negatives==0 and #sent==1 and sent[1]==6")


@pytest.mark.parametrize(
    "change",
    [
        "reply(6,7)",
        "reply(6,6,'DIPLOMATIC_DELEGATION')",
        "reply(4)",  # PROPOSED, not our EQUALIZE response
        "closed(6); sid=6; reply(6)",  # ID reused
        "Game.GetCurrentGameTurn=function() return 58 end",
        "visible=true; acceptVisible=true; reply(6)",
    ],
)
def test_changed_preview_never_answers_or_closes_another_negotiation(game, change):
    lua, run = game
    lua.execute("delayReply=true")
    run(lq.build_test_trade(6, OFFER, [BORDER]))
    poll = lq.build_trade_preview_poll("")
    assert run(poll) == ["PREVIEW|PRICING"]
    lua.execute(change)
    assert run(poll)[0].startswith("ERR:ACTIVE_SESSION")
    assert lua.eval("closes+negatives==0 and #sent==1 and sent[1]==6")


def test_preview_timeout_detaches_without_sending_again_or_closing(game, monkeypatch):
    lua, run = game
    lua.execute("delayReply=true")
    conn = AsyncMock()
    conn.execute_write.side_effect = run
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    message = asyncio.run(GameState(conn).test_trade(6, OFFER, [BORDER]))
    assert message.startswith("PENDING|")
    assert "mode='send'" not in message
    assert lua.eval("statement==nil and closed==nil and __civmcp_quote==nil")
    assert lua.eval("closes+negatives==0 and #sent==1 and sent[1]==6")


def test_other_poll_token_cannot_send_or_cancel_preview(game):
    lua, run = game
    run(lq.build_test_trade(6, OFFER, [BORDER], token="correct"))
    for cancel in (False, True):
        assert run(lq.build_trade_preview_poll("other", cancel=cancel))[0].startswith(
            "ERR:PREVIEW_CHANGED"
        )
    assert lua.eval("#sent + closes + negatives") == 0
    assert run(lq.build_trade_preview_poll("correct", cancel=True)) == [
        "PREVIEW_CANCELLED"
    ]


def test_hidden_panels_ignore_cached_text_and_never_suggest_answering(game):
    lua, run = game
    lua.execute("""
        sid=6; theirPending=true
        ContextPtr.LookUpControl = function(_, path)
            return {IsHidden=function() return true end, GetText=function() return "old delegation" end}
        end
    """)
    sessions = lq.parse_diplomacy_sessions(run(lq.build_diplomacy_session_query()))
    assert sessions[0].panels_hidden and not sessions[0].dialogue_text
    text = narrate.narrate_diplomacy_sessions(sessions)
    assert (
        "Background session" in text
        and "end_turn" in text
        and "respond_to_" not in text
    )


def test_mid_turn_64_waiting_trade_does_not_get_accepted_or_reissued(game):
    lua, run = game
    lua.execute("sid=nil; theirPending=true")
    conn = AsyncMock()
    conn.execute_write.side_effect = run
    state = GameState(conn)
    state._pending_end_turn = True
    state._pending_end_turn_from = 64
    message, turn = asyncio.run(_check_mid_turn_diplomacy(state, 64))
    assert turn is None and state._pending_end_turn
    # The reverse pending flag alone must not masquerade as a decision.
    assert message is None
    waiting = asyncio.run(state.get_pending_deals(include_waiting=True, review=True))
    assert len(waiting) == 1 and waiting[0].awaiting_reply
    assert "PENDING" in narrate.narrate_pending_deals(waiting)
    assert "respond_to_trade" not in narrate.narrate_pending_deals(waiting)
    assert lua.eval("#sent + closes + clears + negatives") == 0


@pytest.mark.parametrize("builder", [lq.build_test_trade, lq.build_propose_trade])
@pytest.mark.parametrize("busy", ["sid=6", "ourPending=true", "theirPending=true"])
def test_existing_exchange_is_untouched(game, builder, busy):
    lua, run = game
    lua.execute(busy)
    assert run(builder(6, OFFER, [BORDER]))[0].startswith("ERR:")
    assert lua.eval("#sent + closes + clears + negatives") == 0


def test_preview_cannot_close_a_followup_session(game):
    lua, run = game
    lua.execute("onSend = function() sid=7; info={FromPlayer=6,ToPlayer=0} end")
    assert run(lq.build_test_trade(6, [BORDER], [BORDER])) == ["PREVIEW|OPENING"]
    run(lq.build_trade_preview_poll(""))
    assert run(lq.build_trade_preview_poll(""))[0].startswith("ERR:")
    assert lua.globals().sid == 7
    assert lua.globals().closes == 0


@pytest.mark.parametrize("builder", [lq.build_propose_trade, lq.build_test_trade])
def test_no_negotiation_yet_cannot_submit_a_deal(game, builder):
    lua, run = game
    lua.execute("DiplomacyManager.RequestSession = function() sid=-1 end")
    if builder is lq.build_test_trade:
        assert run(builder(6, OFFER, [BORDER])) == ["PREVIEW|OPENING"]
        assert run(lq.build_trade_preview_poll("")) == ["PREVIEW|OPENING"]
    else:
        assert run(builder(6, OFFER, [BORDER]))[0].startswith("ERR:TRADE_PENDING")
    assert lua.eval("#sent + closes + negatives") == 0


def test_reused_session_id_cannot_close_visible_leader_dialogue(game):
    lua, run = game
    lua.execute("""
        onSend = function()
            ContextPtr.LookUpControl = function(_, path)
                if path:find("DiplomacyActionView") then
                    return {IsHidden = function() return false end}
                end
            end
        end
    """)
    run(lq.build_test_trade(6, [BORDER], [BORDER]))
    run(lq.build_trade_preview_poll(""))
    assert run(lq.build_trade_preview_poll(""))[0].startswith("ERR:ACTIVE_SESSION")
    assert lua.globals().sid == 6 and lua.globals().closes == 0


def test_stale_preview_is_not_narrated_as_an_acceptable_offer(game):
    lua, run = game
    lua.execute("stale=true; incoming:AddItemOfType(99290615,0):SetAmount(4)")
    conn = AsyncMock()
    conn.execute_write.side_effect = run
    result = asyncio.run(GameState(conn).test_trade(6, OFFER, [BORDER]))
    assert result.startswith("Error: PREVIEW_UNCONFIRMED")
    assert lua.eval("table.concat(sent, ',')") == "6"


def test_current_counter_in_our_session_requires_explicit_response(game):
    lua, run = game
    run(lq.build_propose_trade(6, OFFER, [BORDER]))
    lua.execute("""
        visible=true
        theirPending=true
        incoming:AddItemOfType(-1950382900, 0):SetSubType(-242352742)
        incoming:AddItemOfType(-1950382900, 6):SetSubType(-242352742)
    """)
    assert run(lq.build_trade_status_query(6))[0] == "TRADE|SESSION"
    lua.execute("equal=true; acceptVisible=true")
    assert run(lq.build_trade_status_query(6))[0] == "TRADE|OFFER"
    (deal,) = lq.parse_pending_deals_response(run(lq.build_pending_deals_query()))
    assert deal.items_from_them[0].name == deal.items_from_us[0].name == "Open Borders"
    for change in ["disabled=true", "equal=false", "ourPending=true", "visible=false"]:
        lua.execute(
            "disabled=false; equal=true; ourPending=false; visible=true; " + change
        )
        assert run(lq.build_respond_to_deal(6, True))[0].startswith("ERR:NO_DEAL")
    lua.execute("visible=true")
    assert run(lq.build_respond_to_deal(6, True)) == ["OK:DEAL_ACCEPTED|法国"]
    assert lua.eval("table.concat(sent, ',')") == "4,1"
    assert lua.eval("closes + negatives") == 0


def test_lost_acknowledgement_does_not_resubmit_or_claim_success():
    conn = AsyncMock()
    conn.execute_write.return_value = []
    state = GameState(conn)
    assert asyncio.run(state.propose_trade(6, OFFER, [BORDER])).startswith("PENDING|")
    assert asyncio.run(state.respond_to_deal(6, True)).startswith("PENDING|")
    assert conn.execute_write.await_count == 1  # no reviewed offer to answer


@pytest.mark.parametrize("bound", [False, True])
def test_preview_returns_terms_using_the_poll_requests_own_frame(
    game, monkeypatch, bound
):
    """A Lua function held between requests cannot retain the original output tag."""
    from test_tuner_frames import setup_wire

    async def simulate():
        vm, _ = game
        conn, tuner = setup_wire(monkeypatch, bound)
        tuner.lua = vm
        vm.globals().print = tuner.output
        vm.execute("""
            PlayerConfigurations[0]={GetCivilizationTypeName=function() return "CIVILIZATION_TEST" end}
            GameConfiguration={GetValue=function() return 10 end}
            MapConfiguration={GetValue=function() return -11 end}
        """)
        try:
            result = await GameState(conn).test_trade(6, [BORDER], [BORDER])
            assert "4 gold, 1 gold/turn (30 turns)" in result, result
            assert vm.eval("#sent == 1 and closes == 1 and negatives == 0")
        finally:
            await conn.disconnect()

    asyncio.run(simulate())


@pytest.mark.parametrize("mode", ["test", "send"])
@pytest.mark.parametrize("change", ["amount", "duration", "owner"])
def test_reject_silent_deal_coercion_even_when_count_matches(game, mode, change):
    lua, run = game
    lua.execute("""
        local original=draft
        function draft()
            local d=original()
            local add=d.AddItemOfType
            function d:AddItemOfType(kind,who)
                local row=add(self,kind,who)
                if changed=="amount" then row.GetAmount=function() return 333 end end
                if changed=="duration" then row.GetDuration=function() return 60 end end
                if changed=="owner" then row.GetFromPlayerID=function() return 6 end end
                return row
            end
            return d
        end
    """)
    lua.globals().changed = change
    if mode == "test":
        result = run(lq.build_test_trade(6, OFFER, [], token="safe"))
        for _ in range(4):
            if not result[0].startswith("PREVIEW|"):
                break
            result = run(lq.build_trade_preview_poll("safe"))
    else:
        result = run(lq.build_propose_trade(6, OFFER, []))
    assert result[0].startswith("ERR:INCOMPLETE_TRADE")
    assert lua.eval("#sent==0")


@pytest.mark.parametrize(
    "case", ["invalid_resource", "missing_target", "no_war", "ambiguous", "unique"]
)
def test_joint_war_only_for_exact_target_and_native_legal_type(game, case):
    lua, run = game
    lua.execute("""
        GameInfo={Resources={}}
        Players[3]=Players[6]
        DealAgreementTypes.JOINT_WAR=45
        options={{ForType=3,Parameters={WarType=12}},{ForType=2,Parameters={WarType=11}}}
        function DealManager.GetPossibleDealItems(from,to,kind,sub,deal)
            assert(from==0 and to==6 and kind==DealItemTypes.AGREEMENTS)
            if deal==nil then return {{SubType=45,Duration=0}} end
            assert(sub==45 and deal==outgoing)
            return options
        end
        local original=draft
        function draft()
            local d=original()
            local add=d.AddItemOfType
            function d:AddItemOfType(kind,who)
                local row=add(self,kind,who)
                function row:SetValueType(v) self.v=v end
                function row:GetValueType() return self.v end
                function row:SetParameterValue(k,v) self[k]=v end
                function row:GetParameterValue(k) return self[k] end
                return row
            end
            return d
        end
    """)
    item = {"type": "AGREEMENT", "subtype": "JOINT_WAR", "target": 3}
    if case == "invalid_resource":
        item = {"type": "RESOURCE", "name": "RESOURCE_FAKE"}
    elif case == "missing_target":
        item["target"] = 5
    elif case == "no_war":
        lua.execute("options[1].Parameters={}")
    elif case == "ambiguous":
        lua.execute("options[2].ForType=3")
    result = run(lq.build_propose_trade(6, [item], []))
    if case != "unique":
        assert result[0].startswith("ERR:")
        assert lua.eval("sid==nil and clears==0 and #sent==0")
    else:
        assert result[0].startswith("OK:PROPOSED")
        assert lua.eval("outgoing:GetItemCount()==1 and #sent==1")
        assert lua.eval(
            'outgoing:Items()():GetValueType()==3 and outgoing:Items()():GetParameterValue("WarType")==12'
        )
