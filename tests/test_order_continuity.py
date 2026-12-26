"""Replay mixed purchase, movement, and turn handoff via the bound MCP in memory."""

import asyncio

import pytest
from mcp import Client
from test_game_continuity import simulation  # noqa: F401
from test_mcp_surface import SURFACE
from test_tuner_frames import LocalTuner

from civ_mcp import server

_INVENTORY = r"""
GameInfo.Terrains={[0]={TerrainType="TERRAIN_GRASS"}}
for i=0, Map.GetPlotCount()-1 do
    Map.GetPlotByIndex(i).GetFeatureType=function()return -1 end
end
local player=Players[0]
local city=CityManager.GetCity(0,0)
local religion=player:GetReligion()
local info={Index=8,Hash=403,UnitType="UNIT_APOSTLE",FormationClass="FORMATION_CLASS_CIVILIAN"}
local ordinary=GameInfo.Units
GameInfo.Units=setmetatable({[8]=info,UNIT_APOSTLE=info},{
    __index=ordinary,
    __call=function()
        local sent=false
        return function() if not sent then sent=true; return info end end
    end
})
faith,orders,purchases=1000,0,0
religion.GetFaithBalance=function() return faith end
religion.CanAfford=function(_,id,hash) return id==city:GetID() and hash==403 and faith>=250 end
player.GetReligion=function()return religion end
city.GetGold=function()return {GetPurchaseCost=function(_,currency,hash)
    assert(currency==5 and hash==403)
    return 250
end}end
CityCommandTypes.PURCHASE=530
CityCommandTypes.PARAM_UNIT_TYPE=531
UnitOperationTypes.MOVE_TO=560
UnitOperationTypes.PARAM_X=561
UnitOperationTypes.PARAM_Y=562
local function worker(id,kind,x,y)
    local u={id=id,kind=kind,x=x,y=y,moves=4}
    function u:GetID()return self.id end
    function u:GetType()return self.kind end
    function u:GetName()return self.kind==8 and "使徒" or "建造者" end
    function u:GetX()return self.x end
    function u:GetY()return self.y end
    function u:GetOwner()return 0 end
    function u:GetBuildCharges()return self.kind==8 and 0 or 2 end
    function u:GetSpreadCharges()return self.kind==8 and 4 or 0 end
    function u:GetGreatPerson()return nil end
    function u:GetMaxDamage()return 100 end
    function u:GetDamage()return 0 end
    function u:GetMaxMoves()return 4 end
    function u:GetMovesRemaining()return inGame and self.moves or math.floor(self.moves) end
    function u:IsReadyToMove()return self.moves>0 and self.goal==nil end
    function u:GetReligionType()return -1 end
    function u:GetAttacksRemaining()return 0 end
    return u
end
builder=worker(131073,1,city:GetX(),city:GetY())
builder.goal=2
local roster={}
function roster:Members()return ipairs({builder,apostle})end
function roster:FindID(id)if id==1 then return builder elseif id==2 then return apostle end end
function roster:GetFirstReadyUnit()if apostle and apostle:IsReadyToMove() then return apostle end end
player.GetUnits=function()return roster end
UnitManager.GetUnit=function(_,id)return roster:FindID(id)end
UnitManager.GetQueuedDestination=function(u)
    if not inGame then error("not exposed to the core") end
    return u.goal
end
UnitManager.GetMoveToPathEx=function()return {plots={4,5,6,7},turns={1,1,1,2}}end
UnitManager.CanStartOperation=function(_,op)return op==560 end
UnitManager.CanStartCommand=function()return false end
UnitManager.RequestOperation=function(u,op,params)
    assert(inGame and u==apostle and op==560)
    assert(params[561]==3 and params[562]==1 and u.goal==nil)
    orders=orders+1
    u.x=2; u.y=1; u.goal=7; u.moves=roadMoves
end
local centerUnits={GetCount=function()return 1 end,Units=function()
    local done=false
    return function()if not done then done=true; return builder end end
end}
Map.GetUnitsAt=function(x,y)
    if x==builder.x and y==builder.y then return centerUnits end
end
CityManager.CanStartCommand=function(c,op,visible,params)
    return (visible or not denied) and inGame and c==city and op==530 and params[531]==403
        and params[668]==5 and apostle==nil
end
CityManager.RequestCommand=function(c,op,params)
    assert(CityManager.CanStartCommand(c,op,false,params))
    faith=faith-250
    purchases=purchases+1
    apostle=worker(131074,8,0,1)
end
EndTurnBlockingTypes.ENDTURN_BLOCKING_UNITS=108
NotificationManager.GetFirstEndTurnBlocking=function()return roster:GetFirstReadyUnit() and 108 or 0 end
NotificationManager.FindEndTurnBlocking=function()
    return {IsDismissed=function()return false end,GetEndTurnBlocking=function()return 108 end}
end
"""


