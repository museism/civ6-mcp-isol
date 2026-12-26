"""Authorize player orders for a single observed game turn.

An MCP call can span multiple FireTuner requests. Keep checks scoped to the
request so background observers, replies and recovery can still inspect the UI.
"""

from __future__ import annotations

import asyncio
import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING

from civ_mcp.lua._helpers import GAME_FINISHED, SENTINEL
from civ_mcp.lua.popup import (
    POPUP_VISIBILITY,
    PROTECTED_POPUPS,
    PROTECTED_VISIBLE,
    TURN_POPUP_PROBE,
    popup_check,
)
from civ_mcp.settings import simplified_chinese
from civ_mcp.turn_panels import panel_guidance

if TYPE_CHECKING:
    from collections.abc import Iterator

    from civ_mcp.game_state import GameState


# Do not block replies to leaders, trades, or votes during AI processing.
# Only commands that require normal local control go through this preflight.
PLAYER_ORDERS = frozenset(
    {
        "unit_action",
        "skip_remaining_units",
        "upgrade_unit",
        "promote_unit",
        "spy_action",
        "send_envoy",
        "choose_pantheon",
        "found_religion",
        "choose_dedication",
        "appoint_governor",
        "assign_governor",
        "promote_governor",
        "set_policies",
        "change_government",
        "propose_trade",
        "propose_peace",
        "send_diplomatic_action",
        "form_alliance",
        "set_city_production",
        "purchase_item",
        "purchase_tile",
        "set_research",
        "recruit_great_person",
        "patronize_great_person",
        "reject_great_person",
        "set_city_focus",
    }
)


class OrderPaused(RuntimeError):
    """Control is uncertain or belongs to a different turn."""


class PanelBeforeOrder(OrderPaused):
    """A screen preempted a command before it reached a handler."""

    def __init__(self, status: str, turn: int):
        self.status = status
        self.turn = turn
        hint = (
            "未下令，勿重发。"
            if simplified_chinese()
            else "No order submitted. Do not resend."
        )
        super().__init__(f"ORDER_PAUSED | {status} | {hint} {panel_guidance(status)}")


@dataclass
class OrderWindow:
    turn: int
    player: int
    interrupted: str | None = None
    diplomatic_ui: bool = False
    choosing_artifact: bool = False


_window: ContextVar[OrderWindow | None] = ContextVar("civ6_order", default=None)


@contextmanager
def pin_order(window: OrderWindow) -> Iterator[None]:
    token = _window.set(window)
    try:
        yield
    finally:
        _window.reset(token)


def current_order() -> OrderWindow | None:
    return _window.get()


_CONTROL = (
    TURN_POPUP_PROBE
    + GAME_FINISHED
    + f"""
local function check()
    local turn, me = Game.GetCurrentGameTurn(), Game.GetLocalPlayer()
    if type(turn) ~= "number" or type(me) ~= "number" or me < 0 then return end
    local p = Players[me]
    if not p or not ContextPtr or not UI then return end
    if gameFinished(me) then return "FINISHED" end
    local panel = turnPopup()
    if panel and not (selectArtifact and panel=="PANEL|ChooseArtifact") then return panel .. "|" .. turn .. "|" .. me end
    if p:IsTurnActive() ~= true or UI.HasSentTurnComplete() ~= false
        or (p.CanUnreadyTurn and p:CanUnreadyTurn() ~= false) then return "INACTIVE" end
    if (UI.IsProcessingMessages and UI.IsProcessingMessages() ~= false)
        or (UI.IsGameCoreBusy and UI.IsGameCoreBusy() ~= false) then return "BUSY|" .. turn .. "|" .. me end
    if Game.GetCurrentGameTurn() ~= turn or Game.GetLocalPlayer() ~= me then return end
    return "READY|" .. turn .. "|" .. me
end
local ok, result = pcall(check)
print("ORDER_CONTROL|" .. (ok and result or "UNKNOWN"))
print("{SENTINEL}")
"""
)


_ARTIFACT_PROTECTION = " or ".join(
    popup_check(n) for n in PROTECTED_POPUPS if n != "ChooseArtifact"
)


