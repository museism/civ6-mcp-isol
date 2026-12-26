"""Run the actual FireTuner command chunks in Lua 5.1 over a fake transport."""

import asyncio
from collections import deque
from unittest.mock import AsyncMock, Mock

import pytest
from lupa import lua51

from civ_mcp import load_screen, tuner_client
from civ_mcp.binding import BindingError, GameKey, SaveScope, use_scope
from civ_mcp.connection import GameConnection, WaitingForContinue
from civ_mcp.orders import OrderPaused, OrderWindow, pin_order

KEY = GameKey("china", -2147483648, 2147483647)
SCOPE = SaveScope("thread", KEY, "run", "2026-12-21-23-41_")
COMMAND = 'executed = executed + 1; print("西安"); print("---END---")'


class Wire:
    def __init__(self):
        self.sent = []
        self.writers = []
        self.messages = deque()
        self.lua = lua51.LuaRuntime()
        self.lua.globals().print = self.output
        self.lua.execute("""
            executed = 0
            localPlayer = 2
            civ = "CIVILIZATION_CHINA"
            gameSeed = -2147483648
            mapSeed = 2147483647
            Game = {GetLocalPlayer=function() return localPlayer end}
            PlayerConfigurations = {[2]={GetCivilizationTypeName=function() return civ end}}
            GameConfiguration = {GetValue=function(k)
                assert(k == "GAME_SYNC_RANDOM_SEED")
                return gameSeed
            end}
            MapConfiguration = {GetValue=function(k)
                assert(k == "RANDOM_SEED")
                return mapSeed
            end}
        """)

    def output(self, text):
        self.messages.append(tuner_client.Message(3, f"O\x00InGame: {text}"))

    async def connect(self, host, port):
        writer = Mock()
        writer.wait_closed = AsyncMock()
        writer.is_closing.side_effect = lambda: writer.close.called
        self.writers.append(writer)
        return self, writer

    async def send_message(self, writer, tag, payload):
        assert writer is self.writers[-1]
        assert tag == tuner_client.TAG_COMMAND
        command, index, source = payload.split(":", 2)
        assert command == "CMD"
        self.sent.append((int(index), source))
        await asyncio.sleep(0)
        self.lua.execute(source)

    async def receive(self, reader, timeout):
        return self.messages.popleft() if self.messages else None

    def at_eof(self):
        return False


@pytest.fixture
def game(monkeypatch):
    monkeypatch.setenv("CIV_MCP_BIND_SESSION", "1")
    wire = Wire()
    states = ["17", "GameCore_Tuner", "21", "InGame", "57", "NotificationPanel"]
    monkeypatch.setattr(tuner_client, "connect", wire.connect)
    monkeypatch.setattr(
        tuner_client, "handshake", AsyncMock(return_value=("Civ VI", states))
    )
    monkeypatch.setattr(tuner_client, "send_message", wire.send_message)
    monkeypatch.setattr(tuner_client, "recv_message_timeout", wire.receive)
    return GameConnection(), wire


def _execute(conn, index):
    if index == 17:
        return conn.execute_read(COMMAND)
    if index == 21:
        return conn.execute_write(COMMAND)
    return conn.execute_in_state(index, COMMAND)


@pytest.mark.parametrize("index", [17, 21, 57])
def test_unbound_requires_explicit_probe_and_claim_before_lua(game, index):
    conn, wire = game
    with pytest.raises(BindingError):
        asyncio.run(_execute(conn, index))
    assert not wire.writers
    assert asyncio.run(conn.read_game_key()) == KEY
    assert len(wire.sent) == 1 and wire.sent[0][0] == 21
    assert conn.bound_scope is None
    with pytest.raises(BindingError):
        asyncio.run(_execute(conn, index))
    assert wire.lua.globals().executed == 0
    conn.bound_scope = SCOPE
    assert asyncio.run(_execute(conn, index)) == ["西安"]
    assert [i for i, _ in wire.sent] == [21, index]
    assert wire.lua.globals().executed == 1


