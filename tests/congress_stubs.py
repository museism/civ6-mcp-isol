"""Small, offline UI contexts. No FireTuner port or game process required."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

from lupa import lua51

from civ_mcp.game_state import GameState

# The native popup owns these tables as locals, not globals accessible from
# InGame. Keep the test harness equally strict about the context boundary.
SCENE = r"""
turn, player, favor, seed, mapseed = 181, 1, 144, 99, -3
stage, visible, remaining = 1, "WorldCongressPopup", 0
paused, network, sent = false, false, false
clicks, previews, accepts, notices, sentRows = 0, 0, 0, 0, {}
agenda = {
    [0]={Type=6,TargetType="YieldType",PossibleTargets={"生产力","金币","信仰值"}},
    [1]={Type=7,TargetType="ResourceType",PossibleTargets={"香料","茶叶"}},
    Stage=1,
}
proposals={Proposals={}}
review={Resolutions={}}
defs={
    [6]={Hash=-15,ResolutionType="MERCENARY",Name="雇佣兵公司",Effect1Description="+100%",Effect2Description="-50%"},
    [7]={Hash=18,ResolutionType="LUXURY",Name="奢侈品政策",Effect1Description="重复提供",Effect2Description="无法提供"}
}
GameInfo={Resolutions=defs,VotingBlockers={[1]={NoDownvote=true},[2]={NoUpvote=true,NoDownvote=true}}}
costs={MaxVotes=5,[0]=0,6,18,36,60}
wc={
    IsInSession=function() return stage==1 or stage==2 end,
    GetMeetingStatus=function() return {TurnsLeft=remaining} end,
    GetVotesandFavorCost=function(_,p) assert(p==player);return costs end,
    GetResolutions=function(_,p) assert(p==player);return agenda end,
    GetProposals=function(_,p) assert(p==player);return proposals end,
    GetReview=function(_,p) assert(p==player);return review end,
}
Game={
    GetWorldCongress=function() return wc end,
    GetLocalPlayer=function() return player end,
    GetCurrentGameTurn=function() return turn end,
    GetCurrentTurnSegment=function() return stage end,
}
DB={MakeHash=function(k) return ({TURNSEG_WORLDCONGRESS_1=1,TURNSEG_WORLDCONGRESS_2=2,TURNSEG_WORLDCONGRESS_RESOLUTION=3})[k] end}
GameConfiguration={
    GetValue=function() return seed end, IsPaused=function() return paused end,
    IsNetworkMultiplayer=function() return network end,IsHotseat=function() return false end,
}
MapConfiguration={GetValue=function() return mapseed end}
Locale={Lookup=function(x) return x end}
UI={HasSentTurnComplete=function() return sent end}
Players={[1]={GetFavor=function() return favor end,
    GetDiplomacy=function() return {HasMet=function(_,id) return id==7 end} end}}
PlayerConfigurations={
    [1]={GetCivilizationShortDescription=function() return "本国" end},
    [7]={GetCivilizationShortDescription=function() return "刚果" end},
}
function control(hidden,disabled,text)
    return {IsHidden=function() return hidden and hidden() or false end,
            IsDisabled=function() return disabled and disabled() or false end,
            GetText=function() return text and text() end}
end
function context(name)
    return {GetID=function() return name end,
            IsHidden=function() return name~=visible end,
            IsVisible=function() return name==visible end,
            LookUpControl=function(_,path)
                local id=string.match(path,"([^/]+)$")
                return control(function() return id~=visible and id~=overlay end)
            end}
end

env={}
function run(name,code)
    local t=env[name]
    if not t then
        t=setmetatable({ContextPtr=context(name)}, {__index=_G})
        env[name]=t
    end
    return setfenv(assert(loadstring(code)),t)()
end
function legacy(status)
    env.InGame.__civmcp_wc_plan={game="99/-3",turn=181,player=1,status=status}
    if status=="REGISTERED" then
        env.InGame.__civmcp_wc_handler=function() error("legacy handler fired") end
    end