async def authorize_order(
    gs: GameState, *, choosing_artifact: bool = False
) -> OrderWindow:
    if gs._last_game_over is not None:
        raise OrderPaused("GAME OVER | No further orders.")
    if gs._unreported_advance is not None:
        raise OrderPaused(
            "TURN_ADVANCED | Collect the previous report with end_turn once before giving orders."
        )
    if gs._pending_end_turn:
        raise OrderPaused("TURN_PENDING | Check get_turn_status before issuing orders.")
    turn = await gs.get_core_turn()
    if turn is None:
        raise OrderPaused(
            "TURN_UNCONFIRMED | Check get_game_overview. No order submitted."
        )
    if gs._observed_turn is not None and turn != gs._observed_turn:
        raise OrderPaused(
            f"TURN_CHANGED | previous={gs._observed_turn}, GameCore={turn}. Check get_game_overview."
        )
    # A previous native command may still be settling. Wait only before
    # dispatch and only while the same active player is processing messages.
    busy_player = None
    control = "local selectArtifact=" + str(choosing_artifact).lower() + "\n" + _CONTROL
    for delay in (0.0, 0.08, 0.22, 0.45):
        if delay:
            await asyncio.sleep(delay)
        lines = await gs.conn.execute_write(control)
        rows = [
            line.removeprefix("ORDER_CONTROL|")
            for line in lines
            if line.startswith("ORDER_CONTROL|")
        ]
        result = rows[0] if len(rows) == 1 else "UNKNOWN"
        busy = re.fullmatch(r"BUSY\|([0-9]{1,10})\|([0-9]{1,2})", result)
        if not busy:
            break
        if int(busy[1]) != turn or busy_player not in (None, int(busy[2])):
            raise OrderPaused(
                "TURN_CHANGED | Check get_game_overview. No order submitted."
            )
        busy_player = int(busy[2])
    if result == "FINISHED":
        raise OrderPaused(
            "GAME OVER | Check get_game_overview for the result. No order submitted."
        )
    match = re.fullmatch(r"READY\|([0-9]{1,10})\|([0-9]{1,2})", result)
    if match:
        if (
            int(match[1]) != turn
            or busy_player not in (None, int(match[2]))
            or (busy_player is not None and await gs.get_core_turn() != turn)
        ):
            raise OrderPaused(
                f"TURN_CHANGED | GameCore={turn}, InGame={match[1]}. Check get_game_overview."
            )
        return OrderWindow(turn, int(match[2]), choosing_artifact=choosing_artifact)
    panel = re.fullmatch(
        r"(PANEL\|[a-zA-Z_]+|NATURAL_WONDER)\|([0-9]{1,10})\|([0-9]{1,2})", result
    )
    if panel:
        if int(panel[2]) != turn or busy_player not in (None, int(panel[3])):
            raise OrderPaused(
                "TURN_CHANGED | Check get_game_overview. No order submitted."
            )
        raise PanelBeforeOrder(panel[1], turn)
    raise OrderPaused(
        f"ORDER_PAUSED | {result} | Check get_turn_status. No order submitted."
    )


def guard_order(order: OrderWindow, code: str, *, ingame: bool) -> str:
    """Repeat the identity check in the same frame as a possible mutation."""
    if order.interrupted:
        raise OrderPaused(order.interrupted)
    sent = " or UI.HasSentTurnComplete() ~= false" if ingame else ""
    # Diplomacy itself opens a leader panel. Its follow-up commands instead
    # verify session identity, the selected leader, and current offer terms.
    check_panels = ingame and not order.diplomatic_ui
    panel = (
        f"""
    if naturalWonderVisible() or naturalDisasterVisible() or {_ARTIFACT_PROTECTION if order.choosing_artifact else PROTECTED_VISIBLE} then
        print("CIV6_ORDER_PANEL")
        print("{SENTINEL}")
        return
    end
"""
        if check_panels
        else ""
    )
    return f"""
do
    {POPUP_VISIBILITY if check_panels else ""}
    {GAME_FINISHED}
    local player = Game.GetLocalPlayer()
    if gameFinished(player) then
        print("CIV6_GAME_FINISHED")
        print("{SENTINEL}")
        return
    end
    if Game.GetCurrentGameTurn() ~= {order.turn} or player ~= {order.player}
        or not Players[player] or Players[player]:IsTurnActive() ~= true{sent} then
        print("CIV6_ORDER_INTERRUPTED")
        print("{SENTINEL}")
        return
    end
    {panel}
end
{code}"""
