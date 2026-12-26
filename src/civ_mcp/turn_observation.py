"""Shared observations for get_turn_status, recovery and pending requests.

Reading a UI frame does not confer permission to resubmit a turn. Confirm
that control returned in two independent frames before clearing the receipt.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from civ_mcp import lua as lq
from civ_mcp.connection import LuaError
from civ_mcp.diplomacy_overview import diplomacy_overview
from civ_mcp.lua._helpers import MOVE_POINTS
from civ_mcp.lua.turn_status import (
    build_turn_status_query,
    native_blocker,
    parse_turn_status,
)
from civ_mcp.settings import simplified_chinese
from civ_mcp.turn_panels import panel_guidance

if TYPE_CHECKING:
    from civ_mcp.game_state import GameState

log = logging.getLogger(__name__)


def request_state(gs: GameState) -> str:
    """Describe what this process actually saw, independently of the engine."""
    if gs._unreported_advance is not None:
        before, after = gs._unreported_advance
        return f"ADVANCED({before}->{after})"
    if not gs._pending_end_turn:
        return "NO_PENDING"
    state = "LUA_REPLIED" if gs._turn_acknowledged else "DISPATCH_UNCONFIRMED"
    return f"{state}({gs._pending_end_turn_from})"


@dataclass(frozen=True)
class TurnReading:
    core: int | None
    ui: int | None
    native: str
    details: str
    blocker: str | None = None


async def inspect_turn(gs: GameState) -> TurnReading:
    """One matched UI and core observation. The UI may still show an older event."""
    core = await gs.get_core_turn()
    lines = await gs.conn.execute_write(build_turn_status_query())
    rows = [line.split("|") for line in lines if line.startswith("TURN_STATUS|")]
    row = rows[0] if len(rows) == 1 else []
    ui = (
        int(row[1])
        if len(row) > 2 and row[1].isascii() and row[1].isdigit() and len(row[1]) <= 10
        else None
    )
    status = (
        parse_turn_status(lines, ui, pending=gs._pending_end_turn)
        if ui is not None
        else "UNKNOWN"
    )
    details = f"GameCore={core}, InGame={ui}, MCP={request_state(gs)}"
    if (
        len(row) in (4, 10)
        and row[2] == "UNCERTAIN"
        and row[3]
        in {
            "IDENTITY",
            "SCREEN",
            "CONTROL_FLAGS",
            "BLOCKER_INDEX",
            "STALE_BLOCKER",
            "FRAME_CHANGED",
        }
    ):
        details += f", probe={row[3]}"
        if len(row) == 10 and all(v in {"true", "false", "?"} for v in row[4:]):
            details += f", active={row[4]}, sent={row[5]}, unready={row[6]}, processing={row[7]}, busy={row[8]}, canEnd={row[9]}"
    elif len(row) == 9 and all(val in {"true", "false"} for val in row[2:8]):
        details += f", active={row[2]}, sent={row[3]}, unready={row[4]}, processing={row[5]}, busy={row[6]}, canEnd={row[7]}"
        if row[-1] in {"NONE", "BLOCKED", "UNITS"}:
            details += f", blocker={row[-1]}"
    if ui == core and status == "UNITS":
        candidates = [line for line in lines if line.startswith("READY_UNIT|")]
        if len(candidates) == 1 and re.fullmatch(
            rf"READY_UNIT(?:\|[0-9]{{1,10}}){{4}}\|{MOVE_POINTS}", candidates[0]
        ):
            _, turn, uid, x, y, moves = candidates[0].split("|")
            if int(turn) == core and float(moves) > 0:
                details += f", ready_unit_id={uid} ({x},{y}) moves={moves}"
                queues = [line for line in lines if line.startswith("READY_QUEUE|")]
                if len(queues) == 1:
                    prefix = f"READY_QUEUE|{turn}|{uid}|"
                    goal = queues[0].removeprefix(prefix)
                    if goal == "NONE":
                        details += ", ready_unit_queue=NONE"
                    elif re.fullmatch(r"[0-9]{1,6},[0-9]{1,6}", goal):
                        details += f", ready_unit_queue=ROUTE_QUEUED({goal})"
    blocker = None
    if (
        core is not None
        and core == ui
        and status in {"RETURNED", "UNITS"}
        and row[-1] in {"BLOCKED", "UNITS"}
    ):
        blocker = native_blocker(lines, core)
        if blocker:
            details += f", decision={blocker}"
    return TurnReading(core, ui, status, details, blocker)


async def describe_turn_status(
    gs: GameState, reading: TurnReading | None = None
) -> str:
    """Read only. Never call popup handlers, respond, submit or clear pending."""
    if gs._last_game_over is not None:
        return "GAME OVER | Check get_game_overview for the final result."
    reading = reading or await inspect_turn(gs)
    core, ui, status, details = (
        reading.core,
        reading.ui,
        reading.native,
        reading.details,
    )
    zh = simplified_chinese()
    if core is not None and ui is not None and core != ui:
        code = "TURN_CHANGED"
        hint = (
            "界面与引擎尚未同步。先查 get_game_overview，仍未同步时调用 recover_turn，暂停下令。"
            if zh
            else "Check get_game_overview, then recover_turn if still out of sync. Pause orders."
        )
    elif core is None or ui is None:
        code = "TURN_UNCONFIRMED"
        hint = (
            "无法核实回合，请检查游戏画面，勿重发。"
            if zh
            else "Check the screen. Do not resubmit."
        )
    elif (
        gs._pending_end_turn
        and gs._pending_end_turn_from is not None
        and core < gs._pending_end_turn_from
    ):
        code = "TURN_REGRESSED"
        hint = (
            "请核实当前存档，暂停下令。"
            if zh
            else "Verify the loaded save before continuing."
        )
    elif gs._unreported_advance is not None or (
        gs._pending_end_turn
        and gs._pending_end_turn_from is not None
        and core > gs._pending_end_turn_from
    ):
        code = "TURN_ADVANCED"
        hint = (
            "用一次 end_turn 领取上次报告，再检查新回合的单位。"
            if zh
            else "Collect the previous report with end_turn once, then review the new turn."
        )
    elif status.startswith("PANEL|") or status == "NATURAL_WONDER":
        if status == "PANEL|DiplomacyActionView":
            overview = await diplomacy_overview(gs.conn, expected_turn=core)
            if overview:
                return f"{overview} | {details}"
        code = status
        hint = panel_guidance(status)
    elif status in {"RETURNED", "UNITS"}:
        if gs._pending_end_turn:
            code = "TURN_RECHECK"
            hint = (
                "游戏显示本地行动权。用一次 recover_turn 复核原请求，再查看剩余待办。不要重发结算。"
                if zh
                else "Use recover_turn once to reconcile the pending request. Review outstanding decisions before a new turn submission."
            )
        elif status == "UNITS":
            code = "UNITS_NEED_ORDERS"
            hint = (
                "仍有待命单位，请查 get_units 并逐个下令，不要批量跳过。"
                if zh
                else "Use get_units and issue individual orders. Do not skip all units."
            )
        else:
            code = "LOCAL_CONTROL"
            hint = (
                "本地回合。检查 get_notifications 和 get_units 后再决定是否结算。"
                if zh
                else "Review get_notifications and get_units before deciding whether to end the turn."
            )
    elif status in {"IN_FLIGHT", "INACTIVE", "BUSY"}:
        code = "TURN_PROCESSING"
        hint = (
            "等待处理，勿重发或跳过单位。调用 recover_turn 等待并核实状态。"
            if zh
            else "Use recover_turn to wait and verify control. Do not resubmit or skip units."
        )
    else:
        code = "TURN_UNCONFIRMED"
        hint = (
            "状态未确认。保留原请求和单位路线。没有已确认的弹窗，不要关闭窗口或再次提交。"
            if zh
            else "Control remains uncertain. Preserve the pending request and unit orders. Do not dismiss a screen or submit again."
        )
    if code in {"LOCAL_CONTROL", "UNITS_NEED_ORDERS"} and reading.blocker:
        if reading.blocker == "ENDTURN_BLOCKING_PRODUCTION":
            hint = (
                "本回合可以正常操作，城市需要选择生产项目。用 get_cities 查空队列，"
                "用 get_city_production 查看可选项目，再用 set_city_production 安排生产。"
                if zh
                else "Choose production. Check get_cities for empty queues, then get_city_production and set_city_production."
            )
        else:
            hint += " " + lq.BLOCKING_TOOL_MAP.get(
                reading.blocker, "Check get_notifications."
            )
    return f"{code} | {details}, native={status} | {hint}"


async def _pending_status(gs: GameState, turn: int | None) -> str:
    """Never infer a cancelled request from an unchanged turn number alone."""
    expected = gs._pending_end_turn_from
    if turn is None or expected is None or turn != expected or not gs._pending_end_turn:
        return "UNKNOWN"
    try:
        probe = build_turn_status_query()
        status = parse_turn_status(await gs.conn.execute_write(probe), expected)
        if status in {"RETURNED", "UNITS"}:
            # The first sample may catch a UI frame before the core has
            # accepted the request. Confirm on a separate frame.
            await asyncio.sleep(0.5)
            status = parse_turn_status(await gs.conn.execute_write(probe), expected)
            if status in {"RETURNED", "UNITS"} and await gs.get_core_turn() != expected:
                return "UNKNOWN"
        return status
    except (ConnectionError, TimeoutError, LuaError):
        log.debug("Turn completion status unavailable", exc_info=True)
        return "UNKNOWN"


def _turn_returned(gs: GameState) -> str:
    """Stop waiting, leaving any fresh submission to a separate explicit call."""
    turn = gs._pending_end_turn_from
    gs._pending_end_turn = False
    gs._pending_end_turn_from = None
    message = (
        f"第 {turn} 回合的行动权已交还给你，之前的结算请求已不再生效。"
        "本次没有重发。请用 get_game_overview 核对回合，处理剩余事项后仅调用一次 end_turn。"
        if simplified_chinese()
        else f"Turn {turn} is back under local control. The previous end-turn request "
        "is no longer active. Nothing was resent. Check get_game_overview, "
        "resolve outstanding orders and call end_turn once if still on this turn."
    )
    return f"Turn paused — TURN_RETURNED | {message}"
