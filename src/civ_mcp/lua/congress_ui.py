"""World Congress framing and guarded calls in the game's own UI contexts.

The popup keeps its ballot in file-local tables. Its renderer enumerates the
actual vote rows. A synchronous observer reads the arguments to that renderer,
then immediately restores it. No callbacks remain installed between requests.
"""

from __future__ import annotations

from civ_mcp.lua._helpers import SENTINEL, _require_feature, lua_ident, lua_int, lua_str
from civ_mcp.lua.popup import (
    NOTICE_POPUPS,
    POPUP_VISIBILITY,
    PROTECTED_POPUPS,
    popup_check,
)

CONGRESS_PANELS = (
    "WorldCongressIntro",
    "WorldCongressPopup",
    "WorldCongressBetweenTurns",
)
_OTHER = " or ".join(
    popup_check(k)
    for k in (*PROTECTED_POPUPS, *NOTICE_POPUPS)
    if k not in CONGRESS_PANELS
)

_STAGE = """
local function congressStage()
    if not Game.GetCurrentTurnSegment or not DB or not DB.MakeHash then return -1 end
    local s = Game.GetCurrentTurnSegment()
    if type(s) ~= "number" then return -1 end
    if s == DB.MakeHash("TURNSEG_WORLDCONGRESS_1") then return 1 end
    if s == DB.MakeHash("TURNSEG_WORLDCONGRESS_2") then return 2 end
    if s == DB.MakeHash("TURNSEG_WORLDCONGRESS_RESOLUTION") then return 3 end
    return 0
end
local function congressIdentity()
    local gs=GameConfiguration and GameConfiguration.GetValue("GAME_SYNC_RANDOM_SEED")
    local ms=MapConfiguration and MapConfiguration.GetValue("RANDOM_SEED")
    if gs==nil or ms==nil then return nil end
    return tostring(gs).."/"..tostring(ms)
end
"""
_PANEL = (
    POPUP_VISIBILITY
    + f"""
local function congressPanel()
    local intro={popup_check("WorldCongressIntro")}
    local votes={popup_check("WorldCongressPopup")}
    local waiting={popup_check("WorldCongressBetweenTurns")}
    if not intro and not votes and not waiting then return "NONE" end
    if naturalWonderVisible() or {_OTHER} then return "OVERLAY" end
    if (intro and (votes or waiting)) or (votes and waiting) then return "OVERLAY" end
    if intro then return "WorldCongressIntro" end
    if votes then return "WorldCongressPopup" end
    return "WorldCongressBetweenTurns"
end
"""
)

# InGame may outlive an MCP update. Earlier versions stored "SUBMITTED"
# immediately after sending raw operations, even with a blank voting page.
_FRAME = """
local function readCongressFrame()
    local turn,me = Game.GetCurrentGameTurn(), Game.GetLocalPlayer()
    local wc = Game.GetWorldCongress()
    local old=__civmcp_wc_plan
    local legacy="NONE"
    local key=congressIdentity()
    if old and key and old.game==key and old.player==me and old.turn==turn then
        if old.status=="SUBMITTED" or old.status=="SUBMISSION_UNCONFIRMED" then
            legacy=old.status
        elseif __civmcp_wc_handler then legacy="ARMED" end
    end
    local panel=congressPanel()
    local stage=congressStage()
    if not wc or type(wc:IsInSession())~="boolean" then return end
    local meeting=wc:GetMeetingStatus()
    local remaining=meeting and meeting.TurnsLeft or -1
    if Game.GetCurrentGameTurn()~=turn or Game.GetLocalPlayer()~=me then return end
    return table.concat({"WC_FRAME",turn,me,stage,panel,legacy,
        tostring(wc:IsInSession()),remaining,Players[me]:GetFavor()},"|")
end
local valid,row=pcall(readCongressFrame)
if valid and row then print(row) end
"""

FRAME = _STAGE + _PANEL + _FRAME


def build_congress_frame() -> str:
    return _require_feature("world_congress") + FRAME + f'print("{SENTINEL}")'


