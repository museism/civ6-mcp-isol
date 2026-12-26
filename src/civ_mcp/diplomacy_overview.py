"""Recognize and leave an idle leader overview through its own close button.

After a locally initiated exchange, OnDiplomacySessionClosed returns to
OVERVIEW_MODE. The portrait can still be visible while there is no session.
OnClose is also used by other modes, so recheck the UI and engine in the
same Lua frame as the callback. Never infer a trade outcome from the screen.
"""

from __future__ import annotations

import asyncio
import logging
import re

from civ_mcp.connection import GameConnection, LuaError
from civ_mcp.lua._helpers import SENTINEL, lua_int
from civ_mcp.lua.popup import (
    NOTICE_POPUPS,
    POPUP_VISIBILITY,
    PROTECTED_POPUPS,
    popup_check,
)
from civ_mcp.settings import simplified_chinese

log = logging.getLogger(__name__)
_VIEW = "DiplomacyActionView"
_DEAL = "DiplomacyDealView"
_OTHER_PANELS = " or ".join(
    popup_check(name)
    for name in (*PROTECTED_POPUPS, *NOTICE_POPUPS)
    if name not in {_VIEW, _DEAL, "LeaderScene"}
)

# The portrait is part of the overview. It is never itself a close target.
# The view owns a private PopupDialog (e.g. confirm denouncement), which
# must be checked inside the view's own VM, not via the HUD's popup list.
_CHECK = (
    POPUP_VISIBILITY
    + f"""
local function idleOverview()
    if ContextPtr:GetID() ~= "{_VIEW}" or ContextPtr:IsHidden() ~= false then return end
    if Controls.OverviewContainer:IsHidden() ~= false
        or Controls.PlayerContainer:IsHidden() ~= false
        or Controls.ConversationContainer:IsHidden() ~= true
        or Controls.VoiceoverTextContainer:IsHidden() ~= true
        or Controls.CloseButton:IsHidden() ~= false
        or Controls.CloseButton:IsDisabled() ~= false
        or Controls.BlackFadeAnim:IsStopped() ~= true
        or m_PopupDialog:IsOpen() ~= false or m_LiteMode ~= false
        or ms_ActiveSessionID ~= nil then return end
    if {popup_check(_DEAL)} ~= false or naturalWonderVisible()
        or {_OTHER_PANELS} then return end
    local turn, me, other = Game.GetCurrentGameTurn(), Game.GetLocalPlayer(), GetSelectedPlayerID()
    if type(me) ~= "number" or me < 0 or me ~= ms_LocalPlayerID
        or type(other) ~= "number" or other < 0 or other > 62 or other == me
        or not Players[other] or Players[other]:IsAlive() ~= true
        or Players[other]:IsMajor() ~= true then return end
    local diplo = Players[me]:GetDiplomacy()
    if diplo:HasMet(other) ~= true or DiplomacyManager.HasQueuedSession(me) ~= false then return end
    for i = 0, 62 do
        if i ~= me and Players[i] and Players[i]:IsAlive() then
            local sid = DiplomacyManager.FindOpenSessionID(me, i)
            if sid ~= nil and sid ~= -1 then return end
            if Players[i]:IsMajor() and diplo:HasMet(i)
                and (DealManager.HasPendingDeal(me, i) ~= false
                    or DealManager.HasPendingDeal(i, me) ~= false) then return end
        end
    end
    for _, id in ipairs(NotificationManager.GetList(me)) do
        local entry = NotificationManager.Find(me, id)
        if not entry then return end
        if not entry:IsDismissed() then
            local kind = entry:GetTypeName()
            if not kind or kind == "" or kind == "NOTIFICATION_DIPLOMACY_SESSION"
                or kind == "NOTIFICATION_DIPLO_DEAL_RECEIVED"
                or kind == "NOTIFICATION_DIPLO_COUNTERDEAL_RECEIVED" then return end
        end
    end
    if Game.GetCurrentGameTurn() ~= turn or Game.GetLocalPlayer() ~= me
        or GetSelectedPlayerID() ~= other or ms_ActiveSessionID ~= nil then return end
    return turn, me, other
end
local ok, turn, me, other = pcall(idleOverview)
"""
)

