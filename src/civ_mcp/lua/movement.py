"""Shared route checks for the movement order and the path estimate."""

from __future__ import annotations

import re

from civ_mcp.lua._helpers import (
    SENTINEL,
    _bail,
    _bail_lua,
    _lua_get_unit,
    _lua_get_unit_gamecore,
    lua_int,
)
from civ_mcp.lua.models import PathingEstimate

# WorldInput displays this destination even while a unit is between frames.
QUEUED_DESTINATION = """
local function queuedGoal(unit)
    if not UnitManager or not UnitManager.GetQueuedDestination then return end
    local ok,idx=pcall(UnitManager.GetQueuedDestination,unit)
    if not ok then return end
    if idx==nil or idx==-1 then return "NONE" end
    if type(idx)~="number" or idx<0 or not Map.GetPlotByIndex then return end
    local goal=Map.GetPlotByIndex(idx)
    if goal then return goal:GetX()..","..goal:GetY() end
end
"""


def queued_move_query(uid: int, turn: int, player: int) -> str:
    """Observe the exact unit's route without initiating or changing movement."""
    return f"""
{_lua_get_unit(uid)}
{QUEUED_DESTINATION}
if me~={lua_int(player)} or Game.GetCurrentGameTurn()~={lua_int(turn)} then
    {_bail("MOVE_FRAME_CHANGED")}
end
local goal=queuedGoal(unit)
if goal and unit:GetID()=={lua_int(uid)} then
    print("MOVE_QUEUE|"..goal)
end
print("{SENTINEL}")
"""


# The stock WorldInput renders pathInfo.plots and pathInfo.turns from
# GetMoveToPathEx. Turn one is the current turn. Never replace the caller's
# destination with an intermediate tile, and never dispatch during a query.
_MOVE_PATH = """
local function movePath(unit,goal)
    local dest=goal:GetIndex()
    local plots,turns
    if UnitManager.GetMoveToPathEx then
        local ok,data=pcall(UnitManager.GetMoveToPathEx,unit,dest)
        if ok and type(data)=="table" and type(data.plots)=="table" then
            plots,turns=data.plots,data.turns
        end
    end
    if not plots and UnitManager.GetMoveToPath then
        local ok,path=pcall(UnitManager.GetMoveToPath,unit,dest)
        if ok and type(path)=="table" then plots=path end
    end
    local start=Map.GetPlot(unit:GetX(),unit:GetY()):GetIndex()
    if start==dest then return {status="HERE",steps={},now=0,remaining=0} end
    if not plots then return end
    if #plots==0 or plots[#plots]~=dest then return {status="NO_PATH"} end
    local from=plots[1]==start and 2 or 1
    local precise=type(turns)=="table" and #turns==#plots
    local steps,now,last={},0,0
    for i=from,#plots do
        local id=plots[i]
        if type(id)~="number" or id<0 or id==start then return end
        steps[#steps+1]=id
        if precise then
            local n=turns[i]
            if type(n)~="number" or n<1 or n<last or n%1~=0 then
                precise=false
            else
                if n==1 then now=now+1 end
                last=n
            end
        end
    end
    if precise then
        return {status="NATIVE",steps=steps,remaining=last-1,now=now}
    end
    local reached={}
    if UnitManager.GetReachableMovement then
        local ok,list=pcall(UnitManager.GetReachableMovement,unit)
        if ok and type(list)=="table" then
            for _,idx in ipairs(list) do reached[idx]=true end
        end
    end
    now=0
    for _,idx in ipairs(steps) do
        if not reached[idx] then break end
        now=now+1
    end
    return {status="ESTIMATE",steps=steps,now=now,
        remaining=math.ceil((#steps-now)/math.max(1,now))}
end
"""


# Civ6Common.RequestMoveOperation sets the exploration modifier on MOVE_TO.
# Do not call the UI dispatcher directly. It may choose a raid, a unit swap,
# an automatic ranged attack or a declaration-of-war prompt instead of a move.
_MOVE_OPTIONS = """
local function moveOptions(unit,me,dest,x,y)
    local params={[UnitOperationTypes.PARAM_X]=x,[UnitOperationTypes.PARAM_Y]=y}
    local vis=PlayersVisibility and PlayersVisibility[me]
    local visible=vis and vis.IsVisible and vis:IsVisible(dest:GetIndex())==true
    local capture=false
    if visible then
        if CombatManager and CombatManager.IsAttackChangeWarState and unit.GetComponentID then
            local enemies=CombatManager.IsAttackChangeWarState(unit:GetComponentID(),x,y)
            if enemies and #enemies>0 then return nil,"WAR_CONFIRMATION_REQUIRED" end
        end
        local row=GameInfo.Units[unit:GetType()]
        local formation=row and row.FormationClass
        local occupants=Map.GetUnitsAt(x,y)
        if occupants then
            for other in occupants:Units() do
                local owner=other:GetOwner()
                local info=GameInfo.Units[other:GetType()]
                if owner==me then
                    if info and formation and formation==info.FormationClass then
                        return nil,"STACKING_CONFLICT"
                    end
                elseif owner==63 or Players[me]:GetDiplomacy():IsAtWarWith(owner) then
                    if not info or (info.Combat or 0)>0 or (info.RangedCombat or 0)>0 then
                        return nil,"ATTACK_REQUIRED"
                    end
                    capture=true
                end
            end
        end
    end
    local key=UnitOperationTypes.PARAM_MODIFIERS
    local flags=UnitOperationMoveModifiers
    if key and flags then
        local fog=flags.MOVE_IGNORE_UNEXPLORED_DESTINATION or 0
        params[key]=(capture and flags.ATTACK or flags.NONE or 0)+fog
    elseif capture then
        return nil,"CAPTURE_UNAVAILABLE"
    end
    -- The visibility-only form checks the unit, not this destination.
    if UnitManager.CanStartOperation(unit,UnitOperationTypes.MOVE_TO,nil,params)~=true then
        return nil,"MOVE_NOT_AVAILABLE"
    end
    return params,capture and "CAPTURE" or "MOVE"
end
"""


