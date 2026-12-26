"""Read one InGame snapshot of an outstanding end-turn request."""

from __future__ import annotations

import re

from civ_mcp.lua._helpers import SENTINEL
from civ_mcp.lua.notifications import BLOCKING_TOOL_MAP
from civ_mcp.lua.popup import NOTICE_POPUPS, PROTECTED_POPUPS, TURN_POPUP_PROBE
from civ_mcp.lua.turn_diplomacy import CHECK_UNIT_ORDERS


def build_turn_screen_query() -> str:
    """Read the UI's turn and any blocking screen together, even between turns."""
    return (
        TURN_POPUP_PROBE
        + f"""
local turn = Game.GetCurrentGameTurn()
local ok, panel = pcall(turnPopup)
if type(turn) == "number" and turn == Game.GetCurrentGameTurn() then
    print("TURN_SCREEN|" .. tostring(turn) .. "|" .. (ok and (panel or "CLEAR") or "UNKNOWN"))
end
print("{SENTINEL}")
"""
    )


def parse_turn_screen(lines: list[str]) -> tuple[int | None, str]:
    rows = [line.split("|", 2) for line in lines if line.startswith("TURN_SCREEN|")]
    if len(rows) != 1 or len(rows[0]) != 3:
        return None, "UNKNOWN"
    _, turn, panel = rows[0]
    if not (turn.isascii() and turn.isdigit() and len(turn) <= 10):
        return None, "UNKNOWN"
    if panel not in {"NATURAL_WONDER", "CLEAR", "UNKNOWN"}:
        prefix, _, name = panel.partition("|")
        if prefix != "PANEL" or name not in (*PROTECTED_POPUPS, *NOTICE_POPUPS):
            return None, "UNKNOWN"
    return int(turn), panel


_KNOWN_BLOCKERS = ", ".join(f'"{key}"' for key in BLOCKING_TOOL_MAP)
_UNIT_BLOCKERS = {
    "ENDTURN_BLOCKING_UNITS",
    "ENDTURN_BLOCKING_UNIT_NEEDS_ORDERS",
    "ENDTURN_BLOCKING_STACKED_UNITS",
}


def native_blocker(lines: list[str], turn: int) -> str | None:
    """Accept one same-turn decision reported by the verified notification."""
    keys = [line.split("|") for line in lines if line.startswith("NATIVE_BLOCKER|")]
    if (
        len(keys) == 1
        and len(keys[0]) == 3
        and keys[0][1] == str(turn)
        and re.fullmatch(r"ENDTURN_BLOCKING_[A-Z_]{1,90}", keys[0][2])
    ):
        return keys[0][2]
    return None


