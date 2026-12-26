"""World Congress domain — Lua builders and parsers."""

from __future__ import annotations

from civ_mcp.lua._helpers import (
    SENTINEL,
    _bail,
    _require_feature,
    lua_int,
    raise_if_unsupported,
)
from civ_mcp.lua.models import CongressProposal, CongressResolution, WorldCongressStatus


def build_world_congress_query() -> str:
    """Get World Congress status, resolutions, and proposals (InGame context)."""
    return f"""
{_require_feature("world_congress")}
local me = Game.GetLocalPlayer()
local pDiplo = Players[me]:GetDiplomacy()
local wc = Game.GetWorldCongress()
if not wc then {_bail("ERR:NO_WORLD_CONGRESS|World Congress not available yet")} end
local inSession = wc:IsInSession()
local meeting = wc:GetMeetingStatus()
local turnsLeft = meeting and meeting.TurnsLeft or -1
local favor = Players[me]:GetFavor()
local costs = wc:GetVotesandFavorCost(me)
local maxVotes = costs.MaxVotes or 5
local costStr = ""
for i = 0, maxVotes do
    if i > 0 then costStr = costStr .. "," end
    costStr = costStr .. tostring(costs[i] or 0)
end
print("WC_STATUS|" .. tostring(inSession) .. "|" .. turnsLeft .. "|" .. favor .. "|" .. maxVotes .. "|" .. costStr)
local plan = __civmcp_wc_plan
if plan and plan.player == me and plan.turn == Game.GetCurrentGameTurn() then print("WC_PLAN|" .. plan.status) end
local ress = wc:GetResolutions()
if ress then
    for _, res in ipairs(ress) do
        local rType = res.Type
        local gRes = nil
        for row in GameInfo.Resolutions() do
            if row.Hash == rType then gRes = row end
        end
        local typeName = gRes and gRes.ResolutionType or ("HASH_" .. tostring(rType))
        local name = gRes and Locale.Lookup(gRes.Name) or "Unknown"
        local targetKind = gRes and (gRes.TargetKind or "") or ""
        local effectA = gRes and gRes.Effect1Description and Locale.Lookup(gRes.Effect1Description) or ""
        local effectB = gRes and gRes.Effect2Description and Locale.Lookup(gRes.Effect2Description) or ""
        local isPassed = "0"
        local winner = -1
        local chosen = ""
        if not inSession then
            isPassed = "1"
            winner = res.Winner or -1
            if res.ChosenThing then
                if res.TargetType == "PlayerType" then
                    local pid = tonumber(res.ChosenThing)
                    if pid and PlayerConfigurations[pid] and pDiplo:HasMet(pid) then
                        chosen = Locale.Lookup(PlayerConfigurations[pid]:GetCivilizationShortDescription())
                    else
                        chosen = "Unmet Player"
                    end
                else
                    chosen = Locale.Lookup(res.ChosenThing)
                end
            end
        end
        local targets = ""
        if res.PossibleTargets then
            local isPlayerType = (res.TargetType == "PlayerType")
            for ti, tgt in ipairs(res.PossibleTargets) do
                if ti > 1 then targets = targets .. "~" end
                local tName = ""
                local tId = tostring(ti - 1)  -- 0-based index as fallback ID
                if isPlayerType then
                    -- PlayerType: targets are player IDs (numbers)
                    local pid = tonumber(tgt)
                    tId = tostring(pid or (ti - 1))
                    if pid and PlayerConfigurations[pid] and pDiplo:HasMet(pid) then
                        tName = Locale.Lookup(PlayerConfigurations[pid]:GetCivilizationShortDescription())
                    else
                        tName = "Unmet Player"
                    end
                else
                    -- Other types (District, Yield, etc.): targets are LOC key strings
                    local ok, resolved = pcall(Locale.Lookup, tostring(tgt))
                    if ok and resolved then tName = resolved
                    else tName = tostring(tgt) end
                end
                targets = targets .. tId .. ":" .. tName
            end
        end
        effectA = effectA:gsub("|", "/"):gsub("~", "-")
        effectB = effectB:gsub("|", "/"):gsub("~", "-")
        name = name:gsub("|", "/"):gsub("~", "-")
        chosen = chosen:gsub("|", "/"):gsub("~", "-")
        print("WC_RES|" .. rType .. "|" .. typeName .. "|" .. name .. "|" .. targetKind .. "|" .. effectA .. "|" .. effectB .. "|" .. isPassed .. "|" .. winner .. "|" .. chosen .. "|" .. targets)
    end
end
if inSession then
    local props = wc:GetProposals()
    if props then
        for _, prop in ipairs(props) do
            local sid = prop.SenderID or -1
            local tid = prop.TargetID or -1
            local sName = sid >= 0 and Locale.Lookup(PlayerConfigurations[sid]:GetCivilizationShortDescription()) or "Unknown"
            local tName = tid >= 0 and Locale.Lookup(PlayerConfigurations[tid]:GetCivilizationShortDescription()) or "Unknown"
            local pType = prop.Type or 0
            local desc = prop.Description and Locale.Lookup(prop.Description) or ""
            desc = desc:gsub("|", "/"):gsub("~", "-")
            sName = sName:gsub("|", "/")
            tName = tName:gsub("|", "/")
            print("WC_PROP|" .. sid .. "|" .. sName .. "|" .. tid .. "|" .. tName .. "|" .. pType .. "|" .. desc)
        end
    end
end
print("{SENTINEL}")
"""


