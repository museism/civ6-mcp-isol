"""Resolve live diplomacy controls without mixing short and nested UI paths."""

import pytest

from civ_mcp.lua import diplomacy as diplo

lua51 = pytest.importorskip("lupa.lua51")


@pytest.fixture(params=["direct", "nested"])
def panels(request):
    vm = lua51.LuaRuntime()
    lines = []
    vm.globals().print = lines.append
    vm.globals().current = request.param
    vm.execute("""
        sid, replies, closes, deals = 7, 0, 0, 0
        Game = {GetLocalPlayer=function() return 0 end, GetCurrentGameTurn=function() return 25 end}
        GameInfo = {DiplomacySelections=function() return ipairs({}) end}
        Players = {
            [0]={GetDiplomacy=function() return {
                IsAtWarWith=function() return false end, HasMet=function() return true end
            } end},
            [6]={IsAlive=function() return true end, IsMajor=function() return true end},
        }
        PlayerConfigurations = {[6]={
            GetLeaderName=function() return "领袖" end,
            GetCivilizationShortDescription=function() return "刚果" end,
        }}
        Locale = {Lookup=function(key, leader)
            if leader then return leader.."说" end
            if key=="LOC_DIPLO_CHOICE_EXIT" then return "再见" end
            return key
        end, ToUpper=string.upper}
        local function control(hidden, text)
            return {
                hidden=hidden, text=text,
                IsHidden=function(self) return self.hidden end,
                GetText=function(self) return self.text end,
                IsDisabled=function() return false end
            }
        end
        local function branch(hidden, name)
            local root = control(hidden)
            local label = control(false, hidden and "再见" or "接受代表团")
            label.GetID=function() return "SelectionText" end
            local button=control(false)
            button.GetChildren=function() return {label} end
            local stack=control(false)
            stack.GetChildren=function() return {button} end
            root.ConversationContainer=control(false)
            root.ConversationSelectionStack=stack
            root.LeaderResponseText=control(false, name.." speech")
            root.LeaderReasonText=control(false, name.." reason")
            root.LeaderResponseName=control(false, "领袖说")
            root.LeaderDialog=control(false, name.." offer")
            root.OtherPlayerBubbleName=control(false, "领袖说")
            root.AcceptDeal=control(false)
            return root
        end
        active = branch(false, "live")
        old = branch(true, "stale")
        trade = branch(false, "live")
        staleTrade = branch(true, "stale")
        trade.hidden=true
        alternate = current=="direct" and "nested" or "direct"
        trees = {
            [current]={DiplomacyActionView=active, DiplomacyDealView=trade},
            [alternate]={DiplomacyActionView=old, DiplomacyDealView=staleTrade}
        }
        ContextPtr={LookUpControl=function(_, path)
            local key = path:find("^/InGame/Diplomacy/") and "nested" or "direct"
            local name, child=path:match("(Diplomacy%w+View)/?(%w*)$")
            local root=trees[key][name]
            if not root or child=="" then return root end
            return root[child]
        end}
        Events = {
            DiplomacyStatement={Add=function(fn) statement=fn end, Remove=function() end},
            DiplomacySessionClosed={Add=function() end, Remove=function() end},
        }
        DiplomacyManager={
            FindOpenSessionID=function() return sid end,
            GetSessionInfo=function() return {FromPlayer=0, ToPlayer=6} end,
            GetKeyName=function(s) return s end,
            AddResponse=function() replies=replies+1 end,
            CloseSession=function() closes=closes+1 end,
            RequestSession=function()
                sid=7
                statement(6,0,{SessionID=7, StatementType="MAKE_DEAL",
                    StatementSubType="NONE", RespondingToDealAction=0})
            end
        }
        DealProposalAction={ACCEPTED=1, REJECTED=2}
        DealItemTypes={GOLD=1}
        DealDirection={INCOMING=0, OUTGOING=1}
        local gold={
            GetFromPlayerID=function() return 6 end, GetType=function() return 1 end,
            GetAmount=function() return 3 end, GetDuration=function() return 0 end,
            GetSubType=function() return 0 end, GetValueType=function() return 0 end
        }
        local offer={
            GetItemCount=function() return 1 end,
            IsValid=function() return true end,
            Items=function()
                local sent=false
                return function() if not sent then sent=true; return gold end end
            end
        }
        DealManager={
            HasPendingDeal=function() return false end,
            AreWorkingDealsEqual=function() return true end,
            GetWorkingDeal=function() return offer end,
            ClearWorkingDeal=function() end,
            SendWorkingDeal=function() deals=deals+1 end
        }
    """)

    def run(code):
        lines.clear()
        vm.execute(code)
        assert lines.pop() == diplo.SENTINEL
        return lines.copy()

    return vm, run