def build_disarm_legacy(turn: int, player: int) -> str:
    """Replace an old pending event handler only on explicit pre-session registration."""
    return (
        _STAGE
        + f"""
local p,handler=__civmcp_wc_plan,__civmcp_wc_handler
if p and handler and p.status=="REGISTERED" and p.game and p.game==congressIdentity()
    and p.turn=={lua_int(turn)} and p.turn==Game.GetCurrentGameTurn()
    and p.player=={lua_int(player)} and p.player==Game.GetLocalPlayer()
    and congressStage()==0 and Game.GetWorldCongress():IsInSession()==false then
    __civmcp_wc_handler=nil
    p.status="REPLACED"
    pcall(function() Events.WorldCongressStage1.Remove(handler) end)
    print("WC_DISARMED")
end
print("{SENTINEL}")
"""
    )


def _guard(turn: int, player: int, stage: int, context: str) -> str:
    if context not in CONGRESS_PANELS:
        raise ValueError("Invalid Congress context")
    return (
        _STAGE
        + _PANEL
        + f"""
local turn,me,stage={lua_int(turn)},{lua_int(player)},{lua_int(stage)}
local function same()
    return ContextPtr:GetID()=={lua_str(context)} and Game.GetCurrentGameTurn()==turn
        and Game.GetLocalPlayer()==me and congressStage()==stage
end
local function visible()
    return same() and ContextPtr:IsHidden()==false and ContextPtr:IsVisible()==true
        and congressPanel()=={lua_str(context)}
end
local function singlePlayer()
    return GameConfiguration.IsPaused()==false and GameConfiguration.IsHotseat()==false
        and GameConfiguration.IsNetworkMultiplayer()==false
end
"""
    )


def _finish(body: str, *, failure: str = "UNCONFIRMED") -> str:
    return (
        body
        + f"""
local ok,result = pcall(inspectCongress)
print("WC_UI|" .. (ok and result or "{failure}"))
print("{SENTINEL}")
"""
    )


def build_congress_notice(turn: int, player: int, stage: int, context: str) -> str:
    """Use native notice callbacks only after identifying the exact screen."""
    guard = _guard(turn, player, stage, context)
    if context == "WorldCongressIntro":
        action = """
    if stage~=1 and stage~=2 then return "CHANGED" end
    local title=stage==1 and "LOC_WORLD_CONGRESS_INTRO_TITLE" or "LOC_SPECIAL_CONGRESS_INTRO_TITLE"
    if Controls.Title:GetText()~=Locale.Lookup(title) or Controls.AcceptButton:IsHidden()~=false
        or Controls.AcceptButton:IsDisabled()~=false or not Game.GetWorldCongress():IsInSession() then return "CHANGED" end
    OnClose()
"""
    elif context == "WorldCongressBetweenTurns":
        action = """
    if Controls.Status:GetText()~=Locale.Lookup("LOC_WORLD_CONGRESS_BETWEEN_TURNS_READY")
        or Controls.TimerAnim:IsStopped()~=true then return "WAITING" end
    OnHide()
"""
    else:
        action = """
    if (stage~=0 and stage~=3) or Game.GetWorldCongress():IsInSession()~=false
        or Controls.ReviewTabsContainer:IsHidden()~=false or Controls.ReviewContainer:IsHidden()~=false
        or Controls.ResolutionContainer:IsHidden()~=true or Controls.ReturnButton:IsHidden()~=false
        or Controls.ReturnButton:IsDisabled()~=false or Controls.PassButton:IsHidden()~=true
        or Controls.AcceptButton:IsHidden()~=true or Controls.AvailableProposalsSelected:IsHidden()~=true
        or Controls.LastResultsSelected:IsHidden()~=false then return "REVIEW" end
    OnClose()
"""
    return guard + _finish(
        """
local function inspectCongress()
    if not visible() or not singlePlayer() then return "CHANGED" end
"""
        + action
        + """
    return "CLOSE_REQUESTED"
end
"""
    )


