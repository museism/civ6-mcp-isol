"""Exercise the public MCP API, wire framing, Lua and persisted recovery together."""

import asyncio
import json
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from mcp import Client
from ruleset_stubs import STUB_LUA
from test_tuner_frames import LocalTuner

from civ_mcp import (
    autosave,
    diary,
    heartbeat,
    load_screen,
    server,
    telemetry,
    tuner_client,
)
from civ_mcp.binding import BindingStore


class SimulatedGame:
    def __init__(self):
        self.lua = None
        self.fail_receipt = False

    async def connect(self, *_):
        device = LocalTuner()
        if self.lua is None:
            self.lua = device.lua
            self.lua.execute(
                "MISSING={}; MISSING_TABLES={}; MISSING_ROWS={}; MISSING_ENUMS={}; TRACKED={}"
            )
            self.lua.execute(STUB_LUA)
            self.lua.execute("""
                turn,submitted,requests,log=23,false,0,{}
                Game.GetCurrentGameTurn=function() return turn end
                GameConfiguration.GetValue=function()return 10 end
                PlayerConfigurations[0].GetCivilizationTypeName=function()return "CIVILIZATION_TEST" end
                MapConfiguration={GetValue=function()return -11 end}
                Players[0].IsTurnActive=function() return not submitted end
                UI.CanEndTurn=function()return not submitted end
                UI.HasSentTurnComplete=function()return submitted end
                UI.GetInterfaceMode=function()return 1 end
                InterfaceModeTypes={CINEMATIC=2}
                EndTurnBlockingTypes={NO_ENDTURN_BLOCKING=0}
                NotificationManager={GetList=function() return {} end,GetFirstEndTurnBlocking=function() return 0 end}
                Game.GetWorldCongress().IsInSession=function() return false end
                Game.GetWorldCongress().GetMeetingStatus=function()return {TurnsLeft=10} end
                ActionTypes={ACTION_ENDTURN=12}
                function UI.RequestAction(operation)
                    assert(operation==12 and not submitted)
                    requests=requests+1
                    log[turn]=(log[turn] or 0)+1
                    if refuse then return false end
                    if hold then submitted=true else turn=turn+1 end
                end
            """)
        device.lua = self.lua

        def output(value):
            if self.fail_receipt and str(value).endswith("OK:TURN_ENDED"):
                self.fail_receipt = False
                raise ConnectionResetError("simulated missing acknowledgement")
            device.output(value)

        self.lua.globals().print = output
        return device.reader, device


@pytest.fixture
def simulation(tmp_path, monkeypatch):
    engine = SimulatedGame()
    monkeypatch.setenv("CIV_MCP_BIND_SESSION", "1")
    monkeypatch.setenv("CIV_MCP_LANGUAGE", "zh-Hans")
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.setattr(tuner_client, "connect", engine.connect)
    monkeypatch.setattr(server.AppContext, "start_watchers", Mock())
    monkeypatch.setattr(server.MapCapture, "capture", AsyncMock())
    monkeypatch.setattr(heartbeat, "HEARTBEAT_PATH", tmp_path / "heartbeat.json")
    monkeypatch.setattr(telemetry, "LOCAL_DIR", tmp_path)
    monkeypatch.setattr(diary, "DIARY_DIR", tmp_path)
    monkeypatch.setattr(load_screen, "waiting_for_continue", lambda *_: False)
    monkeypatch.setattr(autosave, "first_turn_time", lambda *_: None)
    monkeypatch.setattr(autosave, "saves_work_on_this_platform", lambda: False)
    store = BindingStore(tmp_path / "test.sqlite3")
    monkeypatch.setattr(server, "BindingStore", lambda: store)
    sleep = asyncio.sleep

    async def next_frame(*_args, **_kwargs):
        await sleep(0)

    monkeypatch.setattr(asyncio, "sleep", next_frame)
    return engine, store, str(uuid4())


@pytest.mark.parametrize("mode", ["legacy", "auto"])
def test_reconnect_reconcile_and_continue(simulation, mode):
    engine, store, thread = simulation

    async def run():
        async def tool(name, *, failed=False, **args):
            result = await client.call_tool(name, args, meta={"thread_id": thread})
            text = result.content[0].text
            assert bool(result.is_error) == failed, text
            return text

        def notes(turn):
            return {
                "expected_turn": turn,
                "tactical": f"回合计划-{turn}",
                "strategic": "发展",
                "tooling": "正常",
                "planning": "造船",
                "hypothesis": "开拓",
            }

        async with Client(server.mcp, mode=mode) as client:
            assert "23" in await tool("get_game_overview")
            scope = store.lookup(thread)
            assert "UNIT_WARRIOR" in await tool("get_units")
            assert "Roma" in await tool("get_cities")
            assert "LOCAL_CONTROL" in await tool("get_turn_status")
            engine.fail_receipt = True
            assert "TURN_CHECK_REQUIRED" in await tool(
                "end_turn", failed=True, **notes(23)
            )
            assert engine.lua.eval("requests==1 and turn==24")
            assert store.pending_turn(scope).turn == 23
        async with Client(server.mcp, mode=mode) as client:
            assert "TURN_ADVANCED" in await tool("get_game_overview")
            assert "TURN_ADVANCED" in await tool("recover_turn")
            assert "Turn 23 -> 24" in await tool("end_turn")
            assert store.pending_turn(scope) is None
            assert "TURN_CHANGED" in await tool("end_turn", **notes(23))
            assert engine.lua.eval("requests==1 and turn==24")
            engine.lua.execute("hold=true")
            stalled = await tool("end_turn", **notes(24))
            assert "TURN_PROCESSING" in stalled and "DIARY_UNCONFIRMED" not in stalled
            assert "TURN_PROCESSING" in await tool("recover_turn")
            assert "TURN_PENDING" in await tool(
                "unit_action", failed=True, unit_id=65536, action="skip"
            )
            assert engine.lua.eval("requests==2 and turn==24")
            engine.lua.execute("hold=false; submitted=false; turn=25")
            assert "TURN_ADVANCED" in await tool("get_turn_status")
            assert "Turn 24 -> 25" in await tool("end_turn")
            engine.lua.execute("refuse=true")
            assert "TURN_REFUSED" in await tool("end_turn", **notes(25))
            assert store.pending_turn(scope) is None
            engine.lua.execute("refuse=false")
            for turn in range(25, 31):
                result = await tool("end_turn", **notes(turn))
                assert (
                    f"Turn {turn} -> {turn + 1}" in result
                    and "DIARY_UNCONFIRMED" not in result
                ), result
            assert "回合计划-30" in await tool("get_diary", last_n=2)
            assert store.pending_turn(scope) is None
            assert engine.lua.eval(
                "requests==9 and turn==31 and log[25]==2 and log[23]==1 and log[24]==1"
            )
            rows = [
                json.loads(line)
                for line in diary.diary_path("test", 10, scope.run_id)
                .read_text(encoding="utf8")
                .splitlines()
            ]
            assert [r["turn"] for r in rows if r.get("is_agent")] == list(range(23, 31))

    asyncio.run(run())