def parse_world_congress_response(lines: list[str]) -> WorldCongressStatus:
    """Parse WC_STATUS / WC_RES / WC_PROP lines into WorldCongressStatus."""
    raise_if_unsupported(lines)
    status = WorldCongressStatus(
        is_in_session=False,
        turns_until_next=-1,
        favor=0,
        max_votes=5,
        favor_costs=[],
        resolutions=[],
        proposals=[],
    )
    for line in lines:
        if line.startswith("WC_STATUS|"):
            parts = line.split("|")
            status.is_in_session = parts[1] == "true"
            status.turns_until_next = int(parts[2])
            status.favor = int(parts[3])
            status.max_votes = int(parts[4])
            if len(parts) > 5 and parts[5]:
                status.favor_costs = [int(x) for x in parts[5].split(",")]
        elif line.startswith("WC_PLAN|"):
            status.vote_status = line.partition("|")[2]
        elif line.startswith("WC_RES|"):
            parts = line.split("|")
            targets = parts[10].split("~") if len(parts) > 10 and parts[10] else []
            status.resolutions.append(
                CongressResolution(
                    resolution_type=parts[2],
                    resolution_hash=int(parts[1]),
                    name=parts[3],
                    target_kind=parts[4],
                    effect_a=parts[5],
                    effect_b=parts[6],
                    possible_targets=targets,
                    is_passed=parts[7] == "1",
                    winner=int(parts[8]),
                    chosen_thing=parts[9],
                )
            )
        elif line.startswith("WC_PROP|"):
            parts = line.split("|")
            status.proposals.append(
                CongressProposal(
                    sender_id=int(parts[1]),
                    sender_name=parts[2],
                    target_id=int(parts[3]),
                    target_name=parts[4],
                    proposal_type=int(parts[5]),
                    description=parts[6] if len(parts) > 6 else "",
                )
            )
    return status


def build_congress_vote(
    resolution_hash: int, option: int, target_index: int, num_votes: int
) -> str:
    """Vote on a World Congress resolution (InGame context).

    option: 1=A, 2=B
    target_index: 0-based index into PossibleTargets
    num_votes: total votes to commit (A.votes + B.votes = this value, allocated to chosen option)
    """
    return f"""
{_require_feature("world_congress")}
local me = Game.GetLocalPlayer()
local kParams = {{}}
kParams[PlayerOperations.PARAM_RESOLUTION_TYPE] = {resolution_hash}
kParams[PlayerOperations.PARAM_WORLD_CONGRESS_VOTES] = {num_votes}
kParams[PlayerOperations.PARAM_RESOLUTION_OPTION] = {option}
kParams[PlayerOperations.PARAM_RESOLUTION_SELECTION] = {target_index}
UI.RequestPlayerOperation(me, PlayerOperations.WORLD_CONGRESS_RESOLUTION_VOTE, kParams)
print("OK:VOTED|res:{resolution_hash}|option:{option}|target:{target_index}|votes:{num_votes}")
print("{SENTINEL}")
"""


