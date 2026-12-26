"""Religion domain — Lua builders and parsers."""

from __future__ import annotations

from civ_mcp.lua._helpers import (
    _LUA_WINNER,
    SENTINEL,
    _bail,
    _bail_lua,
    _lua_get_unit,
    lua_ident,
)
from civ_mcp.lua.charges import watch_charge
from civ_mcp.lua.models import (
    BeliefInfo,
    CityReligionInfo,
    PantheonStatus,
    ReligionBeliefOption,
    ReligionFoundingStatus,
    ReligionStatus,
    ReligionSummary,
)
from civ_mcp.lua.overview import parse_gameover_response


def build_pantheon_status_query() -> str:
    """Get pantheon status and available beliefs (InGame context)."""
    return """
local me = Game.GetLocalPlayer()
local pReligion = Players[me]:GetReligion()
local currentPantheon = pReligion:GetPantheon()
local faith = pReligion:GetFaithBalance()
local hasPantheon = currentPantheon >= 0
local beliefName = "None"
local beliefType = "None"
if hasPantheon then
    local entry = GameInfo.Beliefs[currentPantheon]
    if entry then
        beliefType = entry.BeliefType
        beliefName = Locale.Lookup(entry.Name)
    end
end
print("STATUS|" .. (hasPantheon and "1" or "0") .. "|" .. beliefType .. "|" .. beliefName:gsub("|","/") .. "|" .. string.format("%.1f", faith))
if not hasPantheon then
    local taken = {}
    for i = 0, 62 do
        if Players[i] and Players[i]:IsAlive() and i ~= me then
            local ok, pan = pcall(function() return Players[i]:GetReligion():GetPantheon() end)
            if ok and pan and pan >= 0 then taken[pan] = true end
        end
    end
    for belief in GameInfo.Beliefs() do
        if belief.BeliefClassType == "BELIEF_CLASS_PANTHEON" and not taken[belief.Index] then
            local name = Locale.Lookup(belief.Name):gsub("|","/")
            local desc = Locale.Lookup(belief.Description):gsub("|","/"):gsub("\\n", " ")
            print("BELIEF|" .. belief.BeliefType .. "|" .. name .. "|" .. desc)
        end
    end
end
print("{SENTINEL}")
""".replace("{SENTINEL}", SENTINEL)


def build_choose_pantheon(belief_type: str) -> str:
    """Found a pantheon with the specified belief (InGame context)."""
    lua_ident(belief_type, "belief_type")
    return f"""
local me = Game.GetLocalPlayer()
local pReligion = Players[me]:GetReligion()
if pReligion:GetPantheon() >= 0 then {_bail("ERR:ALREADY_HAS_PANTHEON|You already have a pantheon")} end
local belief = GameInfo.Beliefs["{belief_type}"]
if belief == nil then {_bail(f"ERR:BELIEF_NOT_FOUND|{belief_type}")} end
local gameRel=Game.GetReligion()
if belief.BeliefClassType~="BELIEF_CLASS_PANTHEON" or not pReligion:CanCreatePantheon()
    or gameRel:IsInSomeReligion(belief.Index) or gameRel:IsInSomePantheon(belief.Index) then
    {_bail("ERR:PANTHEON_UNAVAILABLE|Check get_pantheon_beliefs. No belief selected.")}
end
local params = {{}}
params[PlayerOperations.PARAM_BELIEF_TYPE] = belief.Hash
params[PlayerOperations.PARAM_INSERT_MODE] = PlayerOperations.VALUE_EXCLUSIVE
if UI.RequestPlayerOperation(me, PlayerOperations.FOUND_PANTHEON, params)==false then
    {_bail("ERR:PANTHEON_REFUSED|Check get_pantheon_beliefs.")}
end
print("OK:PANTHEON_REQUESTED|" .. Locale.Lookup(belief.Name))
print("{SENTINEL}")
"""


