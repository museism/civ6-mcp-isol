"""Persistent, reconnectable FireTuner connection to Civilization VI.

Wraps tuner_client.py into a stateful connection manager with:
- Lua state index discovery (GameCore_Tuner, InGame)
- asyncio lock for serializing commands
- Sentinel-based multi-line response collection
- Output prefix parsing (O\x00<context>: <value>)
- Reconnection on connection loss
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from civ_mcp import binding, load_screen, tuner_client
from civ_mcp.binding import BindingError, GameKey, SaveScope
from civ_mcp.lua._helpers import SENTINEL, lua_str

log = logging.getLogger(__name__)

# InGameTopOptionsMenu.lua reads these two separate configuration values.
# A UI context can disappear during loading. Treat missing APIs or a player
# without a configuration as unverified, even when the socket is still open.
_READ_KEY = """
local ok, key = pcall(function()
    local id = Game.GetLocalPlayer()
    if id == nil or id < 0 then return nil end
    local civ = PlayerConfigurations[id]:GetCivilizationTypeName()
    local game = GameConfiguration.GetValue("GAME_SYNC_RANDOM_SEED")
    local world = MapConfiguration.GetValue("RANDOM_SEED")
    return "CIV6_BIND|" .. civ .. "|" .. tostring(game) .. "|" .. tostring(world)
end)
"""
_KEY_PROBE = f"""
{_READ_KEY}
if ok and key then print(key) end
local known, ready = pcall(function()
    return GameConfiguration.IsSavedGame() and InputContext.Ready ~= nil
        and Input.GetActiveContext() == InputContext.Ready
end)
if known and ready then print("CIV6_CONTINUE_GAME") end
print("{SENTINEL}")
"""
_ALLOWED = "CIV6_BIND_OK"
_DENIED = "CIV6_BIND_DENIED"


def _guarded_lua(game: GameKey, code: str) -> str:
    # Check in the destination VM in the very same chunk as the command. A
    # separate preflight command alone would leave a window for a game change.
    key = f"CIV6_BIND|CIVILIZATION_{game.civ.upper()}|{game.game_seed}|{game.map_seed}"
    return f"""
do
{_READ_KEY}
if not ok or key ~= {lua_str(key)} then
    print("{_DENIED}")
    print("{SENTINEL}")
    return
