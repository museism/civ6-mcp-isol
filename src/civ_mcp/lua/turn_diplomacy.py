"""Distinguish a background negotiation from a decision blocking end turn."""

from __future__ import annotations

from civ_mcp.lua._helpers import SENTINEL, _bail, lua_int, lua_str
from civ_mcp.lua.models import DiplomacySession
from civ_mcp.lua.notifications import build_end_turn
from civ_mcp.lua.popup import POPUP_VISIBILITY, PROTECTED_VISIBLE, popup_check


def background_candidate(session: DiplomacySession) -> bool:
    """Only an empty WAIT warrants further inspection. It never authorizes a reply."""
    return session.phase == "WAIT" and not (
        session.buttons
        or session.choices
        or session.deal_summary
        or session.dialogue_text
        or session.reason_text
    )


# Wait for an explicit all-clear from the game. Missing controls, a stale
# session ID or a failed query must never be interpreted as a hidden panel.
# A counterquote can leave both a cached INCOMING draft and a reverse pending
# flag after EQUALIZE. Neither alone is an offer we can respond to.
_CHECK_BACKGROUND = """
    if DiplomacyManager.IsSessionIDOpen(sid) ~= true then return nil, "CHANGED" end
    local info = DiplomacyManager.GetSessionInfo(sid)
    if not info then return nil, "UNKNOWN" end
    local ours = info.FromPlayer == me and info.ToPlayer == other
    local theirs = info.FromPlayer == other and info.ToPlayer == me
    if not ours and not theirs then return nil, "CHANGED" end
    local outgoing = DealManager.HasPendingDeal(me, other)
    local incoming = DealManager.HasPendingDeal(other, me)
    if type(outgoing) ~= "boolean" or type(incoming) ~= "boolean" then return nil, "UNKNOWN" end
    if theirs and not outgoing and not incoming then return nil, "INCOMING" end

    for _, name in ipairs({"DiplomacyActionView", "DiplomacyDealView"}) do
        if popupVisible("/InGame/" .. name, "/InGame/Diplomacy/" .. name) ~= false then
            return nil, "PANEL"
        end
    end
    -- Quick Deals reparents its modal under Screens when it opens. Its
    -- toolbar alert by itself is just a notification about available goods.
    local quickDeals = ContextPtr:LookUpControl("/InGame/Screens/qd_dealpopup")
    if quickDeals and quickDeals:IsHidden() ~= true then return nil, "QUICK_DEALS" end
    local list = NotificationManager.GetList(me)
    if not list then return nil, "UNKNOWN" end
    for _, id in ipairs(list) do
        local note = NotificationManager.Find(me, id)
        if not note then return nil, "UNKNOWN" end
        if not note:IsDismissed() then
            local kind = note:GetTypeName()
            if not kind or kind == "" then return nil, "UNKNOWN" end
            if kind == "NOTIFICATION_DIPLOMACY_SESSION" or kind == "NOTIFICATION_DIPLO_DEAL_RECEIVED"
                or kind == "NOTIFICATION_DIPLO_COUNTERDEAL_RECEIVED" then return nil, "INCOMING" end
        end
    end
    if UI.CanEndTurn() ~= true then return nil, "NOT_READY" end
    return table.concat({me, other, sid, info.FromPlayer, info.ToPlayer,
        tostring(outgoing), tostring(incoming)}, ":")
"""


# ActionPanel routes these blockers to a ready unit even if CanEndTurn is
# true. Use its native ready list, which excludes automated units. Neither
# a command notification nor a sleeping unit's movement points suffice.
CHECK_UNIT_ORDERS = """
local function unitOrdersPending(me)
    local first = NotificationManager.GetFirstEndTurnBlocking(me)
    local kinds = EndTurnBlockingTypes
    if type(first) ~= "number" or first == kinds.NO_ENDTURN_BLOCKING then return false end
    if first ~= kinds.ENDTURN_BLOCKING_UNITS
        and first ~= kinds.ENDTURN_BLOCKING_UNIT_NEEDS_ORDERS
        and first ~= kinds.ENDTURN_BLOCKING_STACKED_UNITS then return false end
    local note = NotificationManager.FindEndTurnBlocking(first, me)
    if not note or note:IsDismissed() ~= false or note:GetEndTurnBlocking() ~= first then
        return false
    end
    local units = Players[me]:GetUnits()
    if units.GetFirstReadyUnit then
        local unit = units:GetFirstReadyUnit()
        if unit and unit:GetX() >= 0 and unit:GetMovesRemaining() > 0
            and (not unit.IsReadyToMove or unit:IsReadyToMove() == true) then
            return true, unit
        end
        return false
    end
    -- Older rulesets may expose readiness on each unit only.
    for _, unit in units:Members() do
        if unit:GetX() >= 0 and unit:GetMovesRemaining() > 0
            and unit:IsReadyToMove() == true
            and UnitManager.GetActivityType(unit) == ActivityTypes.ACTIVITY_AWAKE then
            return true, unit
        end
    end
    return false
end
"""


