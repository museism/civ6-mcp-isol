"""Great People domain — Lua builders and parsers."""

from __future__ import annotations

from civ_mcp.lua._helpers import (
    SENTINEL,
    _bail,
    _bail_lua,
    _int,
    _lua_get_unit,
    lua_ident,
    lua_int,
)
from civ_mcp.lua.charges import watch_charge
from civ_mcp.lua.models import GPAdvisorCity, GPAdvisorResult, GreatPersonInfo


def build_great_people_query() -> str:
    """Get available Great People and recruitment progress (InGame context)."""
    return f"""
local me = Game.GetLocalPlayer()
local gp = Game.GetGreatPeople()
if gp == nil then {_bail("ERR:NO_GP_SYSTEM|Great People system not available")} end
local timeline = gp:GetTimeline()
if timeline == nil then {_bail("ERR:NO_TIMELINE|No great people timeline")} end
local function getAbility(ind)
    if ind.ActionEffectTextOverride and ind.ActionEffectTextOverride ~= "" then
        local ok, t = pcall(Locale.Lookup, ind.ActionEffectTextOverride)
        if ok and t and t ~= "" and t ~= ind.ActionEffectTextOverride then return t end
    end
    local locKey = "LOC_GREATPERSON_" .. string.gsub(ind.GreatPersonIndividualType, "GREAT_PERSON_INDIVIDUAL_", "") .. "_ACTIVE"
    local ok2, t2 = pcall(Locale.Lookup, locKey)
    if ok2 and t2 and t2 ~= locKey and t2 ~= "" then return t2 end
    local parts = {{}}
    for mod in GameInfo.GreatPersonIndividualActionModifiers() do
        if mod.GreatPersonIndividualType == ind.GreatPersonIndividualType then
            local mrow = GameInfo.Modifiers[mod.ModifierId]
            if mrow then
                local args = {{}}
                for arg in GameInfo.ModifierArguments() do
                    if arg.ModifierId == mod.ModifierId then args[arg.Name] = arg.Value end
                end
                local amt = args["Amount"] or ""
                local yt = args["YieldType"] and string.gsub(args["YieldType"], "YIELD_", "") or ""
                local mt = mrow.ModifierType
                local matched = false
                if string.find(mt, "ADJACENT") and string.find(mt, "YIELD") and amt ~= "" then
                    local feat = args["FeatureType"] and string.gsub(args["FeatureType"], "FEATURE_", "") or "feature"
                    table.insert(parts, "+" .. amt .. " " .. yt .. " per adjacent " .. feat .. " tile")
                    matched = true
                elseif string.find(mt, "GRANT_YIELD") and amt ~= "" then
                    table.insert(parts, "+" .. amt .. " " .. yt)
                    matched = true
                elseif string.find(mt, "GRANT_PRODUCTION") and amt ~= "" then
                    table.insert(parts, "+" .. amt .. " production toward current build")
                    matched = true
                elseif string.find(mt, "GRANT_INFLUENCE") and amt ~= "" then
                    table.insert(parts, "+" .. amt .. " envoy tokens")
                    matched = true
                elseif string.find(mt, "GRANT_UNIT") then
                    local ut = args["UnitType"] or ""
                    if ut ~= "" then
                        local uRow = GameInfo.Units[ut]
                        table.insert(parts, "free " .. (uRow and Locale.Lookup(uRow.Name) or ut:gsub("UNIT_", "")))
                    else
                        table.insert(parts, "free military unit")
                    end
                    matched = true
                elseif string.find(mt, "RANDOM_TECHNOLOGY_BOOST") then
                    local era = args["StartEraType"] or args["EraType"] or ""
                    era = era:gsub("ERA_", "")
                    if era ~= "" then
                        table.insert(parts, (amt ~= "" and amt or "1") .. " random eurekas from " .. era .. " era onward")
                    else
                        table.insert(parts, (amt ~= "" and amt or "1") .. " random eurekas")
                    end
                    matched = true
                elseif string.find(mt, "GRANT_TECH") then
                    table.insert(parts, "free tech boost")
                    matched = true
                elseif string.find(mt, "GOVERNOR") then
                    table.insert(parts, "+" .. (amt ~= "" and amt or "1") .. " governor title(s)")
                    matched = true
                elseif string.find(mt, "GREAT_WORK") or string.find(mt, "CREATE_GREAT_WORK") then
                    local gwType = args["GreatWorkType"] or ""
                    if gwType ~= "" then
                        table.insert(parts, "creates " .. gwType:gsub("GREATWORK_", ""))
                    else
                        table.insert(parts, "creates great work")
                    end
                    matched = true
                elseif string.find(mt, "GRANT_RESOURCE") then
                    local resType = args["ResourceType"] or ""
                    table.insert(parts, "+" .. (amt ~= "" and amt or "1") .. " " .. resType:gsub("RESOURCE_", ""))
                    matched = true
                elseif string.find(mt, "ADJUST_SCIENCE") and amt ~= "" then
                    table.insert(parts, "+" .. amt .. " science to adjacent tiles")
                    matched = true
                elseif string.find(mt, "ADJUST_CULTURE") and amt ~= "" then
                    table.insert(parts, "+" .. amt .. " culture to adjacent tiles")
                    matched = true
                elseif string.find(mt, "TOURISM") and amt ~= "" then
                    table.insert(parts, "+" .. amt .. " tourism")
                    matched = true
                elseif string.find(mt, "ADJUST_POPULATION") and amt ~= "" then
                    table.insert(parts, "+" .. amt .. " population in city")
                    matched = true
                end
                if not matched then
                    local desc = mt:gsub("MODIFIER_PLAYER_", ""):gsub("MODIFIER_", "")
                    if amt ~= "" then desc = desc .. " (amount=" .. amt .. ")" end
                    table.insert(parts, desc)
                end
            end
        end
    end
    for mod in GameInfo.GreatPersonIndividualBirthModifiers() do
        if mod.GreatPersonIndividualType == ind.GreatPersonIndividualType then
            local mrow = GameInfo.Modifiers[mod.ModifierId]
            if mrow then
                local mt = mrow.ModifierType
                if string.find(mt, "COMBAT_STRENGTH") then table.insert(parts, "combat bonus to nearby units (passive)")
                elseif string.find(mt, "MOVEMENT") then table.insert(parts, "movement bonus to nearby units (passive)")
                else
                    table.insert(parts, mt:gsub("MODIFIER_", "") .. " (passive)")
                end
            end
        end
    end
    if ind.GreatWorkCollection and type(ind.GreatWorkCollection) == "table" then
        local n = 0
        for _ in pairs(ind.GreatWorkCollection) do n = n + 1 end
        if n > 0 then table.insert(parts, "creates " .. n .. " Great Works") end
    end
    if #parts > 0 then return table.concat(parts, ", ") end
    return ""
end
for _, entry in ipairs(timeline) do
    if entry.Class ~= nil and entry.Individual ~= nil then
    local classInfo = GameInfo.GreatPersonClasses[entry.Class]
    local indivInfo = GameInfo.GreatPersonIndividuals[entry.Individual]
    if classInfo and indivInfo then
        local className = Locale.Lookup(classInfo.Name)
        local indivName = Locale.Lookup(indivInfo.Name)
        local eraInfo = GameInfo.Eras[entry.Era]
        local eraName = eraInfo and Locale.Lookup(eraInfo.Name) or "Unknown"
        local claimant = "Unclaimed"
        if entry.Claimant and entry.Claimant >= 0 then
            local cfg = PlayerConfigurations[entry.Claimant]
            if cfg then claimant = Locale.Lookup(cfg:GetCivilizationShortDescription()) end
        end
        local myPoints = 0
        local threshold = entry.Cost or 0
        local pGP = Players[me]:GetGreatPeoplePoints()
        if pGP then
            myPoints = pGP:GetPointsTotal(entry.Class)
        end
        local ability = getAbility(indivInfo)
        local goldCost = 0
        local faithCost = 0
        local canRecruit = false
        pcall(function()
            goldCost = gp:GetPatronizeCost(me, entry.Individual, 2)
            faithCost = gp:GetPatronizeCost(me, entry.Individual, 5)
            canRecruit = gp:CanRecruitPerson(me, entry.Individual)
        end)
        local costStr = "gold:" .. goldCost .. ",faith:" .. faithCost .. ",recruit:" .. tostring(canRecruit)
        print("GP|" .. className .. "|" .. indivName .. "|" .. eraName .. "|" .. threshold .. "|" .. claimant .. "|" .. myPoints .. "|" .. ability .. "|" .. costStr .. "|" .. entry.Individual)
    end
    end
end
print("{SENTINEL}")
"""