def build_religion_beliefs_query() -> str:
    """Get religion founding status, available religions, and beliefs by class (InGame context)."""
    return """
local me = Game.GetLocalPlayer()
local pRel = Players[me]:GetReligion()
local relCreated = pRel:GetReligionTypeCreated()
local faith = pRel:GetFaithBalance()
local pantheon = pRel:GetPantheon()

-- Current religion info
if relCreated >= 0 then
    local rRow = GameInfo.Religions[relCreated]
    if rRow then
        print("MYRELIGION|" .. rRow.ReligionType .. "|" .. Locale.Lookup(rRow.Name))
    end
end
print("STATUS|relCreated=" .. relCreated .. "|pantheon=" .. pantheon .. "|faith=" .. string.format("%.0f", faith))

-- A pantheon scan alone misses beliefs in founded religions.
local gameReligion=Game.GetReligion and Game.GetReligion()
local function available(b)
    if type(gameReligion)~="table" and type(gameReligion)~="userdata" then return true end
    return not gameReligion:IsInSomeReligion(b.Index) and not gameReligion:IsInSomePantheon(b.Index)
        and not gameReligion:IsTooManyForReligion(b.Index,relCreated)
end
-- Collect taken beliefs across all players
local takenBeliefs = {}
for i = 0, 62 do
    if Players[i] and Players[i]:IsAlive() then
        pcall(function()
            local pr = Players[i]:GetReligion()
            if pr then
                local pan = pr:GetPantheon()
                if pan >= 0 then takenBeliefs[pan] = true end
            end
        end)
    end
end

-- Collect taken religions
local takenReligions = {}
for i = 0, 62 do
    if Players[i] and Players[i]:IsAlive() then
        pcall(function()
            local pr = Players[i]:GetReligion()
            if pr then
                local rt = pr:GetReligionTypeCreated()
                if rt >= 0 then takenReligions[rt] = true end
            end
        end)
    end
end

-- Available religions (non-custom, not taken)
for row in GameInfo.Religions() do
    if row.ReligionType ~= "RELIGION_PANTHEON" and not row.ReligionType:find("CUSTOM") and not takenReligions[row.Index] then
        print("RELIGION|" .. row.ReligionType .. "|" .. Locale.Lookup(row.Name))
    end
end

-- Available beliefs by class (excluding pantheon and taken)
local classes = {"BELIEF_CLASS_FOLLOWER", "BELIEF_CLASS_FOUNDER", "BELIEF_CLASS_ENHANCER", "BELIEF_CLASS_WORSHIP"}
for _, cls in ipairs(classes) do
    for belief in GameInfo.Beliefs() do
        if belief.BeliefClassType == cls and not takenBeliefs[belief.Index] and available(belief) then
            local name = Locale.Lookup(belief.Name):gsub("|", "/")
            local desc = Locale.Lookup(belief.Description):gsub("|", "/"):gsub("\\n", " ")
            print("BELIEF|" .. cls .. "|" .. belief.BeliefType .. "|" .. name .. "|" .. desc)
        end
    end
end
print("{SENTINEL}")
""".replace("{SENTINEL}", SENTINEL)


def parse_religion_beliefs_response(lines: list[str]) -> ReligionFoundingStatus:
    """Parse the output of build_religion_beliefs_query."""
    status = ReligionFoundingStatus(
        has_religion=False,
        religion_type=None,
        religion_name=None,
        pantheon_index=-1,
        faith_balance=0.0,
    )
    for line in lines:
        if line.startswith("MYRELIGION|"):
            parts = line.split("|", 2)
            status.has_religion = True
            status.religion_type = parts[1]
            status.religion_name = parts[2] if len(parts) > 2 else parts[1]
        elif line.startswith("STATUS|"):
            for kv in line[7:].split("|"):
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    if k == "relCreated":
                        status.has_religion = int(v) >= 0
                    elif k == "pantheon":
                        status.pantheon_index = int(v)
                    elif k == "faith":
                        status.faith_balance = float(v)
        elif line.startswith("RELIGION|"):
            parts = line.split("|", 2)
            if len(parts) >= 3:
                status.available_religions.append((parts[1], parts[2]))
        elif line.startswith("BELIEF|"):
            parts = line.split("|", 4)
            if len(parts) >= 5:
                cls = parts[1]
                opt = ReligionBeliefOption(
                    belief_class=cls,
                    belief_type=parts[2],
                    name=parts[3],
                    description=parts[4],
                )
                status.beliefs_by_class.setdefault(cls, []).append(opt)
    return status


