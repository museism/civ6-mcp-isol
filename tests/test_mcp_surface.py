"""Exercise every public bound tool via the SDK on a disconnected local stub."""

import asyncio
from unittest.mock import AsyncMock

from mcp import Client
from test_game_continuity import simulation  # noqa: F401

from civ_mcp import server

CITY = {"city_id": 65536}
UNIT = {"unit_id": 65536}
OTHER = {"other_player_id": 1}
TARGET = {"target_x": 10, "target_y": 11}
GOV = {"governor_type": "GOVERNOR_THE_STEWARD"}
BUILD = {**CITY, "item_type": "UNIT", "item_name": "UNIT_WARRIOR"}

# Extend the ruleset fixture with native collection types and empty choices.
SURFACE = r"""
Map.GetAdjacentPlot=function() return nil end
GameInfo.Leaders={}
GameInfo.Quests={}
GameInfo.UnitOperations={}
GameInfo.Yields={YIELD_GOLD={Index=2},YIELD_FOOD={Index=0},YIELD_FAITH={Index=5}}
CityManager.GetCommandTargets=function() return {} end
function Game.GetGreatPeople() return {
 GetPatronizeCost=function()return 500 end,GetTimeline=function() return {} end,CanRecruitPerson=function()return false end,
 CanPatronizePerson=function()return false end,CanRejectPerson=function() return false end
} end
for _,p in pairs(Players) do
  for _,c in p:GetCities():Members() do
    c.GetCitizens=function() return {IsFavoredYield=function()return false end,IsDisfavoredYield=function()return false end} end
    c.GetGold=function()return {GetPurchaseCost=function()return 125 end} end
    local rel=c:GetReligion()
    rel.GetReligionsInCity=function() return {} end
    c.GetReligion=function() return rel end
  end
  local treasury=p:GetTreasury()
  treasury.CanAfford=function(_,cityId,hash)
    assert(cityId and hash)
    return true
  end
  p.GetTreasury=function() return treasury end
  local units=p:GetUnits()
  units.FindID=function() return nil end
  p.GetUnits=function() return units end
end
UnitManager={GetUnit=function()return nil end}
Game.GetCurrentTurnSegment=function() return 0 end
DB={MakeHash=function() return -777 end}
YieldTypes={GOLD=2,FAITH=5}
MilitaryFormationTypes={STANDARD_MILITARY_FORMATION=0}
CityCommandTypes.PARAM_MILITARY_FORMATION_TYPE=667
GameInfo.GreatPersonIndividuals={}
setmetatable(GameInfo.Yields,{__call=function(t)
  local i=0
  return function() if i==0 then i=1;return t.YIELD_FOOD end end
end})
CityCommandTypes.PARAM_YIELD_TYPE=668
CityCommandTypes.PARAM_FLAGS=669
CityCommandTypes.SET_FOCUS=670
function CityManager.CanStartCommand(_,kind,visibility,params)
 assert(kind and type(params)=="table")
 return true
end
"""
NO_ARGS = [
    "get_game_overview",
    "get_session_binding",
    "get_units",
    "get_cities",
    "get_turn_status",
    "get_spies",
    "get_global_settle_advisor",
    "get_builder_tasks",
    "get_empire_resources",
    "get_strategic_map",
    "get_diplomacy",
    "get_tech_civics",
    "get_pending_trades",
    "get_policies",
    "get_notifications",
    "get_pending_diplomacy",
    "get_governors",
    "get_city_states",
    "get_pantheon_beliefs",
    "get_religion_beliefs",
    "get_dedications",
    "get_diary",
    "get_trade_routes",
    "get_great_people",
    "get_world_congress",
    "get_victory_progress",
    "get_religion_spread",
    "recover_turn",
    "dismiss_popup",
    "skip_remaining_units",
]
EXAMPLES = {
    **{name: {} for name in NO_ARGS},
    "spy_action": {**UNIT, **TARGET, "action": "travel"},
    "get_city_production": CITY,
    "get_map_area": {"center_x": 10, "center_y": 11, "radius": 2},
    "get_settle_advisor": UNIT,
    "get_pathing_estimate": {**UNIT, **TARGET},
    "appoint_governor": GOV,
    "assign_governor": {**GOV, **CITY},
    "promote_governor": {**GOV, "promotion_type": "GOVERNOR_PROMOTION_GUILDMASTER"},
    "get_unit_promotions": UNIT,
    "promote_unit": {**UNIT, "promotion_type": "PROMOTION_BATTLECRY"},
    "send_envoy": {"player_id": 2},
    "choose_pantheon": {"belief_type": "BELIEF_GOD_OF_THE_SEA"},
    "found_religion": {
        "religion_type": "RELIGION_HINDUISM",
        "follower_belief": "BELIEF_WORK_ETHIC",
        "founder_belief": "BELIEF_STEWARDSHIP",
    },
    "upgrade_unit": UNIT,
    "choose_dedication": {"dedication_index": 1},
    "get_trade_options": OTHER,
    "respond_to_trade": {**OTHER, "accept": False},
    "propose_trade": {**OTHER, "offer_gold": 1, "mode": "test"},
    "propose_peace": OTHER,
    "set_policies": {"assignments": "0=POLICY_AGOGE"},
    "respond_to_diplomacy": {**OTHER, "response": "POSITIVE"},
    "send_diplomatic_action": {**OTHER, "action": "DIPLOMATIC_DELEGATION"},
    "form_alliance": {**OTHER, "alliance_type": "MILITARY"},
    "city_action": {**CITY, **TARGET, "action": "attack"},
    "unit_action": {**UNIT, "action": "skip"},
    "set_city_production": BUILD,
    "purchase_item": BUILD,
    "set_research": {"tech_or_civic": "TECH_POTTERY"},
    "get_trade_destinations": UNIT,
    "get_district_advisor": {**CITY, "district_type": "DISTRICT_CAMPUS"},
    "get_wonder_advisor": {**CITY, "wonder_name": "BUILDING_PYRAMIDS"},
    "get_purchasable_tiles": CITY,
    "purchase_tile": {**CITY, "x": 11, "y": 12},
    "change_government": {"government_type": "GOVERNMENT_CLASSICAL_REPUBLIC"},
    "get_gp_advisor": {"unit_index": 0},
    "recruit_great_person": {"individual_id": 0},
    "patronize_great_person": {"individual_id": 0},
    "reject_great_person": {"individual_id": 0},
    "queue_wc_votes": {"votes": "[]", "allow_free_defaults": True},
    "set_city_focus": {**CITY, "focus": "FOOD"},
    "end_turn": {
        "expected_turn": 23,
        "tactical": "T23",
        "strategic": "Build",
        "tooling": "OK",
        "planning": "Scout",
        "hypothesis": "T24",
    },
    "list_saves": {},
    "load_save": {"save_index": 1},
    "load_game_save": {"save_name": "0023"},
    "launch_game": {},
    "load_save_from_menu": {"save_name": "0023"},
    "restart_and_load": {"save_name": "0023"},
    "kill_game": {},
}