def build_congress_submit() -> str:
    """Submit all World Congress votes and resume turn processing (InGame context).

    Mirrors WorldCongressPopup.lua OnAccept(): submit votes then ACTION_ENDTURN
    to resume turn-segment processing after the WC stage.
    """
    return f"""
{_require_feature("world_congress")}
local me = Game.GetLocalPlayer()
local intro = ContextPtr:LookUpControl("/InGame/WorldCongressIntro")
if intro then intro:SetHide(true) end
local popup = ContextPtr:LookUpControl("/InGame/WorldCongressPopup")
if popup then popup:SetHide(true) end
UI.RequestPlayerOperation(me, PlayerOperations.WORLD_CONGRESS_SUBMIT_TURN, {{}})
UI.RequestAction(ActionTypes.ACTION_ENDTURN)
print("OK:CONGRESS_SUBMITTED")
print("{SENTINEL}")
"""


def build_register_wc_voter(
    votes: list[dict] | None = None,
    *,
    allow_free_defaults: bool = False,
) -> str:
    """Queue a one-shot ballot for the local player's regular congress.

    Resolve player IDs at voting time. For other kinds use the zero-based
    target printed by get_world_congress. Validate the whole ballot first.
    """
    if votes is not None and not isinstance(votes, list):
        raise ValueError("votes must be a JSON list of objects")
    entries = []
    seen = set()
    for v in votes or []:
        if not isinstance(v, dict):
            raise ValueError(f"Invalid vote entry {v!r}: expected an object")
        h = lua_int(v.get("hash", v.get("resolution_hash")), "hash")
        o = lua_int(v.get("option"), "option")
        t = lua_int(v.get("target", v.get("target_index", 0)), "target")
        n = lua_int(v.get("votes", v.get("num_votes", 1)), "votes")
        if (
            h in seen
            or o not in (1, 2)
            or t < 0
            or n < 1
            or n > 2**31 - 1
            or not -(2**31) <= h <= 2**32 - 1
        ):
            raise ValueError(
                "Check get_world_congress. Use each hash once, option 1 or 2, a valid target and at least one vote."
            )
        seen.add(h)
        entries.append(f'["{h}"] = {{o={o}, t={t}, v={n}}}')
    prefs_lua = "{" + ", ".join(entries) + "}"
    return f"""
{_require_feature("world_congress")}
local prefs = {prefs_lua}
local defaults = {str(allow_free_defaults).lower()}
local me, turn = Game.GetLocalPlayer(), Game.GetCurrentGameTurn()
local function identity()
    local game = GameConfiguration.GetValue("GAME_SYNC_RANDOM_SEED")
    local world = MapConfiguration and MapConfiguration.GetValue("RANDOM_SEED")
    if game == nil or world == nil then return nil end
    return tostring(game) .. "/" .. tostring(world)
end
local game = identity()
local old = __civmcp_wc_plan
local wc = Game.GetWorldCongress()
if not wc then {_bail("ERR:NO_WORLD_CONGRESS|Check get_world_congress.")} end
if not game then {_bail("ERR:WC_UNCONFIRMED|Unable to pin the current game. Check get_game_overview.")} end
local same = old and old.player == me and old.turn == turn and old.game == game
if same and (old.status == "SUBMISSION_UNCONFIRMED" or old.status == "SUBMITTED") then
    {_bail("ERR:WC_ALREADY_ATTEMPTED|Do not resend. Check get_world_congress and get_turn_status.")}
end
local reviewing = same and old.status == "NEEDS_REVIEW"
if wc:IsInSession() and not reviewing then
    {_bail("ERR:WC_STAGE_UNCONFIRMED|No new vote submitted. Check get_world_congress and the active voting stage.")}
end
if __civmcp_wc_handler then
    pcall(function() Events.WorldCongressStage1.Remove(__civmcp_wc_handler) end)
    __civmcp_wc_handler = nil
end
local plan = {{player=me,turn=turn,game=game,status="REGISTERED"}}
__civmcp_wc_plan = plan
local function cast()
    if not game or identity() ~= game or Game.GetLocalPlayer() ~= me
        or Game.GetCurrentGameTurn() ~= turn or __civmcp_wc_plan ~= plan then
        plan.status = "CHANGED"
        return
    end
    local congress = Game.GetWorldCongress()
    if not congress or not congress:IsInSession() then plan.status="CHANGED"; return end
    plan.status = "NEEDS_REVIEW"
    local favor = Players[me]:GetFavor()
    local costs = congress:GetVotesandFavorCost(me)
    local maxV = costs.MaxVotes or 1
    local resolutions = congress:GetResolutions()
    if not resolutions or #resolutions == 0 then return end
    local ballot = {{}}
    local matched = {{}}
    for _,res in ipairs(resolutions) do
        if not res.Type or matched[res.Type] then return end
        matched[res.Type] = true
        local pref = prefs[tostring(res.Type)]
        if not pref then
            if not defaults then return end
            pref = {{o=1,v=1}}
        end
        local target, choices = nil, res.PossibleTargets
        if not choices or #choices == 0 then
            if pref.t and pref.t ~= 0 then return end
            target = 0
        elseif pref.t == nil then
            target = 0
        elseif res.TargetType == "PlayerType" then
            for index, value in ipairs(choices) do
                if tonumber(value) == pref.t then target = index-1; break end
            end
        elseif pref.t >= 0 and pref.t < #choices then
            target = pref.t
        end
        if target == nil then return end
        local count,spent = 1,0
        for v=2,math.min(pref.v,maxV) do
            local cost = costs[v-1]
            if type(cost) ~= "number" or cost < spent or cost > favor then break end
            count,spent = v,cost
        end
        favor = favor-spent
        local params = {{}}
        params[PlayerOperations.PARAM_RESOLUTION_TYPE] = res.Type
        params[PlayerOperations.PARAM_WORLD_CONGRESS_VOTES] = count
        params[PlayerOperations.PARAM_RESOLUTION_OPTION] = pref.o
        params[PlayerOperations.PARAM_RESOLUTION_SELECTION] = target
        ballot[#ballot+1] = params
    end
    -- A failure after the first dispatch is ambiguous. Never replay a partial ballot.
    plan.status = "SUBMISSION_UNCONFIRMED"
    for _,params in ipairs(ballot) do
        if UI.RequestPlayerOperation(me,PlayerOperations.WORLD_CONGRESS_RESOLUTION_VOTE,params)==false then return end
    end
    if UI.RequestPlayerOperation(me,PlayerOperations.WORLD_CONGRESS_SUBMIT_TURN,{{}})~=false then
        plan.status = "SUBMITTED"
    end
end
local function handler(player)
    if player ~= me or __civmcp_wc_plan ~= plan or __civmcp_wc_handler ~= handler then return end
    __civmcp_wc_handler = nil
    pcall(function() Events.WorldCongressStage1.Remove(handler) end)
    plan.status = "CHANGED"
    pcall(cast)
end
if reviewing and wc:IsInSession() then
    pcall(cast)
    print("OK:WC_" .. plan.status .. "|Check get_world_congress and get_turn_status. Do not resend submitted votes.")
else
    Events.WorldCongressStage1.Add(handler)
    __civmcp_wc_handler = handler
    print("OK:WC_VOTER_REGISTERED")
end
print("{SENTINEL}")
"""