def build_found_religion(
    religion_type: str, follower_belief: str, founder_belief: str
) -> str:
    """Found a religion with chosen name and beliefs (InGame context).

    Requires Great Prophet already activated on Holy Site (UNITOPERATION_FOUND_RELIGION).
    """
    lua_ident(religion_type, "religion_type")
    lua_ident(follower_belief, "follower_belief")
    lua_ident(founder_belief, "founder_belief")
    return f"""
local me = Game.GetLocalPlayer()
local pRel = Players[me]:GetReligion()
if pRel:GetReligionTypeCreated() >= 0 then
    {_bail("ERR:ALREADY_FOUNDED|You already have a religion")}
end
local relRow = GameInfo.Religions["{religion_type}"]
if not relRow then {_bail(f"ERR:RELIGION_NOT_FOUND|{religion_type}")} end
local follower = GameInfo.Beliefs["{follower_belief}"]
if not follower then {_bail(f"ERR:BELIEF_NOT_FOUND|{follower_belief}")} end
local founder = GameInfo.Beliefs["{founder_belief}"]
if not founder then {_bail(f"ERR:BELIEF_NOT_FOUND|{founder_belief}")} end

local gameRel=Game.GetReligion()
if relRow.Pantheon or relRow.RequiresCustomName or gameRel:HasBeenFounded(relRow.Index)
    or pRel:GetNumBeliefsEarned()<2 then
    {_bail("ERR:RELIGION_UNAVAILABLE|Check get_religion_beliefs and Great Prophet activation.")}
end
if follower.BeliefClassType~="BELIEF_CLASS_FOLLOWER" or
    (founder.BeliefClassType~="BELIEF_CLASS_FOUNDER" and founder.BeliefClassType~="BELIEF_CLASS_ENHANCER"
     and founder.BeliefClassType~="BELIEF_CLASS_WORSHIP") then
    {_bail("ERR:BELIEF_CLASS|Choose a follower and a different belief class.")}
end
for _,b in ipairs({{follower,founder}}) do
    if gameRel:IsInSomeReligion(b.Index) or gameRel:IsInSomePantheon(b.Index)
        or gameRel:IsTooManyForReligion(b.Index,pRel:GetReligionTypeCreated()) then
        {_bail("ERR:BELIEF_UNAVAILABLE|Check get_religion_beliefs. Nothing sent.")}
    end
end
local ops=PlayerOperations
if not ops.ADD_BELIEF or not ops.PARAM_BELIEF_TYPE or not ops.PARAM_INSERT_MODE
    or not ops.VALUE_EXCLUSIVE or not ops.FOUND_RELIGION or not ops.PARAM_RELIGION_TYPE then
    {_bail("ERR:RELIGION_API_UNAVAILABLE|Nothing sent.")}
end
local function send(op,key,value)
    return UI.RequestPlayerOperation(me,op,{{[key]=value,[ops.PARAM_INSERT_MODE]=ops.VALUE_EXCLUSIVE}})~=false
end
if not send(ops.FOUND_RELIGION,ops.PARAM_RELIGION_TYPE,relRow.Hash) then
    {_bail("ERR:RELIGION_REFUSED|Check get_religion_beliefs. No beliefs sent.")}
end
for _,b in ipairs({{follower,founder}}) do
    if not send(ops.ADD_BELIEF,ops.PARAM_BELIEF_TYPE,b.Hash) then
        {_bail("ERR:RELIGION_UNCONFIRMED|Religion or beliefs may be partially applied. Do not repeat.")}
    end
end
print("OK:RELIGION_REQUESTED|" .. Locale.Lookup(relRow.Name) .. "|" .. Locale.Lookup(follower.Name) .. "|" .. Locale.Lookup(founder.Name))
print("{SENTINEL}")
"""