def test_all_bound_tools(simulation, monkeypatch):  # noqa: F811
    engine, _, thread = simulation
    # The console entry point registers these variants when strict mode is
    # active at startup. Isolate this test from import order in the suite.
    registry = server.mcp._tool_manager
    monkeypatch.setattr(registry, "_tools", dict(registry._tools))
    if "run_lua" in registry._tools:
        registry.remove_tool("run_lua")
    if "get_session_binding" not in registry._tools:
        server.mcp.add_tool(server.get_session_binding, annotations=server.READ_ONLY)
    for name in ("kill_game", "launch_game", "load_save_from_menu", "restart_and_load"):
        monkeypatch.setattr(
            server.game_launcher, name, AsyncMock(return_value="Error: offline stub")
        )
    monkeypatch.setattr(server.game_launcher, "is_game_running", lambda: True)
    for name in ("list_saves", "load_save", "load_game_save"):
        monkeypatch.setattr(
            server.GameState, name, AsyncMock(return_value="Error: offline stub")
        )

    async def run():
        async with Client(server.mcp) as client:
            offered = await client.list_tools()
            assert {t.name for t in offered.tools} == set(EXAMPLES)
            for name, args in EXAMPLES.items():
                result = await client.call_tool(name, args, meta={"thread_id": thread})
                value = result.content[0].text
                assert value.strip() and "Error executing tool" not in value, (
                    name,
                    value,
                )
                if name == "get_game_overview":
                    assert "23" in value
                    engine.lua.execute(SURFACE)
                if name in {"launch_game", "load_save_from_menu"}:
                    assert result.is_error and (
                        "未启动第二个进程" in value or "未进行点击" in value
                    )
                else:
                    assert not result.is_error, (name, value)
                if name == "purchase_item":
                    assert (
                        "PURCHASE_UNCONFIRMED" in value and "Do not purchase" in value
                    )
                if name == "end_turn":
                    assert "Turn 23 -> 24" in value
            assert engine.lua.eval("requests==1")
            server.game_launcher.launch_game.assert_not_awaited()
            server.game_launcher.load_save_from_menu.assert_not_awaited()

    asyncio.run(run())


