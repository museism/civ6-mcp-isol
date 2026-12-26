"""World Congress readback in the InGame context."""

from __future__ import annotations

from civ_mcp.lua._helpers import SENTINEL, _bail, _require_feature, raise_if_unsupported
from civ_mcp.lua.congress_ui import FRAME, PROPOSAL_IDENTITY
from civ_mcp.lua.models import CongressProposal, CongressResolution, WorldCongressStatus


def build_world_congress_query() -> str:
    """Read the agenda, live costs and the last published local player votes."""
    return (
        _require_feature("world_congress")
        + FRAME
        + PROPOSAL_IDENTITY
        + """
local me = Game.GetLocalPlayer()
local pDiplo = Players[me]:GetDiplomacy()
local wc = Game.GetWorldCongress()
if not wc then """
        + _bail("ERR:NO_WORLD_CONGRESS|World Congress not available yet")
        + """ end
local inSession = wc:IsInSession()
local meeting = wc:GetMeetingStatus()
local turnsLeft = meeting and meeting.TurnsLeft or -1
local favor = Players[me]:GetFavor()
local costs = wc:GetVotesandFavorCost(me) or {}
local maxVotes = costs.MaxVotes or 0
local costList = {}
for i = 0, math.min(maxVotes,1000)-1 do
    if not costs[i] then break end
    costList[#costList+1]=tostring(costs[i])
end
print(table.concat({"WC_STATUS",tostring(inSession),turnsLeft,favor,maxVotes,table.concat(costList,",")},"|"))
local function clean(s)
    return (tostring(s or ""):gsub("[|~%z\\001-\\031]", " "))
end
local function label(s)
    if s==nil then return "" end
    local ok,v=pcall(Locale.Lookup,tostring(s))
    return clean(ok and v or s)
end
local function playerName(pid)
    if not pid or pid<0 then return "-" end
    if PlayerConfigurations[pid] and (pid==me or pDiplo:HasMet(pid)) then
        return label(PlayerConfigurations[pid]:GetCivilizationShortDescription())
    end
    return "Unmet Player"
end
local function targetName(kind,value)
    if value==nil then return "" end
    if kind=="PlayerType" then return playerName(tonumber(value)) end
    return label(value)
end
for i,res in pairs(wc:GetResolutions(me) or {}) do
    if type(i)=="number" and not (inSession and congressStage()==2) then
        local def=GameInfo.Resolutions[res.Type]
        local targets={}
        for j,v in ipairs(res.PossibleTargets or {}) do
            local id=res.TargetType=="PlayerType" and tonumber(v) or j-1
            targets[j]=id..":"..targetName(res.TargetType,v)
        end
        local winner=res.Winner
        if not winner and res.ChosenOption then
            if res.ChosenOption==def.Effect1Description then winner=0 end
            if res.ChosenOption==def.Effect2Description then winner=1 end
        end
        print(table.concat({"WC_RES",def.Hash,def.ResolutionType,label(def.Name),
            res.TargetType or def.TargetKind or "",label(def.Effect1Description),label(def.Effect2Description),
            inSession and "0" or "1",winner or -1,targetName(res.TargetType,res.ChosenThing),
            table.concat(targets,"~")},"|"))
    end
end
if inSession then
    local props=wc:GetProposals(me)
    local function emitProposal(p)
        local a,b=tonumber(p.Sender) or -1,tonumber(p.Target) or -1
        local kind=proposalType(p)
        local up,down=proposalRights(p)
        if not kind or up==nil or down==nil then return false end
        local dest=playerName(b)
        local title=p.Name and clean(Locale.Lookup(p.Name,dest)) or ""
        local desc=label(p.Description or p.TypeName or p.Type)
        if title~="" and title~=desc then desc=title.." "..desc end
        print(table.concat({"WC_PROP",a,playerName(a),b,dest,kind,desc,tostring(up),tostring(down)},"|"))
        return true
    end
    for _,cat in pairs(props and props.Proposals or {}) do
        if type(cat)=="table" and type(cat.ProposalsOfType)=="table" then
            for _,p in pairs(cat.ProposalsOfType) do
                local ok,known=pcall(emitProposal,p)
                if not ok or not known then print("WC_PROPOSAL_UNKNOWN") end
            end
        else print("WC_PROPOSAL_UNKNOWN") end
    end
elseif wc.GetReview then
    -- A review can still describe the previous meeting. Keep it separate
    -- from the current page and never use it to acknowledge a new request.
    pcall(function()
        local review=wc:GetReview(me)
        for _,r in pairs(review.Resolutions or {}) do
            if type(r)=="table" then
                local def=GameInfo.Resolutions[r.Type]
                for _,v in pairs(r.PlayerSelections or {}) do
                    if tonumber(v.PlayerID)==me and v.Votes>0 then
                        print(table.concat({"WC_REVIEW",def.Hash,label(def.Name),v.OptionChosen,v.Votes,
                            targetName(r.TargetType,v.ResolutionTarget)},"|"))
                    end
                end
            end
        end
    end)
end
"""
        + f'print("{SENTINEL}")\n'
    )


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
        elif line.startswith("WC_REVIEW|"):
            _, key, name, option, count, target = line.split("|", 5)
            choice = {"1": "A", "2": "B"}.get(option, "?")
            status.last_votes.append(
                f"{name} [{key}] {choice} ×{int(count)} {target}".strip()
            )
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
        elif line == "WC_PROPOSAL_UNKNOWN":
            status.unknown_proposals += 1
        elif line.startswith("WC_PROP|"):
            parts = line.split("|")
            status.proposals.append(
                CongressProposal(
                    sender_id=int(parts[1]),
                    sender_name=parts[2],
                    target_id=int(parts[3]),
                    target_name=parts[4],
                    proposal_type=int(parts[5])
                    if parts[5].removeprefix("-").isdecimal()
                    else parts[5],
                    description=parts[6] if len(parts) > 6 else "",
                    allow_for=len(parts) < 8 or parts[7] == "true",
                    allow_against=len(parts) < 9 or parts[8] == "true",
                )
            )
    if any(line.startswith("ERR:NO_WORLD_CONGRESS") for line in lines):
        status.vote_status = "UNAVAILABLE"
        return status
    if not any(line.startswith("WC_STATUS|") for line in lines):
        raise ValueError(
            "WC_UNCONFIRMED | World Congress data unavailable. Check get_turn_status."
        )
    return status
