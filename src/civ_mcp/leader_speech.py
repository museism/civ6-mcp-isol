"""Identify leader speech independently of recycled dialogue controls."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from civ_mcp.binding import BindingError
from civ_mcp.connection import LuaError
from civ_mcp.lua._helpers import SENTINEL, lua_int
from civ_mcp.lua.popup import (
    NOTICE_POPUPS,
    POPUP_VISIBILITY,
    PROTECTED_POPUPS,
    popup_check,
)

if TYPE_CHECKING:
    from civ_mcp.connection import GameConnection
    from civ_mcp.lua import DiplomacySession

_VIEW = "DiplomacyActionView"
_OTHERS = " or ".join(
    popup_check(name)
    for name in (*PROTECTED_POPUPS, *NOTICE_POPUPS)
    if name not in {_VIEW, "LeaderScene"}
)

# In DiplomacyActionView.ShowCinemaMode the conversation and overview are
# hidden while the voiceover label is visible. StartFadeOut is the game's
# animation-complete transition. Never call CloseFocusedState or CloseSession.
_INSPECT = (
    POPUP_VISIBILITY
    + """
local function stage()
    if ContextPtr:GetID()~="DiplomacyActionView" or ContextPtr:IsHidden()~=false then return "HIDDEN" end
    if ms_ActiveSessionID~=sid or GetSelectedPlayerID()~=other or me~=ms_LocalPlayerID then return "OTHER" end
    if DiplomacyManager.FindOpenSessionID(me,other)~=sid or DiplomacyManager.IsSessionIDOpen(sid)~=true then return "CHANGED" end
    if m_LiteMode~=false or m_PopupDialog:IsOpen()~=false then return "DIALOG" end
    if Controls.ConversationContainer:IsHidden()==false then
        if Controls.ConversationSelectionStack:IsHidden()~=false then return "CHOICES_HIDDEN" end
        local shown,active=0,0
        for _,button in ipairs(Controls.ConversationSelectionStack:GetChildren()) do
            if button:IsHidden()==false then
                shown=shown+1
                if button:IsDisabled()==false then active=active+1 end
            end
        end
        return "CHOICES_"..shown.."_"..active
    end
    if Controls.OverviewContainer:IsHidden()~=true then return "OVERVIEW" end
    if Controls.VoiceoverTextContainer:IsHidden()~=false or Controls.ConversationContainer:IsHidden()~=true then return "WAIT" end
    if Controls.BlackFadeAnim:IsStopped()~=true or Controls.FadeTimerAnim:IsStopped()~=true then return "FADING" end
    local info=DiplomacyManager.GetSessionInfo(sid)
    if not info or not ((info.FromPlayer==other and info.ToPlayer==me) or
        (info.FromPlayer==me and info.ToPlayer==other)) then return "OTHER" end
    if DiplomacyManager.HasQueuedSession(me)~=false then return "QUEUED" end
    if DealManager.HasPendingDeal(me,other)~=false or DealManager.HasPendingDeal(other,me)~=false then return "TRADE" end
    if (__TRADE__)~=false or naturalWonderVisible() or __OTHERS__ then return "OVERLAY" end
    if type(StartFadeOut)~="function" then return "WAIT" end
    if Game.GetCurrentGameTurn()~=turn or Game.GetLocalPlayer()~=me then return "CHANGED" end
    return "SPEECH"
end
local ok,mode=pcall(stage)
if not ok then mode="UNAVAILABLE" end
""".replace("__TRADE__", popup_check("DiplomacyDealView")).replace(
        "__OTHERS__", _OTHERS
    )
)


def _script(session: DiplomacySession, turn: int | None = None) -> str:
    pre = f"""
local turn,me=Game.GetCurrentGameTurn(),Game.GetLocalPlayer()
local other,sid={lua_int(session.other_player_id)},{lua_int(session.session_id)}
"""
    if turn is None:
        tail = 'print("LEADER_VIEW|"..mode.."|"..turn)'
    else:
        tail = f"""
if mode=="SPEECH" and turn=={lua_int(turn)} then
    StartFadeOut()
    print("SPEECH_END_REQUESTED")
else
    print("VIEW_CHANGED")
end"""
    return pre + _INSPECT + tail + f'\nprint("{SENTINEL}")\n'


def _index(conn: GameConnection) -> int | None:
    states = getattr(conn, "lua_states", None)
    if not isinstance(states, dict):
        return None
    indices = [i for i, name in states.items() if name == _VIEW]
    return indices[0] if len(indices) == 1 else None


async def inspect_leader(
    conn: GameConnection, session: DiplomacySession
) -> tuple[str, int | None]:
    """An unresolved session does not itself imply a choice or a farewell."""
    idx = _index(conn)
    if idx is None:
        return "", None
    try:
        rows = await conn.execute_in_state(idx, _script(session), timeout=2.0)
    except BindingError:
        raise
    except (LuaError, OSError, EOFError, ValueError):
        return "UNAVAILABLE", None
    row = (
        re.fullmatch(r"LEADER_VIEW\|([A-Z_0-9]+)\|(\d+)", rows[0])
        if len(rows) == 1
        else None
    )
    return (row[1], int(row[2])) if row else ("UNAVAILABLE", None)


async def finish_speech(
    conn: GameConnection, session: DiplomacySession, turn: int
) -> str:
    """One revalidated request to let a speech reveal the choices. Never retry."""
    idx = _index(conn)
    if idx is None:
        return "DIPLOMACY_VIEW_CHANGED"
    try:
        result = await conn.execute_in_state(
            idx, _script(session, turn), timeout=2.0, retry_on_disconnect=False
        )
    except BindingError:
        raise
    except (LuaError, OSError, EOFError, ValueError):
        return "DIPLOMACY_SPEECH_UNCONFIRMED"
    if result == ["SPEECH_END_REQUESTED"]:
        return result[0]
    return (
        "DIPLOMACY_VIEW_CHANGED"
        if result == ["VIEW_CHANGED"]
        else "DIPLOMACY_SPEECH_UNCONFIRMED"
    )
