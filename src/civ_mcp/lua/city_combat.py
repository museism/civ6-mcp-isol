"""City and district strikes follow the native WorldInput target filter."""

from __future__ import annotations

from civ_mcp.lua._helpers import SENTINEL, _bail, _lua_get_city, lua_int
from civ_mcp.lua.combat_events import WATCH_COMBAT

# Target metadata contains range and modifier arrays too. Only entries
# explicitly marked MODIFIER_IS_TARGET refer to attackable plots.
STRIKE_TARGETS = """
local function defender(plot,me)
    if not plot or not PlayersVisibility[me]:IsVisible(plot:GetIndex()) then return end
    local here=Map.GetUnitsAt(plot:GetX(),plot:GetY())
    if not here then return end
    for unit in here:Units() do
        local owner=unit:GetOwner()
        if owner~=me and (owner==63 or Players[me]:GetDiplomacy():IsAtWarWith(owner)) then
            local info=GameInfo.Units[unit:GetType()]
            if info and ((info.Combat or 0)>0 or (info.RangedCombat or 0)>0) then return unit end
        end
    end
end

local function attacksFrom(source,me)
    local results={}
    local keys=CityCommandResults
    local op=CityCommandTypes.RANGE_ATTACK
    if not keys or not keys.MODIFIER_IS_TARGET or not CityManager.CanStartCommand(source,op) then
        return results
    end
    local targets=CityManager.GetCommandTargets(source,op)
    local plots=targets and targets[keys.PLOTS]
    local modifiers=targets and targets[keys.MODIFIERS]
    if type(plots)~="table" or type(modifiers)~="table" then return results end
    for i,modifier in ipairs(modifiers) do
        local id=plots[i]
        if modifier==keys.MODIFIER_IS_TARGET and type(id)=="number" then
            local plot=Map.GetPlotByIndex(id)
            local target=defender(plot,me)
            if target then
                local params={}
                params[UnitOperationTypes.PARAM_X]=plot:GetX()
                params[UnitOperationTypes.PARAM_Y]=plot:GetY()
                if CityManager.CanStartCommand(source,op,params) then
                    results[id]={plot=plot,unit=target,params=params,source=source}
                end
            end
        end
    end
    return results
end

local function rangedTargets(city,me,districts)
    if not districts then return attacksFrom(city,me) end
    local targets,ambiguous={},{}
    local center=GameInfo.Districts["DISTRICT_CITY_CENTER"].Index
    for _,district in city:GetDistricts():Members() do
        if district:GetType()~=center and not district:IsPillaged() then
            local ok,entries=pcall(attacksFrom,district,me)
            if ok then
                for id,entry in pairs(entries) do
                    if targets[id] then ambiguous[id]=true end
                    targets[id]=entry
                end
            end
        end
    end
    for id in pairs(ambiguous) do targets[id]=nil end
    return targets
end

local function listStrikes(city,me,districts)
    local result={}
    local ok,entries=pcall(rangedTargets,city,me,districts)
    if ok then
        for _,entry in pairs(entries) do
            local u,p=entry.unit,entry.plot
            local hp=u:GetMaxDamage()-u:GetDamage()
            local shot=GameInfo.Units[u:GetType()].UnitType.."@"..p:GetX()..","..p:GetY()..
                "("..hp.."hp) owner="..u:GetOwner().." id="..u:GetID()
            if districts then shot="district_id="..entry.source:GetID().." "..shot end
            result[#result+1]=shot
        end
    end
    table.sort(result)
    return result
end
"""


def build_city_attack(
    city_id: int, target_x: int, target_y: int, *, district: bool = False
) -> str:
    """Resolve a single eligible source. Never substitute the other kind of strike."""
    x, y = lua_int(target_x), lua_int(target_y)
    kind = "DISTRICT" if district else "CITY"
    return (
        STRIKE_TARGETS
        + WATCH_COMBAT
        + f"""
{_lua_get_city(city_id)}
local plot=Map.GetPlot({x},{y})
if not plot or not PlayersVisibility[me]:IsVisible(plot:GetIndex()) then
    {_bail("ERR:TARGET_UNSEEN|No shot submitted.")}
end
local entry=rangedTargets(pCity,me,{str(district).lower()})[plot:GetIndex()]
if not entry then
    {_bail("ERR:CANNOT_ATTACK|No unique available shot from that source. No command sent.")}
end
local u=entry.unit
local hp=u:GetMaxDamage()-u:GetDamage()
local sourceName=Locale.Lookup(pCity:GetName()):gsub("|","/")
local data="OK:{kind}_RANGE_ATTACK|"..sourceName.." -> "..GameInfo.Units[u:GetType()].UnitType..
    "@{x},{y}"..tryWatch(entry.source,u).."|pre_hp:"..hp.."/"..u:GetMaxDamage().."|shooter:"..Game.GetCurrentGameTurn()..
    ","..me..",{kind},"..entry.source:GetID().."|defender:"..u:GetOwner()..","..u:GetID()
if CityManager.RequestCommand(entry.source,CityCommandTypes.RANGE_ATTACK,entry.params)==false then
    cancelWatch()
    {_bail("ERR:ATTACK_REJECTED|Check get_cities before acting.")}
end
print(data)
print("{SENTINEL}")
"""
    )