@pytest.mark.parametrize("index", [17, 21, 57])
@pytest.mark.parametrize(
    "change",
    [
        'civ = "CIVILIZATION_FRANCE"',
        "gameSeed = 0",
        "mapSeed = -1",
        "MapConfiguration = nil",
        "PlayerConfigurations = nil",
        "localPlayer = -1",
    ],
)
def test_guard_runs_in_target_context_after_map_changes(game, index, change):
    conn, wire = game
    conn.bound_scope = SCOPE
    assert asyncio.run(conn.read_game_key()) == KEY
    wire.lua.execute(change)
    with pytest.raises(BindingError):
        asyncio.run(_execute(conn, index))
    assert wire.lua.globals().executed == 0
    assert [i for i, _ in wire.sent] == [21, index]
    assert conn.binding_conflict and not conn.is_connected
    wire.writers[0].close.assert_called_once()
    wire.writers[0].wait_closed.assert_awaited_once()
    for command in (17, 21, 57):
        with pytest.raises(BindingError):
            asyncio.run(_execute(conn, command))
    assert len(wire.writers) == 1
    assert len(wire.sent) == 2


def test_queued_background_commands_wait_for_explicit_recovery(game):
    conn, wire = game
    conn.bound_scope = SCOPE
    wire.lua.execute("mapSeed = 123")

    async def exercise():
        results = await asyncio.gather(
            *(_execute(conn, i) for i in (17, 21, 57)), return_exceptions=True
        )
        assert all(isinstance(r, BindingError) for r in results)
        assert len(wire.writers) == len(wire.sent) == 1
        with pytest.raises(BindingError):
            await conn.read_game_key()
        assert conn.binding_conflict and not conn.is_connected
        wire.lua.execute("mapSeed = 2147483647")
        with pytest.raises(BindingError):
            await conn.execute_write(COMMAND)
        assert len(wire.writers) == 2
        assert await conn.read_game_key() == KEY
        assert not conn.binding_conflict
        assert await conn.execute_write(COMMAND) == ["西安"]
        assert wire.lua.globals().executed == 1

    asyncio.run(exercise())


def test_request_cannot_borrow_a_different_thread_connection(game):
    conn, wire = game
    conn.bound_scope = SCOPE
    with (
        use_scope(SaveScope("different", KEY, "other", "2026-12-22-08-00_")),
        pytest.raises(BindingError),
    ):
        asyncio.run(conn.execute_read(COMMAND))
    assert not wire.writers


def test_saved_game_in_ready_context_requires_manual_continue(game):
    conn, wire = game
    conn.bound_scope = SCOPE
    wire.lua.execute("""
        GameConfiguration.IsSavedGame=function() return true end
        InputContext={Ready=1, World=2}
        Input={GetActiveContext=function() return InputContext.Ready end}
    """)
    with pytest.raises(WaitingForContinue):
        asyncio.run(conn.read_game_key())
    assert not conn.is_connected
    wire.lua.execute("Input.GetActiveContext=function() return InputContext.World end")
    assert asyncio.run(conn.read_game_key()) == KEY
    wire.lua.execute("""
        Input.GetActiveContext=function() return InputContext.Ready end
        GameConfiguration.IsSavedGame=function() return false end
    """)
    assert asyncio.run(conn.read_game_key()) == KEY


