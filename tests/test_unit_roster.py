"""The post-combat roster must not roll a confirmed attack back to the UI frame."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from civ_mcp import lua as lq
from civ_mcp.binding import BindingError
from civ_mcp.connection import LuaError
from civ_mcp.game_state import GameState
from civ_mcp.narrate import narrate_units

lua51 = pytest.importorskip("lupa.lua51")

_KNIGHT = "2490384|16|骑士|UNIT_KNIGHT|119,52|4/4|49/100|50|0|0|UNIT_SLINGER@118,53(100hp)|1|1|UNIT_TANK|140|FORT||118,51,1|false"
_UI = [_KNIGHT, "UI_ROSTER|203|0"]
_CORE = ["CORE_UNIT|2490384|118|53|44|0|0", "CORE_ROSTER|203|0|1"]


def test_post_combat_ui_cannot_restore_attack_or_old_position():
    vm = lua51.LuaRuntime()
    vm.execute("""
        Game={GetCurrentGameTurn=function()return 203 end,GetLocalPlayer=function()return 0 end}
        local knight={GetID=function()return 2490384 end,GetX=function()return 118 end,
            GetY=function()return 53 end,GetMaxDamage=function()return 100 end,
            GetDamage=function()return 56 end,GetMovesRemaining=function()return 0 end,
            GetAttacksRemaining=function()return 0 end}
        Players={[0]={GetUnits=function()return {Members=function()return ipairs({knight}) end} end}}
    """)

    def core(script):
        lines = []
        vm.globals().print = lines.append
        vm.execute(script)
        assert lines.pop() == lq.SENTINEL and lines == _CORE
        return lines

    conn = AsyncMock()
    conn.execute_write.return_value = [
        _KNIGHT,
        _KNIGHT.replace("2490384", "1111"),
        _UI[-1],
    ]
    conn.execute_read.side_effect = core
    units = asyncio.run(GameState(conn).get_units())
    assert len(units) == 1 and units[0].unit_id == 2490384
    for zh in [False, True]:
        text = narrate_units(units, zh=zh)
        assert "(118,53)" in text and "44/100" in text and "moves 0/4" in text
        assert "CAN ATTACK" not in text and "UNIT_SLINGER" not in text
        assert "CAN UPGRADE" not in text and "PROMOTION" not in text
        assert "119,52" not in text and "118,51" not in text
        assert ("模拟层" if zh else "GameCore") in text
    assert conn.execute_write.await_count == conn.execute_read.await_count == 1
    assert "RequestOperation" not in conn.execute_write.await_args.args[0]
    assert "RequestOperation" not in conn.execute_read.await_args.args[0]


@pytest.mark.parametrize("attacks,can_attack", [(0, False), (1, True), (-1, True)])
def test_unchanged_source_respects_native_attack_budget(attacks, can_attack):
    conn = AsyncMock()
    conn.execute_write.return_value = _UI
    conn.execute_read.return_value = [
        f"CORE_UNIT|2490384|119|52|49|4|{attacks}",
        _CORE[1],
    ]
    result = asyncio.run(GameState(conn).get_units())[0]
    assert bool(result.targets) is can_attack
    assert not result.from_simulation and result.needs_promotion
    assert result.nearby_goody_huts == [(118, 51, 1)]


@pytest.mark.parametrize(
    "rows",
    [
        ["CORE_ROSTER|204|0|0"],
        ["CORE_ROSTER|203|1|0"],
        _CORE[:1],
        [_CORE[1]],
        _CORE + _CORE[:1],
        ["ERR:unavailable", *_CORE],
        ["CORE_UNIT|bad", _CORE[1]],
        [*_CORE, _CORE[1]],
    ],
)
def test_incompatible_frames_do_not_publish_orders(rows):
    conn = AsyncMock()
    conn.execute_write.return_value = _UI
    conn.execute_read.return_value = rows
    with pytest.raises(LuaError, match="UNIT_FRAME_UNCONFIRMED|TURN_CHANGED"):
        asyncio.run(GameState(conn).get_units())


def test_missing_unit_with_reused_slot_never_inherits_coordinates():
    conn = AsyncMock()
    conn.execute_write.return_value = _UI
    conn.execute_read.return_value = [_CORE[0].replace("2490384", "16"), _CORE[1]]
    assert not asyncio.run(GameState(conn).get_units())


def test_roster_does_not_swallow_binding_failure():
    conn = AsyncMock()
    conn.execute_write.return_value = _UI
    conn.execute_read.side_effect = BindingError("bound elsewhere")
    with pytest.raises(BindingError):
        asyncio.run(GameState(conn).get_units())