@pytest.mark.parametrize("road", [0.5, 1.25, 2.5, 3.75])
@pytest.mark.parametrize("language", ["en", "zh-Hans"])
def test_city_to_road_through_bound_mcp(simulation, monkeypatch, road, language):  # noqa: F811
    engine, _, thread = simulation
    execute = LocalTuner.execute_command

    def with_context(device, script):
        device.lua.globals().inGame = device.index == "8"
        execute(device, script)

    monkeypatch.setattr(LocalTuner, "execute_command", with_context)
    monkeypatch.setenv("CIV_MCP_LANGUAGE", language)

    async def run():
        async with Client(server.mcp) as client:

            async def invoke(name, **params):
                answer = await client.call_tool(
                    name, params, meta={"thread_id": thread}
                )
                result = answer.content[0].text
                assert not answer.is_error, result
                return result

            assert "23" in await invoke("get_game_overview")
            engine.lua.execute(SURFACE + "\n" + _INVENTORY)
            engine.lua.globals().roadMoves = road
            # Preview and dispatch must both call the city. A missing balance
            # or a blocked placement cannot consume resources or suggest a move.
            for condition, en, zh in [
                ("faith=200;denied=false", "UNAFFORDABLE", "余额不足"),
                ("faith=1000;denied=true", "BLOCKED", "暂不可购"),
            ]:
                engine.lua.execute(condition)
                denied = await invoke("get_city_production", city_id=65536)
                assert (zh if language == "zh-Hans" else en) in denied, denied
                rejection = await invoke(
                    "purchase_item",
                    city_id=65536,
                    item_type="UNIT",
                    item_name="UNIT_APOSTLE",
                    yield_type="YIELD_FAITH",
                )
                assert "CANNOT_PURCHASE" in rejection and "Move it" not in rejection, (
                    rejection
                )
                assert engine.lua.eval("purchases==0 and orders==0 and builder.goal==2")
            engine.lua.execute("denied=false")
            preview = await invoke("get_city_production", city_id=65536)
            assert (
                "UNIT_APOSTLE" in preview
                and "250" in preview
                and "YIELD_FAITH" in preview
            ), preview
            assert "PURCHASE_ONLY" in preview
            assert ("可购买" if language == "zh-Hans" else "AVAILABLE") in preview
            assert engine.lua.eval(
                "purchases==0 and orders==0 and faith==1000 and builder.goal==2"
            )
            receipt = await invoke(
                "purchase_item",
                city_id=65536,
                item_type="UNIT",
                item_name="UNIT_APOSTLE",
                yield_type="YIELD_FAITH",
            )
            assert "PURCHASED|UNIT_APOSTLE|cost=250f" in receipt, receipt
            assert engine.lua.eval("builder.goal==2 and purchases==1 and faith==750")
            status = await invoke("get_turn_status")
            assert (
                "ready_unit_id=131074" in status and "ready_unit_queue=NONE" in status
            ), status
            action = await invoke(
                "unit_action", unit_id=131074, action="move", target_x=3, target_y=1
            )
            assert (
                "PARTIAL_MOVE|ROUTE_QUEUED" in action
                and f"moves_left:{road:g}|" in action
            ), action
            units = await invoke("get_units")
            line = next(
                (line for line in units.splitlines() if "id:131074," in line), ""
            )
            assert f"moves {road:g}/4" in line and "ROUTE_QUEUED → (3,1)" in line, units
            assert "not ready" in line and "[READY]" not in line
            assert "ROUTE_QUEUED → (2,0)" in units
            # The engine can give back control while dropping the old
            # destination. One request, no skipped turns or new movement.
            engine.lua.execute("hold=true")
            submitted = await invoke(
                "end_turn",
                expected_turn=23,
                tactical="travel",
                strategic="test",
                planning="observe",
                tooling="test",
                hypothesis="wait",
            )
            assert "TURN_PROCESSING" in submitted, submitted
            engine.lua.execute("submitted=false; hold=false; apostle.goal=nil")
            recovery = await invoke("recover_turn")
            assert "TURN_RETURNED" in recovery and "UNITS_NEED_ORDERS" in recovery, (
                recovery
            )
            status = await invoke("get_turn_status")
            units = await invoke("get_units")
            assert (
                f"ready_unit_id=131074 (2,1) moves={road:g}" in status
                and "ready_unit_queue=NONE" in status
            ), status
            assert "[READY]" in units and "QUEUE_EMPTY" in units, units
            assert engine.lua.eval(
                "builder.goal==2 and purchases==1 and faith==750 and orders==1 and requests==1"
            )

    asyncio.run(run())