def build_recruit_great_person(individual_id: int) -> str:
    """Recruit a Great Person with accumulated GP points (InGame context)."""
    individual_id = lua_int(individual_id, "individual_id")
    return f"""
local me = Game.GetLocalPlayer()
local gp = Game.GetGreatPeople()
if not gp:CanRecruitPerson(me, {individual_id}) then
    local ind = GameInfo.GreatPersonIndividuals[{individual_id}]
    local name = ind and Locale.Lookup(ind.Name) or "unknown"
    {_bail_lua('"ERR:CANNOT_RECRUIT|Not enough GP points to recruit " .. name')}
end
local kParams = {{}}
kParams[PlayerOperations.PARAM_GREAT_PERSON_INDIVIDUAL_TYPE] = {individual_id}
if UI.RequestPlayerOperation(me, PlayerOperations.RECRUIT_GREAT_PERSON, kParams)==false then {_bail("ERR:GP_REFUSED|Check get_great_people.")} end
local ind = GameInfo.GreatPersonIndividuals[{individual_id}]
local name = ind and Locale.Lookup(ind.Name) or "unknown"
print("OK:RECRUIT_REQUESTED|" .. name)
print("{SENTINEL}")
"""


def build_patronize_great_person(
    individual_id: int, yield_type: str = "YIELD_GOLD"
) -> str:
    """Buy a Great Person with gold or faith (InGame context)."""
    lua_ident(yield_type, "yield_type")
    if yield_type not in ("YIELD_GOLD", "YIELD_FAITH"):
        return _bail("ERR:INVALID_YIELD|Use YIELD_GOLD or YIELD_FAITH for patronage.")
    yield_idx = "YieldTypes.GOLD" if yield_type == "YIELD_GOLD" else "YieldTypes.FAITH"
    individual_id = lua_int(individual_id, "individual_id")
    return f"""
local me = Game.GetLocalPlayer()
local gp = Game.GetGreatPeople()
if not gp:CanPatronizePerson(me, {individual_id}, {yield_idx}) then
    local ind = GameInfo.GreatPersonIndividuals[{individual_id}]
    local name = ind and Locale.Lookup(ind.Name) or "unknown"
    local cost = gp:GetPatronizeCost(me, {individual_id}, {yield_idx}) or "?"
    {_bail_lua(f'"ERR:CANNOT_PATRONIZE|Cannot buy " .. name .. " (cost: " .. cost .. " {yield_type.replace("YIELD_", "").lower()})"')}
end
local kParams = {{}}
kParams[PlayerOperations.PARAM_GREAT_PERSON_INDIVIDUAL_TYPE] = {individual_id}
kParams[PlayerOperations.PARAM_YIELD_TYPE] = {yield_idx}
local ind = GameInfo.GreatPersonIndividuals[{individual_id}]
local name = ind and Locale.Lookup(ind.Name) or "unknown"
local cost = gp:GetPatronizeCost(me, {individual_id}, {yield_idx})
if type(cost)~="number" or cost<0 then {_bail("ERR:PRICE_UNCONFIRMED|Check get_great_people.")} end
if UI.RequestPlayerOperation(me, PlayerOperations.PATRONIZE_GREAT_PERSON, kParams)==false then {_bail("ERR:GP_REFUSED|Check get_great_people.")} end
print("OK:PATRONIZE_REQUESTED|" .. name .. "|cost:" .. cost .. " {yield_type.replace("YIELD_", "").lower()}")
print("{SENTINEL}")
"""