@pytest.mark.parametrize(
    "bound, matching_log, change, prompt",
    [
        (True, True, "localPlayer=-1", True),
        (True, True, "Game=nil", True),
        (False, True, "localPlayer=-1", False),
        (True, False, "localPlayer=-1", False),
        (True, True, "localPlayer=-1; Input=nil", False),
        (True, True, "mapSeed=123", False),
        (True, True, "gameSeed=nil", False),
    ],
)
def test_continue_without_key_needs_button_and_owner_evidence(
    game, monkeypatch, bound, matching_log, change, prompt
):
    conn, wire = game
    if bound:
        conn.bound_scope = SCOPE
    check = Mock(return_value=matching_log)
    monkeypatch.setattr(load_screen, "waiting_for_continue", check)
    wire.lua.execute("""
        GameConfiguration.IsSavedGame=function() return true end
        InputContext={Ready=1}
        Input={GetActiveContext=function() return 1 end}
    """)
    wire.lua.execute(change)
    with pytest.raises(BindingError) as raised:
        asyncio.run(conn.read_game_key())
    assert isinstance(raised.value, WaitingForContinue) is prompt
    if prompt:
        check.assert_called_once_with(SCOPE)
    assert not conn.is_connected and conn.binding_conflict
    assert conn.bound_scope == (SCOPE if bound else None)
    assert len(wire.sent) == 1 and wire.lua.globals().executed == 0


