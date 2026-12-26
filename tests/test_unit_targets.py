"""Replay the same target check through the unit list, preview and command."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from lupa import lua51

from civ_mcp import lua as lq
from civ_mcp.game_state import GameState
from civ_mcp.narrate import narrate_combat_estimate


@pytest.fixture()
def battlefield():
    vm = lua51.LuaRuntime()
    lines = []
    vm.globals().print = lines.append
    vm.execute("""
        Game={GetLocalPlayer=function()return 0 end,GetCurrentGameTurn=function()return 203 end}
        Locale={Lookup=function(text)return text end}
        GameInfo={Units={[1]={UnitType="UNIT_KNIGHT",Combat=50,Range=1},
            [2]={UnitType="UNIT_SLINGER",Combat=5},[3]={UnitType="UNIT_SETTLER"}}}
        attacks,moves,targets,zoc,visible,mayStart=1,4,{35},false,true,true
        ranged,air,orders,sims=false,false,0,0
        local function num(n) return function()return n end end
        knight={GetID=num(2490384),GetType=num(1),GetName=num("骑士"),GetComponentID=num(7),
            GetX=num(119),GetY=num(52),GetMaxDamage=num(100),GetDamage=num(51),GetMaxMoves=num(4),
            GetAttacksRemaining=function()return attacks end,GetMovesRemaining=function()return moves end,
            GetBuildCharges=num(0),GetGreatPerson=function()end,HasMovedIntoZOC=function()return zoc end}
        foe={GetID=num(5308439),GetType=num(2),GetMaxDamage=num(100),GetDamage=num(0),
            GetOwner=num(63),GetComponentID=num(9)}
        civilian={GetOwner=num(63),GetType=num(3),GetID=num(4)}
        Players={[0]={GetUnits=function()return {Members=function()return ipairs({knight}) end} end,
            GetDiplomacy=function()return {IsAtWarWith=function()return false end} end}}
        PlayersVisibility={[0]={IsRevealed=num(true),IsVisible=function(_,i)assert(i==35);return visible end}}
        local tile={GetX=num(118),GetY=num(53),GetIndex=num(35),GetImprovementType=num(-1)}
        Map={GetPlot=function(x,y)if x==118 and y==53 then return tile end end,
            GetPlotDistance=num(1),
            GetUnitsAt=function(x,y)
                assert(visible and x==118 and y==53)
                local i=0
                return {Units=function()return function()
                    i=i+1
                    if i==1 then return civilian elseif i==2 then return foe end
                end end}
            end}
        UnitOperationTypes={PARAM_X=1,PARAM_Y=2,PARAM_MODIFIERS=3,MOVE_TO=4,RANGE_ATTACK=5,AIR_ATTACK=6}
        UnitOperationMoveModifiers={ATTACK=7}
        UnitManager={GetUnit=num(knight),GetReachableTargets=function()return targets end,
            CanStartOperation=function(_,op,unused,params)
                assert(params[1]==118 and params[2]==53)
                return mayStart and (op==4 and params[3]==7 or op==5 and ranged or op==6 and air)
            end,
            RequestOperation=function(u,op,params)
                assert(params[1]==118 and params[2]==53)
                assert(orders==0 and u==knight)
                orders,dispatched=orders+1,op
                return not rejected
            end}
        CombatTypes={MELEE=1,RANGED=2,BOMBARD=3,AIR=4}
        CombatResultParameters={COMBAT_TYPE=1,ATTACKER=2,DEFENDER=3,COMBAT_STRENGTH=4,STRENGTH_MODIFIER=5,DAMAGE_TO=6}
        CombatManager={SimulateAttackVersus=function(a,d,mode)
            assert(a==7 and d==9)
            sims=sims+1
            return {mode, {[4]=50,[5]=-5,[6]=mode==1 and 5 or 0}, {[4]=5,[5]=1,[6]=120}}
        end}
    """)

    def run(script):
        lines.clear()
        vm.execute(script)
        assert lines.pop() == lq.SENTINEL
        return lines.copy()

    return vm, run


@pytest.mark.parametrize(
    "state,allowed,kind",
    [
        ("", True, "MELEE_ATTACK"),
        ("targets={}", False, "ATTACK_BLOCKED"),
        ("targets=nil", False, "ATTACK_BLOCKED"),
        ("targets={36}", False, "ATTACK_BLOCKED"),
        ("attacks=0", False, "NO_ATTACKS"),
        ("zoc=true", False, "ZOC"),
        ("moves=0", False, "NO_MOVES"),
        ("visible=false", False, "TARGET_UNSEEN"),
        ("mayStart=false", False, "ATTACK_BLOCKED"),
        (
            "targets={};ranged=true;GameInfo.Units[1].RangedCombat=35",
            True,
            "RANGE_ATTACK",
        ),
        (
            'targets={};air=true;GameInfo.Units[1].Domain="DOMAIN_AIR"',
            True,
            "AIR_ATTACK",
        ),
        (
            "foe.GetOwner=function()return 4 end;civilian.GetOwner=foe.GetOwner",
            False,
            "NO_ENEMY",
        ),
    ],
)
def test_same_target_in_list_and_dispatch(battlefield, state, allowed, kind):
    vm, run = battlefield
    vm.execute(state)
    units = lq.parse_units_response(run(lq.build_units_query()))
    assert units[0].targets == (["UNIT_SLINGER@118,53(100hp)"] if allowed else [])
    preview = run(lq.build_combat_estimate_query(2490384, 118, 53))
    assert vm.globals().orders == 0
    result = run(lq.build_attack_unit(2490384, 118, 53))
    assert vm.globals().orders == int(allowed)
    assert any(
        row.startswith(("OK:" if allowed else "ERR:") + kind + "|") for row in result
    )
    if allowed:
        assert preview[0] == result[0]
        assert "defender:63,5308439" in result[-1]
        assert "source:119,52,49,4|attacker:203,0,2490384,1" in result[-1]
        estimate = lq.parse_combat_estimate(result, 0, 0)
        assert estimate and estimate.est_damage_to_defender == 100
        assert estimate.est_damage_to_attacker == (5 if kind == "MELEE_ATTACK" else 0)
        assert (estimate.attacker_cs, estimate.defender_cs) == (45, 6)
        assert "KILL" not in narrate_combat_estimate(estimate)


@pytest.mark.parametrize("preview", [True, False])
def test_unavailable_preview_does_not_issue_an_extra_request(battlefield, preview):
    vm, run = battlefield
    if not preview:
        vm.execute("CombatManager=nil")
    conn = AsyncMock()

    def engine(code):
        if "RequestOperation" in code:
            return run(code)
        return ["ATTACKS_LEFT|203|0|2490384|0", "EMPTY"]

    conn.execute_write.side_effect = engine
    game = GameState(conn)
    game.dismiss_popup = AsyncMock(return_value="No popups to dismiss.")
    result = asyncio.run(game.attack_unit(2490384, 118, 53))
    assert result.startswith("MELEE_ATTACK|") and "ATTACK_USED" in result
    assert ("Pre-combat preview" in result) is preview
    assert vm.globals().orders == 1 and conn.execute_write.await_count == 2


def test_refused_action_never_displays_a_prediction_as_a_result(battlefield):
    vm, run = battlefield
    vm.execute("rejected=true")
    conn = AsyncMock()
    conn.execute_write.side_effect = run
    game = GameState(conn)
    game.dismiss_popup = AsyncMock(return_value="No popups to dismiss.")
    text = asyncio.run(game.attack_unit(2490384, 118, 53))
    assert "ATTACK_REJECTED" in text and "preview" not in text
    assert vm.globals().orders == 1 and conn.execute_write.await_count == 1


@pytest.mark.parametrize("embarked", [True, False])
def test_available_in_place_actions_match_the_order_and_never_substitute_sleep(
    battlefield, embarked
):
    vm, run = battlefield
    vm.globals().at_sea = embarked
    vm.execute("""
        knight.IsEmbarked=function()return at_sea end
        GameInfo.UnitOperations={UNITOPERATION_ALERT={Hash=51},UNITOPERATION_FORTIFY={Hash=52},
            UNITOPERATION_SLEEP={Hash=53},UNITOPERATION_HEAL={Hash=54},UNITOPERATION_SKIP_TURN={Hash=55}}
        UnitManager.CanStartOperation=function(u,hash,_,visibility)
            if visibility then return true end
            return hash==53 or hash==55 or not at_sea
        end
        UnitManager.RequestOperation=function(u,hash)
            orders=orders+1
            dispatched=hash
        end
    """)
    unit = lq.parse_units_response(run(lq.build_units_query()))[0]
    assert unit.embarked is embarked
    assert unit.stationary_actions == (
        ["sleep", "skip"] if embarked else ["alert", "fortify", "heal", "sleep", "skip"]
    )
    assert vm.globals().orders == 0
    for i, (action, hash_id) in enumerate(
        [("alert", 51), ("fortify", 52), ("heal", 54)], start=1
    ):
        command = getattr(lq, f"build_{action}_unit")(2490384)
        result = run(command)
        if embarked:
            assert result[0].startswith(f"ERR:CANNOT_{action.upper()}|")
            assert vm.globals().orders == 0
        else:
            assert result[0].startswith(f"OK:{action.upper()}_REQUESTED|")
            assert vm.globals().orders == i and vm.globals().dispatched == hash_id


def test_no_unproven_or_disabled_stance_suggestions(battlefield):
    vm, run = battlefield
    vm.execute("""
        knight.GetDamage=function()return 0 end
        GameInfo.UnitOperations={UNITOPERATION_HEAL={Hash=54},UNITOPERATION_ALERT={Hash=51}}
        UnitManager.CanStartOperation=function(u,k,_,visibility)
            if k==51 then error("unsupported") end
            return true
        end
    """)
    unit = lq.parse_units_response(run(lq.build_units_query()))[0]
    assert unit.stationary_actions == []
    assert run(lq.build_heal_unit(2490384))[0].startswith("ERR:FULL_HP")
    assert run(lq.build_alert_unit(2490384))[0].startswith("ERR:UNIT_ORDER_UNAVAILABLE")
    assert vm.globals().orders == 0


@pytest.mark.parametrize(
    "activity,ready,previous,should_submit,label",
    [
        (0, True, 3, True, "AWAKE"),
        (0, False, 3, True, "AWAKE"),
        (1, True, 2, True, "AWAKE"),
        (1, False, 2, False, "FORTIFIED"),
        (2, False, 2, True, "SLEEP"),
        (3, False, 2, True, "HOLD"),
        (4, False, 1, True, "HEAL"),
        (5, False, 1, True, "SENTRY"),
        (1, False, 0, True, ""),
    ],
)
def test_healed_knight_uses_current_activity_instead_of_bonus_turns(
    battlefield, activity, ready, previous, should_submit, label
):
    vm, run = battlefield
    vm.globals().activity = activity
    vm.globals().ready = ready
    vm.globals().previous = previous
    vm.execute("""
        Game.GetCurrentGameTurn=function()return 222 end
        knight.GetX=function()return 91 end
        knight.GetY=function()return 36 end
        knight.GetDamage=function()return 0 end
        knight.GetFortifyTurns=function()return previous end
        knight.IsReadyToMove=function()return ready end
        ActivityTypes={ACTIVITY_AWAKE=0,ACTIVITY_SLEEP=2,ACTIVITY_HOLD=3,ACTIVITY_HEAL=4,ACTIVITY_SENTRY=5}
        UnitManager.GetActivityType=function()return activity end
        GameInfo.UnitOperations={UNITOPERATION_FORTIFY={Hash=52}}
        UnitManager.CanStartOperation=function(u,k)return k==52 end
        UnitManager.RequestOperation=function(u,k)
            assert(u==knight and k==52)
            orders=orders+1
        end
    """)
    unit = lq.parse_units_response(run(lq.build_units_query()))[0]
    assert unit.activity == label and unit.ready_to_move == ready
    assert unit.fortify_turns == previous
    if label == "SENTRY":
        from civ_mcp.narrate import narrate_units

        text = narrate_units([unit], zh=True)
        assert "[activity=SENTRY]" in text and "[fortify_turns=1]" in text
        assert (
            "[ALERT]" not in text and "无需新指令" in text and "可原地执行" not in text
        )
    assert ("fortify" in unit.stationary_actions) == should_submit
    assert vm.globals().orders == 0
    rows = run(lq.build_fortify_unit(2490384))
    assert ("FORTIFY_REQUESTED" in rows[0]) == should_submit
    assert ("ALREADY_FORTIFIED" in rows[0]) != should_submit
    assert vm.globals().orders == int(should_submit)


@pytest.mark.parametrize(
    "state,expected",
    [
        ("ranged=false", "RANGE_ATTACK_BLOCKED"),
        ("ranged=true", "RANGE_ATTACK"),
        ("ranged=true;mark=2", "RANGE_ATTACK_BLOCKED"),
        ("ranged=false;distance=1", "RANGE_ATTACK_BLOCKED"),
        ("ranged=true;UnitManager.GetOperationTargets=nil", "STANDING_ORDER"),
        (
            "ranged=false;UnitManager.GetOperationTargets=nil;ready=true",
            "RANGE_ATTACK_BLOCKED",
        ),
        ("ranged=true;attacks=0", "NO_ATTACKS"),
        (
            "ranged=false;GameInfo.Units[1].RangedCombat=0;GameInfo.Units[1].Bombard=45",
            "RANGE_ATTACK_BLOCKED",
        ),
    ],
)
def test_crossbow_on_sentry_cannot_fall_back_to_a_melee_move(
    battlefield, state, expected
):
    vm, run = battlefield
    vm.execute("""
        Game.GetCurrentGameTurn=function()return 227 end
        knight.GetID=function()return 4980748 end
        knight.GetX=function()return 76 end
        knight.GetY=function()return 42 end
        knight.GetMovesRemaining=function()return 3 end
        knight.IsReadyToMove=function()return ready end
        knight.GetFortifyTurns=function()return 2 end
        GameInfo.Units[1]={UnitType="UNIT_CROSSBOWMAN",Range=2,Combat=30,RangedCombat=40}
        GameInfo.Units[2]={UnitType="UNIT_KNIGHT",Combat=50}
        foe.GetID=function()return 3801089 end
        foe.GetDamage=function()return 21 end
        foe.GetOwner=function()return 7 end
        Players[0].GetDiplomacy=function()return {IsAtWarWith=function(_,id)return id==7 end}end
        distance,ready,mark=2,false,7
        Map.GetPlotDistance=function()return distance end
        local tile=Map.GetPlot(118,53)
        tile.GetX=function()return 74 end
        tile.GetY=function()return 43 end
        Map.GetPlot=function(x,y)if x==74 and y==43 then return tile end end
        local prior=Map.GetUnitsAt
        Map.GetUnitsAt=function()return prior(118,53)end
        UnitOperationMoveModifiers.NONE=0
        UnitOperationResults={PLOTS=1,MODIFIERS=2,MODIFIER_IS_TARGET=7}
        UnitManager.GetActivityType=function()return 2 end
        ActivityTypes={ACTIVITY_AWAKE=1,ACTIVITY_SENTRY=2}
        UnitManager.GetOperationTargets=function(unit,op)
            assert(op==5);return {{35},{mark}}
        end
        meleeChecks=0
        UnitManager.GetReachableTargets=function()meleeChecks=meleeChecks+1;return {35} end
        UnitManager.CanStartOperation=function(_,op,blank,p)
            if op==4 then meleeChecks=meleeChecks+1;return true end
            return op==5 and p[1]==74 and p[2]==43 and p[3]==0 and ranged
        end
        UnitManager.RequestOperation=function(u,op,p)
            assert(op==5 and p[1]==74 and p[2]==43 and p[3]==0)
            orders=orders+1
        end
    """)
    vm.execute(state)
    shot = expected == "RANGE_ATTACK"
    row = lq.parse_units_response(run(lq.build_units_query()))[0]
    assert row.activity == ("AWAKE" if vm.globals().ready else "SENTRY")
    assert row.unit_id == 4980748
    assert bool(row.targets) == shot and row.attack_mode == (
        "RANGE_ATTACK" if shot else ""
    )
    result = run(lq.build_attack_unit(4980748, 74, 43))
    assert any(
        r.startswith(("OK:" if shot else "ERR:") + expected + "|") for r in result
    ), result
    assert vm.globals().orders == int(shot)
    assert vm.globals().meleeChecks == 0


def test_melee_target_list_cannot_authorize_a_distant_move(battlefield):
    vm, run = battlefield
    vm.execute("Map.GetPlotDistance=function()return 2 end")
    assert run(lq.build_attack_unit(2490384, 118, 53))[0].startswith("ERR:OUT_OF_RANGE")
    assert vm.globals().orders == 0


def test_existing_move_queue_cannot_be_overwritten_by_attack(battlefield):
    vm, run = battlefield
    vm.execute("""
        ranged=true
        GameInfo.Units[1].RangedCombat=35
        UnitManager.GetQueuedDestination=function()return 22 end
        Map.GetPlotByIndex=function(i)return {GetX=function()return 101 end,GetY=function()return 17 end}end
    """)
    units = lq.parse_units_response(run(lq.build_units_query()))
    assert units[0].queued_destination == "101,17" and not units[0].targets
    result = run(lq.build_attack_unit(2490384, 118, 53))
    assert result[0].startswith("ERR:ROUTE_QUEUED|")
    assert "101,17" in result[0] and vm.globals().orders == 0