def build_reject_great_person(individual_id: int) -> str:
    """Pass on a Great Person (costs faith). InGame context."""
    individual_id = lua_int(individual_id, "individual_id")
    return f"""
local me = Game.GetLocalPlayer()
local gp = Game.GetGreatPeople()
if not gp:CanRejectPerson(me, {individual_id}) then
    local ind = GameInfo.GreatPersonIndividuals[{individual_id}]
    local name = ind and Locale.Lookup(ind.Name) or "unknown"
    {_bail_lua('"ERR:CANNOT_REJECT|Cannot reject " .. name')}
end
local cost = gp:GetRejectCost(me, {individual_id})
local kParams = {{}}
kParams[PlayerOperations.PARAM_GREAT_PERSON_INDIVIDUAL_TYPE] = {individual_id}
if UI.RequestPlayerOperation(me, PlayerOperations.REJECT_GREAT_PERSON, kParams)==false then {_bail("ERR:GP_REFUSED|Check get_great_people.")} end
local ind = GameInfo.GreatPersonIndividuals[{individual_id}]
local name = ind and Locale.Lookup(ind.Name) or "unknown"
print("OK:REJECT_REQUESTED|" .. name .. "|faith_cost:" .. cost)
print("{SENTINEL}")
"""


def build_activate_great_person(unit_index: int) -> str:
    """Activate a Great Person on their matching district (InGame context).

    Great Prophets use UNITOPERATION_FOUND_RELIGION instead of the generic
    UNITCOMMAND_ACTIVATE_GREAT_PERSON used by all other Great People.
    """
    return f"""
{_lua_get_unit(unit_index)}
local uInfo = GameInfo.Units[unit:GetType()]
local uName = uInfo and uInfo.UnitType or "UNKNOWN"
local ux, uy = unit:GetX(), unit:GetY()

-- Great Prophets use a different activation path
if uName == "UNIT_GREAT_PROPHET" then
    local opRow = GameInfo.UnitOperations["UNITOPERATION_FOUND_RELIGION"]
    if not opRow then {_bail("ERR:CANNOT_ACTIVATE|UNITOPERATION_FOUND_RELIGION not found in GameInfo")} end
    local params = {{}}
    params[UnitOperationTypes.PARAM_X] = ux
    params[UnitOperationTypes.PARAM_Y] = uy
    local canStart = UnitManager.CanStartOperation(unit, opRow.Hash, nil, params, true)
    if not canStart then
        {_bail_lua('"ERR:CANNOT_ACTIVATE|Great Prophet must be on a completed Holy Site with moves remaining (at " .. ux .. "," .. uy .. ")"')}
    end
    if UnitManager.RequestOperation(unit, opRow.Hash, params) == false then
        {_bail("ERR:CANNOT_ACTIVATE|Check get_units and get_religion_spread.")}
    end
    print("OK:PROPHET_REQUESTED|Check get_religion_beliefs and found_religion. Founding is not yet verified.")
    print("{SENTINEL}"); return
end

-- All other Great People: standard activation command
local cmdHash = GameInfo.UnitCommands["UNITCOMMAND_ACTIVATE_GREAT_PERSON"].Hash
local can, failTable = UnitManager.CanStartCommand(unit, cmdHash, nil, true)
if not can then
    -- Extract game's own requirement strings from the failure table.
    -- Structure: top-level strings are category names (skip); nested tables hold
    -- sequential string arrays — requirements ("Must be...") and effect descriptions.
    local requirements = {{}}
    if failTable then
        for _, v in pairs(failTable) do
            if type(v) == "table" then
                for _, s in pairs(v) do
                    if type(s) == "string" and s ~= "" then
                        -- Strip icon codes like [ICON_GreatWork_Artifact]
                        local clean = s:gsub("%[ICON_[^%]]*%]", ""):gsub("[ \\t\\n\\r]+", " "):match("^ *(.-) *$")
                        if clean and clean ~= "" then
                            table.insert(requirements, clean)
                        end
                    end
                end
            end
        end
    end
    -- Also gather valid activation tiles as a fallback hint
    local gp = unit:GetGreatPerson()
    local charges = gp and gp:GetActionCharges() or -1
    local validTiles = {{}}
    if gp then
        local ok, plots = pcall(function() return gp:GetActivationHighlightPlots() end)
        if ok and plots then
            for i = 1, math.min(#plots, 5) do
                local vPlot = Map.GetPlotByIndex(plots[i])
                if vPlot then
                    local vdt = vPlot:GetDistrictType()
                    local vdtName = "none"
                    if vdt >= 0 then
                        local vdInfo = GameInfo.Districts[vdt]
                        if vdInfo then vdtName = vdInfo.DistrictType end
                    end
                    table.insert(validTiles, vPlot:GetX() .. "," .. vPlot:GetY() .. "=" .. vdtName)
                end
            end
        end
    end
    local reqStr = #requirements > 0 and " Requirements: " .. table.concat(requirements, "; ") or ""
    local tilesStr = #validTiles > 0 and " Valid tiles: " .. table.concat(validTiles, "; ") or " No valid activation tiles found."
    local classStr = ""
    local classHint = ""
    pcall(function()
        local individual=gp and GameInfo.GreatPersonIndividuals[gp:GetIndividual()]
        local gpClass=individual and individual.GreatPersonClassType
        if gpClass then
            classStr = " class=" .. gpClass
            if gpClass == "GREAT_PERSON_CLASS_WRITER" or gpClass == "GREAT_PERSON_CLASS_ARTIST" or gpClass == "GREAT_PERSON_CLASS_MUSICIAN" then
                classHint = " Hint: Must be on a city center with an empty Great Work slot of the matching type."
            end
        end
    end)
    {_bail_lua('"ERR:CANNOT_ACTIVATE|" .. Locale.Lookup(unit:GetName()) .. " (" .. uName .. ")" .. classStr .. " at (" .. ux .. "," .. uy .. ") charges=" .. charges .. "." .. reqStr .. tilesStr .. classHint')}
end
local uid, charges = unit:GetID(), -1
pcall(function() charges = unit:GetGreatPerson():GetActionCharges() or -1 end)
{watch_charge("GREAT_PERSON")}
if UnitManager.RequestCommand(unit, cmdHash, {{}}) == false then
    q.close()
    {_bail("ERR:CANNOT_ACTIVATE|Check get_units.")}
end
print("OK:CHARGE_REQUESTED|GREAT_PERSON|" .. uid .. "|" .. charges .. "|" .. uName .. " at (" .. ux .. "," .. uy .. ")" .. "|turn=" .. q.turn)
print("{SENTINEL}")
"""