def build_spread_religion(unit_index: int) -> str:
    """Spread religion at the current tile (InGame context).

    Works for Missionaries and Apostles. Consumes a spread charge.
    """
    return f"""
{_lua_get_unit(unit_index)}
local ux, uy = unit:GetX(), unit:GetY()
local uInfo = GameInfo.Units[unit:GetType()]
local uName = uInfo and uInfo.UnitType or "UNKNOWN"
local charges = unit:GetSpreadCharges()
if charges <= 0 then
    {_bail_lua('"ERR:NO_CHARGES|" .. uName .. " has no spread charges remaining"')}
end
if unit:GetMovesRemaining() <= 0 then
    {_bail_lua('"ERR:NO_MOVES|" .. uName .. " has no moves remaining — wait until next turn"')}
end
local opRow = GameInfo.UnitOperations["UNITOPERATION_SPREAD_RELIGION"]
if not opRow then {_bail("ERR:CANNOT_SPREAD|UNITOPERATION_SPREAD_RELIGION not found in GameInfo")} end
local params = {{}}
params[UnitOperationTypes.PARAM_X] = ux
params[UnitOperationTypes.PARAM_Y] = uy
local canStart = UnitManager.CanStartOperation(unit, opRow.Hash, nil, params, true)
if not canStart then
    {_bail_lua('"ERR:CANNOT_SPREAD|Cannot spread religion here (" .. ux .. "," .. uy .. "). Must be in or adjacent to a city with a different majority religion."')}
end
local uid = unit:GetID()
{watch_charge("SPREAD")}
if UnitManager.RequestOperation(unit, opRow.Hash, params) == false then
    q.close()
    {_bail("ERR:CANNOT_SPREAD|Check get_units and get_religion_spread.")}
end
print("OK:CHARGE_REQUESTED|SPREAD|" .. uid .. "|" .. charges .. "|" .. uName .. " at (" .. ux .. "," .. uy .. ")" .. "|turn=" .. q.turn)
print("{SENTINEL}")
"""


def parse_pantheon_status_response(lines: list[str]) -> PantheonStatus:
    """Parse STATUS| and BELIEF| lines from build_pantheon_status_query."""
    has_pantheon = False
    current_belief = None
    current_belief_name = None
    faith_balance = 0.0
    beliefs: list[BeliefInfo] = []

    for line in lines:
        if line.startswith("STATUS|"):
            parts = line.split("|")
            if len(parts) >= 5:
                has_pantheon = parts[1] == "1"
                current_belief = parts[2] if parts[2] != "None" else None
                current_belief_name = parts[3] if parts[3] != "None" else None
                faith_balance = float(parts[4])
        elif line.startswith("BELIEF|"):
            parts = line.split("|")
            if len(parts) >= 4:
                beliefs.append(
                    BeliefInfo(
                        belief_type=parts[1],
                        name=parts[2],
                        description=parts[3],
                    )
                )

    return PantheonStatus(
        has_pantheon=has_pantheon,
        current_belief=current_belief,
        current_belief_name=current_belief_name,
        faith_balance=faith_balance,
        available_beliefs=beliefs,
    )


# WorldRankings uses team progress for the victory meter, but counts
# majorities by religion ID for its spread breakdown. These can disagree
# even on the turn the engine awards victory. Keep both in one snapshot.
_LUA_RELIGION_STANDINGS = (
    _LUA_WINNER
    + """
if winTeam >= 0 then emitWinner() end
do
    local enabled, progress = "", ""
    pcall(function()
        local active = Game.IsVictoryEnabled("VICTORY_RELIGIOUS")
        if active ~= nil then enabled = active and "1" or "0" end
    end)
    if winTeam < 0 and enabled ~= "0" then
        pcall(function()
            local fraction = Game.GetVictoryProgressForTeam("VICTORY_RELIGIOUS", Players[me]:GetTeam())
            if type(fraction) == "number" and fraction >= 0 and fraction <= 1 then
                progress = tostring(fraction)
            end
        end)
    end
    print("RSTATE|" .. me .. "|" .. enabled .. "|" .. progress)
    local founded = Players[me]:GetReligion():GetReligionTypeCreated()
    local totals, majors = {}, 0
    if founded and founded >= 0 then totals[founded] = 0 end
    for i = 0, 62 do
        local p = Players[i]
        if p and p:IsMajor() and p:IsAlive() then
            majors = majors + 1
            local religion = p:GetReligion():GetReligionInMajorityOfCities()
            if religion and religion >= 0 then
                totals[religion] = (totals[religion] or 0) + 1
            end
        end
    end
    for id, count in pairs(totals) do
        local row = GameInfo.Religions[id]
        if row and row.ReligionType ~= "RELIGION_PANTHEON" then
            local name = Locale.Lookup(row.Name):gsub("|", "/")
            print("RSUMMARY|" .. name .. "|" .. count .. "|" .. majors .. "|" .. (id == founded and "1" or "0"))
        end
    end
end
"""
)