@pytest.mark.parametrize(
    "setup", ["", "trees[alternate]={}", "trees[alternate]=trees[current]"]
)
def test_live_conversation_overrides_hidden_goodbye(panels, setup):
    vm, run = panels
    vm.execute(setup)
    (session,) = diplo.parse_diplomacy_sessions(
        run(diplo.build_diplomacy_session_query())
    )
    assert (
        session.dialogue_text == "live speech" and session.reason_text == "live reason"
    )
    assert session.buttons == "接受代表团"
    assert "VISIBLE|true" in run(diplo.build_diplomacy_choices_query(6))
    assert run(diplo.build_diplomacy_respond(6, "EXIT", 7))[0].startswith(
        "ERR:CHOICES_PENDING"
    )
    assert vm.eval("closes+replies+deals==0")


@pytest.mark.parametrize(
    "setup",
    [
        "active.ConversationSelectionStack=nil",
        "active.ConversationContainer.hidden=true",
        "active.LeaderResponseName.text='其他人说'",
        "old.hidden=false",
        "trade.hidden=false",
    ],
)
def test_hidden_or_ambiguous_choices_do_not_allow_a_response(panels, setup):
    vm, run = panels
    vm.execute(setup)
    (session,) = diplo.parse_diplomacy_sessions(
        run(diplo.build_diplomacy_session_query())
    )
    assert not session.buttons
    for answer in ("EXIT", "POSITIVE"):
        assert run(diplo.build_diplomacy_respond(6, answer, 7))[0].startswith("ERR:")
    assert vm.eval("closes+replies+deals==0")


def test_all_hidden_roots_drop_recycled_speech(panels):
    vm, run = panels
    vm.execute("active.hidden=true")
    (session,) = diplo.parse_diplomacy_sessions(
        run(diplo.build_diplomacy_session_query())
    )
    assert session.panels_hidden and not session.buttons
    assert not session.dialogue_text and not session.reason_text
    assert "VISIBLE|false" in run(diplo.build_diplomacy_choices_query(6))


def test_visible_overview_drops_the_hidden_conversations_text(panels):
    vm, run = panels
    vm.execute("active.ConversationContainer.hidden=true")
    (session,) = diplo.parse_diplomacy_sessions(
        run(diplo.build_diplomacy_session_query())
    )
    assert session.phase == "WAIT" and not session.panels_hidden
    assert not session.dialogue_text and not session.reason_text and not session.buttons
    assert vm.eval("deals+replies+closes==0")


def test_counteroffer_uses_only_the_visible_leader_and_accept_button(panels):
    vm, run = panels
    vm.execute("trade.hidden=false")
    (session,) = diplo.parse_diplomacy_sessions(
        run(diplo.build_diplomacy_session_query())
    )
    assert session.dialogue_text == "live offer" and session.deal_summary
    assert "TRADE|OFFER" in run(diplo.build_trade_status_query(6))
    assert diplo.parse_pending_deals_response(run(diplo.build_pending_deals_query()))
    assert run(diplo.build_respond_to_deal(6, True)) == ["OK:DEAL_ACCEPTED|刚果"]
    assert vm.eval("deals==1 and replies+closes==0")


@pytest.mark.parametrize(
    "setup",
    [
        "trade.OtherPlayerBubbleName=nil",
        "trade.OtherPlayerBubbleName.text='其他人说'",
        "trade.AcceptDeal=nil",
        "trade.AcceptDeal.hidden=true",
        "staleTrade.hidden=false",
    ],
)
def test_hidden_accept_button_cannot_authorize_counteroffer(panels, setup):
    vm, run = panels
    vm.execute("trade.hidden=false; " + setup)
    assert not diplo.parse_pending_deals_response(
        run(diplo.build_pending_deals_query())
    )
    assert "TRADE|SESSION" in run(diplo.build_trade_status_query(6))
    assert run(diplo.build_respond_to_deal(6, True))[0].startswith("ERR:NO_DEAL")
    assert vm.eval("deals+replies+closes==0")


@pytest.mark.parametrize("setup", ["", "active.hidden=true; trade.hidden=false"])
def test_preview_rechecks_live_subtree_before_pricing(panels, setup):
    vm, run = panels
    vm.execute("sid=-1")
    assert run(diplo.build_test_trade(6, [], [], token="test")) == ["PREVIEW|OPENING"]
    vm.execute(setup)
    assert run(diplo.build_trade_preview_poll("test"))[0].startswith(
        "ERR:ACTIVE_SESSION"
    )
    assert vm.eval("deals+replies+closes==0")
