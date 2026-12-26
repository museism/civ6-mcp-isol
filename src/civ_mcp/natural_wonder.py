"""Handle discovery and disaster reports, even during turn processing.

Each popup owns a PopupManager event lock. Its native close callback runs
in that popup's Lua VM and may display another entry before unlocking.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Literal

from civ_mcp.connection import GameConnection, LuaError
from civ_mcp.lua._helpers import SENTINEL, lua_int, lua_str
from civ_mcp.lua.popup import POPUP_VISIBILITY, PROTECTED_VISIBLE
from civ_mcp.settings import simplified_chinese

log = logging.getLogger(__name__)
_Kind = Literal["NATURAL_WONDER", "NATURAL_DISASTER"]
_POPUPS = {
    "NATURAL_WONDER": ("NaturalWonderPopup", "WonderName", "自然奇观发现弹窗"),
    "NATURAL_DISASTER": ("NaturalDisasterPopup", "DisasterName", "自然灾害报告"),
}
_LIMIT = 4


@dataclass(frozen=True)
class WonderResult:
    names: tuple[str, ...]
    verified: bool
    kind: _Kind = "NATURAL_WONDER"

    @property
    def message(self) -> str:
        context, _, label = _POPUPS[self.kind]
        names = ", ".join(self.names)
        zh = simplified_chinese()
        if self.verified:
            if zh:
                return f"已关闭{label}（{names}）。"
            return f"Dismissed: {context} ({names})."
        marker = f"WAITING_FOR_USER|{self.kind}\n"
        if zh:
            return (
                marker
                + f"无法确认{label}已关闭。请提示用户查看游戏，若该弹窗仍在前台，"
                "请点右上角的关闭按钮。暂停并等用户确认后再核对回合，不要重复提交、读档或重启。"
            )
        return (
            marker + f"Could not confirm that {context} closed. Ask the player to "
            "close it if still in front. Wait for confirmation before checking "
            "the turn. Do not resubmit, load or restart."
        )


def _script(
    kind: _Kind, turn: int | None, *, close: bool, expected_name: str | None = None
) -> str:
    """Check identity, title and overlays again in the very frame of the action."""
    context, control, _ = _POPUPS[kind]
    expected_turn = "nil" if turn is None else lua_int(turn)
    title = "nil" if expected_name is None else lua_str(expected_name)
    protected = PROTECTED_VISIBLE
    callback = 'type(OnClose) == "function" and OnClose or Close'
    if kind == "NATURAL_DISASTER":
        # Expansion2's Close button is wired exclusively to OnClose. Avoid
        # OnLocalPlayerTurnEnd, which discards all queued disaster reports.
        callback = "OnClose"
        protected = "naturalWonderVisible() or " + protected
    action = (
        f"""
    local callback = {callback}
    if type(callback) ~= "function" then return "UNCONFIRMED" end
    if Game.GetCurrentGameTurn() ~= turn then return "CHANGED" end
    local invoked, result = pcall(callback)
    if not invoked or result == false then return "UNCONFIRMED" end
    return "REQUESTED|" .. turn .. "|" .. name
"""
        if close
        else '    return "VISIBLE|" .. name'
    )
    return (
        POPUP_VISIBILITY
        + f"""
local function checkPopup()
    if ContextPtr:GetID() ~= "{context}" then return "STALE" end
    local hidden = ContextPtr:IsHidden()
    if hidden == true then return "HIDDEN" end
    if hidden ~= false then return "STALE" end
    local turn = Game.GetCurrentGameTurn()
    local expectedTurn = {expected_turn}
    if type(turn) ~= "number" or turn < 0 or turn % 1 ~= 0 then return "STALE" end
    if expectedTurn and turn ~= expectedTurn then return "CHANGED" end
    -- These two notifications can hold an event after PlayerTurnComplete.
    if {protected} then return "PROTECTED" end
    if not Controls or not Controls.{control} or not Controls.Close then return "UNCONFIRMED" end
    if Controls.Close:IsHidden() ~= false or Controls.Close:IsDisabled() ~= false then return "UNCONFIRMED" end
    local name = Controls.{control}:GetText()
    if type(name) ~= "string" or not name:find("%S") then return "UNCONFIRMED" end
    name = name:gsub("[|\\r\\n]", " ")
    local expected = {title}
    if expected and name ~= expected then return "CHANGED" end
{action}
end
local ok, value = pcall(checkPopup)
print("{kind}|" .. (ok and value or "STALE"))
print("{SENTINEL}")
"""
    )


def _result(kind: _Kind, lines: list[str]) -> tuple[str, str]:
    prefix = kind + "|"
    rows = [line for line in lines if line.startswith(prefix)]
    if len(rows) != 1:
        return "STALE", ""
    status, _, name = rows[0].removeprefix(prefix).partition("|")
    return status, name


async def handle_natural_wonder(
    conn: GameConnection, turn: int | None = None, *, visible_hint: bool = False
) -> WonderResult | None:
    return await _handle_popup(conn, "NATURAL_WONDER", turn, visible_hint)


async def handle_natural_disaster(
    conn: GameConnection, turn: int | None = None, *, visible_hint: bool = False
) -> WonderResult | None:
    return await _handle_popup(conn, "NATURAL_DISASTER", turn, visible_hint)


async def _handle_popup(
    conn: GameConnection, kind: _Kind, turn: int | None, visible_hint: bool
) -> WonderResult | None:
    """Only touch the exact named VM, at most once per distinct report."""
    context, _, _ = _POPUPS[kind]
    states = getattr(conn, "lua_states", None)
    indexes = (
        [i for i, name in states.items() if name == context]
        if isinstance(states, dict)
        else []
    )
    if len(indexes) != 1:
        return WonderResult((), False, kind) if visible_hint else None
    index = indexes[0]
    closed: list[str] = []
    next_name = None
    try:
        for _ in range(_LIMIT):
            lines = await conn.execute_in_state(
                index,
                _script(kind, turn, close=True, expected_name=next_name),
                timeout=2.0,
            )
            status, payload = _result(kind, lines)
            if status == "HIDDEN":
                return WonderResult(tuple(closed), True, kind) if closed else None
            if status in {"STALE", "CHANGED", "PROTECTED"} and not visible_hint:
                return None
            observed, _, name = payload.partition("|")
            if (
                status != "REQUESTED"
                or not name
                or not (
                    observed.isascii() and observed.isdigit() and len(observed) <= 10
                )
                or (turn is not None and int(observed) != turn)
            ):
                break
            # Even manual dismissals without an expected turn must never
            # follow the queue onto the next turn.
            turn = int(observed)
            visible_hint = True
            # OnClose may show a queued report instead of unlocking.
            # Only read during verification. Never retry an unchanged title.
            for delay in (0.15, 0.25, 0.4, 0.6):
                await asyncio.sleep(delay)
                observation = await conn.execute_in_state(
                    index, _script(kind, turn, close=False), timeout=2.0
                )
                status, next_name = _result(kind, observation)
                if status != "VISIBLE" or next_name != name:
                    break
            if status == "HIDDEN":
                return WonderResult((*closed, name), True, kind)
            if status != "VISIBLE" or not next_name or next_name in (*closed, name):
                break
            closed.append(name)
    except (LuaError, OSError, EOFError):
        log.debug("%s callback or verification failed", context, exc_info=True)
        if not visible_hint:
            return None
    return WonderResult(tuple(closed), False, kind)