def build_move_unit(unit_index: int, target_x: int, target_y: int) -> str:
    target_x, target_y = lua_int(target_x), lua_int(target_y)
    return f"""
{_lua_get_unit(unit_index)}
{QUEUED_DESTINATION}
local fromX, fromY, uid = unit:GetX(), unit:GetY(), unit:GetID()
if fromX == {target_x} and fromY == {target_y} then
    {_bail(f"OK:ALREADY_AT|{target_x},{target_y}|now_at:{target_x},{target_y}")}
end
local dest=Map.GetPlot({target_x},{target_y})
if not dest then {_bail("ERR:INVALID_TARGET|Outside the map.")} end
if unit:GetMovesRemaining() <= 0 then
    {_bail("ERR:NO_MOVES|Unit has no movement points remaining. Wait until next turn.")}
end
local route=queuedGoal(unit)
if route=="{target_x},{target_y}" then
    {_bail("OK:ROUTE_QUEUED|Destination already queued. No new order submitted.")}
elseif route and route~="NONE" then
    {_bail_lua('"ERR:ROUTE_QUEUED|Preserved route to "..route..". No new order submitted."')}
elseif not route and UnitManager.GetQueuedDestination then
    {_bail("ERR:QUEUE_UNKNOWN|Could not confirm existing route. No new order submitted.")}
end
{_MOVE_PATH}
{_MOVE_OPTIONS}
local active,params,mode=pcall(moveOptions,unit,me,dest,{target_x},{target_y})
if not active then {_bail("ERR:MOVE_CHECK_FAILED|Could not verify the destination. No order sent.")} end
if not params then
    {_bail_lua('"ERR:"..mode.."|This move is unavailable. No order sent."')}
end
local hasHostile=mode=="CAPTURE"
if not hasHostile then
    local ok,path=pcall(movePath,unit,dest)
    if not ok or not path then
        {_bail("ERR:PATH_UNCONFIRMED|No usable route. No movement requested.")}
    elseif path.status=="NO_PATH" then
        {_bail("ERR:NO_PATH|No native route to this destination. No movement requested.")}
    elseif path.now==0 and path.status=="NATIVE" then
        {_bail("OK:NO_STEP_THIS_TURN|First step falls on a later turn. No order sent. Leave the unit stationary this turn.")}
    elseif path.now==0 then
        {_bail("ERR:PATH_UNCONFIRMED|No confirmed first step this turn. No movement requested.")}
    end
end
local frame=""
if Game.GetCurrentGameTurn then frame="|frame:"..Game.GetCurrentGameTurn()..","..me end
if UnitManager.RequestOperation(unit, UnitOperationTypes.MOVE_TO, params) == false then
    {_bail("ERR:MOVE_REJECTED|The game rejected this move. Check get_units.")}
end
local tag = hasHostile and "OK:CAPTURE_MOVE|" or "OK:MOVING_TO|"
print(tag .. {target_x} .. "," .. {target_y} .. frame .. "|from:" .. fromX .. "," .. fromY .. "|unit:" .. uid)
print("{SENTINEL}")
"""


