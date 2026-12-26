"""One set of screen-specific instructions for observations and refused orders."""

from __future__ import annotations

from civ_mcp.lua.congress_ui import CONGRESS_PANELS
from civ_mcp.settings import simplified_chinese

LEADER_PANELS = frozenset({"DiplomacyActionView", "DiplomacyDealView", "LeaderScene"})


def panel_guidance(status: str, *, zh: bool | None = None) -> str:
    if zh is None:
        zh = simplified_chinese()
    name = status.split("|")[-1]
    if name == "ChooseArtifact":
        return (
            "查看 get_units 中的 ARTIFACT_CHOICE，用 unit_action 的 choose_artifact 明确选择一项。"
            if zh
            else "Review ARTIFACT_CHOICE in get_units. Submit one choice with unit_action(action='choose_artifact')."
        )
    if name in LEADER_PANELS:
        return (
            "核对 get_pending_diplomacy 和 get_pending_trades，仅回答当前显示的选项。"
            if zh
            else "Review get_pending_diplomacy and get_pending_trades. Answer only visible choices."
        )
    if name in CONGRESS_PANELS:
        return (
            "先查 get_world_congress 的页面和实际票数。仅在投票页为空且需要审阅时用 queue_wc_votes。等待页或结果页用 recover_turn，勿重复投票。"
            if zh
            else "Check the page and actual counts in get_world_congress. Use queue_wc_votes for an empty ballot needing review. Use recover_turn for waiting or results. Never repeat a vote."
        )
    if name == "WorldCrisisPopup":
        return (
            "这是独立的世界危机窗口。用 get_world_congress 查看危机内容、按钮及一次性票据。不要重投议会或重复恢复。"
            if zh
            else "This is a separate crisis. Read get_world_congress for its choices and one-use crisis ticket. Do not repeat Congress recovery."
        )
    if name in {
        "InGamePopup",
        "GenericPopup",
        "PopupDialog",
        "DeclareWarPopup",
        "qd_dealpopup",
    }:
        return (
            "请用户核实当前窗口，不要猜测或代为确认。"
            if zh
            else "Ask the player to inspect the dialog. Do not guess or confirm it."
        )
    return (
        "调用 recover_turn 检查并处理已识别的提示。"
        if zh
        else "Use recover_turn to handle a verified notice."
    )
