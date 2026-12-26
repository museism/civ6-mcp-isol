"""Run the read-only lookup in Lua 5.1 and inspect the resulting action scripts."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from lupa import lua51

from civ_mcp import lua as lq
from civ_mcp import server
from civ_mcp.game_state import GameState
from civ_mcp.tools import government


@pytest.mark.parametrize("category,label", [("科技", "制陶术"), ("市政", "法典")])
def test_research_mcp_dispatches_chinese_categories(monkeypatch, category, label):
    game = AsyncMock()

    async def run(ctx, tool, params, fn):
        return await fn()

    monkeypatch.setattr(government, "_get_game", lambda ctx: game)
    monkeypatch.setattr(government, "_logged", run)
    asyncio.run(server.set_research(None, label, category))
    handler = game.set_research if category == "科技" else game.set_civic
    handler.assert_awaited_once_with(label)


def _lookup(query: str) -> list[str]:
    lua = lua51.LuaRuntime()
    lines = []
    lua.globals().print = lines.append
    lua.execute("""
        local labels = {
            pottery="制陶术", laws="法典", warrior="勇士", fighter="P-51战斗机",
            monument="纪念碑", campus="学院", launch="发射地球卫星", mod="重名"
        }
        Locale = {Lookup=function(key) return labels[key] end}
        local function rows(items)
            return function()
                local i = 0
                return function() i = i + 1; return items[i] end
            end
        end
        GameInfo = {
            Technologies=rows({{Name="pottery", TechnologyType="TECH_POTTERY"}}),
            Civics=rows({{Name="laws", CivicType="CIVIC_CODE_OF_LAWS"}}),
            Units=rows({
                {Name="warrior", UnitType="UNIT_WARRIOR"},
                {Name="fighter", UnitType="UNIT_AMERICAN_P51"},
                {Name="mod", UnitType="UNIT_MOD_A"},
                {Name="mod", UnitType="UNIT_MOD_B"}
            }),
            Buildings=rows({{Name="monument", BuildingType="BUILDING_MONUMENT"}}),
            Districts=rows({{Name="campus", DistrictType="DISTRICT_CAMPUS"}}),
            Projects=rows({
                {Name="launch", ProjectType="PROJECT_LAUNCH_EARTH_SATELLITE"}
            })
        }
    """)
    lua.execute(query)
    assert lines.pop() == lq.SENTINEL
    return ["unrelated Lua output", *lines]


@pytest.mark.parametrize(
    "method, label, ident, result",
    [
        ("set_research", "制陶术", "TECH_POTTERY", "RESEARCHING"),
        ("set_civic", "法典", "CIVIC_CODE_OF_LAWS", "PROGRESSING"),
    ],
)
def test_research_uses_id_for_action_verification_and_fallback(
    method, label, ident, result
):
    def read(query):
        if "MISMATCH:" in query:
            return ["MISMATCH:1~=2"]
        if "SetResearchingTech" in query or "SetProgressingCivic" in query:
            return [f"OK:FALLBACK|{ident}"]
        return _lookup(query)

    conn = AsyncMock()
    conn.execute_read.side_effect = read
    conn.execute_write.return_value = [f"OK:{result}|{ident}"]
    assert asyncio.run(getattr(GameState(conn), method)(label)) == f"FALLBACK|{ident}"
    lookup, *checks, fallback = conn.execute_read.await_args_list
    assert len(checks) == 3
    assert label in lookup.args[0]
    for call in (conn.execute_write.await_args, *checks, fallback):
        assert ident in call.args[0]
        assert label not in call.args[0]


@pytest.mark.parametrize(
    "category, label, ident",
    [
        ("单位", "勇士", "UNIT_WARRIOR"),
        ("unit", "P-51战斗机", "UNIT_AMERICAN_P51"),
        ("建筑", "纪念碑", "BUILDING_MONUMENT"),
        ("区域", "学院", "DISTRICT_CAMPUS"),
        ("项目", "发射地球卫星", "PROJECT_LAUNCH_EARTH_SATELLITE"),
    ],
)
def test_production_resolves_exact_label_and_verifies_id(category, label, ident):
    conn = AsyncMock()
    conn.execute_read.side_effect = lambda query: (
        ["CONFIRMED|3 turns"] if "CurrentlyBuilding()" in query else _lookup(query)
    )
    conn.execute_write.return_value = [f"OK:PRODUCING|{ident}|3 turns"]
    gs = GameState(conn)
    result = asyncio.run(gs.set_city_production(1, category, label, 3, 4))
    assert result == f"PRODUCING|{ident}|3 turns"
    assert conn.execute_write.await_args.args[0] == lq.build_produce_item(
        1, ident.split("_")[0], ident, 3, 4
    )
    assert conn.execute_read.await_args.args[0] == lq.build_verify_production(1, ident)


@pytest.mark.parametrize(
    "currency, key", [("金币", "YIELD_GOLD"), ("信仰值", "YIELD_FAITH")]
)
def test_purchase_resolves_name_and_currency(currency, key):
    conn = AsyncMock()
    conn.execute_read.side_effect = _lookup
    conn.execute_write.return_value = ["OK:PURCHASED|UNIT_WARRIOR"]
    gs = GameState(conn)
    result = asyncio.run(gs.purchase_item(1, "单位", "勇士", currency))
    assert result == "PURCHASED|UNIT_WARRIOR"
    conn.execute_write.assert_awaited_once_with(
        lq.build_purchase_item(1, "UNIT", "UNIT_WARRIOR", key)
    )


@pytest.mark.parametrize(
    "label, error",
    [("勇", "未找到"), ("纪念碑", "未找到"), ("重名", "UNIT_MOD_A, UNIT_MOD_B")],
)
def test_no_purchase_on_partial_wrong_category_or_ambiguous_match(label, error):
    conn = AsyncMock()
    conn.execute_read.side_effect = _lookup
    with pytest.raises(ValueError, match=error):
        asyncio.run(GameState(conn).purchase_item(1, "UNIT", label))
    conn.execute_write.assert_not_awaited()


@pytest.mark.parametrize(
    "case", [[], ['LOCALIZED_TYPES|UNIT_BAD"'], ["LOCALIZED_TYPES|A"] * 2]
)
def test_invalid_or_missing_response_never_issues_action(case):
    conn = AsyncMock()
    conn.execute_read.return_value = case
    with pytest.raises(ValueError):
        asyncio.run(GameState(conn).set_city_production(1, "单位", "勇士"))
    conn.execute_write.assert_not_awaited()


@pytest.mark.parametrize(
    "category, label", [("未知", "勇士"), ("单位", '勇士";print("oops")')]
)
def test_reject_invalid_argument_before_lookup(category, label):
    conn = AsyncMock()
    with pytest.raises(ValueError):
        asyncio.run(GameState(conn).set_city_production(1, category, label))
    conn.execute_read.assert_not_awaited()
    conn.execute_write.assert_not_awaited()


def test_ids_still_skip_lookup():
    conn = AsyncMock()
    conn.execute_write.return_value = ["OK:PURCHASED|UNIT_WARRIOR"]
    asyncio.run(GameState(conn).purchase_item(1, "UNIT", "UNIT_WARRIOR"))
    conn.execute_read.assert_not_awaited()
    conn.execute_write.assert_awaited_once_with(
        lq.build_purchase_item(1, "UNIT", "UNIT_WARRIOR")
    )