def build_turn_status_query() -> str:
    """Inspect the native ActionPanel state without making a request or subscribing."""
    return (
        TURN_POPUP_PROBE
        + CHECK_UNIT_ORDERS
        + """
local function snapshot()
    local turn, me = Game.GetCurrentGameTurn(), Game.GetLocalPlayer()
    if type(turn) ~= "number" or type(me) ~= "number" or me < 0 then return end
    local panel = turnPopup()
    if panel then return tostring(turn) .. "|" .. panel end
    local player = Players[me]
    if not player then return end
    local active = player:IsTurnActive()
    local sent = UI.HasSentTurnComplete()
    local unready = player:CanUnreadyTurn()
    local processing = UI.IsProcessingMessages()
    local busy = UI.IsGameCoreBusy()
    local canEnd = UI.CanEndTurn()
    if type(active) ~= "boolean" or type(sent) ~= "boolean"
        or type(unready) ~= "boolean" or type(processing) ~= "boolean"
        or type(busy) ~= "boolean" or type(canEnd) ~= "boolean" then return end

    local first = NotificationManager.GetFirstEndTurnBlocking(me)
    local none = EndTurnBlockingTypes.NO_ENDTURN_BLOCKING
    if type(first) ~= "number" or type(none) ~= "number" then return end
    local blocker = "NONE"
    if first ~= none then
        -- A stale blocker ID alone does not establish a local decision.
        local note = NotificationManager.FindEndTurnBlocking(first, me)
        if not note or note:IsDismissed() ~= false
            or note:GetEndTurnBlocking() ~= first then return end
        blocker = "BLOCKED"
        pcall(function()
            -- Some contexts expose enum fields via an index metamethod.
            -- Prefer the named field even if pairs() cannot enumerate it.
            for _,key in ipairs({__KNOWN_BLOCKERS__}) do
                if EndTurnBlockingTypes[key]==first then
                    print("NATIVE_BLOCKER|" .. turn .. "|" .. key)
                    return
                end
            end
            for key, value in pairs(EndTurnBlockingTypes) do
                if value == first and type(key) == "string" and key:match("^ENDTURN_BLOCKING_[A-Z_]+$") then
                    print("NATIVE_BLOCKER|" .. turn .. "|" .. key)
                    break
                end
            end
        end)
        local ok, ready, unit = pcall(unitOrdersPending, me)
        if ok and ready == true then
            blocker = "UNITS"
            pcall(function()
                print(table.concat({"READY_UNIT", turn, unit:GetID(), unit:GetX(),
                    unit:GetY(), unit:GetMovesRemaining()}, "|"))
            end)
        end
    end
    if Game.GetCurrentGameTurn() ~= turn or Game.GetLocalPlayer() ~= me then return end
    return table.concat({turn, tostring(active), tostring(sent), tostring(unready),
        tostring(processing), tostring(busy), tostring(canEnd), blocker}, "|")
end
local ok, row = pcall(snapshot)
print("TURN_STATUS|" .. (ok and row or "UNKNOWN"))
print("{SENTINEL}")
""".replace("__KNOWN_BLOCKERS__", _KNOWN_BLOCKERS).replace("{SENTINEL}", SENTINEL)
    )


def parse_turn_status(
    lines: list[str], expected_turn: int, *, pending: bool = True
) -> str:
    """Classify one observation. Only repeated RETURNED can clear a pending action."""
    if type(expected_turn) is not int or expected_turn < 0:
        return "UNKNOWN"
    rows = [line.split("|") for line in lines if line.startswith("TURN_STATUS|")]
    if rows == [["TURN_STATUS", str(expected_turn), "NATURAL_WONDER"]]:
        return "NATURAL_WONDER"
    if (
        len(rows) == 1
        and len(rows[0]) == 4
        and rows[0][1:3] == [str(expected_turn), "PANEL"]
    ):
        name = rows[0][3]
        if name in NOTICE_POPUPS or name in PROTECTED_POPUPS:
            return "PANEL|" + name
    if len(rows) != 1 or len(rows[0]) != 9:
        return "UNKNOWN"
    _, turn, *flags, blocker = rows[0]
    if not (turn.isascii() and turn.isdigit() and len(turn) <= 10):
        return "UNKNOWN"
    if blocker not in {"NONE", "BLOCKED", "UNITS"} or any(
        flag not in {"true", "false"} for flag in flags
    ):
        return "UNKNOWN"
    active, sent, unready, processing, busy, can_end = (f == "true" for f in flags)
    if int(turn) < expected_turn or (unready and not sent):
        return "UNKNOWN"
    if int(turn) > expected_turn:
        return "ADVANCED"
    if processing or busy:
        return "BUSY"
    if sent:
        return "IN_FLIGHT"
    if not active:
        return "UNKNOWN" if can_end else "INACTIVE"
    if blocker == "UNITS":
        return "UNITS"
    # CanEndTurn is permission to submit. It does not describe whether
    # ActionPanel still has decisions (e.g. a city needing production).
    # Never release an outstanding request on an ambiguous unit alert.
    if can_end and blocker == "BLOCKED" and pending:
        key = native_blocker(lines, expected_turn)
        if key not in BLOCKING_TOOL_MAP or key in _UNIT_BLOCKERS:
            return "UNKNOWN"
    if can_end or blocker == "BLOCKED":
        return "RETURNED"
    return "UNKNOWN"
