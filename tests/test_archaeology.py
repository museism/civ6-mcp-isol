"""An archaeologist cannot choose an artifact owner implicitly."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from lupa import lua51
from test_player_orders import world  # noqa: F401

from civ_mcp import archaeology
from civ_mcp.orders import OrderPaused, authorize_order, guard_order


@pytest.fixture()
def dig(monkeypatch):
    vm = lua51.LuaRuntime()
    vm.execute("""
        turn,me,kind,actor,other,uid,idx=218,0,3,0,7,65539,11
        active,shown=true,false
        orders,excavations=0,0
        local function fixed(n)return function()return n end end
        GameInfo={Units={[1]={UnitType="UNIT_ARCHAEOLOGIST"}},UnitOperations={UNITOPERATION_EXCAVATE={Hash=19}},Eras={[2]={Name="古典时代"}}}
        Locale={Lookup=fixed(nil)}
        function Locale.Lookup(t)return t end
        Game={GetLocalPlayer=function()return me end,GetCurrentGameTurn=function()return turn end,
            GetArtifactByIndex=function(i)
                assert(i==idx)
                return {Type=kind,ActingPlayerID=actor,TargetPlayerID=other,ActingPlayerEra=2}
            end}
        unit={GetID=function()return uid end, GetType=fixed(1),GetOwner=fixed(0),
            GetArchaeology=function()return {GetArtifactIndex=function()return idx end}end}
        Players={[0]={GetUnits=function()return {GetNextExtractingArchaeologist=function()
            if active then return unit end end}end}}
        PlayerConfigurations={[0]={GetPlayerName=fixed("巴比伦")},[7]={GetPlayerName=fixed("奥斯曼")}}
        UnitManager={GetUnit=fixed(unit),CanStartOperation=function()return not active and not blocked end,
            RequestOperation=function(u,h)assert(u==unit and h==19);excavations=excavations+1;active=true end}
        PlayerOperations={PARAM_PLAYER_ONE=9,CHOOSE_ARTIFACT_PLAYER=4}
        UI={HasSentTurnComplete=fixed(false),RequestPlayerOperation=function(p,op,params)
            assert(not shown and p==me and op==4)
            picked=params[9];orders=orders+1;active=false
        end}
        ContextPtr={GetID=fixed("ChooseArtifact"),IsHidden=function()return not shown end,
            LookUpControl=function(self,path)
                if path=="/InGame/FakePopups/ChooseArtifact" then return self end
            end}
        g_ActingPlayerID=0; g_TargetPlayerID=7
        Controls={Button1={IsHidden=fixed(false),IsDisabled=fixed(false)},
                  Button2={IsHidden=function()return single or false end,IsDisabled=function()return disabled or false end}}
        function OnButton1() picked=actor;orders=orders+1;shown=false;active=false end
        function OnButton2() picked=other;orders=orders+1;shown=false;active=false end
    """)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())

    def run(code):
        out = []
        vm.globals().print = out.append
        vm.execute(code)
        assert out.pop() == "---END---"
        return out

    def in_state(i, code, **kw):
        assert i == 7 and kw["retry_on_disconnect"] is False
        return run(code)

    conn = SimpleNamespace(
        lua_states={7: "ChooseArtifact"},
        execute_write=AsyncMock(side_effect=run),
        execute_in_state=AsyncMock(side_effect=in_state),
    )
    conn.review = archaeology.ArtifactReview()
    return vm, conn


@pytest.mark.parametrize("show", [False, True])
def test_excavation_and_choice_are_separate(dig, show):
    vm, conn = dig
    vm.execute("active=false")
    msg = asyncio.run(archaeology.excavate(conn, 65539, conn.review))
    assert msg.startswith("ARTIFACT_CHOICE") and "巴比伦" in msg and "奥斯曼" in msg
    assert vm.eval("excavations==1 and orders==0")
    vm.globals().shown = show
    ticket = "218:0:65539:11:3:0:7:2"
    assert ticket in msg
    assert "CHOICE_CLEARED" in asyncio.run(
        archaeology.choose(conn, 65539, ticket, conn.review)
    )
    assert "CHANGED" in asyncio.run(
        archaeology.choose(conn, 65539, ticket, conn.review)
    )
    assert vm.eval("orders==1 and picked==7")


@pytest.mark.parametrize(
    "change",
    [
        "other=0",
        "actor=7",
        "turn=219",
        "idx=14",
        "uid=3",
        "disabled=true",
        "g_TargetPlayerID=1",
        "shown=true;kind=1",
        "active=false",
        "single=true",
    ],
)
def test_stale_or_unavailable_choice_never_falls_back(dig, change):
    vm, conn = dig
    ticket = "218:0:65539:11:3:0:7:2"
    assert ticket in asyncio.run(archaeology.read_choice(conn, conn.review))
    vm.execute("shown=true;" + change)
    assert "CHANGED" in asyncio.run(
        archaeology.choose(conn, 65539, ticket, conn.review)
    )
    assert vm.eval("orders==0 and excavations==0")


@pytest.mark.parametrize("kind", [1, 2, 5])
def test_single_option_requires_explicit_acknowledgement(dig, kind):
    vm, conn = dig
    vm.execute(f"shown=true;single=true;kind={kind}")
    msg = asyncio.run(archaeology.read_choice(conn, conn.review))
    assert msg.count("artifact_choice=") == 1
    ticket = msg.split("artifact_choice=")[-1]
    assert "CHANGED" in asyncio.run(
        archaeology.choose(conn, 65539, ticket[:-1] + "2", conn.review)
    )
    assert vm.globals().orders == 0
    assert "CLEARED" in asyncio.run(
        archaeology.choose(conn, 65539, ticket, conn.review)
    )
    assert vm.eval("orders==1 and picked==0")


def test_artifact_panel_blocks_every_other_order(world):  # noqa: F811
    vm, gs, execute = world
    vm.execute('panel="/InGame/FakePopups/ChooseArtifact"')
    with pytest.raises(OrderPaused, match="ARTIFACT_CHOICE"):
        asyncio.run(authorize_order(gs))
    pinned = asyncio.run(authorize_order(gs, choosing_artifact=True))
    vm.execute('panel="/InGame/Diplomacy/DiplomacyDealView"')
    assert execute(guard_order(pinned, "commands=commands+1", ingame=True)) == [
        "CIV6_ORDER_PANEL"
    ]
    assert vm.globals().commands == 0


def test_artifact_needs_a_review_and_never_replays_a_missing_reply(dig):
    vm, conn = dig
    ticket = "218:0:65539:11:3:0:7:2"
    assert "CHANGED" in asyncio.run(
        archaeology.choose(conn, 65539, ticket, conn.review)
    )
    assert ticket in asyncio.run(archaeology.read_choice(conn, conn.review))
    vm.execute("UI.RequestPlayerOperation=function()orders=orders+1 end")
    assert "UNCONFIRMED" in asyncio.run(
        archaeology.choose(conn, 65539, ticket, conn.review)
    )
    assert "UNCONFIRMED" in asyncio.run(archaeology.read_choice(conn, conn.review))
    assert "CHANGED" in asyncio.run(
        archaeology.choose(conn, 65539, ticket, conn.review)
    )
    assert vm.globals().orders == 1