def build_unit_position_query(
    unit_index: int,
    move_target_x: int | None = None,
    move_target_y: int | None = None,
    *,
    frame: tuple[int, int] | None = None,
) -> str:
    """GameCore: read a unit's current position.

    When *move_target_x/y* are provided, also diagnoses why a blocked move
    failed (water, mountain, foreign border) so the caller doesn't need a
    second round-trip.
    """
    frame_guard = ""
    if frame:
        turn, player = map(lua_int, frame)
        frame_guard = f"if me~={player} or Game.GetCurrentGameTurn()~={turn} then {_bail('ERR:MOVE_FRAME_CHANGED')} end"
        frame_guard += """
pcall(function()
    local hp=unit:GetMaxDamage()-unit:GetDamage()
    print(table.concat({"POS_SOURCE",Game.GetCurrentGameTurn(),me,unit:GetID(),hp},"|"))
end)
"""
    diag_block = ""
    if move_target_x is not None and move_target_y is not None:
        diag_block = f"""
-- Diagnose blocked move target
pcall(function()
    local plot = Map.GetPlot({move_target_x}, {move_target_y})
    if not plot then print("DIAG|UNKNOWN|tile does not exist"); return end
    local vis=PlayersVisibility and PlayersVisibility[me]
    if not vis or not vis:IsRevealed(plot:GetIndex()) then
        print("DIAG|UNKNOWN|destination not revealed");return
    end
    -- Location alone cannot establish the cause of a failed move.
    -- Missionaries, for example, can enter foreign lands without a treaty.
    local terrain=plot:IsMountain() and "mountain" or plot:IsWater() and "water" or "land"
    local owner=plot:GetOwner()
    local info=GameInfo.Units[unit:GetType()]
    local kind=info and info.UnitType or "unit"
    print("DIAG|TARGET|"..kind.." target="..terrain.." owner="..tostring(owner)..". Path restriction not established.")
end)
"""
    return f"""
{_lua_get_unit_gamecore(unit_index)}
{frame_guard}
print("POS|" .. unit:GetX() .. "|" .. unit:GetY() .. "|" .. unit:GetMovesRemaining())
{diag_block}print("{SENTINEL}")
"""


def parse_blocked_diagnostic(lines: list[str]) -> str:
    """Extract human-readable block reason from diagnostic Lua output."""
    for line in lines:
        if line.startswith("DIAG|"):
            parts = line.split("|", 2)
            if len(parts) >= 3:
                return parts[2]
    return "unit did not move — impassable terrain, border, or no path"


def build_pathing_estimate_query(unit_index: int, target_x: int, target_y: int) -> str:
    """Use the same verified path as movement, including native turn boundaries."""
    return f"""
{_lua_get_unit(unit_index)}
{_MOVE_PATH}
local dest=Map.GetPlot({lua_int(target_x)},{lua_int(target_y)})
if not dest then {_bail("ERR:INVALID_TARGET|Destination is outside the map.")} end
if unit:GetX()=={lua_int(target_x)} and unit:GetY()=={lua_int(target_y)} then {_bail("PATH|0|0|0")} end
if unit:GetMovesRemaining()<=0 then {_bail("PATH|-2|0|0")} end
local ok,path=pcall(movePath,unit,dest)
if not ok or not path then {_bail("PATH|-3|0|0")} end
if path.status=="NO_PATH" then {_bail("PATH|-1|0|0")} end
{_MOVE_OPTIONS}
if path.now>0 then
    local ok,params,reason=pcall(moveOptions,unit,me,dest,{lua_int(target_x)},{lua_int(target_y)})
    if not ok then {_bail("PATH|-3|0|0")} end
    if not params then
        print("MOVEMENT_BLOCK|"..reason)
        {_bail("PATH|-4|0|0")}
    end
end
local points={{}}
for i,id in ipairs(path.steps) do
    local plot=Map.GetPlotByIndex(id)
    if not plot then {_bail("PATH|-3|0|0")} end
    points[#points+1]="("..plot:GetX()..","..plot:GetY()..")"
end
print("PATH|"..path.remaining.."|"..#points.."|"..path.now)
print("PATH_SOURCE|"..path.status)
print("WAYPOINTS|"..table.concat(points,";"))
print("{SENTINEL}")
"""


def parse_pathing_estimate(lines: list[str]) -> PathingEstimate:
    """A missing, truncated or contradictory reply cannot mean arrival."""
    errors = [line for line in lines if line.startswith("ERR:")]
    if errors:
        raise ValueError(errors[0][4:])
    rows = [line for line in lines if line.startswith("PATH|")]
    match = (
        re.fullmatch(r"PATH\|(-?\d+)\|(\d+)\|(\d+)", rows[0])
        if len(rows) == 1
        else None
    )
    if not match:
        raise ValueError("PATH_UNCONFIRMED | No reliable path estimate.")
    turns, total, now = map(int, match.groups())
    wp = [row.partition("|")[2] for row in lines if row.startswith("WAYPOINTS|")]
    points = wp[0].split(";") if len(wp) == 1 and wp[0] else []
    if turns >= 0 and (
        len(points) != total
        or now > total
        or (turns == 0 and now != total)
        or any(not re.fullmatch(r"\(\d+,\d+\)", xy) for xy in points)
    ):
        raise ValueError("PATH_UNCONFIRMED | Route and waypoints disagree.")
    return PathingEstimate(
        turns,
        total,
        now,
        points,
        native="PATH_SOURCE|NATIVE" in lines,
        blocked_by=next(
            (
                r.partition("|")[2]
                for r in lines
                if re.fullmatch(r"MOVEMENT_BLOCK\|[A-Z_]+", r)
            ),
            None,
        ),
    )