end
function setProposal(restriction)
    proposals={Proposals={[8]={ProposalsOfType={{
        Type=8,Sender=1,Target=7,Description="援助请求",VotingRestriction=restriction,
    }}}}}
end
"""
NOTICE = r"""
Controls={
    AcceptButton=control(),Title=control(nil,nil,function()
        return stage==1 and "LOC_WORLD_CONGRESS_INTRO_TITLE" or "LOC_SPECIAL_CONGRESS_INTRO_TITLE"
    end),
    Status=control(nil,nil,function() return ready and "LOC_WORLD_CONGRESS_BETWEEN_TURNS_READY" or "WAIT" end),
    TimerAnim={IsStopped=function() return stopped end}
}
function OnClose()
    _G.notices=notices+1
    _G.visible="WorldCongressPopup"
end
function OnHide()
    assert(ready and stopped)
    _G.notices=notices+1
    _G.visible="NONE"
end
"""
POPUP = r"""
local choices,rows,props={},{},{}
local function button() return control(nil,function() return disallow end) end
local function widget()
    local w={UpButton=button(),DownButton=button(),number=0}
    w.Label=control(nil,nil,function() return "[ICON_VOTE_UP]"..w.number end)
    return w
end
local function render()
    if stage~=2 then
        for i,res in pairs(agenda) do
            if type(i)=="number" then
                local def=defs[res.Type]
                local instance={Vote1=widget(),Vote2=widget()}
                local function option(o)
                    return {choice=o,votes=0,cost=0,instance=instance,data=def,kResolutionData=res}
                end
                choices[def.Hash]={hash=def.Hash,target=-1,choice=-1,instance=instance}
                rows[i]={Hash=def.Hash,A=option(1),B=option(2)}
            end
        end
    end
    for _,cat in pairs(proposals.Proposals) do
        for _,p in pairs(cat.ProposalsOfType) do
            local block=GameInfo.VotingBlockers[p.VotingRestriction]
            if not p.Disabled and not (block and block.NoUpvote and block.NoDownvote) then
                props[#props+1]={data=p,votes=0,cost=0,voteDirection=0,instance={Vote=widget()},voteBlocker=block}
            end
        end
    end
end
render()
function changeTarget() choices[-15].target=3 end
function manual() rows[0].A.votes=1; UpdateAllVotingWidgets(costs) end
function missingRow() rows[1]=nil end
function UpdateResolutionChoice() end
function UpdateVotingWidget(w,data)
    if not frozenLabel then w.number=data.votes end
end
originalChoice,originalWidget=UpdateResolutionChoice,UpdateVotingWidget
function UpdateAllVotingWidgets(c)
    for _,r in pairs(rows) do
        UpdateVotingWidget(r.A.instance.Vote1,r.A,c,TestResolutionVote,1)
        if broken then error("renderer error") end
        UpdateVotingWidget(r.B.instance.Vote2,r.B,c,TestResolutionVote,2)
    end
    for _,p in pairs(props) do UpdateVotingWidget(p.instance.Vote,p,c,TestProposalVote) end
end
function TestResolutionVote() return not rejectVote end
function OnVoteResolution(o,dir,r,c,test)
    return function()
        assert(not test and dir==1 and o==r.choice)
        _G.clicks=clicks+1
        if clicks==interrupt then error("callback failed") end
        if ignored then return end
        r.votes=r.votes+1
        r.cost=c[r.votes-1]
        local choice=choices[r.data.Hash]
        if choice.choice~=o then choice.target=-1 end
        choice.choice=o
        UpdateResolutionChoice(choice)
        UpdateAllVotingWidgets(c)
    end
end
function TestProposalVote() return true end
function OnVoteProposal(dir,r,c,test)
    return function()
        assert(not test and (dir==1 or dir==-1))
        _G.clicks=clicks+1
        r.voteDirection=dir
        r.votes=r.votes+1
        r.cost=c[r.votes-1]
        UpdateAllVotingWidgets(c)
    end
end
function CanMoveToNextPhase()
    if page~="VOTING" or blockNext then return false end
    for _,v in pairs(choices) do if v.choice<=0 or v.target<=0 then return false end end
    for _,p in pairs(props) do if p.votes==0 then return false end end
    return true
end
function OnNext()
    assert(CanMoveToNextPhase())
    _G.previews=previews+1
    if not stay then _G.page="CONFIRM" end
    return true
end
function CanSubmit() return not refuseSubmit end
function OnAccept()
    assert(page=="CONFIRM" and CanSubmit())
    _G.accepts=accepts+1
    for _,r in pairs(rows) do
        local c=choices[r.Hash]
        sentRows[r.Hash]={o=c.choice,t=c.target-1,v=r.A.votes+r.B.votes}
        _G.favor=favor-r.A.cost-r.B.cost
    end
    for _,p in pairs(props) do
        sentRows[p.data.TypeName or p.data.Type]=p.voteDirection*p.votes
        _G.favor=favor-p.cost
    end
    if failAccept then error("lost ACK") end
    if not stuck then _G.visible="WorldCongressBetweenTurns" end
end
function OnClose()
    assert(page=="RESULTS" and (stage==0 or stage==3))
    _G.notices=notices+1
    if not stuck then _G.visible="NONE" end
end
_G.page="VOTING"
local function unlessPage(p) return function() return page~=p end end
Controls={
    ReviewTabsContainer=control(function() return page=="VOTING" or page=="CONFIRM" end),
    ResolutionContainer=control(unlessPage("VOTING")),
    ReviewContainer=control(function() return page=="VOTING" end),
    NextButton=control(unlessPage("VOTING"),function() return disabledNext end),
    AcceptButton=control(unlessPage("CONFIRM"),function() return disabledAccept end),
    AvailableProposalsSelected=control(unlessPage("EMERGENCY")),
    LastResultsSelected=control(unlessPage("RESULTS")),
    ReturnButton=control(unlessPage("RESULTS")),
    PassButton=control(unlessPage("EMERGENCY"))
}
"""


class CongressGame:
    lua_states: dict[int, str]

    def __init__(self, setup="", popup=POPUP):
        self.lua_states = {
            2: "InGame",
            4: "WorldCongressIntro",
            8: "WorldCongressPopup",
            12: "WorldCongressBetweenTurns",
        }

        self.lua = lua51.LuaRuntime()
        self.lua.execute(SCENE)
        self.lua.globals().run("InGame", "")
        self.lua.execute(setup)
        self.lua.globals().run("WorldCongressPopup", popup)
        for key in (4, 12):
            self.lua.globals().run(self.lua_states[key], NOTICE)
        self.gs = GameState(self)
        self.gs.check_game_over = AsyncMock(return_value=None)
        self.gs.get_diplomacy_sessions = AsyncMock(return_value=[])
        self.gs.get_pending_deals = AsyncMock(return_value=[])
        self.before_accept = ""
        self.lose_reply = False

    def script(self, code):
        self.lua.execute(code)

    def check(self, condition):
        assert self.lua.eval(condition), condition

    def queue(self, votes, **kwargs):
        return asyncio.run(self.gs.queue_wc_votes(votes, **kwargs))

    def query(self):
        return asyncio.run(self.gs.get_world_congress())

    async def execute_read(self, code, **kwargs):
        assert "Game.GetCurrentGameTurn()" in code
        return [str(self.lua.globals().turn)]

    async def execute_write(self, code, **kwargs):
        return await self.execute_in_state(2, code, **kwargs)

    async def execute_in_state(
        self, index, code, *, retry_on_disconnect=False, **kwargs
    ):
        assert not retry_on_disconnect
        lines = []
        self.lua.globals().print = lines.append
        if "OnAccept()" in code:
            self.script(self.before_accept)
        self.lua.globals().run(self.lua_states[index], code)
        if "OnAccept()" in code and self.lose_reply:
            raise ConnectionResetError()
        assert lines[-1] == "---END---"
        return lines[:-1]
