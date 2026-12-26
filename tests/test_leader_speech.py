"""Only the exact visible voiceover may transition to its conversation."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from lupa import lua51

from civ_mcp import lua as lq
from civ_mcp.leader_speech import inspect_leader
from civ_mcp.turn_recovery import _leader


@pytest.fixture()
def leader(monkeypatch):
    vm = lua51.LuaRuntime()
    vm.execute("""
        turn,me,other,sid=209,0,7,7
        shown=true
        fades,orders=0,0
        ms_ActiveSessionID,ms_LocalPlayerID,m_LiteMode=sid,me,false
        GetSelectedPlayerID=function()return other end
        Game={GetCurrentGameTurn=function()return turn end,GetLocalPlayer=function()return me end}
        m_PopupDialog={IsOpen=function()return modal or false end}
        local function blocked()orders=orders+1 end
        local function hidden(b)return {IsHidden=function()return b end} end
        ContextPtr={GetID=function()return "DiplomacyActionView" end,
            IsHidden=function()return not shown end,LookUpControl=function(_,path)
                if path==overlay then return hidden(false) end
                if path=="/InGame/DiplomacyDealView" then return hidden(true) end
            end}
        Controls={ConversationContainer=hidden(true),OverviewContainer=hidden(true),VoiceoverTextContainer=hidden(false),
            BlackFadeAnim={IsStopped=function()return not fading end},FadeTimerAnim={IsStopped=function()return true end},
            ConversationSelectionStack={IsHidden=function()return false end,GetChildren=function()return {} end}}
        DiplomacyManager={FindOpenSessionID=function()return sid end,IsSessionIDOpen=function()return true end,
            HasQueuedSession=function()return queued or false end,
            GetSessionInfo=function()return {FromPlayer=7,ToPlayer=0} end,
            CloseSession=blocked,AddResponse=blocked}
        DealManager={HasPendingDeal=function()return offer or false end}
        function StartFadeOut()fades=fades+1;fading=true end
    """)

    def call(index, script, **kwargs):
        assert index == 6 and not kwargs.get("retry_on_disconnect")
        out = []
        vm.globals().print = out.append
        vm.execute(script)
        assert out.pop() == lq.SENTINEL
        return out

    session = lq.DiplomacySession(7, 7, "奥斯曼", "苏莱曼", [], phase="WAIT")
    conn = SimpleNamespace(
        lua_states={6: "DiplomacyActionView"},
        execute_in_state=AsyncMock(side_effect=call),
    )
    gs = SimpleNamespace(
        conn=conn,
        get_diplomacy_sessions=AsyncMock(return_value=[session]),
        get_core_turn=AsyncMock(return_value=209),
    )
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    yield vm, gs, session
    assert vm.globals().orders == 0


def test_real_speech_read_and_guarded_fade_are_distinct(leader):
    vm, gs, session = leader
    assert asyncio.run(inspect_leader(gs.conn, session)) == ("SPEECH", 209)
    assert vm.globals().fades == 0
    report, _ = asyncio.run(_leader(gs, 209, "DiplomacyActionView"))
    assert "SPEECH_END_REQUESTED" in report
    assert vm.globals().fades == 1
    assert asyncio.run(inspect_leader(gs.conn, session))[0] == "FADING"


@pytest.mark.parametrize(
    "change",
    [
        "turn=210",
        "sid=8",
        "other=3",
        "me=2",
        "ms_ActiveSessionID=nil",
        "modal=true",
        "shown=false",
        "fading=true",
        "offer=true",
        "queued=true",
        'overlay="/InGame/WorldCongressPopup"',
        'overlay="/InGame/DiplomacyDealView"',
        "Controls.ConversationContainer.IsHidden=function()return false end",
        "Controls.VoiceoverTextContainer.IsHidden=function()return true end",
        "Controls.FadeTimerAnim=nil",
        "StartFadeOut=nil",
    ],
)
def test_speech_rechecked_at_the_exact_transition(leader, change):
    vm, gs, _ = leader

    async def switch():
        vm.execute(change)
        return 209

    gs.get_core_turn = switch
    result, _ = asyncio.run(_leader(gs, 209, "DiplomacyActionView"))
    assert result.startswith("DIPLOMACY_VIEW_CHANGED")
    assert vm.globals().fades == 0
