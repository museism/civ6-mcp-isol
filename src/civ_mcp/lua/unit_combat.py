"""Target selection, native preview, dispatch and post-combat observations."""

from __future__ import annotations

from civ_mcp.lua._helpers import SENTINEL, _bail, _bail_lua, _lua_get_unit, lua_int
from civ_mcp.lua.combat_events import WATCH_COMBAT
from civ_mcp.lua.movement import QUEUED_DESTINATION

# SelectedUnit uses GetReachableTargets for melee indicators. UnitPanel
# simulates combat against a specific target to preview actual modifiers.
ATTACK_TARGETS = """
local function weapon(unit)
    local row=GameInfo.Units[unit:GetType()]
    if not row then return "UNKNOWN" end
    if row.Domain=="DOMAIN_AIR" then return "AIR_ATTACK" end
    if (row.RangedCombat or 0)>0 or (row.Bombard or 0)>0 or (row.BombardCombat or 0)>0 then
        return "RANGE_ATTACK"
    end
    if unit.GetRangedCombat and (unit:GetRangedCombat() or 0)>0 then return "RANGE_ATTACK" end
    if unit.GetBombardCombat and (unit:GetBombardCombat() or 0)>0 then return "RANGE_ATTACK" end
    if (row.Combat or 0)>0 then return "MELEE_ATTACK" end
    return "UNKNOWN"
end

local function nativeTargets(unit)
    local kind=weapon(unit)
    if kind=="RANGE_ATTACK" or kind=="AIR_ATTACK" then
        local api=UnitOperationResults
        local operation=UnitOperationTypes[kind]
        if not operation or not api or not api.MODIFIER_IS_TARGET or not UnitManager.GetOperationTargets then return end
        local ok,data=pcall(UnitManager.GetOperationTargets,unit,operation)
        if not ok or not data then return end
        local plots,flags=data[api.PLOTS],data[api.MODIFIERS]
        if type(plots)~="table" or type(flags)~="table" then return end
        local valid={}
        for i,flag in ipairs(flags) do
            if flag==api.MODIFIER_IS_TARGET and type(plots[i])=="number" then valid[plots[i]]=true end
        end
        return valid
    end
    if not UnitManager.GetReachableTargets then return end
    local plots=UnitManager.GetReachableTargets(unit)
    local result={}
    for _,idx in ipairs(plots or {}) do result[idx]=true end
    return result
end

local function defenderAt(me,plot)
    local here=Map.GetUnitsAt(plot:GetX(),plot:GetY())
    if not here then return end
    local civilian
    for other in here:Units() do
        local owner=other:GetOwner()
        if owner~=me and (owner==63 or Players[me]:GetDiplomacy():IsAtWarWith(owner)) then
            local row=GameInfo.Units[other:GetType()]
            if row and ((row.Combat or 0)>0 or (row.RangedCombat or 0)>0) then
                return other
            end
            civilian=civilian or other
        end
    end
    return civilian
end

local function attackMode(unit,plot,targets)
    if unit:GetMovesRemaining()<=0 then return nil,"NO_MOVES" end
    if unit.GetAttacksRemaining and unit:GetAttacksRemaining()<=0 then return nil,"NO_ATTACKS" end
    local kind=weapon(unit)
    local ops=UnitOperationTypes
    local params={[ops.PARAM_X]=plot:GetX(),[ops.PARAM_Y]=plot:GetY()}
    -- A ranged unit's Combat stat also supplies its defense. It does not
    -- authorize issuing MOVE_TO when a ranged shot is unavailable.
    if kind=="RANGE_ATTACK" or kind=="AIR_ATTACK" then
        local op=ops[kind]
        if not op or (targets and not targets[plot:GetIndex()]) then return nil,kind.."_BLOCKED" end
        if unit.IsReadyToMove and unit:IsReadyToMove()==false and not targets then
            return nil,"STANDING_ORDER"
        end
        if ops.PARAM_MODIFIERS and UnitOperationMoveModifiers then
            params[ops.PARAM_MODIFIERS]=kind=="AIR_ATTACK" and UnitOperationMoveModifiers.ATTACK
                or UnitOperationMoveModifiers.NONE
        end
        if UnitManager.CanStartOperation(unit,op,nil,params)==true then return kind,op,params end
        return nil,kind.."_BLOCKED"
    end
    if kind~="MELEE_ATTACK" then return nil,"ATTACK_BLOCKED" end
    if Map.GetPlotDistance(unit:GetX(),unit:GetY(),plot:GetX(),plot:GetY())~=1 then
        return nil,"OUT_OF_RANGE"
    end
    if unit.HasMovedIntoZOC and unit:HasMovedIntoZOC() then return nil,"ZOC" end
    if targets and not targets[plot:GetIndex()] then return nil,"ATTACK_BLOCKED" end
    params[ops.PARAM_MODIFIERS]=UnitOperationMoveModifiers.ATTACK
    if UnitManager.CanStartOperation(unit,ops.MOVE_TO,nil,params) then
        return "MELEE_ATTACK",ops.MOVE_TO,params
    end
    return nil,"ATTACK_BLOCKED"
end
"""

