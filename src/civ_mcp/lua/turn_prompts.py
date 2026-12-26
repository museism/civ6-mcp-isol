"""Turn-bound notification checks. None of these functions ends a turn."""

from __future__ import annotations

from civ_mcp.lua._helpers import SENTINEL, _bail, lua_int, lua_str
from civ_mcp.lua.congress_ui import _STAGE
from civ_mcp.lua.espionage import build_spy_escape_route
from civ_mcp.lua.notifications import NATIVE_BLOCKER
from civ_mcp.lua.popup import TURN_POPUP_PROBE


def read_empty_queues() -> str:
    return """
local empty={}
for _,city in Players[Game.GetLocalPlayer()]:GetCities():Members() do
    local queue=city:GetBuildQueue()
    if queue:GetSize()==0 or queue:GetCurrentProductionTypeHash()==0 then
        local name=Locale.Lookup(city:GetName()):gsub("|","/")
        empty[#empty+1]=name.." (id:"..city:GetID()..")"
    end
end
if #empty>0 then print("EMPTY|"..table.concat(empty,", ")) else print("CLEAN") end
print("{SENTINEL}")
""".replace("{SENTINEL}", SENTINEL)


def _study(kind: str) -> str:
    if kind == "ENDTURN_BLOCKING_RESEARCH":
        return "Players[me]:GetTechs():GetResearchingTech()"
    if kind == "ENDTURN_BLOCKING_CIVIC":
        return "Players[me]:GetCulture():GetProgressingCivic()"
    raise ValueError("Unexpected research prompt")


def read_research(kind: str) -> str:
    return f"""
local me=Game.GetLocalPlayer()
local selected={_study(kind)}
print(type(selected)=="number" and selected>=0 and "SELECTED" or "NEEDED")
print("{SENTINEL}")
"""


def read_tokens() -> str:
    return f"""
local me=Game.GetLocalPlayer()
print("TOKENS|"..Players[me]:GetInfluence():GetTokensToGive())
print("{SENTINEL}")
"""


def verify_prompt(turn: int, kind: str) -> str:
    """Recheck the specific HUD prompt in the frame where it may be handled."""
    guard = (
        TURN_POPUP_PROBE
        + NATIVE_BLOCKER
        + f"""
local me=Game.GetLocalPlayer()
local player=Players[me]
if Game.GetCurrentGameTurn()~={lua_int(turn)} or not player or player:IsTurnActive()~=true
   or not ContextPtr or turnPopup() or UI.HasSentTurnComplete()~=false
   or (player.CanUnreadyTurn and player:CanUnreadyTurn()~=false)
   or (UI.IsProcessingMessages and UI.IsProcessingMessages()~=false)
   or (UI.IsGameCoreBusy and UI.IsGameCoreBusy()~=false)
   or DiplomacyManager.HasQueuedSession(me)~=false then
   {_bail("PROMPT_CHANGED")}
end
local current,note=currentBlocker(me)
if current~={lua_str(kind)} then {_bail("NOT_CURRENT")} end
"""
    )
    if kind == "ENDTURN_BLOCKING_WORLD_CONGRESS_LOOK":
        # The native ClosePopup acknowledges this advisory between meetings.
        # Only mark it as reviewed. No vote, proposal, pass or dismissal.
        return (
            guard
            + _STAGE
            + f"""
local wc=Game.GetWorldCongress()
local identity=congressIdentity()
if not identity or congressStage()~=0 or not wc or wc:IsInSession()~=false
    or not PlayerOperations or not PlayerOperations.WORLD_CONGRESS_LOOKED_AT_AVAILABLE then
    {_bail("PROMPT_CHANGED")}
end
local marker=identity.."|"..me.."|"..Game.GetCurrentGameTurn()
if __civmcp_reviewed_agenda==marker then {_bail("REVIEW_PENDING")} end
__civmcp_reviewed_agenda=marker
if UI.RequestPlayerOperation(me,PlayerOperations.WORLD_CONGRESS_LOOKED_AT_AVAILABLE,{{}})==false then
    {_bail("REVIEW_REFUSED")}
end
print("ACKNOWLEDGED")
print("{SENTINEL}")
"""
        )
    if kind == "ENDTURN_BLOCKING_SPY_CHOOSE_ESCAPE_ROUTE":
        # The native escape accessor must only run for a live escape prompt.
        return guard + build_spy_escape_route()
    if kind == "ENDTURN_BLOCKING_CONSIDER_GOVERNMENT_CHANGE":
        action = "player:GetCulture():SetGovernmentChangeConsidered(true)"
    elif kind == "ENDTURN_BLOCKING_GIVE_INFLUENCE_TOKEN":
        action = f"""
local influence=player:GetInfluence()
if influence:GetTokensToGive()~=0 then {_bail("PROMPT_CHANGED")} end
influence:SetGivingTokensConsidered(true)
"""
    else:
        selection = ""
        if kind != "ENDTURN_BLOCKING_GOVERNOR_IDLE":
            selection = f"""
local selected={_study(kind)}
if type(selected)~="number" or selected<0 then {_bail("PROMPT_CHANGED")} end
"""
        action = (
            selection
            + f"""
local found=false
for _,nid in ipairs(NotificationManager.GetList(me)) do
    local entry=NotificationManager.Find(me,nid)
    if entry and entry:IsDismissed()==false and entry:GetEndTurnBlocking()==EndTurnBlockingTypes[current] then
        NotificationManager.Dismiss(me,nid)
        found=true
        break
    end
end
if not found then {_bail("NOT_CURRENT")} end
"""
        )
    return guard + action + f'\nprint("ACKNOWLEDGED")\nprint("{SENTINEL}")\n'