def test_reject_trade_typos_before_starting_diplomacy(simulation):  # noqa: F811
    engine, _, thread = simulation

    async def run():
        async with Client(server.mcp) as client:
            meta = {"thread_id": thread}
            await client.call_tool("get_game_overview", {}, meta=meta)
            engine.lua.execute("""
                opened=0
                function DiplomacyManager.RequestSession() opened=opened+1 end
                function DealManager.ClearWorkingDeal() opened=opened+1 end
            """)
            for fields in (
                {"mode": "preview"},
                {"mode": "tset"},
                {"mode": ""},
                {"offer_gold": -1},
                {"request_gold": -1},
                {"request_gold": 2**31},
                {"joint_war_target": 1},
                {"offer_resources": "RESOURCE_TEA,"},
                {"offer_resources": "RESOURCE_TEA,RESOURCE_TEA"},
                {"request_resources": "茶叶"},
            ):
                args = {"other_player_id": 1, "offer_gold": 12, **fields}
                reply = await client.call_tool("propose_trade", args, meta=meta)
                assert "No negotiation opened" in reply.content[0].text, fields
                assert engine.lua.eval("opened==0")

    asyncio.run(run())


def test_congress_through_bound_mcp_and_framed_tuner(simulation, monkeypatch):  # noqa: F811
    from congress_stubs import POPUP, SCENE
    from test_tuner_frames import LocalTuner

    engine, _, thread = simulation
    monkeypatch.setattr(
        LocalTuner,
        "extra_states",
        "\0" + "18\0WorldCongressPopup\0" + "19\0WorldCrisisPopup",
    )

    def dispatch(device, code):
        if device.index == "18":
            device.lua.globals().run("WorldCongressPopup", code)
        elif device.index == "19":
            device.lua.globals().run("WorldCrisisPopup", code)
        else:
            device.lua.execute(code)

    monkeypatch.setattr(LocalTuner, "execute_command", dispatch)

    async def run():
        async with Client(server.mcp) as client:

            async def tool(name, **args):
                reply = await client.call_tool(name, args, meta={"thread_id": thread})
                assert not reply.is_error, reply.content[0].text
                return reply.content[0].text

            await tool("get_game_overview")
            # Preserve the same bound map across the transition and use a
            # separate native environment for the popup's private ballot.
            engine.lua.execute(SCENE)
            engine.lua.execute("""
                seed,mapseed=10,-11
                ContextPtr=context("InGame")
                PlayerConfigurations[1].GetCivilizationTypeName=function() return "CIVILIZATION_TEST" end
                __civmcp_wc_plan={game="10/-11",turn=181,player=1,status="SUBMITTED"}
            """)
            engine.lua.globals().run("WorldCongressPopup", POPUP)
            assert "PANEL|WorldCongressPopup" in await tool("get_turn_status")
            first = await tool("get_world_congress")
            assert "WC_LEGACY_EMPTY" in first and "selected_votes=0" in first
            votes = '[{"hash":-15,"option":2,"target":0,"votes":1},{"hash":18,"option":1,"target":1,"votes":1}]'
            assert "WC_LEGACY_EMPTY" in await tool("queue_wc_votes", votes=votes)
            assert engine.lua.eval("clicks==0")
            receipt = await tool(
                "queue_wc_votes", votes=votes, confirm_empty_legacy=True
            )
            assert "WC_VOTING_EXITED" in receipt and "cost=0" in receipt
            assert "WorldCongressBetweenTurns" in await tool("get_turn_status")
            assert "WC_VOTING_EXITED" not in await tool(
                "queue_wc_votes", votes=votes, confirm_empty_legacy=True
            )
            assert engine.lua.eval(
                "clicks==2 and previews==1 and accepts==1 and favor==144"
            )
            engine.lua.execute('turn=187; stage=0; visible="WorldCrisisPopup";seen=0')
            engine.lua.globals().run(
                "WorldCrisisPopup",
                """
                Controls={TitleString=control(nil,nil,function() return "援助" end),
                    JoinButton=control(function() return true end),RejectButton=control(function()return true end),
                    OKButton=control()}
                Controls.OKButton.IsVisible=function()return true end
                function OnClose() _G.seen=seen+1;_G.visible="NONE" end
            """,
            )
            page = await tool("get_world_congress")
            assert "WORLD_CRISIS_NOTICE" in page
            ticket = page.split("crisis_ticket=")[-1].rstrip(".")
            args = {"crisis_ticket": ticket, "crisis_action": "acknowledge"}
            assert "Error" in await tool("queue_wc_votes", votes=votes, **args)
            assert engine.lua.eval("seen==0")
            assert "WORLD_CRISIS_CLOSED" in await tool(
                "queue_wc_votes", votes="[]", **args
            )
            assert "CRISIS_CHANGED" in await tool("queue_wc_votes", votes="[]", **args)
            assert engine.lua.eval("seen==1 and accepts==1")

    asyncio.run(run())


