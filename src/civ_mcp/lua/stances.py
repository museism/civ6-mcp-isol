"""In-place orders share one native legality check. No fallback orders."""

from __future__ import annotations

from civ_mcp.lua._helpers import SENTINEL, _bail, _bail_lua, _lua_get_unit

# UnitPanel's visibility check can include disabled buttons. Ask the
# operation manager about actual availability, including for embarked units.
STANCES = """
local function operationFor(unit,key)
    local row=GameInfo.UnitOperations and GameInfo.UnitOperations["UNITOPERATION_"..key]
    local hash=row and row.Hash or UnitOperationTypes and UnitOperationTypes[key]
    if hash==nil then return end
    if key=="HEAL" and unit:GetDamage()<=0 then return false end
    if UnitManager.CanStartOperation(unit,hash,nil,false,false)==true then return hash end
    return false
end
local function inPlace(unit)
    if unit:GetMovesRemaining()<=0 then return "" end
    local available,known={},false
    for _,name in ipairs({"ALERT","FORTIFY","HEAL","SLEEP","SKIP_TURN"}) do
        local ok,hash=pcall(operationFor,unit,name)
        if ok and hash~=nil then
            known=true
            if hash then available[#available+1]=name=="SKIP_TURN" and "skip" or string.lower(name) end
        end
    end
    if #available==0 then return known and "NONE" or "" end
    return table.concat(available,",")
end
local function embarkState(unit)
    local ok,embarked=pcall(function() return unit:IsEmbarked() end)
    return ok and embarked==true and "EMBARKED" or ""
end
"""


def available_stances(value: str) -> list[str] | None:
    if value == "NONE":
        return []
    names = value.split(",")
    if not set(names) <= {"fortify", "alert", "heal", "sleep", "skip"}:
        return None
    return names


def _order(unit_index: int, action: str) -> str:
    if action not in {"ALERT", "FORTIFY", "HEAL", "SLEEP"}:
        raise ValueError("Unsupported in-place order")
    return (
        STANCES
        + f"""
{_lua_get_unit(unit_index)}
local key="{action}"
if key=="FORTIFY" and unit.GetFortifyTurns and unit:GetFortifyTurns()>0 then
    {_bail("OK:ALREADY_FORTIFIED")}
end
if key=="HEAL" and unit:GetDamage()<=0 then
    {_bail("ERR:FULL_HP|Unit already at full health. No order sent.")}
end
local ok,hash=pcall(operationFor,unit,key)
if not ok or hash==nil then
    {_bail("ERR:UNIT_ORDER_UNAVAILABLE|Operation availability unknown. No order sent.")}
end
if not hash then
    {_bail_lua('"ERR:CANNOT_"..key.."|Unavailable for this unit. No order sent. No alternative selected."')}
end
local at=unit:GetX()..","..unit:GetY()
if UnitManager.RequestOperation(unit,hash,{{}})==false then
    {_bail("ERR:UNIT_ORDER_REFUSED|Game declined the order. No alternative selected.")}
end
print("OK:"..key.."_REQUESTED|"..at.."|verify with get_units")
print("{SENTINEL}")
"""
    )


def build_fortify_unit(unit_index: int) -> str:
    return _order(unit_index, "FORTIFY")


def build_heal_unit(unit_index: int) -> str:
    return _order(unit_index, "HEAL")


def build_alert_unit(unit_index: int) -> str:
    return _order(unit_index, "ALERT")


def build_sleep_unit(unit_index: int) -> str:
    return _order(unit_index, "SLEEP")