def parse_great_people_response(lines: list[str]) -> list[GreatPersonInfo]:
    """Parse GP| lines from build_great_people_query."""
    results: list[GreatPersonInfo] = []
    for line in lines:
        if line.startswith("GP|"):
            parts = line.split("|")
            if len(parts) >= 7:
                ability = parts[7] if len(parts) >= 8 else ""
                gold_cost = 0
                faith_cost = 0
                can_recruit = False
                individual_id = 0
                if len(parts) >= 10:
                    cost_str = parts[8]  # "gold:X,faith:Y,recruit:true/false"
                    for kv in cost_str.split(","):
                        k, _, v = kv.partition(":")
                        if k == "gold":
                            gold_cost = _int(v) if v else 0
                        elif k == "faith":
                            faith_cost = _int(v) if v else 0
                        elif k == "recruit":
                            can_recruit = v == "true"
                    individual_id = _int(parts[9])
                results.append(
                    GreatPersonInfo(
                        class_name=parts[1],
                        individual_name=parts[2],
                        era_name=parts[3],
                        cost=_int(parts[4]),
                        claimant=parts[5],
                        player_points=_int(parts[6]),
                        ability=ability,
                        gold_cost=gold_cost,
                        faith_cost=faith_cost,
                        can_recruit=can_recruit,
                        individual_id=individual_id,
                    )
                )
    return results