def test_every_player_order_respects_turn_ownership_and_new_panels(simulation):  # noqa: F811
    """An allowed HUD flag alone must never override a different active UI."""
    engine, _, thread = simulation

    async def run():
        async with Client(server.mcp) as client:

            def invoke(name):
                return client.call_tool(
                    name, EXAMPLES[name], meta={"thread_id": thread}
                )

            assert not (await invoke("get_game_overview")).is_error
            engine.lua.execute("""
                function ContextPtr:LookUpControl(path)
                    if path==overlay then return {IsHidden=function()return false end} end
                end
                mutations=0
                local function forbidden() mutations=mutations+1; error("unexpected mutating call") end
                for _,m in ipairs({UI,CityManager,DealManager,DiplomacyManager}) do
                    for _,op in ipairs({"RequestAction","RequestPlayerOperation","RequestOperation",
                                        "RequestCommand","SendWorkingDeal","RequestSession"}) do m[op]=forbidden end
                end
            """)
            for change, reason in (
                (
                    'overlay="/InGame/Diplomacy/WorldCongressPopup"',
                    "PANEL|WorldCongressPopup",
                ),
                ('overlay="/InGame/WorldCrisisPopup"', "PANEL|WorldCrisisPopup"),
                ("overlay=nil;submitted=true", "INACTIVE"),
                ("submitted=false;turn=24", "TURN_CHANGED"),
            ):
                engine.lua.execute(change)
                for name in sorted(server.PLAYER_ORDERS | {"city_action"}):
                    reply = await invoke(name)
                    msg = reply.content[0].text
                    assert reply.is_error and reason in msg, (name, change, msg)
                assert engine.lua.eval("mutations==0 and requests==0")

    asyncio.run(run())


def test_new_diplomacy_is_visible_before_dispatch(simulation, monkeypatch):  # noqa: F811
    from civ_mcp import lua as lq
    from civ_mcp.game_state import GameState

    engine, _, thread = simulation
    choice = lq.DiplomacySession(
        13, 1, "文明", "领袖", [], buttons="欢迎;拒绝", phase="ACTIVE"
    )
    review = AsyncMock(return_value=[choice])
    move = AsyncMock()
    answer = AsyncMock()
    monkeypatch.setattr(GameState, "get_diplomacy_sessions", review)
    monkeypatch.setattr(GameState, "move_unit", move)
    monkeypatch.setattr(GameState, "diplomacy_respond", answer)

    async def run():
        async with Client(server.mcp) as client:

            def invoke(name):
                return client.call_tool(
                    name, EXAMPLES[name], meta={"thread_id": thread}
                )

            assert not (await invoke("get_game_overview")).is_error
            engine.lua.execute("""
                function ContextPtr:LookUpControl(path)
                    if path==overlay then return {IsHidden=function()return false end} end
                end
                overlay="/InGame/Diplomacy/DiplomacyActionView"
            """)
            overview = (await invoke("get_game_overview")).content[0].text
            assert (
                "PANEL|DiplomacyActionView" in overview
                and "get_pending_diplomacy" in overview
            )
            reply = await invoke("unit_action")
            text = reply.content[0].text
            assert not reply.is_error and text.startswith("DIPLOMACY_REVIEW"), text
            assert (
                "未下令" in text
                and "欢迎;拒绝" in text
                and "get_pending_trades" in text
            )
            assert "recover_turn" not in text
            choice.panels_hidden = True
            blocked = await invoke("unit_action")
            assert blocked.is_error and "欢迎" not in blocked.content[0].text
            engine.lua.execute('overlay="/InGame/WorldCrisisPopup"')
            crisis = (await invoke("get_game_overview")).content[0].text
            assert "PANEL|WorldCrisisPopup" in crisis and "get_world_congress" in crisis
            engine.lua.execute('overlay="/InGame/PopupDialog"')
            unknown = await invoke("unit_action")
            assert unknown.is_error and "recover_turn" not in unknown.content[0].text
            assert "PANEL|PopupDialog" in unknown.content[0].text
            move.assert_not_awaited()
            answer.assert_not_awaited()
            assert engine.lua.eval("requests==0")

    asyncio.run(run())