# Capture the actual objects already held by the popup. Do not synthesize
# a second set of widgets or write a response to the simulation from here.
# The keys of GetProposals().Proposals name categories. An individual
# discussion can have TypeName and no numeric Type. The native popup
# identifies those rows by TypeName, Target and optional Sender.
PROPOSAL_IDENTITY = """
local function proposalType(p)
    if type(p.TypeName)=="string" and p.TypeName:match("^[A-Za-z_][A-Za-z0-9_]*$") then return p.TypeName end
    local id=tonumber(p.Type) or tonumber(p.EmergencyType)
    if id and id%1==0 then return id end
    if type(p.Type)=="string" and p.Type:match("^[A-Za-z_][A-Za-z0-9_]*$") then return p.Type end
end
local function proposalKey(p)
    local kind=proposalType(p)
    if not kind then return nil end
    return table.concat({p.Sender or -1,p.Target or -1,kind},":")
end
local function proposalRights(p)
    if p.Disabled then return false,false end
    if not p.VotingRestriction or p.VotingRestriction==-1 or p.VotingRestriction=="" then return true,true end
    local rules=GameInfo.VotingBlockers
    local block=rules and rules[p.VotingRestriction]
    if not block then return nil,nil end
    return not block.NoUpvote,not block.NoDownvote
end
"""
_OBSERVE = (
    PROPOSAL_IDENTITY
    + """
local function scanBallot()
    if type(UpdateVotingWidget)~="function" or type(UpdateAllVotingWidgets)~="function" then return nil end
    local rows,props={},{}
    local render=UpdateVotingWidget
    UpdateVotingWidget=function(widget, data, costs, test, option)
        -- A vote in the model with a zero still painted on the card is
        -- not a verified selection. The stock label may include an icon.
        local n=tonumber(tostring(widget.Label:GetText()):match("(%d+)%s*$"))
        if n~=data.votes then error("label mismatch") end
        if option==nil then
            local p=data.data
            local key=proposalKey(p)
            if props[key] then error("duplicate proposal") end
            props[key]=data
        else
            local h=data.data.Hash
            if type(h)~="number" or (option~=1 and option~=2) or data.choice~=option then error("unexpected option") end
            local r=rows[h] or {}
            if r[option] then error("duplicate option") end
            r[option]=data
            rows[h]=r
        end
    end
    local ok=pcall(UpdateAllVotingWidgets, {})
    UpdateVotingWidget=render
    if not ok then return nil end
    local choices,total,summary=0,0,{}
    for h,r in pairs(rows) do
        if not r[1] or not r[2] or r[1].instance~=r[2].instance then return nil end
        if r[1].votes<0 or r[2].votes<0 then return nil end
        total=total+r[1].votes+r[2].votes
        choices=choices+1
        summary[#summary+1]=h..":"..r[1].votes..","..r[2].votes
    end
    for key,p in pairs(props) do
        choices=choices+1
        total=total+p.votes
        summary[#summary+1]="P"..key..":"..p.votes*p.voteDirection
    end
    table.sort(summary)
    return {rows=rows,props=props,count=choices,total=total,summary=table.concat(summary,";")}
end
local function phase()
    if not visible() then return "HIDDEN" end
    if Controls.ReviewTabsContainer:IsHidden()==false then
        if Controls.AvailableProposalsSelected:IsHidden()==false then return "EMERGENCY" end
        if Controls.LastResultsSelected:IsHidden()==false then return "RESULTS" end
        return "REVIEW"
    end
    if stage~=1 and stage~=2 then return "TRANSITION" end
    if Controls.NextButton:IsHidden()==false and Controls.AcceptButton:IsHidden()==true
        and Controls.ResolutionContainer:IsHidden()==false then return "VOTING" end
    if Controls.AcceptButton:IsHidden()==false and Controls.NextButton:IsHidden()==true
        and Controls.ReviewContainer:IsHidden()==false and Controls.ResolutionContainer:IsHidden()==true then
        return "CONFIRM"
    end
    return "TRANSITION"
end
local function currentPlan()
    local p=__civmcp_wc_native
    if p and p.player==me and p.turn==turn and p.game and p.game==congressIdentity()
        and (p.stage==stage or stage==0) then return p end
end
"""
)


def _popup(turn: int, player: int, stage: int) -> str:
    return _guard(turn, player, stage, "WorldCongressPopup") + _OBSERVE


def build_congress_inspect(turn: int, player: int, stage: int) -> str:
    return (
        _require_feature("world_congress")
        + _popup(turn, player, stage)
        + _finish("""
local function inspectCongress()
    if not same() then return "CHANGED" end
    local p=currentPlan()
    local page=phase()
    local info=page.."|"..(p and p.status or "NONE")
    if page=="VOTING" or page=="CONFIRM" then
        local scan=scanBallot()
        if not scan then return "UNCONFIRMED" end
        info=info.."|"..scan.count.."|"..scan.total.."|"..scan.summary
    end
    return info
end
""")
    )


def _preference(v: dict, key: str, alias: str, default: int | None = None) -> int:
    if key in v and alias in v:
        raise ValueError(f"Use only one of {key} and {alias}")
    return lua_int(v.get(key, v.get(alias, default)), key)


