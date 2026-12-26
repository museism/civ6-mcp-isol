"""Read and answer the separate World Crisis page that can follow Congress.

A native OK acknowledges an event already underway. Join and Reject are
distinct player decisions. Recovery and generic dismissal never choose one.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import uuid4

from civ_mcp.lua._helpers import SENTINEL, lua_int, lua_str
from civ_mcp.lua.popup import (
    NOTICE_POPUPS,
    POPUP_VISIBILITY,
    PROTECTED_POPUPS,
    popup_check,
)
from civ_mcp.lua.turn_status import build_turn_screen_query, parse_turn_screen

if TYPE_CHECKING:
    from civ_mcp.game_state import GameState

NAME = "WorldCrisisPopup"
PANEL = "PANEL|" + NAME
CHANGED = (
    "CRISIS_CHANGED | Check get_turn_status and get_world_congress. No response issued."
)
HOLD = "CRISIS_UNCONFIRMED | The panel did not confirm closure. Do not repeat the response."
OTHERS = " or ".join(
    popup_check(p) for p in (*PROTECTED_POPUPS, *NOTICE_POPUPS) if p != NAME
)


@dataclass(frozen=True)
class Crisis:
    ticket: str
    turn: int
    index: int
    mode: str


def _script(
    turn: int, ticket: str, preview: Crisis | None = None, action: str = ""
) -> str:
    """Re-read the visible controls in the same frame as the callback."""
    body = f"""
    if __civmcp_crisis_done==key then return "ALREADY_SENT" end
    -- Keep the exact raw fields here, never compare their display encoding
    -- after transport. Only the single-use ASCII ticket crosses back.
    __civmcp_crisis_review={{ticket={lua_str(ticket)},key=key}}
    local shown={{turn,me,mode}}
    for _,field in ipairs(fields) do
        shown[#shown+1]=(field:gsub("[|%z\\001-\\031]"," "))
    end
    return "PAGE|"..table.concat(shown,"|")
"""
    if preview is not None:
        mode, button, handler = {
            "acknowledge": ("NOTICE", "OKButton", "OnClose"),
            "join": ("CHOICE", "JoinButton", "OnJoinClicked"),
            "reject": ("CHOICE", "RejectButton", "OnRejectClicked"),
        }[action]
        body = f"""
    local seen=__civmcp_crisis_review
    if not seen or seen.ticket~={lua_str(preview.ticket)} then return "EXPIRED" end
    __civmcp_crisis_review=nil
    if key~=seen.key or mode~="{mode}" then return "CONTENT_CHANGED" end
    if __civmcp_crisis_done==key then return "ALREADY_SENT" end
    if not GameConfiguration or GameConfiguration.IsPaused()~=false
        or GameConfiguration.IsNetworkMultiplayer()~=false or GameConfiguration.IsHotseat()~=false
        or Controls.{button}:IsDisabled()~=false or Controls.{button}:IsVisible()~=true
        or type({handler})~="function" then return "NOT_READY" end
    __civmcp_crisis_done=key
    {handler}()
    return "REQUESTED"
"""
    return (
        POPUP_VISIBILITY
        + f"""
local function describe(control)
    if not control or control:IsHidden() then return "" end
    local text=control:GetText()
    if type(text)~="string" then return "" end
    return text
end
local function inspectCrisis()
    local turn,me=Game.GetCurrentGameTurn(),Game.GetLocalPlayer()
    if ContextPtr:GetID()~="{NAME}" or turn~={lua_int(turn)} or me<0
        or ContextPtr:IsHidden()~=false or ContextPtr:IsVisible()~=true
        or {popup_check(NAME)}~=true or naturalWonderVisible() or {OTHERS} then return "CHANGED" end
    if Controls.SlideOnShow and Controls.SlideOnShow:IsReversing() then return "CLOSING" end
    local yes,no,ok=Controls.JoinButton,Controls.RejectButton,Controls.OKButton
    local mode
    if yes:IsHidden()==true and no:IsHidden()==true and ok:IsHidden()==false then
        mode="NOTICE"
    elseif yes:IsHidden()==false and no:IsHidden()==false and ok:IsHidden()==true then
        mode="CHOICE"
    else return "CHANGED" end
    local title,summary=describe(Controls.TitleString),describe(Controls.TrinketString)
    local target,city=describe(Controls.CrisisTargetTitle),describe(Controls.CrisisTargetTitle2)
    local duration,goal=describe(Controls.CrisisDuration),describe(Controls.CrisisTrinketTitle)
    if title=="" and summary=="" then return "CHANGED" end
    if mode=="CHOICE" and summary=="" and target=="" and city=="" then return "CHANGED" end
    local fields={{title,summary,target,city,duration,goal}}
    local parts={{turn,me,mode}}
    for _,field in ipairs(fields) do parts[#parts+1]=#field..":"..field end
    local key=table.concat(parts,"|")
    if Game.GetLocalPlayer()~=me or Game.GetCurrentGameTurn()~=turn then return "CHANGED" end
    {body}
end
local ok,value=pcall(inspectCrisis)
print("CRISIS|"..(ok and value or "UNKNOWN"))
print("{SENTINEL}")
"""
    )


async def _page(gs: GameState) -> tuple[int | None, str]:
    return parse_turn_screen(
        await gs.conn.execute_write(build_turn_screen_query(), timeout=2.5)
    )


def _index(gs: GameState) -> int | None:
    indices = [i for i, name in gs.conn.lua_states.items() if name == NAME]
    return indices[0] if len(indices) == 1 else None


async def _call(gs: GameState, index: int, script: str) -> str:
    rows = await gs.conn.execute_in_state(
        index, script, timeout=3.0, retry_on_disconnect=False
    )
    messages = [s.removeprefix("CRISIS|") for s in rows if s.startswith("CRISIS|")]
    return messages[0] if len(messages) == 1 else "UNKNOWN"


async def inspect_crisis(gs: GameState) -> str:
    gs._crisis_preview = None
    turn, panel = await _page(gs)
    if turn is None or panel == "UNKNOWN":
        return CHANGED
    if panel != PANEL:
        return f"NO_WORLD_CRISIS | Turn {turn}, screen={panel}."
    index = _index(gs)
    if index is None or await gs.get_core_turn() != turn:
        return CHANGED
    ticket = uuid4().hex
    result = await _call(gs, index, _script(turn, ticket))
    if result in {"CLOSING", "ALREADY_SENT"}:
        return HOLD
    key = result.removeprefix("PAGE|")
    fields = key.split("|")
    if (
        not result.startswith("PAGE|")
        or len(fields) != 9
        or fields[0] != str(turn)
        or not fields[1].isdigit()
        or fields[2] not in {"NOTICE", "CHOICE"}
    ):
        return f"CRISIS_UNCONFIRMED | Turn {turn}, page={result.split('|')[0]}. No response issued."
    mode = fields[2]
    preview = Crisis(ticket, turn, index, mode)
    gs._crisis_preview = preview
    hint = (
        "Only the native OK button is available. Use crisis_action=acknowledge to mark this incident seen."
        if mode == "NOTICE"
        else "Review this invitation and choose exactly one action, join or reject."
    )
    return (
        f"WORLD_CRISIS_{mode} | turn={turn} | "
        + " · ".join(x for x in fields[3:] if x)
        + f'\n{hint} Use queue_wc_votes with votes="[]", crisis_action and crisis_ticket={preview.ticket}.'
    )


async def respond(gs: GameState, ticket: str, action: str) -> str:
    p = gs._crisis_preview
    if p is None or p.ticket != ticket:
        return CHANGED + " reason=TICKET"
    permitted = {"NOTICE": {"acknowledge"}, "CHOICE": {"join", "reject"}}
    if action not in permitted[p.mode]:
        return "Error: This action is unavailable on the reviewed crisis screen. No response issued."
    gs._crisis_preview = None
    if (
        gs._last_game_over
        or await gs.get_core_turn() != p.turn
        or await _page(gs) != (p.turn, PANEL)
        or _index(gs) != p.index
    ):
        return CHANGED + " reason=PAGE_OR_TURN"
    reply = await _call(gs, p.index, _script(p.turn, p.ticket, p, action))
    if reply in {"CHANGED", "NOT_READY", "EXPIRED", "CONTENT_CHANGED"}:
        return CHANGED + f" reason={reply}"
    if reply != "REQUESTED":
        return HOLD
    for delay in (0.1, 0.25, 0.55, 1.0, 1.5):
        await asyncio.sleep(delay)
        turn, panel = await _page(gs)
        if turn is not None and turn >= p.turn and panel not in {PANEL, "UNKNOWN"}:
            return (
                f"WORLD_CRISIS_CLOSED | response={action}, turn={turn}, next={panel}. "
                "Only closure verified. Do not repeat the response. Use get_turn_status."
            )
    return HOLD