def build_gp_advisor_query(unit_index: int) -> str:
    """Resolve the exact individual first. Class districts only earn points."""
    index = lua_int(unit_index)
    if not 0 <= index <= 0xFFFFFFFF:
        raise ValueError("Invalid Great Person unit ID")
    # The original diagnostic took a low index. Support it on builds where
    # the manager wants a full ID, but never downgrade a full ID to a slot.
    lookup = (
        _lua_get_unit(index)
        if index >= 65536
        else f"""
local me=Game.GetLocalPlayer()
local unit=nil
for _,candidate in Players[me]:GetUnits():Members() do
    if candidate:GetID()%65536=={index} then
        if unit then {_bail("ERR:AMBIGUOUS_UNIT|Use the full ID from get_units.")} end
        unit=candidate
    end
end
if not unit then {_bail("ERR:UNIT_NOT_FOUND|Check get_units for the current ID.")} end
"""
    )
    return (
        lookup
        + """
local info=GameInfo.Units[unit:GetType()]
local gp=unit:GetGreatPerson()
local person=nil
pcall(function()
    if gp and (not gp.IsGreatPerson or gp:IsGreatPerson()) then
        person=GameInfo.GreatPersonIndividuals[gp:GetIndividual()]
    end
end)
local class=person and person.GreatPersonClassType
if not class and info then
    pcall(function()
        for row in GameInfo.GreatPersonClasses() do
            if row.UnitType==info.UnitType then class=row.GreatPersonClassType; break end
        end
    end)
    if not class then
        local suffix=string.match(info.UnitType,"^UNIT_GREAT_(%u+)$")
        if suffix then class="GREAT_PERSON_CLASS_"..suffix end
    end
end
if not class or class=="" then
    print("ERR:NOT_A_GREAT_PERSON|No Great Person class matched this unit.")
    print("{SENTINEL}");return
end
local function clean(value)
    return tostring(value or ""):gsub("[|%z\\001-\\031]"," ")
end
local x,y=unit:GetX(),unit:GetY()
local charges=-1
pcall(function() charges=gp:GetActionCharges() or -1 end)
local district=person and person.ActionRequiresCompletedDistrictType
local wonder=person and (person.ActionRequiresIncompleteWonder==true or person.ActionRequiresIncompleteWonder==1)
local target=wonder and "INCOMPLETE_WONDER" or district or "INDIVIDUAL_RULES"
local name=clean(Locale.Lookup(unit:GetName()))
print(table.concat({"GP_INFO",name,class,target,x,y,charges,unit:GetID()},"|"))
local canHere=false
pcall(function()
    local ok,reasons
    if class=="GREAT_PERSON_CLASS_PROPHET" then
        local params={[UnitOperationTypes.PARAM_X]=x,[UnitOperationTypes.PARAM_Y]=y}
        ok,reasons=UnitManager.CanStartOperation(unit,GameInfo.UnitOperations["UNITOPERATION_FOUND_RELIGION"].Hash,nil,params,true)
    else
        local command=GameInfo.UnitCommands["UNITCOMMAND_ACTIVATE_GREAT_PERSON"]
        ok,reasons=UnitManager.CanStartCommand(unit,command.Hash,nil,true)
    end
    if type(ok)=="boolean" then
        canHere=ok
        print("GP_CURRENT|"..tostring(ok))
    end
    if not ok and type(reasons)=="table" then
        for _,group in pairs(reasons) do
            if type(group)=="table" then
                for _,reason in pairs(group) do
                    if type(reason)=="string" and reason~="" then print("GP_HINT|"..clean(reason)) end
                end
            end
        end
    end
end)
if person and person.ActionEffectTextOverride and person.ActionEffectTextOverride~="" then
    pcall(function() print("GP_HINT|"..clean(Locale.Lookup(person.ActionEffectTextOverride))) end)
end
local highlighted={}
pcall(function()
    local vis=PlayersVisibility[me]
    for _,id in ipairs(gp:GetActivationHighlightPlots() or {}) do
        if vis:IsRevealed(id) and not highlighted[id] then
            local plot=Map.GetPlotByIndex(id)
            if plot then
                highlighted[id]=true
                print("GP_PLOT|"..plot:GetX().."|"..plot:GetY())
            end
        end
    end
end)
local yields={SCIENTIST="SCIENCE",ENGINEER="PRODUCTION",MERCHANT="GOLD",WRITER="CULTURE",
    ARTIST="CULTURE",MUSICIAN="CULTURE",PROPHET="FAITH",GENERAL="PRODUCTION",ADMIRAL="GOLD"}
local metric=yields[class:gsub("^GREAT_PERSON_CLASS_","")]
local cultural=metric=="CULTURE"
for _,city in Players[me]:GetCities():Members() do
    local function report(dx,dy)
        local d=Map.GetPlotDistance(x,y,dx,dy)
        local yield=0
        if metric then
            pcall(function() yield=city:GetYield(GameInfo.Yields["YIELD_"..metric].Index) or 0 end)
        end
        local available,total=-1,-1
        if cultural then
            pcall(function()
                local b=city:GetBuildings()
                local used,count=0,0
                for row in GameInfo.Buildings() do
                    if b:HasBuilding(row.Index) then
                        for slot=0,b:GetNumGreatWorkSlots(row.Index)-1 do
                            count=count+1
                            local work=b:GetGreatWorkInSlot(row.Index,slot)
                            if work and work>=0 then used=used+1 end
                        end
                    end
                end
                available,total=count-used,count
            end)
        end
        local active=dx==x and dy==y and canHere
        print(table.concat({"GP_CITY",clean(Locale.Lookup(city:GetName())),city:GetID(),
            dx,dy,tostring(active),d,yield,available,total},"|"))
    end
    pcall(function()
        if not wonder and (district=="DISTRICT_CITY_CENTER" or (not district and cultural)) then
            report(city:GetX(),city:GetY())
        elseif district and not wonder then
            for _,obj in city:GetDistricts():Members() do
                local row=GameInfo.Districts[obj:GetType()]
                local plot=Map.GetPlot(obj:GetX(),obj:GetY())
                if row and (row.DistrictType==district or (plot and highlighted[plot:GetIndex()]))
                   and (not obj.IsComplete or obj:IsComplete()) and not obj:IsPillaged() then
                    report(obj:GetX(),obj:GetY())
                end
            end
        end
    end)
end
print("{SENTINEL}")
""".replace("{SENTINEL}", SENTINEL)
    )


