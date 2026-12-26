"""One-shot evidence for actions that consume the acting unit."""

from __future__ import annotations

from civ_mcp.lua._helpers import SENTINEL, lua_int, lua_str

_SPREAD = """
    local faith=unit:GetReligionType()
    if not faith or faith<0 then return end
    local cities={}
    local function record(c)
        local list=c:GetReligion():GetReligionsInCity()
        if type(list)~="table" then return end
        for _,v in pairs(list) do
            if v.Religion==faith then
                return {pressure=v.Pressure,followers=v.Followers}
            end
        end
        return {pressure=0,followers=0}
    end
    local function inspect(x,y)
        local c=CityManager.GetCityAt(x,y)
        if not c then return end
        local state=record(c)
        if not state then return end
        state.x,state.y,state.owner,state.city=x,y,c:GetOwner(),c:GetID()
        cities[#cities+1]=state
    end
    inspect(ux,uy)
    if Map and Map.GetAdjacentPlot then
        for dir=0,5 do
            local p=Map.GetAdjacentPlot(ux,uy,dir)
            if p then inspect(p:GetX(),p:GetY()) end
        end
    end
    q.effect=function()
        for _,s in ipairs(cities) do
            local city=CityManager.GetCityAt(s.x,s.y)
            if city and city:GetOwner()==s.owner and city:GetID()==s.city then
                local now=record(city)
                if now then
                    for _,field in ipairs({"pressure","followers"}) do
                        local a,b=s[field],now[field]
                        if type(a)=="number" and type(b)=="number" and b>a then
                            return "city_id="..s.city.." religion="..faith.." "..field.."="..a.."->"..b
                        end
                    end
                end
            end
        end
    end
"""
_BUILDER = """
    local cid=cityOwner:GetID()
    local index=GameInfo.Projects[producing].Index
    local before=bq:GetProjectProgress(index)
    q.effect=function()
        for _,c in Players[me]:GetCities():Members() do
            if c:GetID()==cid then
                local nextQ=c:GetBuildQueue()
                if nextQ:GetCurrentProductionTypeHash()~=currentHash then return end
                local now=nextQ:GetProjectProgress(index)
                if now>before then return "city_id="..cid.." production="..before.."->"..now end
            end
        end
    end
"""


def watch_charge(kind: str) -> str:
    """Attach read-only observers before the one permitted operation."""
    event, match, effect = {
        "SPREAD": ("UnitOperationStarted", "opRow.Hash", _SPREAD),
        "BUILDER": ("UnitCommandStarted", "cmdHash", _BUILDER),
        "GREAT_PERSON": ("UnitGreatPersonActivated", "nil", ""),
    }[kind]
    return f"""
local prev=__civmcp_charge
if prev and prev.close then prev.close() end
local q={{owner=me,turn=Game.GetCurrentGameTurn(),kind="{kind}",id=uid,before=charges}}
__civmcp_charge=q
local function close()
    if __civmcp_charge==q then __civmcp_charge=nil end
    if q.callback then pcall(function() Events.{event}.Remove(q.callback) end) end
    pcall(function() Events.LocalPlayerTurnEnd.Remove(close) end)
end
q.close=close
pcall(function()
    local wanted={match}
    q.callback=function(player,id,action)
        if __civmcp_charge==q and player==me and id==uid and (not wanted or wanted==action)
            and Game.GetCurrentGameTurn()==q.turn then
            q.observed=true
        end
    end
    Events.{event}.Add(q.callback)
    Events.LocalPlayerTurnEnd.Add(close)
end)
pcall(function()
{effect}
end)
"""


def read_charge(unit_id: int, kind: str, before: int, turn: int, *, final: bool) -> str:
    getter = {
        "SPREAD": "GetSpreadCharges()",
        "BUILDER": "GetBuildCharges()",
        "GREAT_PERSON": "GetGreatPerson():GetActionCharges()",
    }[kind]
    return f"""
local q=__civmcp_charge
local function check()
    if not q or q.kind~={lua_str(kind)} or q.id~={lua_int(unit_id)} or q.before~={lua_int(before)}
        or q.turn~={lua_int(turn)} then return "MISMATCH" end
    if Game.GetLocalPlayer()~=q.owner or Game.GetCurrentGameTurn()~=q.turn then return "CHANGED" end
    local u=UnitManager.GetUnit(q.owner,q.id%65536)
    if u and u:GetID()~=q.id then return "STALE" end
    local left
    if u then pcall(function() left=u:{getter} end) end
    local ok,evidence=pcall(function() if q.effect then return q.effect() end end)
    if ok and evidence then return "EFFECT|"..evidence end
    if q.kind=="GREAT_PERSON" and q.observed then return "EFFECT|Great Person activation recorded" end
    if type(left)=="number" and left>=0 and left<q.before then return "CHARGES|"..left end
    if not u and q.observed and (q.before==1 or q.kind=="BUILDER") then
        -- Require an exact event and an independent roster check. Neither
        -- a missing unit nor an operation-start event alone suffices.
        for _,v in Players[q.owner]:GetUnits():Members() do
            if v:GetID()==q.id then return "PENDING" end
        end
        if {str(final).lower()} then return "CONSUMED" end
    end
    return "PENDING"
end
local ok,result=pcall(check)
if not ok then result="UNKNOWN" end
if q and result~="MISMATCH" and (result~="PENDING" or {str(final).lower()}) then q.close() end
print(result)
print("{SENTINEL}")
"""