_PREVIEW = """
local function preview(unit,enemy,kind)
    local keys=CombatResultParameters
    local mode=CombatTypes.MELEE
    if kind=="RANGE_ATTACK" then
        mode=CombatTypes.RANGED
        if unit.GetBombardCombat and unit:GetBombardCombat()>unit:GetRangedCombat() then
            mode=CombatTypes.BOMBARD
        end
    elseif kind=="AIR_ATTACK" then mode=CombatTypes.AIR end
    if mode==nil then return end
    local sim=CombatManager.SimulateAttackVersus(unit:GetComponentID(),enemy:GetComponentID(),mode)
    if not sim or sim[keys.COMBAT_TYPE]~=mode then return end
    local function info(u,k)
        local row=sim[k]
        local strength=math.max(0,row[keys.COMBAT_STRENGTH]+row[keys.STRENGTH_MODIFIER])
        local hp=u:GetMaxDamage()-u:GetDamage()
        local loss=math.min(hp,math.max(0,row[keys.DAMAGE_TO]))
        return strength,hp,loss
    end
    local a,ahp,aloss=info(unit,keys.ATTACKER)
    local d,dhp,dloss=info(enemy,keys.DEFENDER)
    return table.concat({"PREVIEW",GameInfo.Units[unit:GetType()].UnitType,
        GameInfo.Units[enemy:GetType()].UnitType,a,d,kind,ahp,dhp,aloss,dloss},"|")
end
"""


def _prepare(unit_index: int, target_x: int, target_y: int) -> str:
    x, y = lua_int(target_x), lua_int(target_y)
    return (
        ATTACK_TARGETS
        + QUEUED_DESTINATION
        + _PREVIEW
        + f"""
{_lua_get_unit(unit_index)}
local goal=queuedGoal(unit)
if goal and goal~="NONE" then
    {_bail_lua('"ERR:ROUTE_QUEUED|Preserved route to "..goal..". No attack or move sent."')}
end
local tile=Map.GetPlot({x},{y})
local vis=PlayersVisibility and PlayersVisibility[me]
if not tile or not vis or vis:IsVisible(tile:GetIndex())~=true then
    {_bail("ERR:TARGET_UNSEEN|Target is not visible. No order sent.")}
end
local enemy=defenderAt(me,tile)
if not enemy then {_bail(f"ERR:NO_ENEMY|No hostile unit at ({x},{y})")} end
local kind,op,params=attackMode(unit,tile,nativeTargets(unit))
if not kind then
    {_bail_lua('"ERR:"..op.."|No attack available against that target. No order sent."')}
end
local ok,estimate=pcall(preview,unit,enemy,kind)
if ok and estimate then print(estimate) end
"""
    )


def build_combat_estimate_query(unit_index: int, target_x: int, target_y: int) -> str:
    """Read the preview only. Unsupported builds return no prediction."""
    return _prepare(unit_index, target_x, target_y) + f'print("{SENTINEL}")\n'


