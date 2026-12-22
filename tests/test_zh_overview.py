"""Offline overview fixtures with localized names and stable game identifiers."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

from civ_mcp import server
from civ_mcp.lua.models import GameOverStatus
from civ_mcp.lua.overview import parse_overview_response
from civ_mcp.narrate import narrate_game_over_zh, narrate_overview
from civ_mcp.settings import simplified_chinese

FULL = [
    "42|0|中国|秦始皇|80|-3|25.4|18.6|12|Mining|法典|2|3|120|8|2|7|9|12",
    "MAXTURNS|330",
    "DIFFICULTY|王子",
    "SPEED|GAMESPEED_QUICK|快速|67",
    "UNITBREAKDOWN|Scout:1,勇士:2|4",
    "EXPLORE|10|30",
    "REL|0|中国|道教",
    "RELSLOTS|2|3",
    "VENABLED|VICTORY_DIPLOMATIC,VICTORY_TECHNOLOGY",
    "ERA|远古时代|9|12|24",
    "RANK|1|Rome|100",
    "RANK|2|埃及|140",
]


def test_zh_overview_includes_optional_details_and_keeps_names():
    text = narrate_overview(parse_overview_response(FULL), zh=True)
    assert text.splitlines() == [
        "回合 42/330 | 中国（秦始皇） | 得分 120 | 难度 王子 | 速度 快速（成本 67%）",
        "金币 80（每回合 -3） | 收入 9 | 维护费 -12（其中单位 4）"
        " | 科技值 25.4 | 文化值 18.6 | 信仰值 12 | 外交支持 8（每回合 +2）",
        "科技 Mining | 市政 法典",
        "城市 2 | 人口 7 | 单位 3 — 勇士 ×2、Scout ×1",
        "已探索陆地 33%（10/30 格）",
        "宗教 道教（已创立 2/3 个宗教）",
        "胜利方式 科技、外交（已禁用 征服、文化、宗教）",
        "时代 远古时代 | 时代得分 9（普通 12，黄金 24），还需 3 分才能避免黑暗时代",
        "得分排名 埃及 140 > 中国 120 > Rome 100",
    ]


def test_default_overview_remains_english_with_localized_game_data():
    overview = parse_overview_response(FULL)
    assert narrate_overview(overview) == narrate_overview(overview, zh=False)
    assert narrate_overview(overview).splitlines() == [
        "Turn 42/330 | 中国 (秦始皇) | Score: 120 | 王子 | 快速 speed (67% costs)",
        "Gold: 80 (-3/turn) | Income: 9 | Maintenance: -12 (units: 4)"
        " | Science: 25.4 | Culture: 18.6 | Faith: 12 | Favor: 8 (+2/turn)",
        "Research: Mining | Civic: 法典",
        "Cities: 2 | Population: 7 | Units: 3 — 2 勇士, 1 Scout",
        "Explored: 33% of land (10/30 tiles)",
        "Religion: 道教 (2/3 slots)",
        "Victory: Science, Diplomatic only (disabled: Domination, Culture, Religious)",
        "Era: 远古时代 | Score: 9 (Dark: 12, Golden: 24) !! 3 short of avoiding Dark Age",
        "Rankings: 埃及 140 > 中国 120 > Rome 100",
    ]


def test_zh_overview_minimal_game_preserves_names_that_look_like_labels():
    overview = parse_overview_response(
        [
            "1|0|Gold Coast|Faith|0|5|1|2|0|None|None|0|2|0",
            "SPEED|GAMESPEED_STANDARD|标准|100",
        ]
    )
    lines = narrate_overview(overview, zh=True).splitlines()
    assert len(lines) == 4
    assert lines[0] == "回合 1 | Gold Coast（Faith） | 得分 0 | 速度 标准"
    assert "维护费" not in lines[1]
    assert lines[2] == "科技 未选择 | 市政 未选择"


def test_zh_overview_religion_slots_and_golden_age():
    overview = parse_overview_response(
        [FULL[0], "REL|1|罗马|天主教", "RELSLOTS|1|2", "ERA|古典时代|24|12|24"]
    )
    text = narrate_overview(overview, zh=True)
    assert "剩余名额 1/2，需要大预言家" in text
    assert "已达到黄金时代门槛" in text
    overview.religions_founded = 2
    assert "2 个名额已满（罗马的天主教）" in narrate_overview(overview, zh=True)
    overview.founded_religions = None
    assert "未创立宗教，2 个名额已满\n" in narrate_overview(overview, zh=True)


def test_workspace_language_selects_chinese_at_the_mcp_boundary(monkeypatch):
    for code in ("zh-CN", "zh_Hans_CN", "zh-Hans"):
        assert simplified_chinese({"CIV_MCP_LANGUAGE": code})
    assert not simplified_chinese({})
    assert not simplified_chinese({"CIV_MCP_LANGUAGE": "en"})
    monkeypatch.setenv("CIV_MCP_LANGUAGE", "zh-Hans")
    ctx = MagicMock()
    app = ctx.request_context.lifespan_context
    app.game.get_game_overview = AsyncMock(return_value=parse_overview_response(FULL))
    app.game.get_game_identity = AsyncMock(side_effect=ConnectionError())
    app.game.check_game_over = AsyncMock(
        return_value=GameOverStatus(
            True, True, "埃及", "克利奥帕特拉", "VICTORY_CULTURE", True
        )
    )
    app.logger.log_game_over = AsyncMock()
    app.logger.log_tool_call = AsyncMock()
    app.spatial.record = AsyncMock()
    monkeypatch.setattr(server.heartbeat, "write", lambda *args, **kwargs: None)
    result = asyncio.run(server.get_game_overview(ctx))
    assert result.startswith("回合 42/330")
    assert "埃及（克利奥帕特拉）获胜，文化胜利" in result
    assert app.logger.log_game_over.await_args.kwargs["victory_type"] == "Culture"


def test_zh_game_over_without_a_known_winner():
    status = GameOverStatus(True, True, "Unknown", "Unknown", "Elimination", False)
    assert "我方已被淘汰" in narrate_game_over_zh(status)
    assert "Unknown" not in narrate_game_over_zh(status)
