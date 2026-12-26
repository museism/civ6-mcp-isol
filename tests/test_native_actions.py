"""Execute and verify delayed native commands in one isolated Lua 5.1 game."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from civ_mcp import lua as lq
from civ_mcp.end_turn import _resolve_local_blockers
from civ_mcp.game_state import GameState
from civ_mcp.readback import check_charge

lua51 = pytest.importorskip("lupa.lua51")


@pytest.fixture
def match(monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    vm = lua51.LuaRuntime()
    lines = []
    vm.globals().print = lines.append
    vm.execute("""
        requests, reads, gold, faith = 0, 0, 500, 250
        improvement, route, feature, pillaged, owner = -1, -1, -1, false, 0
        pendingId = 65539
        Game={GetLocalPlayer=function() return 0 end,GetCurrentGameTurn=function() return 40 end}
        Locale={Lookup=function(text) return text end}
        function request(_,kind,params)
            assert(requests==0, "no automatic retries")
            requests=requests+1
            if kind==24 then assert(params[25]==7,"expected native promotion index") end
            if refuse then return false end
        end
        local tile = {
            GetX=function() return 9 end,GetY=function() return 17 end,GetIndex=function() return 91 end,
            GetOwner=function() return owner end, GetImprovementType=function() return improvement end,
            IsImprovementPillaged=function() return pillaged end,GetFeatureType=function() return feature end,
            GetRouteType=function() return route end,
        }
        Map={GetPlot=function(x,y) assert(x==9 and y==17);return tile end,GetUnitsAt=function() return nil end}
        PlayersVisibility={[0]={IsVisible=function() return not hidden end}}
        local experience={
            HasPromotion=function(_,i) return i==7 and promoted or false end,
            GetExperiencePoints=function() return 0 end,GetExperienceForNextLevel=function() return 35 end,
        }
        local unit={
            GetID=function() return successor and 196611 or 131075 end,
            GetX=function() return 9 end, GetY=function() return 17 end,
            GetMovesRemaining=function() return 2 end, GetType=function() return 5 end,
            GetExperience=function() return experience end,
        }
        local roster={FindID=function(_,i) assert(i==3); return unit end,
            Members=function() return ipairs(extra and {unit,unit} or {unit}) end}
        local city={
            GetX=function() return 9 end,GetY=function() return 17 end,GetID=function() return pendingId end,
            GetName=function() return "广州" end, GetPopulation=function() return 4 end,
            GetGold=function() return {GetPurchaseCost=function() return 100 end,GetPlotPurchaseCost=function() return 80 end} end,
            GetBuildings=function() return {HasBuilding=function() return built or false end} end,
        }
        Players={[0]={
            GetUnits=function() return roster end,
            GetTreasury=function() return {GetGoldBalance=function() return gold end} end,
            GetReligion=function() return {GetFaithBalance=function() return faith end} end,
            GetCities=function() return {
                GetNextRebelledCity=function() if rebel and not done then return city end end,
                GetNextCapturedCity=function() if not rebel and not done then return city end end
            } end,
        }}
        UnitCommandTypes={PROMOTE=24,PARAM_PROMOTION_TYPE=25}
        UnitCommandResults={PROMOTIONS=83}
        UnitOperationTypes={PARAM_X=1,PARAM_Y=2,BUILD_IMPROVEMENT=3,PARAM_IMPROVEMENT_TYPE=4,PARAM_FLAGS=71}
        UnitManager={GetUnit=function(_,i) assert(i==3);return unit end,
            CanStartCommand=function(_,id,a,b) assert(id==24 and a and b);return not invalid,{[83]={7}} end,
            RequestCommand=request, RequestOperation=request, CanStartOperation=function() return not invalid end}
        CityCommandTypes={PURCHASE=11,DESTROY=12,PARAM_UNIT_TYPE=40,PARAM_BUILDING_TYPE=41,PARAM_PLOT_PURCHASE=50,PARAM_X=1,PARAM_Y=2,
            PARAM_YIELD_TYPE=51,PARAM_MILITARY_FORMATION_TYPE=52}
        CityDestroyDirectives={KEEP=1,REJECT=2,RAZE=3,LIBERATE_FOUNDER=4,LIBERATE_PREVIOUS_OWNER=5}
        CityCommandResults={PLOTS=2}
        CityManager={GetCity=function(_,i) assert(i==3);return city end,
            GetCommandTargets=function() return {[2]=invalid and {} or {91}} end,
            CanStartCommand=function() return not invalid end, RequestCommand=request}
        MilitaryFormationTypes={STANDARD_MILITARY_FORMATION=0}
        local farm={Index=2,Hash=121,ImprovementType="IMPROVEMENT_FARM"}
        local promo={Index=7,Hash=112,Name="齐射",Description="远程",UnitPromotionType="PROMOTION_VOLLEY"}
        local warrior={Index=5,Hash=103,UnitType="UNIT_WARRIOR"}
        GameInfo={
            Units={UNIT_WARRIOR=warrior,[5]=warrior},
            UnitPromotions={PROMOTION_VOLLEY=promo,[7]=promo,PROMOTION_OTHER={Index=14}},
            Buildings={BUILDING_LIBRARY={Index=2,Hash=90}}, Improvements={IMPROVEMENT_FARM=farm,[2]=farm},
            Routes={[4]={RouteType="ROUTE_RAILROAD"}},Features={[6]={FeatureType="FEATURE_FOREST"}},
            UnitOperations={UNITOPERATION_REPAIR={Hash=20}, UNITOPERATION_REMOVE_FEATURE={Hash=21},
                UNITOPERATION_REMOVE_IMPROVEMENT={Hash=22},UNITOPERATION_BUILD_ROUTE={Hash=23}},
            Yields={YIELD_GOLD={Index=1},YIELD_FAITH={Index=2}},
        }
    """)

    def execute(script):
        lines.clear()
        vm.execute(
            "if requests>0 then reads=reads+1; if reads==2 and change then change() end end"
        )
        vm.execute(script)
        assert lines.pop() == lq.SENTINEL
        return lines.copy()

    gs = GameState(
        SimpleNamespace(
            execute_write=AsyncMock(side_effect=execute),
            execute_read=AsyncMock(side_effect=execute),
        )
    )
    return vm, gs


@pytest.mark.parametrize(
    "kind,change,op,expected",
    [
        (
            "",
            "improvement=2",
            ("improve_tile", "IMPROVEMENT_FARM"),
            "IMPROVED|IMPROVEMENT_FARM",
        ),
        (
            "improvement=2; pillaged=true",
            "pillaged=false",
            ("repair_improvement",),
            "REPAIRED|IMPROVEMENT_FARM",
        ),
        (
            "feature=6",
            "feature=-1",
            ("remove_feature",),
            "FEATURE_REMOVED|FEATURE_FOREST",
        ),
        (
            "improvement=2",
            "improvement=-1",
            ("remove_improvement",),
            "IMPROVEMENT_REMOVED|IMPROVEMENT_FARM",
        ),
        ("", "route=4", ("build_route",), "ROUTE|ROUTE_RAILROAD"),
    ],
)
def test_tile_work_reads_original_plot_after_unit_is_gone(
    match, kind, change, op, expected
):
    vm, gs = match
    vm.execute(kind + "\nfunction change() successor=true; " + change + " end")
    result = asyncio.run(getattr(gs, op[0])(131075, *op[1:]))
    assert result.startswith(expected) and "(9,17)" in result
    assert vm.eval("requests==1 and reads==2")


@pytest.mark.parametrize("setup", ["invalid=true", "pillaged=false", "improvement=-1"])
def test_refused_repair_cannot_be_forced(match, setup):
    vm, gs = match
    vm.execute("improvement=2; pillaged=true; " + setup)
    assert asyncio.run(gs.repair_improvement(131075)).startswith("Error:")
    assert vm.eval("requests==0")


@pytest.mark.parametrize(
    "change", ["hidden=true", "improvement=1", "improvement=2; pillaged=true", ""]
)
def test_no_readback_cannot_claim_completion(match, change):
    vm, gs = match
    vm.execute("function change() " + change + " end")
    assert asyncio.run(gs.improve_tile(131075, "IMPROVEMENT_FARM")).startswith(
        "TILE_WORK_UNCONFIRMED"
    )
    assert vm.eval("requests==1")


@pytest.mark.parametrize(
    "kind,item,currency,change",
    [
        ("UNIT", "UNIT_WARRIOR", "YIELD_GOLD", "extra=true;gold=400"),
        ("BUILDING", "BUILDING_LIBRARY", "YIELD_FAITH", "built=true;faith=150"),
    ],
)
def test_purchase_requires_item_and_matching_debit(match, kind, item, currency, change):
    vm, gs = match
    vm.execute("function change() " + change + " end")
    result = asyncio.run(gs.purchase_item(65539, kind, item, currency))
    assert result.startswith("PURCHASED|" + item) and "cost=100" in result
    assert vm.eval("requests==1 and reads==2")


@pytest.mark.parametrize(
    "case,expected",
    [
        ("allowed", "PURCHASED|UNIT_APOSTLE|cost=100f"),
        ("occupied", "圣地已被占用"),
        ("short", "costs 100f"),
        ("reserved", "Cannot afford"),
        ("unknown", "CANNOT_PURCHASE"),
        ("declined", "CANNOT_PURCHASE"),
        ("lost_receipt", "PURCHASE_UNCONFIRMED"),
    ],
)
def test_t238_city_builder_does_not_decide_faith_purchase(match, case, expected):
    vm, gs = match
    vm.globals().scenario = case
    vm.execute("""
        pendingId = 262147
        if scenario=="short" then faith=99 end
        Game.GetCurrentGameTurn=function() return 238 end
        local city=CityManager.GetCity(0,3)
        city.GetX=function() return 57 end
        city.GetY=function() return 33 end
        local builder={GetOwner=function() return 0 end, GetID=function() return 7012380 end,
            GetX=city.GetX,GetY=city.GetY,GetType=function() return 11 end,route="59,32"}
        local apostle={GetX=city.GetX,GetY=function() return 35 end,GetType=function() return 12 end}
        GameInfo.Units[11]={UnitType="UNIT_BUILDER",FormationClass="FORMATION_CLASS_CIVILIAN"}
        local info={Index=12,Hash=221,UnitType="UNIT_APOSTLE",FormationClass="FORMATION_CLASS_CIVILIAN"}
        GameInfo.Units.UNIT_APOSTLE=info
        GameInfo.Units[12]=info
        Players[0]:GetUnits().Members=function()
            return ipairs(extra and {builder,apostle} or {builder})
        end
        Map.GetUnitsAt=function()
            return {GetCount=function() return 1 end,Units=function()
                local seen=false
                return function() if not seen then seen=true; return builder end end
            end}
        end
        local religion=Players[0]:GetReligion()
        religion.CanAfford=function(_,id,hash)
            assert(id==pendingId and hash==221)
            return scenario~="reserved"
        end
        Players[0].GetReligion=function() return religion end
        checks = 0
        CityManager.CanStartCommand=function(c,cmd,visible,params,details)
            assert(c==city and cmd==CityCommandTypes.PURCHASE and not visible and details)
            assert(params[CityCommandTypes.PARAM_UNIT_TYPE]==221)
            assert(params[CityCommandTypes.PARAM_YIELD_TYPE]==2)
            checks=checks+1
            if scenario=="occupied" then return false, {reasons={"圣地已被占用"}} end
            if scenario=="unknown" then return nil end
            return true
        end
        CityManager.RequestCommand=function(c,cmd,params)
            assert(checks==1 and c==city and cmd==CityCommandTypes.PURCHASE)
            assert(params[CityCommandTypes.PARAM_MILITARY_FORMATION_TYPE]==0)
            requests=requests+1
            if scenario=="declined" then return false end
        end
        UnitManager.RequestOperation=function() error("builder must not move") end
        function change()
            if scenario=="allowed" then extra=true;faith=faith-100 end
        end
        function unchanged() return builder.route=="59,32" and builder:GetX()==57 and builder:GetY()==33 end
    """)
    result = asyncio.run(
        gs.purchase_item(262147, "UNIT", "UNIT_APOSTLE", "YIELD_FAITH")
    )
    assert expected in result and "Move it" not in result and "retry" not in result
    assert vm.eval("unchanged() and checks==1")
    assert vm.globals().requests == int(case in {"allowed", "declined", "lost_receipt"})
    assert vm.eval("gold==500")
    if case == "allowed":
        assert vm.eval("faith==150 and extra and reads==2")


@pytest.mark.parametrize(
    "change", ["extra=true", "gold=400", "extra=true;gold=375", ""]
)
def test_incomplete_purchase_never_reissues(match, change):
    vm, gs = match
    vm.execute("function change() " + change + " end")
    result = asyncio.run(gs.purchase_item(65539, "UNIT", "UNIT_WARRIOR"))
    assert result.startswith("PURCHASE_UNCONFIRMED") and "get_units" in result
    assert vm.eval("requests==1")


@pytest.mark.parametrize(
    "setting,change,expected,n",
    [
        ("owner=-1", "owner=0;gold=420", "TILE_PURCHASED", 1),
        ("owner=-1", "owner=1;gold=420", "TILE_UNCONFIRMED", 1),
        ("owner=-1", "gold=420", "TILE_UNCONFIRMED", 1),
        ("owner=0", "", "Error: NOT_PURCHASABLE", 0),
        ("owner=-1;invalid=true", "", "Error: NOT_PURCHASABLE", 0),
    ],
)
def test_purchase_tile_requires_enabled_target_and_owner(
    match, setting, change, expected, n
):
    vm, gs = match
    vm.execute(setting + "; function change() " + change + " end")
    assert asyncio.run(gs.purchase_tile(65539, 9, 17)).startswith(expected)
    assert vm.globals().requests == n


def test_free_promotion_from_game_overrides_xp_without_editing_data(match):
    vm, gs = match
    vm.execute("function change() promoted=true end")
    status = asyncio.run(gs.get_unit_promotions(131075))
    assert status.xp == 0 and status.promotions[0].promotion_type == "PROMOTION_VOLLEY"
    assert asyncio.run(gs.promote_unit(131075, "PROMOTION_OTHER")).startswith(
        "Error: CANNOT_PROMOTE"
    )
    assert vm.eval("requests==0")
    result = asyncio.run(gs.promote_unit(131075, "PROMOTION_VOLLEY"))
    assert result.startswith("PROMOTED|") and vm.eval("requests==1 and reads==2")


@pytest.mark.parametrize("change", ["successor=true;promoted=true", ""])
def test_promotion_requires_the_same_unit(match, change):
    vm, gs = match
    vm.execute("function change() " + change + " end")
    assert asyncio.run(gs.promote_unit(131075, "PROMOTION_VOLLEY")).startswith(
        "PROMOTION_UNCONFIRMED"
    )
    assert vm.eval("requests==1")


def test_city_decision_checks_full_id_and_new_pending_city(match):
    vm, gs = match
    assert asyncio.run(gs.resolve_city_capture(131075, "raze")).startswith(
        "Error: CITY_CHANGED"
    )
    assert asyncio.run(gs.resolve_city_capture(3, "raze")).startswith(
        "Error: CITY_CHANGED"
    )
    assert vm.eval("requests==0")
    vm.execute("function change() pendingId=65540 end")
    result = asyncio.run(gs.resolve_city_capture(65539, "keep"))
    assert result.startswith("KEEP|") and "65540" in result
    assert vm.eval("requests==1")


def test_disloyal_city_cannot_be_razed(match):
    vm, gs = match
    vm.execute("rebel=true")
    result = asyncio.run(gs.resolve_city_capture(65539, "raze"))
    assert result.startswith("Error: INVALID_CITY_DECISION")
    assert vm.eval("requests==0")


@pytest.mark.parametrize(
    "kind", ["CONSIDER_DISLOYAL_CITY", "CONSIDER_RAZE_CITY", "UNIT_PROMOTION"]
)
def test_end_turn_cannot_make_a_city_decision_or_spend_a_promotion(monkeypatch, kind):
    monkeypatch.setenv("CIV_MCP_BIND_SESSION", "1")
    gs = GameState(AsyncMock())
    gs.dismiss_popup = AsyncMock(return_value="No popups to dismiss.")
    gs.get_world_congress = AsyncMock(
        return_value=SimpleNamespace(turns_until_next=5, is_in_session=False)
    )
    gs.get_units = AsyncMock(
        return_value=[SimpleNamespace(unit_id=131075, needs_promotion=True)]
    )
    gs.conn.execute_write.side_effect = [
        [f"BLOCKING|ENDTURN_BLOCKING_{kind}|decision"],
        ["CITY_DECISION|65539|captured|广州"],
    ]
    gs.resolve_city_capture = AsyncMock()
    result = asyncio.run(_resolve_local_blockers(gs, 40))
    assert ("unit_id=131075" if kind == "UNIT_PROMOTION" else "city_id=65539") in result
    gs.resolve_city_capture.assert_not_awaited()
    gs.conn.execute_read.assert_not_awaited()
    for c in gs.conn.execute_write.await_args_list:
        assert (
            "RequestCommand" not in c.args[0]
            and "ChangeStoredPromotions" not in c.args[0]
        )


@pytest.mark.parametrize("kind", ["BUILDER", "GREAT_PERSON", "SPREAD"])
def test_charge_is_never_invented(kind):
    conn = AsyncMock()
    result = f"CHARGE_REQUESTED|{kind}|131075|3|example"
    conn.execute_write.side_effect = [["CHARGES|3"], ["CHARGES|2"]]
    assert "charges=3->2" in asyncio.run(check_charge(conn, result))
    conn.execute_write.side_effect = [["ERR:UNIT_NOT_FOUND"]]
    assert asyncio.run(check_charge(conn, result)).startswith("CHARGE_UNCONFIRMED")
    for call in conn.execute_write.await_args_list:
        assert (
            "RequestCommand" not in call.args[0]
            and "RequestOperation" not in call.args[0]
        )


def test_inspection_and_retries_have_no_hidden_effects():
    assert ":RemoveAt(" not in lq.build_cities_query()
    assert lq.build_sacrifice_builder_charges(131075).count("RequestCommand") == 1
    assert "RequestCommandImmediate" not in lq.build_sacrifice_builder_charges(131075)
    promotion = lq.build_promote_unit(131075, "PROMOTION_VOLLEY")
    assert all(
        method not in promotion
        for method in (":SetDamage(", ":SetPromotion(", ":ChangeStoredPromotions(")
    )