end
print("{_ALLOWED}")
end
{code}"""


class LuaError(Exception):
    """Raised when Lua code execution returns an error."""


class TunerUnavailable(ConnectionError):
    """The socket could not be opened. The current map is still unknown."""


class MapNotReady(ConnectionError):
    """FireTuner answered, but the in-game Lua states were missing."""


class WaitingForContinue(BindingError):
    """The matching save is waiting for player input on its leader screen."""


class GameConnection:
    """Persistent FireTuner TCP connection to Civ 6."""

    def __init__(self, host: str = "127.0.0.1", port: int = 4318):
        self.host = host
        self.port = port
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._lock = asyncio.Lock()
        self.app_identity: str | None = None  # APP: reply from the last handshake
        self.lua_states: dict[int, str] = {}  # index -> name
        self.gamecore_index: int | None = None
        self.ingame_index: int | None = None
        self.bound_scope: SaveScope | None = None
        self.binding_conflict = False
        self._disconnected_after_reply = False

    @property
    def is_connected(self) -> bool:
        return self._writer is not None and not self._writer.is_closing()

    async def connect(self) -> None:
        """Connect to Civ 6 and discover Lua state indexes."""
        log.info("Connecting to Civ 6 at %s:%d", self.host, self.port)
        try:
            self._reader, self._writer = await tuner_client.connect(
                self.host, self.port
            )
        except OSError as e:
            raise TunerUnavailable(
                f"Cannot connect to Civ 6 at {self.host}:{self.port}. "
                "Is the game running with EnableTuner=1?"
            ) from e
        try:
            app_identity, raw_states = await tuner_client.handshake(
                self._reader, self._writer
            )
        except (asyncio.CancelledError, OSError, asyncio.IncompleteReadError):
            # Menu and load transitions can also call reconnect() directly.
            # Never reuse a socket whose APP/LSQ handshake was interrupted.
            await self._suspend_binding()
            raise
        self.app_identity = app_identity
        log.info("Connected: %s", app_identity)

        # The state list is alternating [index_number, state_name] pairs
        self.lua_states = tuner_client.pair_lua_states(raw_states)
        self.gamecore_index = tuner_client.find_lua_state(
            self.lua_states, tuner_client.GAMECORE_STATE
        )
        self.ingame_index = tuner_client.find_lua_state(
            self.lua_states, tuner_client.INGAME_STATE
        )

        log.info(
            "Discovered %d Lua states (GameCore=%s, InGame=%s)",
            len(self.lua_states),
            self.gamecore_index,
            self.ingame_index,
        )

    async def disconnect(self) -> None:
        writer = self._writer
        self._writer = None
        self._reader = None
        self.app_identity = None
        self.gamecore_index = self.ingame_index = None
        self.lua_states = {}
        if writer and not writer.is_closing():
            writer.close()
            await writer.wait_closed()

    async def ensure_connected(self) -> None:
        """Connect (or reconnect) if not connected. Raises ConnectionError on failure."""
        if self.is_connected:
            return
        log.info("Connecting to Civ 6...")
        await self.connect()

    async def reconnect(self) -> None:
        """Force a fresh connection and re-discover Lua states."""
        await self.disconnect()
        await self.connect()

    async def _ensure_game_states(self) -> None:
        """Ensure we have GameCore and InGame state indexes.

        If connected but missing game states (e.g. connected at main menu),
        reconnect to re-discover states now that a game may be loaded.
        """
        await self.ensure_connected()
        if self.gamecore_index is None or self.ingame_index is None:
            log.info("Game states not found, reconnecting to re-discover...")
            await self.reconnect()
        if self.gamecore_index is None or self.ingame_index is None:
            raise MapNotReady(
                "GameCore_Tuner/InGame states not found. "
                "Make sure a game is in progress (not at the main menu)."
            )

    async def _suspend_binding(self, *, completed: bool = False) -> None:
        """Release FireTuner's only slot and stop background connection attempts."""
        bound = self.bound_scope is not None or binding.strict_mode()
        # The middleware treats binding_conflict as a failed tool result.
        # Preserve a complete reply, but still block autonomous reconnects.
        self.binding_conflict = bound and not completed
        self._disconnected_after_reply = bound and completed
        try:
            await self.disconnect()
        except OSError:
            log.debug("FireTuner connection already closed", exc_info=True)

    async def release_tuner(self) -> None:
        """Keep the bound scope but require a new foreground probe to reconnect."""
        async with self._lock:
            await self._suspend_binding()

    @asynccontextmanager
    async def _request_lock(self) -> AsyncIterator[None]:
        # Cancelling a queued waiter must not interrupt the current command.
        # Once we own the lock, however, a cancelled read may leave a partial
        # frame or an entire late reply. Drop it before releasing the lock.
        async with self._lock:
            try:
                yield
            except asyncio.CancelledError:
                await self._suspend_binding()
                raise

    async def read_game_key(self) -> GameKey:
        """Probe InGame without running ordinary commands or changing ownership."""
        async with self._request_lock():
            try:
                await self._ensure_game_states()
                assert self.ingame_index is not None
                lines = await self._locked_execute(
                    self.ingame_index, _KEY_PROBE, 5.0, require_sentinel=True
                )
                # On the leader screen Game.GetLocalPlayer() can still be -1.
                # The log may corroborate the button for an existing owner.
                # It cannot authorize a claim or override any observed key.
                ready = "CIV6_CONTINUE_GAME" in lines
                if (
                    ready
                    and self.bound_scope is not None
                    and not any(line.startswith("CIV6_BIND|") for line in lines)
                    and await asyncio.to_thread(
                        load_screen.waiting_for_continue, self.bound_scope
                    )
                ):
                    raise WaitingForContinue("领袖画面正在等待玩家点击“继续游戏”。")
                actual = GameKey.from_lines(lines)
                if self.bound_scope is not None:
                    self.bound_scope.check(actual)
                if ready:
                    raise WaitingForContinue("领袖画面正在等待玩家点击“继续游戏”。")
            except (BindingError, TunerUnavailable, MapNotReady):
                await self._suspend_binding()
                raise
            except LuaError as exc:
                await self._suspend_binding()
                raise BindingError("无法读取对局身份，请进入地图后重试。") from exc
            except (OSError, asyncio.IncompleteReadError) as exc:
                await self._suspend_binding()
                raise ConnectionError("读取对局身份时未能连接到已加载的游戏。") from exc
            self.binding_conflict = False
            self._disconnected_after_reply = False
            return actual

    async def execute_read(self, lua_code: str, timeout: float = 5.0) -> list[str]:
        """Execute Lua in GameCore context (read state). Returns parsed output lines."""
        return await self._execute_and_collect(
            tuner_client.GAMECORE_STATE, lua_code, timeout
        )

    async def execute_write(self, lua_code: str, timeout: float = 5.0) -> list[str]:
        """Execute Lua in InGame context (issue commands). Returns parsed output lines."""
        return await self._execute_and_collect(
            tuner_client.INGAME_STATE, lua_code, timeout
        )

    async def execute_in_state(
        self,
        state_index: int,
        lua_code: str,
        timeout: float = 5.0,
        *,
        retry_on_disconnect: bool = True,
    ) -> list[str]:
        """Execute Lua in an arbitrary state index. Returns parsed output lines."""
        return await self._execute_and_collect(
            state_index, lua_code, timeout, retry_on_disconnect=retry_on_disconnect
        )

    async def _execute_and_collect(
        self,
        state: int | str,
        lua_code: str,
        timeout: float,
        *,
        retry_on_disconnect: bool = True,
    ) -> list[str]:
        """Serialize state discovery, identity checks and the actual command."""
        async with self._request_lock():
            # Check before any connect, including a queued background poll
            # that was waiting for a previous command to discover a conflict.
            if self.binding_conflict or self._disconnected_after_reply:
                raise BindingError("已暂停连接。切回绑定的对局后请重新检查游戏概况。")
            scope = self.bound_scope
            if scope is None and binding.strict_mode():
                raise BindingError("尚未绑定对局，请先调用 get_game_overview。")
            require_sentinel = scope is not None and SENTINEL in lua_code
            if scope is not None:
                # Even tasks without a request context use the pinned scope.
                caller = binding.current_scope(required=False)
                if caller is not None and caller != scope:
                    await self._suspend_binding()
                    raise BindingError("请求与当前连接的会话绑定不符。")
                lua_code = _guarded_lua(scope.game, lua_code)
            index = None
            try:
                if isinstance(state, int):
                    await self.ensure_connected()
                    index = state
                else:
                    await self._ensure_game_states()
                    index = (
                        self.gamecore_index
                        if state == tuner_client.GAMECORE_STATE
                        else self.ingame_index
                    )
                    assert index is not None
                if scope is None:
                    return await self._locked_execute(index, lua_code, timeout)
                lines = await self._locked_execute(
                    index, lua_code, timeout, require_sentinel=require_sentinel
                )
                if _DENIED in lines or lines.count(_ALLOWED) != 1:
                    raise BindingError("当前对局已切换或身份无法确认，已暂停访问。")
                return lines[lines.index(_ALLOWED) + 1 :]
            except BindingError:
                await self._suspend_binding()
                raise
            except (OSError, asyncio.IncompleteReadError) as exc:
                if (
                    scope is not None
                    or not retry_on_disconnect
                    or "ActionTypes.ACTION_ENDTURN" in lua_code
                ):
                    # There is no way to know whether the engine applied a
                    # command before a disconnect. Never replay it on reload.
                    await self._suspend_binding()
                    raise ConnectionError(
                        "连接已中断，未重发操作。请先检查对局。"
                    ) from exc
                if index is None:
                    # Legacy discovery failures were never command retries.
                    raise
                # Dead socket — reconnect once and retry (still holding lock)
                log.info("Connection lost, reconnecting...")
                await self.reconnect()
                return await self._locked_execute(index, lua_code, timeout)

    async def _locked_execute(
        self,
        state_index: int,
        lua_code: str,
        timeout: float,
        *,
        require_sentinel: bool = False,
    ) -> list[str]:
        """Inner execute — must be called while holding self._lock."""
        reader, writer = self._reader, self._writer
        assert reader is not None
        assert writer is not None

        # Drain any stale messages
        await tuner_client.drain_messages(reader, timeout=0.1)

        await tuner_client.send_message(
            writer, tuner_client.TAG_COMMAND, f"CMD:{state_index}:{lua_code}"
        )

        lines: list[str] = []
        complete = False
        deadline = asyncio.get_running_loop().time() + timeout

        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break

            msg = await tuner_client.recv_message_timeout(
                reader, timeout=min(remaining, 2.0)
            )
            if msg is None:
                break

            if msg.payload.startswith("ERR:"):
                if self.bound_scope and _ALLOWED not in lines:
                    # A menu transition can retire the VM before the guard
                    # runs. Do not keep polling a stale state on the only socket.
                    raise BindingError("无法确认 Lua 状态所属的对局，已暂停访问。")
                raise LuaError(msg.payload)

            text = _parse_output(msg.payload)
            if text is not None:
                if text.strip() == SENTINEL:
                    complete = True
                    break
                lines.append(text)
            # Ignore non-output messages (e.g. tag=3 empty ack)

        if require_sentinel and not complete:
            raise BindingError("游戏响应不完整，已暂停访问。请先检查对局，勿重复操作。")
        # LeaveGame can tear down the socket immediately after the load
        # acknowledgement. An EOF during this optional drain must not turn
        # an already completed command into a retry. A probe, conversely,
        # must not authorize gameplay over a known-dead connection.
        try:
            await tuner_client.drain_messages(reader, timeout=0.2)
        except (OSError, asyncio.IncompleteReadError):
            if not complete or lua_code == _KEY_PROBE:
                raise
            await self._suspend_binding(completed=True)
        return lines


def _parse_output(payload: str) -> str | None:
    """Extract value from a print() output message.

    Format: O\\x00<context_name>: <value>
    Returns the value part, or None if not an output message.
    """
    if not payload.startswith("O"):
        return None

    # Find the ': ' separator after the context name
    sep = payload.find(": ", 2)
    if sep >= 0:
        return payload[sep + 2 :]

    # Fallback: strip the O and null byte prefix
    return payload.lstrip("O").lstrip("\x00").strip()