def build_religion_status_query() -> str:
    """InGame: per-city religion status for all visible cities."""
    return (
        _LUA_RELIGION_STANDINGS
        + """
local pVis = PlayersVisibility[me]
local pDiplo = Players[me]:GetDiplomacy()
for pid = 0, 62 do
    local p = Players[pid]
    if p and p:IsMajor() and p:IsAlive() then
        if pid == me or pDiplo:HasMet(pid) then
            local cfg = PlayerConfigurations[pid]
            local civName = Locale.Lookup(cfg:GetCivilizationShortDescription())
            for _, c in p:GetCities():Members() do
                local cx, cy = c:GetX(), c:GetY()
                if pid == me or pVis:IsRevealed(cx, cy) then
                    local cityName = Locale.Lookup(c:GetName())
                    local cityRel = c:GetReligion()
                    local majRel = cityRel:GetMajorityReligion()
                    local relName = "none"
                    if majRel >= 0 then
                        local r = GameInfo.Religions[majRel]
                        if r then relName = Locale.Lookup(r.Name) end
                    end
                    local pop = c:GetPopulation()
                    local followers = ""
                    local rels = cityRel:GetReligionsInCity()
                    if rels then
                        local parts = {}
                        for _, r in ipairs(rels) do
                            if r.Religion >= 0 then
                                local rn = GameInfo.Religions[r.Religion]
                                local rName = rn and Locale.Lookup(rn.Name) or "Unknown"
                                table.insert(parts, rName .. ":" .. r.Followers)
                            end
                        end
                        followers = table.concat(parts, ",")
                    end
                    print("RCITY|" .. pid .. "|" .. civName .. "|" .. cityName .. "|" .. relName .. "|" .. pop .. "|" .. followers)
                end
            end
        end
    end
end
print("{SENTINEL}")
""".replace("{SENTINEL}", SENTINEL)
    )


def parse_religion_status_response(lines: list[str]) -> ReligionStatus:
    cities: list[CityReligionInfo] = []
    summary: list[ReligionSummary] = []
    status = ReligionStatus(
        cities=cities, summary=summary, game_over=parse_gameover_response(lines)
    )
    for line in lines:
        if line.startswith("RSTATE|"):
            parts = line.split("|")
            if len(parts) >= 4:
                status.local_player_id = int(parts[1])
                status.victory_enabled = {"1": True, "0": False}.get(parts[2])
                if parts[3]:
                    status.team_progress = float(parts[3])
        elif line.startswith("RCITY|"):
            parts = line.split("|")
            if len(parts) >= 7:
                followers: dict[str, int] = {}
                if parts[6]:
                    for entry in parts[6].split(","):
                        name, _, count = entry.rpartition(":")
                        if name and count:
                            try:
                                followers[name] = int(count)
                            except ValueError:
                                pass
                cities.append(
                    CityReligionInfo(
                        player_id=int(parts[1]),
                        civ_name=parts[2],
                        city_name=parts[3],
                        majority_religion=parts[4],
                        population=int(parts[5]),
                        followers=followers,
                    )
                )
        elif line.startswith("RSUMMARY|"):
            parts = line.split("|")
            if len(parts) >= 4:
                summary.append(
                    ReligionSummary(
                        religion_name=parts[1],
                        civs_with_majority=int(parts[2]),
                        total_majors=int(parts[3]),
                        founded_by_us=len(parts) > 4 and parts[4] == "1",
                    )
                )
    return status