@pytest.mark.parametrize(
    "availability, status,price",
    [
        ("all", "AVAILABLE", 120),
        ("short", "UNAFFORDABLE", 120),
        ("disabled", "BLOCKED", 120),
        ("hidden", "", -1),
        ("bad_price", "", -1),
        ("missing_quote", "", -1),
    ],
)
def test_production_and_purchase_are_independent(availability, status, price):
    from lupa import lua51

    from civ_mcp import lua as lq
    from civ_mcp.narrate import narrate_city_production

    vm = lua51.LuaRuntime()
    rows = []
    vm.globals().print = rows.append
    vm.globals().mode = availability
    vm.execute("""
        Game={GetLocalPlayer=function()return 0 end}
        calls=0
        local function collection(items)
            return function()
                local i=0
                return function() i=i+1;return items[i] end
            end
        end
        local empty={Members=function()return ipairs({})end}
        Players={[0]={
            GetUnits=function()return empty end,
            GetTrade=function()return {GetOutgoingRouteCapacity=function()return 1 end}end,
            GetTreasury=function()return {GetGoldBalance=function()return mode=="short" and 25 or 500 end}end,
            GetReligion=function()return {GetFaithBalance=function()return 300 end}end,
        }}
        CityCommandTypes={PURCHASE=3,PARAM_BUILDING_TYPE=5,PARAM_YIELD_TYPE=6,PARAM_MILITARY_FORMATION_TYPE=7}
        CityOperationTypes={BUILD=1,PARAM_BUILDING_TYPE=2}
        GameInfo={
            Units=collection({}),Projects=collection({}),Districts=collection({}),
            Yields={YIELD_GOLD={Index=1},YIELD_FAITH={Index=2}},
            Buildings=collection({
                {Hash=80,Index=0,BuildingType="BUILDING_MARKET",Cost=60,IsWonder=false},
                {Hash=81,Index=1,BuildingType="BUILDING_TEST_WONDER",Cost=500,IsWonder=true},
            })
        }
        local city={
            GetID=function()return 65536 end,GetDistricts=function()return empty end,
            GetBuildings=function()return {HasBuilding=function()return false end}end,
            GetBuildQueue=function()return {
                CanProduce=function()return true end,
                GetTurnsLeft=function()return 6 end,
                GetProductionCost=function(_,hash)return hash==80 and 50 or 500 end
            }end,
            GetGold=function()return {GetPurchaseCost=function(_,currency,hash,formation)
                assert(hash==80 and formation==nil)
                if mode=="bad_price" then return -1 end
                if mode=="missing_quote" then error("unavailable") end
                return currency==1 and 120 or 75
            end}end,
        }
        CityManager={
            GetCity=function()return city end,
            CanStartOperation=function(_,action,params)return action==1 and params[2]~=nil end,
            CanStartCommand=function(c,action,visible,params,check)
                assert(c==city and action==3 and params[5]==80 and params[7]==nil)
                assert(visible~=check)
                calls=calls+1
                if visible then return mode~="hidden" end
                return mode~="disabled"
            end,
            RequestCommand=function() error("unexpected purchase") end,
            RequestOperation=function() error("unexpected production") end,
        }
    """)
    query = lq.build_city_production_query(65536)
    assert "RequestCommand" not in query and "RequestOperation" not in query
    vm.execute(query)
    assert rows.pop() == lq.SENTINEL
    options = lq.parse_city_production_response(rows)
    market, wonder = options
    assert not market.purchase_only and market.cost == 50 and market.turns == 6
    assert market.gold_cost == price and market.gold_state == status
    assert not wonder.purchase_only and wonder.gold_cost == wonder.faith_cost == -1
    assert vm.globals().calls == (4 if price > 0 else 2)
    if price > 0:
        assert market.faith_cost == 75
        assert market.faith_state == (
            "AVAILABLE" if availability == "short" else status
        )
    msg = narrate_city_production(options)
    assert "BUILDING_MARKET" in msg and "PURCHASE_ONLY" not in msg
    if price > 0:
        assert f"YIELD_GOLD 120 {status}" in msg
    else:
        assert "YIELD_" not in msg