_INSPECT = (
    _CHECK
    + f"""
if ok and turn then print("IDLE_OVERVIEW|" .. turn .. "|" .. me .. "|" .. other) end
print("{SENTINEL}")
"""
)

_VERIFY = (
    POPUP_VISIBILITY
    + f"""
if {popup_check(_VIEW)} == false and {popup_check(_DEAL)} == false
    and {popup_check("LeaderScene")} == false then print("OVERVIEW_HIDDEN") end
print("{SENTINEL}")
"""
)


def _close_script(turn: int, me: int, other: int) -> str:
    return (
        _CHECK
        + f"""
if ok and turn == {lua_int(turn)} and me == {lua_int(me)} and other == {lua_int(other)}
    and type(OnClose) == "function" then
    local called, result = pcall(OnClose)
    if called and result ~= false then print("OVERVIEW_CLOSE_REQUESTED") end
else
    print("OVERVIEW_CHANGED")
end
print("{SENTINEL}")
"""
    )


async def diplomacy_overview(
    conn: GameConnection,
    *,
    close: bool = False,
    expected_turn: int | None = None,
    expected_player: int | None = None,
) -> str | None:
    """Return None for any other screen. Read-only unless explicitly closing."""
    states = getattr(conn, "lua_states", None)
    if not isinstance(states, dict):
        return None
    indexes = [i for i, name in states.items() if name == _VIEW]
    if len(indexes) != 1:
        return None
    index = indexes[0]
    zh = simplified_chinese()
    attempted = False
    try:
        rows = await conn.execute_in_state(index, _INSPECT, timeout=2.0)
        matches = [s for s in rows if s.startswith("IDLE_OVERVIEW|")]
        if len(matches) != 1 or not re.fullmatch(
            r"IDLE_OVERVIEW\|[0-9]{1,10}\|[0-9]{1,2}\|[0-9]{1,2}", matches[0]
        ):
            return None
        turn, me, other = map(int, matches[0].split("|")[1:])
        if (expected_turn is not None and expected_turn != turn) or (
            expected_player is not None and expected_player != other
        ):
            return None
        if not close:
            return "DIPLOMACY_OVERVIEW | " + (
                "当前是领袖情报概述，无待答选项。调用 dismiss_popup 返回地图，不要重新报价。"
                if zh
                else "Leader overview, no reply required. Use dismiss_popup to return to the map. Do not resend the trade."
            )
        # A fresh core read separates inspection from the guarded action.
        core = await conn.execute_read(
            'print(Game.GetCurrentGameTurn()); print("---END---")'
        )
        if (
            len(core) != 1
            or str(core[0]) != str(turn)
            or conn.lua_states.get(index) != _VIEW
        ):
            return None
        attempted = True
        reply = await conn.execute_in_state(
            index,
            _close_script(turn, me, other),
            timeout=2.0,
            retry_on_disconnect=False,
        )
        if "OVERVIEW_CHANGED" in reply:
            return "DIPLOMACY_VIEW_CHANGED | " + (
                "外交界面已变化或无法核实，未操作。请重新检查 get_pending_diplomacy 和 get_pending_trades。"
                if zh
                else "The view changed or could not be verified. Nothing clicked. Recheck get_pending_diplomacy and get_pending_trades."
            )
        if reply.count("OVERVIEW_CLOSE_REQUESTED") == 1:
            for delay in (0.15, 0.25, 0.4, 0.6):
                await asyncio.sleep(delay)
                if "OVERVIEW_HIDDEN" in await conn.execute_write(_VERIFY):
                    return "DIPLOMACY_OVERVIEW_CLOSED | " + (
                        "已关闭领袖情报概述，未发送外交回复或交易。请用 get_turn_status 核对回合。"
                        if zh
                        else "Closed the leader overview without sending a reply or trade. Check get_turn_status."
                    )
    except (LuaError, OSError, EOFError):
        log.debug("Diplomacy overview could not be verified", exc_info=True)
        if not attempted:
            return None
    return "WAITING_FOR_USER|DIPLOMACY_OVERVIEW | " + (
        "无法确认概述已关闭。请玩家查看画面，仅在仍是情报概述时点右上角的 ×。不要重发交易或结算。"
        if zh
        else "Closure unconfirmed. Ask the player to click × only if the leader overview is still visible. Do not resend the deal or turn."
    )
