"""Run real framed messages and Lua chunks in memory, without a game or port."""

import asyncio
import struct

import pytest
from lupa import lua51

from civ_mcp import tuner_client as wire
from civ_mcp.binding import BindingError, GameKey, SaveScope
from civ_mcp.connection import GameConnection


def frame(tag, value):
    data = value.encode() + b"\0"
    return struct.pack(wire.HEADER_FMT, len(data), tag) + data


class LocalTuner:
    """Model interleaving output, delayed callbacks, and incomplete frames."""

    def __init__(self):
        self.reader = asyncio.StreamReader()
        self.closed = False
        self.fault = None
        self.lua = lua51.LuaRuntime()
        self.lua.globals().print = self.output
        self.lua.execute("""
            actions = 0
            Game = {GetLocalPlayer=function() return 0 end}
            PlayerConfigurations = {[0]={GetCivilizationTypeName=function()
                return "CIVILIZATION_TEST" end}}
            GameConfiguration = {GetValue=function() return 10 end}
            MapConfiguration = {GetValue=function() return -11 end}
        """)

    async def connect(self, *_):
        return self.reader, self

    def output(self, s):
        prefix = "O\0" if self.index == "0" else "O\0InGame: "
        reply = frame(-1, prefix + str(s))
        if self.fault and str(s).endswith("---END---"):
            if self.fault == "partial":
                self.reader.feed_data(reply[:10])
            if self.fault == "malformed":
                self.reader.feed_data(struct.pack(wire.HEADER_FMT, 2**32 - 1, -1))
            return
        self.reader.feed_data(reply)

    extra_states = ""

    def execute_command(self, code):
        self.lua.execute(code)

    def write(self, data):
        size, tag = struct.unpack(wire.HEADER_FMT, data[:8])
        assert len(data) == 8 + size and data[-1] == 0
        payload = data[8:-1].decode()
        if tag == wire.TAG_HANDSHAKE:
            self.reader.feed_data(frame(-1, "O\0Menu: startup"))
            self.reader.feed_data(frame(3, ""))
            value = (
                "Test"
                if payload == "APP:"
                else "0\0Main State\0"
                + "7\0GameCore_Tuner\0"
                + "8\0InGame"
                + self.extra_states
            )
            self.reader.feed_data(frame(tag, value))
            return
        assert tag == wire.TAG_COMMAND
        _, self.index, code = payload.split(":", 2)
        # Both stray game output and a replayed, previously tagged ending
        # can occur between the write and the first line of our response.
        for noise in ("CIV6_BIND_OK", "OK:STALE", "---END---"):
            self.output(noise)
        self.lua.execute("if late then late() end")
        self.execute_command(code)
        self.reader.feed_data(frame(3, ""))

    async def drain(self):
        await asyncio.sleep(0)

    def close(self):
        self.closed = True
        self.reader.feed_eof()

    def is_closing(self):
        return self.closed

    async def wait_closed(self):
        pass


def setup_wire(monkeypatch, bound):
    monkeypatch.setenv("CIV_MCP_BIND_SESSION", "1" if bound else "0")
    tuner = LocalTuner()
    monkeypatch.setattr(wire, "connect", tuner.connect)
    monkeypatch.setattr(
        wire, "drain_messages", lambda *_a, **_k: pytest.fail("fixed idle drain")
    )
    conn = GameConnection()
    if bound:
        conn.bound_scope = SaveScope(
            "t", GameKey("test", 10, -11), "r", "2026-12-20-08-10_"
        )
    return conn, tuner


@pytest.mark.parametrize("bound", [False, True])
def test_response_isolation_and_utf8_without_fixed_waits(monkeypatch, bound):
    async def run():
        conn, tuner = setup_wire(monkeypatch, bound)
        if bound:
            assert await conn.read_game_key() == conn.bound_scope.game
        lua = """
            function late() print("OK:WRONG"); print("---END---") end
            print("OK:正确"); print("---END---")
        """
        assert await conn.execute_write(lua) == ["OK:正确"]
        assert conn.app_identity == "Test"
        assert conn.gamecore_index == 7 and conn.ingame_index == 8
        for _ in range(5):
            assert await conn.execute_read('print(11);print("---END---")') == ["11"]
            assert await conn.execute_in_state(0, 'print("Gold: 3"); return') == [
                "Gold: 3"
            ]
        assert tuner.lua.globals().actions == 0
        await conn.disconnect()

    asyncio.run(run())


@pytest.mark.parametrize("bound", [False, True])
@pytest.mark.parametrize("fault", ["missing", "partial", "malformed"])
def test_broken_reply_does_not_return_stale_success_or_repeat(
    monkeypatch, bound, fault
):
    async def run():
        conn, tuner = setup_wire(monkeypatch, bound)
        tuner.fault = fault
        with pytest.raises((ConnectionError, BindingError)):
            await conn.execute_read(
                'actions=actions+1; print("OK:done"); print("---END---")', timeout=0.05
            )
        assert tuner.closed and not conn.is_connected
        assert tuner.lua.globals().actions == 1
        assert conn.binding_conflict == bound

    asyncio.run(run())


def test_partial_frame_and_delayed_ack_in_same_stream():
    async def run():
        reader = asyncio.StreamReader()
        response = frame(-1, "O\0InGame: 多行")
        reader.feed_data(response[:10])
        asyncio.get_running_loop().call_soon(
            reader.feed_data, response[10:] + frame(3, "")
        )
        assert await wire.recv_message_timeout(reader) == wire.Message(
            -1, "O\0InGame: 多行"
        )
        assert await wire.recv_message(reader) == wire.Message(3, "")

    asyncio.run(run())