def _guard(turn: int, session: DiplomacySession | None) -> str:
    """Recheck the turn and all participants in the Lua frame used for dispatch."""
    other = lua_int(session.other_player_id) if session else -1
    sid = lua_int(session.session_id) if session else -1
    return (
        POPUP_VISIBILITY
        + CHECK_UNIT_ORDERS
        + f"""
local function checkTurn()
    local me = Game.GetLocalPlayer()
    if Game.GetCurrentGameTurn() ~= {lua_int(turn)} then return nil, "TURN_CHANGED" end
    if naturalWonderVisible() then return nil, "NATURAL_WONDER" end
    if {popup_check("DiplomacyActionView")} then return nil, "DIPLOMACY_VIEW" end
    if {PROTECTED_VISIBLE} then return nil, "DECISION" end
    if naturalDisasterVisible() then return nil, "NATURAL_DISASTER" end
    if not me or me < 0 or Players[me]:IsTurnActive() ~= true then return nil, "INACTIVE" end
    -- An active player can still have a completion request in flight.
    -- Recheck on the same frame as ACTION_ENDTURN, including after an MCP restart.
    if (UI.HasSentTurnComplete and UI.HasSentTurnComplete())
        or (Players[me].CanUnreadyTurn and Players[me]:CanUnreadyTurn()) then
        return nil, "ALREADY_SENT"
    end
    if (UI.IsProcessingMessages and UI.IsProcessingMessages())
        or (UI.IsGameCoreBusy and UI.IsGameCoreBusy()) then return nil, "PROCESSING" end
    if DiplomacyManager.HasQueuedSession(me) ~= false then return nil, "QUEUED" end
    local other, sid = {other}, {sid}
    local found = false
    for i = 0, 62 do
        if i ~= me and Players[i] and Players[i]:IsAlive() then
            local current = DiplomacyManager.FindOpenSessionID(me, i)
            if current and current >= 0 then
                if i ~= other or current ~= sid then return nil, "CHANGED" end
                found = true
            end
        end
    end
    if found ~= (other >= 0) then return nil, "CHANGED" end
    -- A missing optional API must not bypass the existing readiness checks.
    local supported, needsOrders = pcall(unitOrdersPending, me)
    if supported and needsOrders then return nil, "UNITS" end
    {_CHECK_BACKGROUND if session else 'return "CLEAR"'}
end
local ok, state, reason = pcall(checkTurn)
if not ok or not state then
    print("TURN_BLOCKED|" .. (reason or "UNKNOWN"))
    print("{SENTINEL}")
    return
end
"""
    )


def build_turn_probe(turn: int, session: DiplomacySession | None) -> str:
    """Read only. An exact repeat of this state is required at submission."""
    return (
        _guard(turn, session)
        + f"""
print("BACKGROUND|" .. state)
print("{SENTINEL}")
"""
    )


def build_checked_end_turn(
    turn: int, session: DiplomacySession | None, expected: str
) -> str:
    """Submit exactly one normal end turn only if the preflight still holds."""
    return (
        _guard(turn, session)
        + f"if state ~= {lua_str(expected)} then {_bail('TURN_BLOCKED|CHANGED')} end\n"
        + """
-- A production notification can arrive during the snapshot. Do not
-- send ACTION_ENDTURN over a verified pending city choice.
local function productionPending()
    local me=Game.GetLocalPlayer()
    local kind=EndTurnBlockingTypes.ENDTURN_BLOCKING_PRODUCTION
    if type(kind)~="number" or NotificationManager.GetFirstEndTurnBlocking(me)~=kind then return false end
    local note=NotificationManager.FindEndTurnBlocking(kind,me)
    return note and note:IsDismissed()==false and note:GetEndTurnBlocking()==kind
end
local ok,required=pcall(productionPending)
if ok and required then
    print("TURN_BLOCKED|ENDTURN_BLOCKING_PRODUCTION")
    print("{SENTINEL}")
    return
end
""".replace("{SENTINEL}", SENTINEL)
        + f"if UI.CanEndTurn() ~= true then {_bail('TURN_BLOCKED|NOT_READY')} end\n"
        + build_end_turn()
    )
