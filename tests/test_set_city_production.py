"""Tests for set_city_production silent-failure detection.

The game's CityManager.RequestOperation is fire-and-forget; even when
CanStartOperation returned true, it can silently no-op if the queue is
in a degenerate state. The OK-path verification catches this.
"""

import asyncio
from unittest.mock import AsyncMock

from lupa import lua51

from civ_mcp.game_state import GameState


class _StubConnection:
    """Stubs execute_write and execute_read with queued responses."""

    def __init__(self, write_lines, read_lines):
        self._write = list(write_lines)
        self._read = list(read_lines)

    async def execute_write(self, lua):
        return self._write.pop(0)

    async def execute_read(self, lua):
        return self._read.pop(0)


def _gs(write_lines, read_lines) -> GameState:
    gs = GameState.__new__(GameState)
    gs.conn = _StubConnection(write_lines, read_lines)
    return gs


class TestSetCityProductionVerification:
    def test_ok_path_verified(self):
        """CanStartOperation=true, verify confirms → return original OK."""
        gs = _gs(
            write_lines=[["OK:PRODUCING|BUILDING_MONUMENT|6 turns"]],
            read_lines=[["CONFIRMED|6 turns"]],
        )
        result = asyncio.run(
            gs.set_city_production(65536, "BUILDING", "BUILDING_MONUMENT")
        )
        assert result == "PRODUCING|BUILDING_MONUMENT|6 turns"

    def test_ok_path_silent_failure(self):
        """Lua returns OK but verify reads NOT_SET → SILENT_FAILURE error."""
        gs = _gs(
            write_lines=[["OK:PRODUCING|UNIT_TRADER|1 turns"]],
            read_lines=[["NOT_SET|current=nil|expected=UNIT_TRADER"]] * 4,
        )
        result = asyncio.run(gs.set_city_production(262145, "UNIT", "UNIT_TRADER"))
        assert "SILENT_FAILURE" in result
        assert "UNIT_TRADER" in result
        assert "get_cities" in result and "purchase_item" not in result

    def test_cannot_produce_bypasses_verify(self):
        """Hard error from CanProduce check never reaches the verify path."""
        gs = _gs(
            write_lines=[
                [
                    "ERR:CANNOT_PRODUCE|BUILDING_UNIVERSITY cannot be produced "
                    "(requires DISTRICT_CAMPUS district)"
                ]
            ],
            read_lines=[],  # never called
        )
        result = asyncio.run(
            gs.set_city_production(65536, "BUILDING", "BUILDING_UNIVERSITY")
        )
        assert "CANNOT_PRODUCE" in result

    def test_verify_failure_is_not_success(self):
        """A lost readback cannot confirm an async purchase or build."""

        class _ThrowingConn:
            async def execute_write(self, lua):
                return ["OK:PRODUCING|UNIT_WARRIOR|2 turns"]

            async def execute_read(self, lua):
                raise RuntimeError("connection dropped")

        gs = GameState.__new__(GameState)
        gs.conn = _ThrowingConn()
        result = asyncio.run(gs.set_city_production(65536, "UNIT", "UNIT_WARRIOR"))
        assert "PRODUCTION_UNCONFIRMED" in result and "get_cities" in result


def _babylon(monkeypatch, change):
    """T182, slot 4, generation 5. Only InGame exposes the reliable hash."""
    vm = lua51.LuaRuntime()
    rows = []
    vm.globals().print = rows.append
    vm.execute("""
        turn,uid,requestCount,hash=182,327684,0,0
        Game={GetCurrentGameTurn=function() return turn end,GetLocalPlayer=function()return 0 end}
        GameInfo={Buildings={BUILDING_TEMPLE={Hash=-135,Index=6}}}
        CityOperationTypes={PARAM_BUILDING_TYPE=1,PARAM_INSERT_MODE=2,VALUE_EXCLUSIVE=3,BUILD=4}
        local queue={
            CanProduce=function()return true end,
            GetTurnsLeft=function()if etaError then error("no ETA") end;return 7 end,
            GetCurrentProductionTypeHash=function()
                if delayed then delayed=false;return 0 end
                return hash
            end,
            GetSize=function()return hash==0 and 0 or 1 end
        }
        local c={GetID=function()return uid end,GetBuildQueue=function()return queue end}
        CityManager={
            GetCity=function(me,index) assert(index==4);return c end,
            CanStartOperation=function() return true end,
            RequestOperation=function(city,op,args)
                assert(city==c and op==4 and args[1]==-135 and args[2]==3)
                requestCount=requestCount+1
                if not refused then hash=-135 end
                if replace then uid=393220 end
            end
        }
        Players={[0]={GetCities=function() return {
            FindID=function(_,id) if not missing and id==4 then return c end end,
            Members=function() return ipairs({c}) end,
        } end}}
    """)
    vm.execute(change)

    def run(script):
        rows.clear()
        vm.execute(script)
        assert rows[-1] == "---END---"
        return rows[:-1]

    conn = AsyncMock()
    conn.execute_write.side_effect = run
    conn.execute_read.side_effect = run
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    result = asyncio.run(
        GameState(conn).set_city_production(327684, "BUILDING", "BUILDING_TEMPLE")
    )
    assert vm.globals().requestCount == 1
    assert (
        sum(
            "RequestOperation" in call.args[0]
            for call in conn.execute_write.await_args_list
        )
        == 1
    )
    return result


def test_t182_temple_verified_by_native_queue(monkeypatch):
    for change in ("", "missing=true", "delayed=true"):
        assert _babylon(monkeypatch, change) == "PRODUCING|BUILDING_TEMPLE|7 turns"
    assert _babylon(monkeypatch, "etaError=true") == "PRODUCING|BUILDING_TEMPLE|? turns"


def test_t182_wrong_slot_generation_or_empty_queue_never_confirms(monkeypatch):
    assert "PRODUCTION_UNCONFIRMED" in _babylon(monkeypatch, "replace=true")
    assert "SILENT_FAILURE" in _babylon(monkeypatch, "refused=true")