def ballot_preferences(
    votes: list[dict], proposal_votes: list[dict], allow_free_defaults: bool
) -> tuple[str, str]:
    """Validate the entire request, including entries that would otherwise be ignored."""
    if not isinstance(votes, list) or not isinstance(proposal_votes, list):
        raise ValueError("votes and proposal_votes must be JSON arrays of objects")  # noqa: TRY004
    if type(allow_free_defaults) is not bool:
        raise ValueError("allow_free_defaults must be a boolean")
    if len(votes) + len(proposal_votes) > 128:
        raise ValueError("Too many ballot entries")
    entries: dict[int, str] = {}
    proposals: dict[str, int] = {}
    for v in votes:
        if not isinstance(v, dict) or v.keys() - {
            "hash",
            "resolution_hash",
            "option",
            "target",
            "target_index",
            "votes",
            "num_votes",
        }:
            raise ValueError(
                "Please supply hash, option, target and votes for each resolution"
            )
        h = _preference(v, "hash", "resolution_hash")
        o = lua_int(v.get("option"), "option")
        t = _preference(v, "target", "target_index")
        n = _preference(v, "votes", "num_votes", 1)
        if (
            h in entries
            or not -(2**31) <= h < 2**32
            or o not in (1, 2)
            or not 0 <= t < 2**31
            or not 1 <= n < 2**31
        ):
            raise ValueError(
                "Use each hash once, option 1 or 2, a valid target and at least one vote."
            )
        entries[h] = f'["{h}"] = {{o={o}, t={t}, v={n}}}'
    for v in proposal_votes:
        if not isinstance(v, dict) or v.keys() != {"sender", "target", "type", "votes"}:
            raise ValueError(
                "Please supply sender, target, type and signed votes for each proposal"
            )
        a, b, n = (lua_int(v[k], k) for k in ("sender", "target", "votes"))
        kind = v["type"]
        if isinstance(kind, str) and not kind.removeprefix("-").isdecimal():
            t = lua_ident(kind, "proposal type")
        else:
            t = lua_int(kind, "proposal type")
        key = f"{a}:{b}:{t}"
        if key in proposals or not (
            -1 <= a < 2**31
            and -1 <= b < 2**31
            and (isinstance(t, str) or -(2**31) <= t < 2**32)
            and 1 <= abs(n) < 2**31
        ):
            raise ValueError("Use each proposal once with nonzero signed votes")
        proposals[key] = n
    return (
        "{" + ", ".join(entries.values()) + "}",
        "{" + ", ".join(f'["{k}"]={n}' for k, n in proposals.items()) + "}",
    )


def build_register_wc_voter(
    votes: list[dict] | None = None,
    *,
    allow_free_defaults: bool = False,
    proposal_votes: list[dict] | None = None,
    turn: int = -1,
    player: int = -1,
    stage: int = 0,
    legacy_empty: bool = False,
) -> str:
    """Store intent in one popup VM. No events or simulation commands."""
    prefs, props = ballot_preferences(
        votes if votes is not None else [],
        proposal_votes if proposal_votes is not None else [],
        allow_free_defaults,
    )
    return (
        _require_feature("world_congress")
        + _popup(turn, player, stage)
        + f"""
local prefs,proposals={prefs},{props}
local defaults,legacy={str(allow_free_defaults).lower()},{str(bool(legacy_empty)).lower()}
"""
        + _finish("""
local function inspectCongress()
    if not same() or not singlePlayer() or not congressIdentity() then return "CHANGED" end
    local old=currentPlan()
    if old and old.status~="REGISTERED" and old.status~="NEEDS_REVIEW" then return "ALREADY_ATTEMPTED" end
    if not next(prefs) and not next(proposals) and not defaults then return "NEEDS_REVIEW" end
    local wc=Game.GetWorldCongress()
    if stage==0 then
        if legacy or wc:IsInSession()~=false or wc:GetMeetingStatus().TurnsLeft~=0
            or congressPanel()~="NONE" or ContextPtr:IsHidden()~=true then return "CHANGED" end
    else
        if not wc:IsInSession() or phase()~="VOTING" then return "CHANGED" end
        local scan=scanBallot()
        if not scan or scan.count==0 then return "NEEDS_REVIEW" end
        if scan.total~=0 then return "EXISTING_BALLOT" end
        if legacy and (stage~=1 or UI.HasSentTurnComplete()~=false or next(scan.props)) then return "CHANGED" end
    end
    __civmcp_wc_native={player=me,turn=turn,game=congressIdentity(),stage=stage==0 and 1 or stage,
                       prefs=prefs,props=proposals,defaults=defaults,legacy=legacy,status="REGISTERED"}
    return "REGISTERED"
end
""")
    )