@pytest.mark.parametrize("operation", ["probe", "write", "read", "custom", "legacy"])
def test_cancelled_io_discards_socket_and_never_replays(game, monkeypatch, operation):
    conn, wire = game
    bound = operation != "legacy"
    if bound:
        conn.bound_scope = SCOPE
    else:
        monkeypatch.delenv("CIV_MCP_BIND_SESSION")

    async def exercise():
        blocked = asyncio.Event()

        async def stalled_reply(reader, timeout):
            blocked.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(tuner_client, "recv_message_timeout", stalled_reply)
        task = asyncio.create_task(
            conn.read_game_key()
            if operation == "probe"
            else _execute(conn, {"read": 17, "custom": 57}.get(operation, 21))
        )
        await asyncio.wait_for(blocked.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(wire.sent) == len(wire.writers) == 1
        assert not conn.is_connected and conn._reader is None
        assert not conn.lua_states and conn.app_identity is None
        assert conn.gamecore_index is None and conn.ingame_index is None
        assert conn.binding_conflict is bound
        wire.writers[0].close.assert_called_once()
        wire.writers[0].wait_closed.assert_awaited_once()
        monkeypatch.setattr(tuner_client, "recv_message_timeout", wire.receive)
        if bound:
            with pytest.raises(BindingError):
                await conn.execute_read(COMMAND)
            assert len(wire.sent) == 1
            assert await conn.read_game_key() == KEY
        assert await conn.execute_read('print("fresh");print("---END---")') == ["fresh"]
        assert len(wire.writers) == 2
        assert wire.lua.globals().executed == (0 if operation == "probe" else 1)

    asyncio.run(exercise())


def test_cancelled_reconnect_never_leaves_half_handshake(game, monkeypatch):
    conn, wire = game
    conn.bound_scope = SCOPE

    async def exercise():
        assert await conn.read_game_key() == KEY
        blocked = asyncio.Event()

        async def stalled_handshake(*args):
            blocked.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(tuner_client, "handshake", stalled_handshake)
        task = asyncio.create_task(conn.reconnect())
        await asyncio.wait_for(blocked.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(wire.writers) == 2
        for writer in wire.writers:
            writer.close.assert_called_once()
        assert conn.binding_conflict and not conn.is_connected
        assert not conn.lua_states and conn.app_identity is None
        assert conn.gamecore_index is None and conn.ingame_index is None
        with pytest.raises(BindingError):
            await conn.execute_write(COMMAND)
        monkeypatch.setattr(
            tuner_client,
            "handshake",
            AsyncMock(return_value=("Civ VI", ["2", "GameCore_Tuner", "3", "InGame"])),
        )
        assert await conn.read_game_key() == KEY
        assert [index for index, _ in wire.sent] == [21, 3]

    asyncio.run(exercise())


def test_cancelling_queued_waiter_does_not_interrupt_active_io(game, monkeypatch):
    conn, wire = game
    conn.bound_scope = SCOPE

    async def exercise():
        blocked = asyncio.Event()
        resume = asyncio.Event()

        async def wait_reply(reader, timeout):
            blocked.set()
            await resume.wait()
            return await wire.receive(reader, timeout)

        monkeypatch.setattr(tuner_client, "recv_message_timeout", wait_reply)
        active = asyncio.create_task(conn.execute_write(COMMAND))
        await asyncio.wait_for(blocked.wait(), 1)
        queued = asyncio.create_task(conn.execute_read(COMMAND))
        await asyncio.sleep(0)
        queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued
        resume.set()
        assert await active == ["西安"]
        assert conn.is_connected and not conn.binding_conflict
        assert len(wire.sent) == 1
        wire.writers[0].close.assert_not_called()

    asyncio.run(exercise())


@pytest.mark.parametrize("bound", [True, False])
@pytest.mark.parametrize("reply", ["RESULT|FOUND", "OK:TURN_ENDED"])
def test_complete_reply_survives_eof_after_sentinel(game, monkeypatch, bound, reply):
    conn, wire = game
    if bound:
        conn.bound_scope = SCOPE
    else:
        monkeypatch.delenv("CIV_MCP_BIND_SESSION")

    monkeypatch.setattr(wire, "at_eof", lambda: bool(wire.sent))
    command = f'executed=executed+1; print("{reply}"); print("---END---")'
    assert asyncio.run(conn.execute_write(command)) == [reply]
    assert wire.lua.globals().executed == 1
    assert len(wire.sent) == len(wire.writers) == 1
    assert not conn.is_connected and not conn.binding_conflict
    assert not conn.lua_states
    if bound:
        with pytest.raises(BindingError):
            asyncio.run(conn.execute_read(COMMAND))
        assert len(wire.writers) == 1
        monkeypatch.setattr(wire, "at_eof", lambda: False)
        assert asyncio.run(conn.read_game_key()) == KEY
        assert asyncio.run(conn.execute_read('print("fresh");print("---END---")')) == [
            "fresh"
        ]


def test_cancelled_after_sentinel_is_not_a_successful_reply(game, monkeypatch):
    conn, wire = game
    conn.bound_scope = SCOPE

    async def cancel_after_command(reader, timeout):
        msg = await wire.receive(reader, timeout)
        if msg.payload.endswith("---END---"):
            asyncio.current_task().cancel()
        return msg

    monkeypatch.setattr(tuner_client, "recv_message_timeout", cancel_after_command)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(conn.execute_write(COMMAND))
    assert conn.binding_conflict and not conn.is_connected
    assert len(wire.sent) == wire.lua.globals().executed == 1


def test_eof_after_identity_probe_cannot_authorize_a_dead_socket(game, monkeypatch):
    conn, wire = game
    conn.bound_scope = SCOPE

    monkeypatch.setattr(wire, "at_eof", lambda: bool(wire.sent))
    with pytest.raises(ConnectionError):
        asyncio.run(conn.read_game_key())
    assert len(wire.sent) == len(wire.writers) == 1
    assert not conn.is_connected and conn.binding_conflict


@pytest.mark.parametrize("change", ["Game = nil", "gameSeed = nil", "mapSeed = nil"])
def test_probe_fails_closed_when_map_is_not_ready(game, change):
    conn, wire = game
    wire.lua.execute(change)
    with pytest.raises(BindingError):
        asyncio.run(conn.read_game_key())
    assert not conn.is_connected
    assert conn.bound_scope is None


@pytest.mark.parametrize("probe", [True, False])
def test_partial_response_does_not_count_as_success(game, probe):
    conn, wire = game
    wire.lua.globals().print = lambda line: (
        None if line.endswith("---END---") else wire.output(line)
    )
    conn.bound_scope = SCOPE
    with pytest.raises(BindingError):
        asyncio.run(conn.read_game_key() if probe else conn.execute_write(COMMAND))
    assert not conn.is_connected and conn.binding_conflict
    assert len(wire.sent) == 1
    assert wire.lua.globals().executed == (0 if probe else 1)


def test_stale_context_releases_the_socket_even_on_a_background_error(
    game, monkeypatch
):
    conn, wire = game
    conn.bound_scope = SCOPE

    async def invalid_state(*args):
        wire.messages.append(tuner_client.Message(3, "ERR: stale context"))

    monkeypatch.setattr(tuner_client, "send_message", invalid_state)
    with pytest.raises(BindingError):
        asyncio.run(conn.execute_write(COMMAND))
    assert conn.binding_conflict and not conn.is_connected
    with pytest.raises(BindingError):
        asyncio.run(conn.execute_read(COMMAND))
    assert len(wire.writers) == 1


def test_guard_does_not_return_unsolicited_output_as_success(game, monkeypatch):
    conn, wire = game
    conn.bound_scope = SCOPE

    async def noise(*args):
        wire.output("Loading UnitFlagManager.lua as base file")
        wire.output("---END---")

    monkeypatch.setattr(tuner_client, "send_message", noise)
    with pytest.raises(BindingError):
        asyncio.run(conn.execute_write(COMMAND))
    assert conn.binding_conflict


@pytest.mark.parametrize("strict", [True, False])
@pytest.mark.parametrize("index", [17, 21, 57])
def test_lost_socket_never_replays_an_action(game, monkeypatch, strict, index):
    conn, wire = game
    if strict:
        conn.bound_scope = SCOPE
    else:
        monkeypatch.delenv("CIV_MCP_BIND_SESSION")

    async def lost_after_send(*args):
        await wire.send_message(*args)
        if len(wire.sent) == 1:
            raise ConnectionResetError("reply lost")

    monkeypatch.setattr(tuner_client, "send_message", lost_after_send)
    with pytest.raises(ConnectionError, match="ACTION_UNCONFIRMED"):
        asyncio.run(_execute(conn, index))
    assert conn.binding_conflict is strict and not conn.is_connected
    assert wire.lua.globals().executed == len(wire.writers) == 1


def test_legacy_discovery_failure_is_not_a_command_retry(game, monkeypatch):
    conn, wire = game
    monkeypatch.delenv("CIV_MCP_BIND_SESSION")
    connect = AsyncMock(side_effect=ConnectionRefusedError("offline"))
    monkeypatch.setattr(tuner_client, "connect", connect)
    with pytest.raises(ConnectionError):
        asyncio.run(conn.execute_read(COMMAND))
    connect.assert_awaited_once()
    assert not wire.sent


@pytest.mark.parametrize("strict", [True, False])
@pytest.mark.parametrize("index", [17, 21, 57])
def test_order_pin_runs_in_the_destination_vm_and_blocks_late_followups(
    game, monkeypatch, strict, index
):
    conn, wire = game
    if strict:
        conn.bound_scope = SCOPE
    else:
        monkeypatch.delenv("CIV_MCP_BIND_SESSION")
    wire.lua.execute("""
        turn=20
        Game.GetCurrentGameTurn=function() return turn end
        Players={[2]={IsTurnActive=function() return true end}}
        UI={HasSentTurnComplete=function() return false end}
    """)
    with pin_order(OrderWindow(turn=20, player=2)):
        assert asyncio.run(_execute(conn, index)) == ["西安"]
        wire.lua.execute("turn=21")
        with pytest.raises(OrderPaused, match="TURN_CHANGED"):
            asyncio.run(_execute(conn, index))
        wire.lua.execute("turn=20")
        with pytest.raises(OrderPaused, match="TURN_CHANGED"):
            asyncio.run(_execute(conn, index))
        assert len(wire.sent) == 2 and wire.lua.globals().executed == 1
    assert asyncio.run(_execute(conn, index)) == ["西安"]