def parse_gp_advisor_response(lines: list[str]) -> GPAdvisorResult | None:
    """Parse GP_INFO and GP_CITY lines from build_gp_advisor_query."""
    gp_name = ""
    gp_class = ""
    target_district = ""
    gp_x = 0
    gp_y = 0
    charges = -1
    cities: list[GPAdvisorCity] = []
    uid = None
    current = None
    hints = []
    highlights = []
    for line in lines:
        if line.startswith("ERR:"):
            raise ValueError(line[4:])
        if line.startswith("GP_INFO|"):
            parts = line.split("|")
            if len(parts) >= 7:
                gp_name = parts[1]
                gp_class = parts[2]
                target_district = parts[3]
                gp_x = int(parts[4])
                gp_y = int(parts[5])
                charges = int(parts[6])
                if len(parts) > 7:
                    uid = int(parts[7])
        elif line in {"GP_CURRENT|true", "GP_CURRENT|false"}:
            current = line == "GP_CURRENT|true"
        elif line.startswith("GP_PLOT|"):
            _, x, y = line.split("|")
            highlights.append((int(x), int(y)))
        elif line.startswith("GP_HINT|"):
            hint = line.split("|", 1)[1]
            if hint and hint not in hints:
                hints.append(hint)
        elif line.startswith("GP_CITY|"):
            parts = line.split("|")
            if len(parts) >= 10:
                try:
                    cities.append(
                        GPAdvisorCity(
                            city_name=parts[1],
                            city_id=int(parts[2]),
                            district_x=int(parts[3]),
                            district_y=int(parts[4]),
                            can_activate=parts[5] == "true",
                            distance=int(parts[6]),
                            city_yield=_int(parts[7]),
                            slots_free=int(parts[8]),
                            slots_total=int(parts[9]),
                        )
                    )
                except (ValueError, IndexError):
                    continue

    if not gp_name:
        return None
    return GPAdvisorResult(
        gp_name=gp_name,
        gp_class=gp_class,
        target_district=target_district,
        gp_x=gp_x,
        gp_y=gp_y,
        charges=charges,
        cities=cities,
        unit_id=uid,
        can_activate_here=current,
        hints=hints,
        highlights=highlights,
    )