# Rebuild the expected choices from both the local player's agenda and the
# widgets. The dropdown's localized sort order is not its engine index.
_VALIDATE = """
local function prepare(p,scan)
    if not scan or scan.count==0 or not visible() or not singlePlayer() then return end
    local wc=Game.GetWorldCongress()
    if wc:IsInSession()~=true or (stage~=1 and stage~=2) then return end
    if p.legacy and (UI.HasSentTurnComplete()~=false or next(scan.props)) then return end
    local costs=wc:GetVotesandFavorCost(me)
    if not costs or not costs.MaxVotes or costs.MaxVotes<1 or costs[0]~=0 then return end
    local entries,seen,found={},{},{}
    if stage==1 then
        local agenda=wc:GetResolutions(me)
        for i,res in pairs(agenda) do
            if type(i)=="number" then
                local h=GameInfo.Resolutions[res.Type].Hash
                local key=tostring(h)
                local r=scan.rows[h]
                local pref=p.prefs[key]
                if not pref and p.defaults then pref={o=1,v=1} end
                if not r or seen[key] or not pref then return end
                local row=r[pref.o]
                local data=row.kResolutionData
                if data.Type~=res.Type or data.TargetType~=res.TargetType then return end
                local target
                if pref.t==nil then target=1
                elseif res.TargetType=="PlayerType" then
                    for k,v in ipairs(res.PossibleTargets) do
                        if tonumber(v)==pref.t then target=k; break end
                    end
                else target=pref.t+1 end
                if not target or not res.PossibleTargets[target]
                    or res.PossibleTargets[target]~=data.PossibleTargets[target] then return end
                local widget=pref.o==1 and row.instance.Vote1 or row.instance.Vote2
                entries[#entries+1]={h=h,key=key,row=row,o=pref.o,widget=widget,target=target,
                    value=res.PossibleTargets[target],limit=pref.v,other=r[3-pref.o]}
                seen[key]=true
            end
        end
        if not next(seen) then return end
    end
    if stage==2 and next(scan.rows) then return end
    for k in pairs(p.prefs) do if not seen[k] then return end end
    local agendas=wc:GetProposals(me)
    if not agendas then return end
    for _,cat in pairs(agendas.Proposals or {}) do
        for _,proposal in pairs(cat.ProposalsOfType) do
            local up,down=proposalRights(proposal)
            if up==nil or down==nil then return end
            if up or down then
                local key=proposalKey(proposal)
                if not key then return end
                local n=p.props[key]
                local row=scan.props[key]
                if not n or not row or row.disabled or found[key] then return end
                if row.data.VotingRestriction~=proposal.VotingRestriction or
                    (n>0 and not up) or (n<0 and not down) then return end
                entries[#entries+1]={key=key,row=row,widget=row.instance.Vote,
                    dir=n>0 and 1 or -1,limit=math.abs(n)}
                found[key]=true
            end
        end
    end
    for k in pairs(p.props) do if not found[k] then return end end
    if #entries~=scan.count then return end
    table.sort(entries,function(a,b) return a.key<b.key end)
    local favor=Players[me]:GetFavor()
    local total,spent=0,0
    for _,e in ipairs(entries) do
        local n=1
        for v=2,math.min(e.limit,costs.MaxVotes,1000) do
            if not costs[v-1] or costs[v-1]<costs[v-2] or spent+costs[v-1]>favor then break end
            n=v
        end
        e.n=n
        e.cost=costs[n-1]
        spent=spent+e.cost
        total=total+n
    end
    if spent>favor or (p.legacy and (spent~=0 or total~=#entries)) then return end
    return {entries=entries,total=total,spent=spent,favor=favor,costs=costs}
end
local function matches(p)
    local scan=scanBallot()
    if not scan or scan.total~=p.total or scan.count~=#p.entries then return false end
    local now=prepare(p,scan)
    if not now or now.favor~=p.favor or now.spent~=p.spent or now.total~=p.total then return false end
    for i,e in ipairs(p.entries) do
        local fresh=now.entries[i]
        if fresh.key~=e.key or fresh.row~=e.row or fresh.value~=e.value or fresh.target~=e.target
            or fresh.n~=e.n or fresh.widget~=e.widget or e.row.votes~=e.n
            or e.row.cost~=e.cost or fresh.cost~=e.cost then return false end
        if e.h then
            if fresh.other~=e.other or e.other.votes~=0 or e.other.cost~=0
                or not e.choice or e.choice.hash~=e.h or e.choice.choice~=e.o
                or e.choice.target~=e.target or e.choice.instance~=e.row.instance then return false end
        elseif e.dir~=e.row.voteDirection then return false end
    end
    return true
end
"""