def build_attack_unit(unit_index: int, target_x: int, target_y: int) -> str:
    """Capture all inputs before the one dispatch, even if combat removes a unit."""
    return (
        _prepare(unit_index, target_x, target_y)
        + WATCH_COMBAT
        + f"""
local maxhp=enemy:GetMaxDamage()
local hp=maxhp-enemy:GetDamage()
local mine=unit:GetMaxDamage()-unit:GetDamage()
local receipt="OK:"..kind.."|target:"..GameInfo.Units[enemy:GetType()].UnitType..
    " at ("..tile:GetX()..","..tile:GetY()..")"..(unit.GetAttacksRemaining and tryWatch(unit,enemy) or "").."|pre_hp:"..hp.."/"..maxhp.."|your pre_hp:"..mine
local attacks=unit.GetAttacksRemaining and unit:GetAttacksRemaining()
if type(attacks)=="number" and attacks>0 then
    receipt=receipt.."|source:"..unit:GetX()..","..unit:GetY()..","..mine..","..unit:GetMovesRemaining()..
        "|attacker:"..Game.GetCurrentGameTurn()..","..me..","..unit:GetID()..","..attacks
end
receipt=receipt.."|defender:"..enemy:GetOwner()..","..enemy:GetID()
if UnitManager.RequestOperation(unit,op,params)==false then
    cancelWatch()
    {_bail("ERR:ATTACK_REJECTED|Check get_units before acting.")}
end
print(receipt)
print("{SENTINEL}")
"""
    )


def build_attack_followup_query(
    target_x: int,
    target_y: int,
    *,
    attacker: tuple[int, int, int] | None = None,
    frame: tuple[int, int] | None = None,
) -> str:
    """InGame context: get actual HP of units at target tile after combat.

    Also checks for city defenses (walls/garrison) at the target — when
    attacking a walled city, damage goes to walls first so the garrison
    unit's HP stays unchanged even though the attack succeeded.

    Runs in InGame context because enemy city district APIs
    (GetDistricts, GetMaxDamage) are not available in GameCore.
    """
    probe = ""
    if frame:
        turn, owner = map(lua_int, frame)
        probe = f"if Game.GetCurrentGameTurn()~={turn} or me~={owner} then {_bail('COMBAT_CHANGED')} end"
    if attacker:
        turn, owner, uid = (lua_int(v) for v in attacker)
        probe = f"""
if Game.GetCurrentGameTurn()~={turn} or me~={owner} then {_bail("COMBAT_CHANGED")} end
pcall(function()
    local attacker=UnitManager.GetUnit(me,{uid % 65536})
    if attacker and attacker:GetID()=={uid} then
        local left=attacker:GetAttacksRemaining()
        if type(left)=="number" and left>=0 then
            print("ATTACKS_LEFT|"..Game.GetCurrentGameTurn().."|"..me.."|"..attacker:GetID().."|"..left)
        end
    end
end)
"""
    return f"""
local me = Game.GetLocalPlayer()
{probe}
local plot = Map.GetPlot({target_x}, {target_y})
local vis = PlayersVisibility and PlayersVisibility[me]
if not plot or not vis or vis:IsVisible(plot:GetIndex()) ~= true then
    {_bail("UNSEEN")}
end
-- Inspect just the visible target tile, not every army and city on the map.
local occupants = Map.GetUnitsAt({target_x}, {target_y})
local found = false
if occupants then
    for u in occupants:Units() do
        local hp = u:GetMaxDamage() - u:GetDamage()
        local entry = GameInfo.Units[u:GetType()]
        local name = entry and entry.UnitType or "UNKNOWN"
        print("UNIT|" .. name .. "|" .. hp .. "/" .. u:GetMaxDamage() .. "|owner:" .. u:GetOwner() .. "|id:" .. u:GetID())
        found = true
    end
end
if not found then print("EMPTY") end
pcall(function()
    local city = CityManager.GetCityAt({target_x}, {target_y})
    if not city then return end
    local cc = GameInfo.Districts["DISTRICT_CITY_CENTER"].Index
    for _, district in city:GetDistricts():Members() do
        if district:GetType() == cc then
            local function health(kind)
                local max = district:GetMaxDamage(kind) or 0
                return tostring(max - (district:GetDamage(kind) or 0)) .. "/" .. max
            end
            print("CITY_DEF|wall:" .. health(DefenseTypes.DISTRICT_OUTER) .. "|garrison:" .. health(DefenseTypes.DISTRICT_GARRISON))
            break
        end
    end
end)
print("{SENTINEL}")
"""