@pytest.mark.parametrize("winner,outcome", [(0, "VICTORY"), (1, "DEFEAT")])
def test_winner_during_ai_processing_stops_this_session(simulation, winner, outcome):
    """The result can arrive without any change in the player's turn number."""
    engine, store, thread = simulation

    async def run():
        async with Client(server.mcp) as client:

            async def tool(name, **kw):
                return await client.call_tool(name, kw, meta={"thread_id": thread})

            assert not (await tool("get_game_overview")).is_error
            engine.lua.globals().winner = winner
            engine.lua.execute("""
                hold=true
                GameInfo.Victories[4]={VictoryType="VICTORY_RELIGIOUS"}
                Game.GetWinningTeam=function()if submitted then return winner,4 end end
            """)
            result = await tool(
                "end_turn",
                expected_turn=23,
                tactical="test",
                strategic="test",
                tooling="test",
                planning="test",
                hypothesis="test",
            )
            msg = result.content[0].text
            assert f"GAME OVER — {outcome}" in msg and "宗教胜利" in msg, msg
            assert store.pending_turn(store.lookup(thread)) is None
            assert engine.lua.eval("turn==23 and requests==1")
            assert "GAME OVER" in (await tool("get_turn_status")).content[0].text
            blocked = await tool("unit_action", unit_id=65536, action="skip")
            assert blocked.is_error and "GAME OVER" in blocked.content[0].text
            for name, args in (
                (
                    "respond_to_diplomacy",
                    {"other_player_id": 1, "response": "POSITIVE"},
                ),
                ("respond_to_trade", {"other_player_id": 1, "accept": True}),
                ("city_action", {"city_id": 65536, "action": "keep"}),
                ("queue_wc_votes", {"votes": "[]"}),
                ("dismiss_popup", {}),
            ):
                refused = await tool(name, **args)
                assert refused.is_error and "GAME OVER" in refused.content[0].text
            assert engine.lua.eval("requests==1")

    asyncio.run(run())


def test_mixed_settlements_over_reconnects(simulation):
    """Repeat the same MCP sequence in fresh processes and lose several replies."""
    _exercise_settlements(simulation, 12)


def _exercise_settlements(simulation, count):
    engine, store, thread = simulation

    async def run():
        async def call(name, **params):
            reply = await client.call_tool(name, params, meta={"thread_id": thread})
            return reply, reply.content[0].text

        first = 23
        for i in range(count):
            turn = first + i
            async with Client(server.mcp, mode="auto" if i % 2 else "legacy") as client:
                state, view = await call("get_game_overview")
                assert not state.is_error and view.startswith(
                    (f"回合 {turn} ", f"回合 {turn}/")
                ), view
                hold = i % 6 == 3
                lost = i % 6 == 1
                engine.lua.globals().hold = hold
                engine.fail_receipt = lost
                result, text = await call(
                    "end_turn",
                    expected_turn=turn,
                    tactical=f"plan-{turn}",
                    strategic="a",
                    planning="b",
                    tooling="c",
                    hypothesis="d",
                )
                if lost:
                    assert result.is_error and "TURN_CHECK_REQUIRED" in text, text
                elif hold:
                    assert not result.is_error and "TURN_PROCESSING" in text, text
                    assert "TURN_PROCESSING" in (await call("recover_turn"))[1]
                    engine.lua.execute("turn=turn+1;submitted=false;hold=false")
                else:
                    assert (
                        not result.is_error and f"Turn {turn} -> {turn + 1}" in text
                    ), text
            scope = store.lookup(thread)
            if lost or hold:
                assert store.pending_turn(scope).turn == turn
                async with Client(server.mcp) as client:
                    assert "TURN_ADVANCED" in (await call("get_game_overview"))[1]
                    assert f"Turn {turn} -> {turn + 1}" in (await call("end_turn"))[1]
            assert store.pending_turn(scope) is None
            assert engine.lua.eval(
                f"log[{turn}]==1 and turn=={turn + 1} and requests=={i + 1}"
            )
        records = [
            json.loads(row)
            for row in diary.diary_path("test", 10, scope.run_id)
            .read_text(encoding="utf8")
            .splitlines()
        ]
        assert [row["turn"] for row in records if row.get("is_agent")] == list(
            range(first, first + count)
        )

    asyncio.run(run())