_APPLY = """
local function fill(e,costs)
    if e.row.votes~=0 or e.row.cost~=0 then return false end
    for n=1,e.n do
        if e.h then
            if e.widget.UpButton:IsDisabled()~=false or not TestResolutionVote(e.o,1,e.row,costs) then return false end
            -- The vote callback resolves the popup's private choice object.
            -- Supply its validated game index before the dropdown is rendered.
            local update=UpdateResolutionChoice
            UpdateResolutionChoice=function(c,...)
                if c.hash==e.h and c.choice==e.o and c.instance==e.row.instance then
                    c.target=e.target
                    e.choice=c
                end
                return update(c,...)
            end
            local ok=pcall(function() OnVoteResolution(e.o,1,e.row,costs,false)() end)
            UpdateResolutionChoice=update
            if not ok or not e.choice or e.choice.target~=e.target or e.choice.choice~=e.o then return false end
        else
            local button=e.dir>0 and e.widget.UpButton or e.widget.DownButton
            if button:IsDisabled()~=false or not TestProposalVote(e.dir,e.row,costs) then return false end
            OnVoteProposal(e.dir,e.row,costs,false)()
        end
        if e.row.votes~=n or e.row.cost~=costs[n-1] then return false end
    end
    return true
end
local function inspectCongress()
    local p=currentPlan()
    if not p then return "NEEDS_REVIEW" end
    if p.status~="REGISTERED" then return p.status end
    if phase()~="VOTING" or p.stage~=stage then return "CHANGED" end
    local scan=scanBallot()
    if not scan or scan.total~=0 then return "EXISTING_BALLOT" end
    local ballot=prepare(p,scan)
    if not ballot then
        p.status="NEEDS_REVIEW"
        return p.status
    end
    p.status="EDITING"
    p.entries,p.total,p.spent,p.favor=ballot.entries,ballot.total,ballot.spent,ballot.favor
    for _,e in ipairs(p.entries) do
        if phase()~="VOTING" or not fill(e,ballot.costs) then return "EDITING" end
    end
    if not matches(p) or not CanMoveToNextPhase() or Controls.NextButton:IsDisabled()~=false then return "EDITING" end
    if OnNext()~=true or phase()~="CONFIRM" or not matches(p) then return "EDITING" end
    p.status="PREVIEW"
    p.token=token
    return "PREVIEW|"..p.total.."|"..p.spent.."|"..token
end
"""


def build_congress_prepare(turn: int, player: int, stage: int, token: str) -> str:
    """Select a complete, authorized ballot and open its native confirmation page."""
    return (
        _require_feature("world_congress")
        + _popup(turn, player, stage)
        + _VALIDATE
        + f"local token={lua_str(token)}\n"
        + _finish(_APPLY)
    )


def build_congress_confirm(turn: int, player: int, stage: int, token: str) -> str:
    """Confirm just the preview produced by this call, once, via the native button."""
    return (
        _require_feature("world_congress")
        + _popup(turn, player, stage)
        + _VALIDATE
        + f"local token={lua_str(token)}\n"
        + _finish(
            """
local function inspectCongress()
    local p=currentPlan()
    if not p or p.stage~=stage or phase()~="CONFIRM" or p.status~="PREVIEW"
        or p.token~=token or not matches(p) or not CanSubmit()
        or Controls.AcceptButton:IsDisabled()~=false then return "CHANGED" end
    p.status="SENDING"
    p.token=nil
    p.entries=nil
    OnAccept()
    p.status="REQUESTED"
    return "REQUESTED|"..p.total.."|"..p.spent
end
""",
            failure="SUBMISSION_UNCONFIRMED",
        )
    )
