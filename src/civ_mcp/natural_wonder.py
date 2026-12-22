"""Handle the non-interactive discovery screen, even during turn processing.

NaturalWonderPopup owns a PopupManager event lock. The callback runs in
that popup's Lua VM. Hiding art, resetting the camera, or clearing a queue
does not release the event.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

from civ_mcp.connection import GameConnection, LuaError
from civ_mcp.lua._helpers import SENTINEL, lua_int, lua_str
from civ_mcp.lua.popup import POPUP_VISIBILITY, PROTECTED_VISIBLE
from civ_mcp.settings import simplified_chinese

log = logging.getLogger(__name__)
_NAME = "NaturalWonderPopup"
_LIMIT = 4


@dataclass(frozen=True)
class WonderResult:
    names: tuple[str, ...]
    verified: bool

    @property
    def message(self) -> str:
        names = ", ".join(self.names)
        if self.verified:
            if simplified_chinese():
                return f"已关闭自然奇观发现弹窗（{names}）。"
            return f"Dismissed: NaturalWonderPopup ({names})."
        return (
            "WAITING_FOR_USER|NATURAL_WONDER\n"
            "无法确认自然奇观发现弹窗已关闭。请提示用户查看游戏，若弹窗仍在，"
            "请点弹窗右上角的关闭按钮。暂停并等用户确认后再核对回合，不要重复提交、读档或重启。"
        )


def _script(turn: int | None, *, close: bool, expected_name: str | None = None) -> str:
    """Check identity, title and overlays again in the very frame of the action."""
    expected_turn = "nil" if turn is None else lua_int(turn)
    title = "nil" if expected_name is None else lua_str(expected_name)
    action = (
        """
    local callback = type(OnClose) == "function" and OnClose or Close
    if type(callback) ~= "function" then return "UNCONFIRMED" end
    local invoked, result = pcall(callback)
    if not invoked or result == false then return "UNCONFIRMED" end
    return "REQUESTED|" .. name
"""
        if close
        else '    return "VISIBLE|" .. name'
    )
    return (
        POPUP_VISIBILITY
        + f"""
local function checkWonder()
    if ContextPtr:GetID() ~= "NaturalWonderPopup" then return "STALE" end
    local hidden = ContextPtr:IsHidden()
    if hidden == true then return "HIDDEN" end
    if hidden ~= false then return "STALE" end
    local turn = {expected_turn}
    if turn and Game.GetCurrentGameTurn() ~= turn then return "CHANGED" end
    -- Local turn activity is deliberately NOT required here. A scout can
    -- discover a wonder during automated movement after PlayerTurnComplete.
    if {PROTECTED_VISIBLE} then return "PROTECTED" end
    if not Controls or not Controls.WonderName or not Controls.Close then return "UNCONFIRMED" end
    if Controls.Close:IsHidden() or Controls.Close:IsDisabled() then return "UNCONFIRMED" end
    local name = Controls.WonderName:GetText()
    if type(name) ~= "string" or name == "" then return "UNCONFIRMED" end
    name = name:gsub("[|\\r\\n]", " ")
    local expected = {title}
    if expected and name ~= expected then return "CHANGED" end
{action}
end
local ok, value = pcall(checkWonder)
print("WONDER_POPUP|" .. (ok and value or "UNCONFIRMED"))
print("{SENTINEL}")
"""
    )


def _result(lines: list[str]) -> tuple[str, str]:
    rows = [line for line in lines if line.startswith("WONDER_POPUP|")]
    if len(rows) != 1:
        return "UNCONFIRMED", ""
    status, _, name = rows[0].removeprefix("WONDER_POPUP|").partition("|")
    return status, name


async def handle_natural_wonder(
    conn: GameConnection, turn: int | None = None, *, visible_hint: bool = False
) -> WonderResult | None:
    """Only touch the exact named VM, at most once per distinct discovery."""
    states = getattr(conn, "lua_states", None)
    indexes = (
        [i for i, name in states.items() if name == _NAME]
        if isinstance(states, dict)
        else []
    )
    if len(indexes) != 1:
        return WonderResult((), False) if visible_hint else None
    index = indexes[0]
    closed: list[str] = []
    next_name = None
    try:
        for _ in range(_LIMIT):
            lines = await conn.execute_in_state(
                index, _script(turn, close=True, expected_name=next_name), timeout=2.0
            )
            status, name = _result(lines)
            if status == "HIDDEN":
                return WonderResult(tuple(closed), True) if closed else None
            if status in {"STALE", "CHANGED", "PROTECTED"} and not (
                closed or visible_hint
            ):
                return None
            if status != "REQUESTED" or not name:
                break
            # OnClose may show a queued discovery instead of unlocking.
            # Only read during verification. Never retry an unchanged title.
            for _ in range(2):
                await asyncio.sleep(0.2)
                observation = await conn.execute_in_state(
                    index, _script(turn, close=False), timeout=2.0
                )
                status, next_name = _result(observation)
                if status != "VISIBLE" or next_name != name:
                    break
            if status == "HIDDEN":
                return WonderResult((*closed, name), True)
            if status != "VISIBLE" or not next_name or next_name in (*closed, name):
                break
            closed.append(name)
    except LuaError:
        log.warning("Natural wonder callback or verification failed", exc_info=True)
    return WonderResult(tuple(closed), False)
