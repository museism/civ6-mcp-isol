"""MCP server for Civilization VI — lets LLM agents read game state and play.

Uses MCPServer (MCP Python SDK 2) with the lifespan pattern to maintain a persistent TCP connection
to the running game via FireTuner protocol.
"""

import asyncio
import json
import logging
import os
import re
import time
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Awaitable, Callable, Optional

import uvicorn
from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.server.mcpserver import Context, MCPServer
from mcp.types import CallToolResult, TextContent, ToolAnnotations

from civ_mcp import autosave, game_launcher, heartbeat, load_screen, world_crisis
from civ_mcp import lua as lq
from civ_mcp import narrate as nr
from civ_mcp.binding import (
    BindingError,
    BindingStore,
    SaveScope,
    current_scope,
    strict_mode,
    use_scope,
)
from civ_mcp.connection import (
    GameConnection,
    LuaError,
    MapNotReady,
    TunerUnavailable,
    WaitingForContinue,
)
from civ_mcp.diary import (
    diary_path as _diary_path,
)
from civ_mcp.diary import (
    format_diary_entry as _format_diary_entry,
)
from civ_mcp.diary import (
    merge_agent_reflections as _merge_agent_reflections,
)
from civ_mcp.diplomacy_overview import diplomacy_overview
from civ_mcp.game_over_watchdog import GameOverWatchdog
from civ_mcp.game_state import GameState
from civ_mcp.logger import GameLogger
from civ_mcp.map_capture import MapCapture
from civ_mcp.orders import PLAYER_ORDERS, OrderPaused, authorize_order, pin_order
from civ_mcp.settings import (
    AUTO_RECOVER_ENV,
    auto_recover_enabled,
    env_flag,
    simplified_chinese,
)
from civ_mcp.spatial import SpatialTracker
from civ_mcp.spectator import CameraController, PopupWatcher
from civ_mcp.telemetry import (
    EVENT_CITY_ROW,
    EVENT_DIARY_ROW,
    AlertSink,
    CloudSink,
    LocalSink,
    TelemetryEmitter,
)
from civ_mcp.thread_identity import ThreadIdentity
from civ_mcp.version import VERSION
from civ_mcp.web_api import (
    DISABLE_WEB_ENV,
    ENABLE_WEB_ENV,
    create_app,
    web_api_settings,
)

log = logging.getLogger(__name__)

# Covers setup, diary capture, dispatch, waiting and reporting together.
_INTERACTIVE_TURN_SECONDS = 30.0


@dataclass
class AppContext:
    game: GameState
    logger: GameLogger
    camera: CameraController
    popup_watcher: PopupWatcher
    spatial: SpatialTracker
    map_capture: MapCapture
    watchdog: GameOverWatchdog
    ending_turn: bool = False
    active_order: str | None = None
    connection_errors: int = 0

    def start_watchers(self) -> None:
        self.camera.start()
        self.popup_watcher.start()
        self.watchdog.start()

    async def stop_watchers(self) -> None:
        await self.watchdog.stop()
        await self.camera.stop()
        self.camera.clear()
        await self.popup_watcher.stop()


def _load_failed(result: str) -> bool:
    """True when load_game_save reported that nothing is loading."""
    return result.startswith(("FAILED", "Error", "ERR", "ABORTED")) or any(
        marker in result for marker in ("| Load: FAILED", "| Load: Error", "| ABORTED:")
    )


def _load_retryable(result: str) -> bool:
    """True when a failed menu load left the game on the main menu.

    A missing save leaves it on the save list (or there is no such file), so
    a retry, which starts by looking for "Single Player", cannot help.
    """
    return result.startswith("FAILED") and not result.startswith("FAILED: Save '")


async def _auto_boot(conn: GameConnection, save_name: str) -> None:
    """Launch game and load a save before MCP tools become available.

    Called during lifespan when CIV_MCP_SAVE_FILE is set (eval mode).
    Blocks until the game is loaded and ready for play.
    """
    from civ_mcp.game_lifecycle import clear_mcp_autosaves, load_game_save

    # 0. Clear stale MCP autosaves. These are the saves that the main
    # menu's "Continue Game" button would load. If a previous run
    # crashed at T197, "Continue Game" resumes T197 instead of loading
    # the scenario save. Clearing them makes "Continue Game" harmless
    # (it would load the scenario save or nothing).
    # This deletes every 0_MCP_* save, including other runs', so it only
    # happens with CIV_MCP_PRUNE_OLD_SAVES=1 (set by the benchmark harness).
    cleared = clear_mcp_autosaves()
    if cleared is None:
        log.info(
            "Auto-boot: leaving existing MCP autosaves in place "
            "(CIV_MCP_PRUNE_OLD_SAVES is not set)"
        )
    elif cleared:
        log.info("Auto-boot: cleared %d stale MCP autosave(s)", cleared)

    # 1. Launch game (or reuse if already running).
    # The eval runner's ensure_game_ready() typically launches the game
    # before the MCP server starts. _launch_game_sync() detects an
    # already-running game and returns immediately, avoiding a wasteful
    # kill + relaunch cycle through the Aspyr launcher.
    heartbeat.write("launching")
    log.info("Auto-boot: launching game...")
    result = await asyncio.to_thread(game_launcher._launch_game_sync)
    log.info("Auto-boot: launch result: %s", result)

    # 2. Connect to FireTuner (retry — game takes time to start)
    for attempt in range(90):
        try:
            await conn.connect()
            log.info("Auto-boot: connected to FireTuner")
            heartbeat.write("connecting")
            break
        except ConnectionError:
            if attempt % 10 == 0:
                log.info("Auto-boot: waiting for FireTuner... (%ds)", attempt)
            await asyncio.sleep(1)
    else:
        log.error("Auto-boot: could not connect to FireTuner after 90s")
        heartbeat.write("error")
        return

    # 3. Fail closed if neither the active game nor a menu can be identified.
    log.info("Auto-boot: loading save '%s'...", save_name)
    result = await load_game_save(conn, save_name)
    log.info("Auto-boot: load result: %s", result)
    if _load_retryable(result):
        log.warning("Auto-boot: load failed, retrying once...")
        await asyncio.sleep(5)
        result = await load_game_save(conn, save_name)
        log.info("Auto-boot: retry load result: %s", result)
    if _load_failed(result):
        # Step 4 would click whatever "CONTINUE" is on screen and then wait
        # on a menu, so stop here.
        log.error("Auto-boot: could not load '%s'; no game loaded", save_name)
        heartbeat.write("error")
        return
    heartbeat.write("loading")

    # 4. Wait for save to load, click through leader intro, then reconnect.
    # A missed OCR result can also mean the game is already on the map.
    # Recheck the game state before sending any further input.
    loader_clicked = "Clicked CONTINUE" in result
    if loader_clicked:
        # Menu navigation already clicked CONTINUE GAME. Hunting for it again
        # would end in blind positional clicks on the live map, landing on
        # whatever window is in front. If the click was swallowed, the
        # check below finds no GameCore and looks for the button by OCR.
        log.info("Auto-boot: leader screen already dismissed by the loader")
        clicked = True
    else:
        log.info("Auto-boot: waiting 15s for save to load...")
        await asyncio.sleep(15)
        clicked = await asyncio.to_thread(
            lambda: game_launcher._click_text(
                game_launcher._LEADER_CONTINUE, timeout=105, post_delay=1
            ),
        )
        if clicked:
            log.info("Auto-boot: clicked CONTINUE GAME via OCR")
        else:
            log.warning("Auto-boot: OCR missed CONTINUE — checking the game state")

    # Verify the click worked — Lua states only appear once past the
    # leader screen into gameplay. Only retry a visible button.
    await asyncio.sleep(3)
    game_ready = False
    for attempt in range(45):
        try:
            await conn.reconnect()
            if conn.gamecore_index is not None:
                log.info("Auto-boot: game ready (GameCore=%s)", conn.gamecore_index)
                heartbeat.write("playing")  # turn unknown until first end_turn
                game_ready = True
                break
        except ConnectionError:
            pass
        # Retry OCR every 10s in case the first click missed
        if attempt > 0 and attempt % 10 == 0:
            heartbeat.write("loading")  # keep heartbeat fresh during retry
            if loader_clicked or not clicked:
                # No game yet after the loader's click: it may have been
                # swallowed. OCR found the button once, so look again. Never
                # fall back to positional clicks here: a failed reconnect
                # does not mean the leader screen is still up, and on a live
                # map those clicks hit whatever is in front.
                log.info("Auto-boot: no game yet after the loader's click")
                await asyncio.to_thread(
                    lambda: game_launcher._click_text(
                        game_launcher._LEADER_CONTINUE, timeout=5, post_delay=1
                    ),
                )
        await asyncio.sleep(1)
    if not game_ready:
        log.warning("Auto-boot: save may not have loaded — GameCore not found")
        heartbeat.write("error")
        return

    # A valid mid-game save can be at any turn. An unexpected turn number
    # must never trigger another load or a forced restart.
    try:
        verify = await conn.execute_read(
            "local t = Game.GetCurrentGameTurn(); "
            'print("VERIFY|" .. t); '
            'print("---END---")'
        )
        for line in verify:
            if line.startswith("VERIFY|"):
                turn = int(line.split("|")[1])
                log.info("Auto-boot: game active at T%d", turn)
                heartbeat.write("playing", turn=turn)
                break
    except Exception:
        log.debug("Auto-boot: save verification failed", exc_info=True)


def _web_server(gs: GameState) -> uvicorn.Server | None:
    """Build (but do not start) the dashboard API server, or None if disabled.

    The API is unauthenticated, so it only starts when CIV_MCP_ENABLE_WEB is
    set, and then binds to loopback. Set CIV_MCP_WEB_HOST=0.0.0.0 as well to
    expose it to other machines on purpose. CIV_MCP_DISABLE_WEB keeps it off
    even when it is enabled.
    """
    web = web_api_settings()
    if not web.enabled:
        if env_flag(DISABLE_WEB_ENV):
            log.info("Web API disabled (%s is set)", DISABLE_WEB_ENV)
        else:
            log.info("Web API disabled, set %s=1 to enable", ENABLE_WEB_ENV)
        return None
    uvi_config = uvicorn.Config(
        create_app(gs), host=web.host, port=web.port, log_level="info"
    )
    log.info("Web API listening on http://%s:%d", web.host, web.port)
    return uvicorn.Server(uvi_config)


@asynccontextmanager
async def _services(
    conn: GameConnection, scope: SaveScope | None = None
) -> AsyncIterator[AppContext]:
    # Telemetry emitter — routes events to local JSONL + optional cloud sink
    emitter = TelemetryEmitter()
    emitter.add_sink(LocalSink())
    cloud_bucket = os.environ.get("CIV_MCP_TELEMETRY_BUCKET")
    if cloud_bucket and scope is None:
        emitter.add_sink(CloudSink(cloud_bucket))
    alert_webhook = os.environ.get("CIV_MCP_ALERT_WEBHOOK")
    if alert_webhook and scope is None:
        emitter.add_sink(AlertSink(alert_webhook))
    emitter.start(run_id=scope.run_id if scope else None)
    heartbeat.init(emitter.run_id)
    # Bind eval identity so the orchestrator can match running games to jobs
    eval_model = os.environ.get("CIV_MCP_AGENT_MODEL", "")
    eval_metadata = os.environ.get("CIV_MCP_METADATA", "")
    eval_scenario = ""
    if eval_metadata:
        try:
            eval_scenario = json.loads(eval_metadata).get("scenario_id", "")
        except Exception:
            pass
    heartbeat.bind_eval(eval_model, eval_scenario)

    logger = GameLogger(emitter)
    spatial = SpatialTracker(emitter)
    map_capture = MapCapture(emitter)
    gs = GameState(conn)
    if scope:
        gs._game_identity = (scope.game.civ, scope.game_seed)
        logger.bind_game(*gs._game_identity)
        spatial.bind_game(*gs._game_identity)
        heartbeat.bind_game(*gs._game_identity)
        gs.spatial = spatial
    heartbeat.write("starting")
    log.info("Game logger session: %s", logger.session_id)

    # Auto-boot: launch game + load save when running as eval
    save_file = os.environ.get("CIV_MCP_SAVE_FILE")
    if save_file and scope is None:
        await _auto_boot(conn, save_file)

    # Spectator-mode background services (camera tracking + popup auto-dismiss)
    # Do not keep switching into InGame every half-second during AI diplomacy.
    def paused() -> bool:
        # A client may start an unbound server just to list its tools.
        # Its popup watcher must never claim FireTuner's only connection.
        return not conn.is_connected or conn.binding_conflict or gs._pending_end_turn

    camera = CameraController(conn, paused=paused)
    popup_watcher = PopupWatcher(conn, paused=paused)
    watchdog = GameOverWatchdog(gs, logger)
    app = AppContext(gs, logger, camera, popup_watcher, spatial, map_capture, watchdog)
    if scope is None:
        app.start_watchers()

    # Start the web dashboard API as a background task, only when
    # CIV_MCP_ENABLE_WEB is set (loopback:8000 unless overridden)
    uvi_server = _web_server(gs) if scope is None else None
    api_task = None
    if uvi_server is not None:
        api_task = asyncio.create_task(uvi_server.serve())

    try:
        yield app
    finally:
        await app.stop_watchers()
        await emitter.close()
        if uvi_server is not None and api_task is not None:
            uvi_server.should_exit = True
            await api_task
        await conn.disconnect()


# Leave the game-over watchdog time for its first poll (30 seconds).
_TUNER_IDLE_SECONDS = 40
_GAME_TRANSITIONS = {
    "kill_game",
    "restart_and_load",
    "load_game_save",
    "load_save",
    "load_save_from_menu",
}


class BoundSession:
    """One stdio server, one thread. No game access at initialization."""

    def __init__(self) -> None:
        self.conn = GameConnection()
        self.store = BindingStore()
        self.identity = ThreadIdentity()
        self.lock = asyncio.Lock()
        self.ending_turn = False
        self.active_order: str | None = None
        self.resources = AsyncExitStack()
        self.scope: SaveScope | None = None
        self.app: AppContext | None = None
        self.watching = False
        self._idle_task: asyncio.Task | None = None

    def _cancel_idle(self) -> None:
        if self._idle_task is not None:
            self._idle_task.cancel()
            self._idle_task = None

    async def _release_tuner(self) -> None:
        if self.watching and self.app is not None:
            await self.app.stop_watchers()
            self.watching = False
        await self.conn.release_tuner()

    async def _release_when_idle(self, finished: asyncio.Event) -> None:
        """Only foreground gameplay renews the lease on the single tuner slot."""
        try:
            async with asyncio.timeout(_TUNER_IDLE_SECONDS):
                await finished.wait()
        except TimeoutError:
            pass
        async with self.lock:
            if self._idle_task is asyncio.current_task():
                self._idle_task = None
                await self._release_tuner()

    def identify(self, ctx: ServerRequestContext) -> str:
        try:
            thread = self.identity.resolve(ctx.meta)
        except ValueError as exc:
            raise BindingError(str(exc)) from exc
        stored = self.store.lookup(thread)
        if self.scope is not None and self.scope != stored:
            raise BindingError("绑定记录发生变化，已停止访问。")
        self.scope = self.conn.bound_scope = stored
        return thread

    async def authorize(self, thread: str, name: str) -> bool:
        """Return whether a live map was verified. Otherwise allow only scoped files."""
        if self.scope is None and name != "get_game_overview":
            raise BindingError(
                "此会话尚未绑定。进入新对局的地图后先调用 get_game_overview。"
            )
        if name == "list_saves":
            return False
        if name in {"load_save_from_menu", "load_save", "load_game_save"}:
            await self.conn.reconnect()
            if (
                self.conn.gamecore_index is None
                and self.conn.ingame_index is None
                and not {"FrontEnd", "MainMenu"}.isdisjoint(
                    self.conn.lua_states.values()
                )
            ):
                return False
            if name == "load_save_from_menu":
                raise BindingError("尚未确认游戏位于主菜单，未进行点击或读档。")
        game = await self.conn.read_game_key()
        if self.scope is None:
            self.scope = self.conn.bound_scope = self.store.claim(
                thread, game, created_at=autosave.first_turn_time(game)
            )
        else:
            self.scope.check(game)
        return True

    async def dispatch(
        self, ctx: ServerRequestContext, call_next: CallNext
    ) -> HandlerResult:
        params = ctx.params or {}
        name = params.get("name")
        if not isinstance(name, str) or name == "run_lua":
            raise BindingError("绑定模式不允许执行任意 Lua。")
        thread = self.identify(ctx)
        if name == "get_session_binding":
            return await call_next(ctx)
        if name == "launch_game":
            if await asyncio.to_thread(game_launcher.is_game_running):
                raise BindingError("文明 VI 已在运行，未启动第二个进程。")
            return await call_next(ctx)
        if name == "get_game_overview" and params.get("arguments") not in (None, {}):
            raise BindingError("get_game_overview 不接受参数。")
        if name == "list_saves":
            # This only enumerates scoped files. Leave any live timer alone.
            await self.authorize(thread, name)
            return await self._run_tool(ctx, call_next, live=False)
        self._cancel_idle()
        try:
            return await self._dispatch_game(ctx, call_next, thread, name)
        finally:
            # The request lock covers the entire call, including long AI turns.
            if (
                not self.watching
                or self.app is None
                or self.conn.binding_conflict
                or self.app.logger.finished.is_set()
            ):
                await self._release_tuner()
            else:
                self._idle_task = asyncio.create_task(
                    self._release_when_idle(self.app.logger.finished),
                    name="release-idle-tuner",
                )

    async def _dispatch_game(
        self, ctx: ServerRequestContext, call_next: CallNext, thread: str, name: str
    ) -> HandlerResult:
        # An OCR load or reconnect can replace every Lua state. Resume
        # background work only after the next verified live request.
        transition = name in _GAME_TRANSITIONS
        if transition and self.app is not None and self.watching:
            await self.app.stop_watchers()
            self.watching = False
        # A live map takes precedence over an old log line after a manual
        # click. Never let a log entry authorize a game action or new binding.
        ready = (
            name == "get_game_overview"
            and self.scope is not None
            and await asyncio.to_thread(load_screen.waiting_for_continue, self.scope)
        )
        try:
            async with asyncio.timeout(4 if ready else None):
                live = await self.authorize(thread, name)
        except WaitingForContinue:
            return self._manual_continue()
        except MapNotReady as exc:
            if ready or await asyncio.to_thread(
                load_screen.waiting_for_continue, self.scope
            ):
                return self._manual_continue()
            raise BindingError(
                "已连接 FireTuner，但尚未找到地图所需的 GameCore 和 InGame。请进入地图后重试。"
            ) from exc
        except TunerUnavailable as exc:
            pid = await asyncio.to_thread(game_launcher.tuner_client_pid)
            if pid:
                raise BindingError(
                    f"FireTuner 4318 已被本机进程 PID {pid} 占用，只允许一个客户端。"
                    "请等旧会话释放连接，或关闭闲置的 FireTuner 客户端，再重试。无需重启游戏。"
                ) from exc
            raise BindingError(
                "无法连接本机 FireTuner 4318，尚未读到游戏状态。请检查游戏进程、EnableTuner 和端口占用。"
            ) from exc
        except (OSError, asyncio.IncompleteReadError, LuaError) as exc:
            if ready or await asyncio.to_thread(
                load_screen.waiting_for_continue, self.scope
            ):
                return self._manual_continue()
            raise BindingError(
                "FireTuner 通信中断，未能核实对局。请重试 get_game_overview。"
            ) from exc
        return await self._run_tool(ctx, call_next, live=live and not transition)

    def _manual_continue(self) -> CallToolResult:
        self.conn.binding_conflict = True
        return CallToolResult(
            content=[TextContent(type="text", text=load_screen.WAITING_FOR_USER)],
            structured_content={"result": load_screen.WAITING_FOR_USER},
        )

    async def _run_tool(
        self, ctx: ServerRequestContext, call_next: CallNext, *, live: bool
    ) -> HandlerResult:
        assert self.scope is not None
        with use_scope(self.scope):
            if self.app is None:
                self.app = await self.resources.enter_async_context(
                    _services(self.conn, self.scope)
                )
            self.app.game.sync_turn(self.store, self.scope)
            if live and not self.watching:
                self.app.start_watchers()
                self.watching = True
            result = await call_next(replace(ctx, lifespan_context=self.app))
            if live and self.conn.binding_conflict:
                if self.app.game._pending_end_turn or self.app.game._unreported_advance:
                    raise BindingError(
                        "TURN_CHECK_REQUIRED | 连接中断或对局身份暂时无法确认。请在原对局调用 get_turn_status，勿重发结算或跳过单位。"
                    )
                raise BindingError(
                    "ACTION_UNCONFIRMED | 对局已切换或身份无法确认，已停止操作。请切回原局，用 get_game_overview 核实状态，勿重复下令。"
                )
            self.app.game.finish_turn_request()
            return result

    async def close(self) -> None:
        async with self.lock:
            self._cancel_idle()
            with use_scope(self.scope) if self.scope else nullcontext():
                await self.resources.aclose()
            if self.app is None:
                await self.conn.disconnect()


@asynccontextmanager
async def lifespan(server: MCPServer) -> AsyncIterator[AppContext | BoundSession]:
    if strict_mode():
        session = BoundSession()
        try:
            yield session
        finally:
            await session.close()
    else:
        async with _services(GameConnection()) as app:
            yield app


async def _session_middleware(
    ctx: ServerRequestContext, call_next: CallNext
) -> HandlerResult:
    session = ctx.lifespan_context
    if ctx.method != "tools/call" or not isinstance(
        session, (BoundSession, AppContext)
    ):
        return await call_next(ctx)
    # Reserve before waiting on the per-session lock. Otherwise a concurrent
    # retry could sit in the queue and end the *next* turn once the first
    # request finishes. No await between the check and the reservation.
    name = (ctx.params or {}).get("name")
    if not isinstance(name, str):
        return CallToolResult(
            content=[TextContent(type="text", text="Invalid tool name.")], is_error=True
        )
    arguments = (ctx.params or {}).get("arguments") or {}
    is_order = name in PLAYER_ORDERS or (
        name == "city_action"
        and isinstance(arguments, dict)
        and arguments.get("action") == "attack"
    )
    ending = name in {"end_turn", "recover_turn"}
    mutating = (
        is_order
        or ending
        or name in _GAME_TRANSITIONS
        or name
        in {
            "city_action",
            "respond_to_diplomacy",
            "respond_to_trade",
            "queue_wc_votes",
            "dismiss_popup",
            "launch_game",
            "run_lua",
        }
    )
    if name == "get_turn_status" and session.ending_turn:
        # Do not queue behind end_turn or disclose a bound game's data.
        message = "TURN_IN_PROGRESS | Wait for the original end_turn call. Do not submit again."
        return CallToolResult(
            content=[TextContent(type="text", text=message)],
            structured_content={"result": message},
        )
    if mutating:
        if session.active_order or session.ending_turn:
            code = "TURN_IN_PROGRESS" if session.ending_turn else "ORDER_IN_PROGRESS"
            message = (
                "已有操作正在处理，未排队或重发。等待原请求返回后核实状态。"
                if simplified_chinese()
                else "An action is running. Nothing queued or resent. Wait for its result."
            )
            return CallToolResult(
                content=[TextContent(type="text", text=f"{code} | {message}")],
                is_error=True,
            )
        session.active_order = name
        session.ending_turn = ending

    async def run(authorized: ServerRequestContext) -> HandlerResult:
        if not is_order:
            return await call_next(authorized)
        try:
            window = await authorize_order(authorized.lifespan_context.game)
        except (OSError, LuaError) as exc:
            raise OrderPaused(
                "TURN_UNCONFIRMED | Check get_turn_status. No order submitted."
            ) from exc
        window.diplomatic_ui = name in {
            "send_diplomatic_action",
            "form_alliance",
            "propose_peace",
            "propose_trade",
        }
        with pin_order(window):
            result = await call_next(authorized)
        if window.interrupted:
            raise OrderPaused(window.interrupted)
        return result

    budget = (
        _INTERACTIVE_TURN_SECONDS
        if ending and (name == "recover_turn" or not auto_recover_enabled())
        else None
    )
    deadline = asyncio.timeout(budget)
    try:
        async with deadline:
            if isinstance(session, BoundSession):
                async with session.lock:
                    result = await session.dispatch(ctx, run)
            else:
                result = await run(ctx)
            return result
    except TimeoutError:
        if not deadline.expired():
            raise
        message = (
            "TURN_CHECK_REQUIRED | 本次检查已到时限。请先调用 get_turn_status 核实结算，"
            "不要重复提交、跳过单位、读档或重启。"
            if simplified_chinese()
            else "TURN_CHECK_REQUIRED | The time budget elapsed. Check get_turn_status before acting. "
            "Do not resubmit, skip units, reload or restart."
        )
        return CallToolResult(
            content=[TextContent(type="text", text=message)],
            structured_content={"result": message},
        )
    except (BindingError, OrderPaused) as exc:
        return CallToolResult(
            content=[TextContent(type="text", text=str(exc))], is_error=True
        )
    finally:
        if mutating:
            session.ending_turn = False
            session.active_order = None


mcp = MCPServer(
    "Civilization VI",
    instructions=(
        "Read game state and issue commands to a running Civ 6 game. "
        "Call get_game_overview first to orient yourself. "
        "Use native tile coordinates: +Y is north (up), -Y is south (down), "
        "+X is east. Odd rows are offset half a tile east. "
        "If the user assigned a maintenance chat, unexpected stalls are report-only. "
        "Stop immediately and output MCP_BLOCKED, the last known turn, raw tool reply and already known screen. "
        "No further calls, troubleshooting, retries, loads, restarts, computer use or other workarounds. "
        "Wait for the maintainer. This takes priority over the recovery guidance. "
        "For WorldCrisisPopup use get_world_congress to review the event and its one-use crisis_ticket. "
        "For World Congress use get_world_congress. A registered plan or unchanged favor never confirms a vote. "
        "Do not resend after an uncertain submission. "
        "On TURN_CHANGED, stop issuing orders and check get_game_overview. "
        "DIPLOMACY_OVERVIEW is a leader information screen. Use dismiss_popup once, "
        "then check get_turn_status. Never resend a deal to leave the screen. "
        "After REQUEST_TIMEOUT or TURN_CHECK_REQUIRED, inspect get_turn_status before any retry. "
        "Use recover_turn for stalled processing, delayed reports or control that may have returned. "
        "It cannot submit a turn. On TURN_ADVANCED collect the previous report with end_turn() without notes. "
        "For a fresh request pass expected_turn from the overview. "
        "Never use skip_remaining_units to resolve a turn mismatch. "
        "On WAITING_FOR_USER|NATURAL_DISASTER, ask the user to close the disaster "
        "report if visible and wait for confirmation."
        + (
            " One game per Codex thread. get_session_binding checks ownership without claiming. "
            "The first get_game_overview permanently claims the loaded map. "
            "If the thread ID is missing, follow the workspace pairing instructions and retry. "
            "Only load verified saves from list_saves or specify the four-digit turn. "
            "On WAITING_FOR_USER|CONTINUE_GAME, immediately ask the user to click 继续游戏 "
            "on the leader screen once. Pause until the user replies, then call get_game_overview. "
            "Do not click automatically, poll, reload, or restart. "
            "On WAITING_FOR_USER|NATURAL_WONDER, pause and ask the user to close the discovery "
            "if it is still visible. Verify the turn before continuing."
            if strict_mode()
            else ""
        )
    ),
    version=VERSION,
    lifespan=lifespan,
    middleware=[_session_middleware],
)

# Tool hints for clients: queries only read game state; destructive tools
# restart, load or kill the game.
READ_ONLY = ToolAnnotations(read_only_hint=True)
DESTRUCTIVE = ToolAnnotations(destructive_hint=True)


async def get_session_binding(ctx: Context) -> str:
    """Check permanent binding and recovery support without claiming or opening a game."""
    scope = ctx.request_context.lifespan_context.scope
    if not scope:
        return "此会话尚未绑定。进入新对局的地图后，首次调用 get_game_overview 将永久绑定本局。支持 recover_turn 和议会原生投票页核验。"
    return (
        f"本会话已绑定 {scope.game.civ}，游戏种子 {scope.game_seed}，"
        f"地图种子 {scope.map_seed}。本局存档前缀为 {scope.prefix}。支持 recover_turn 和议会原生投票页核验。"
    )


if strict_mode():
    mcp.add_tool(get_session_binding, annotations=READ_ONLY)


def _get_game(ctx: Context) -> GameState:
    return ctx.request_context.lifespan_context.game


def _get_logger(ctx: Context) -> GameLogger:
    return ctx.request_context.lifespan_context.logger


def _get_camera(ctx: Context) -> CameraController:
    return ctx.request_context.lifespan_context.camera


def _get_spatial(ctx: Context) -> SpatialTracker:
    return ctx.request_context.lifespan_context.spatial


def _get_map_capture(ctx: Context) -> MapCapture:
    return ctx.request_context.lifespan_context.map_capture


def _get_watchdog(ctx: Context) -> GameOverWatchdog:
    return ctx.request_context.lifespan_context.watchdog


def _param_summary(params: dict[str, Any]) -> str:
    """Compact one-line summary of tool params for console logging."""
    if not params:
        return ""
    parts = []
    for k, v in params.items():
        s = str(v)
        if len(s) > 40:
            s = s[:37] + "..."
        parts.append(f"{k}={s}")
    return " ".join(parts)


def _result_summary(result: str) -> str:
    """First meaningful line of a result, truncated."""
    line = result.split("\n", 1)[0].strip()
    return line[:120] + "..." if len(line) > 120 else line


# Consecutive tool calls that must fail to reach the game before the server
# treats it as crashed.
_CONN_ERROR_THRESHOLD = 5

_NOT_RESTARTED = (
    "Nothing was restarted: the server only kills and relaunches the game "
    f"by itself when {AUTO_RECOVER_ENV}=1 is set."
)


def _connection_lost_help(error: str, failures: int, turn: Any) -> str:
    """What to do when the game stays unreachable and auto-recovery is off."""
    if strict_mode():
        return f"{error}\n暂时无法连接本局，未自动重启。请确认游戏已进入原局，再调用 get_game_overview。"
    save = None
    try:
        from civ_mcp.autosave import get_autosave_for_turn, get_latest_autosave

        save = get_autosave_for_turn(int(turn)) if turn else get_latest_autosave()
    except Exception:
        log.debug("Could not work out a recovery save", exc_info=True)
    restart = (
        f'restart_and_load("{save}") kills it, relaunches it and loads that save'
        if save
        else "restart_and_load() kills it, relaunches it and loads the most "
        "recent autosave"
    )
    return (
        f"{error}\n\n"
        f"The game has not answered {failures} tool calls in a row. "
        f"{_NOT_RESTARTED}\n"
        "To reconnect: check that Civilization VI is running with "
        "EnableTuner=1 and that a game is loaded (not the main menu), then "
        "call any tool again — the connection is retried on every call.\n"
        f"If the game has crashed or frozen: {restart} "
        "(anything since that save is lost)."
    )


def _hang_help(hang_result: str, save_exists: bool) -> str:
    """Turn end_turn's internal ``HANG:{turn}:{save}|...`` marker into advice
    for when auto-recovery is off."""
    marker = hang_result.split("|", 1)[0]
    _, turn, save = marker.split(":")
    if strict_mode():
        advice = (
            f"本局存档为 {save}。" if save_exists else "请用 list_saves 核对本局存档。"
        )
        return (
            f"第 {turn} 回合仍未结束。请检查 get_pending_diplomacy、get_pending_trades 和弹窗，"
            f"再用 end_turn 继续等待。{advice}未自动重启，只有用户明确要求时才可强制重启。"
        )
    missing = (
        ""
        if save_exists
        else " That save file was not found — call list_saves to pick another."
    )
    return (
        f"End turn requested, but the turn is still {turn} and nothing is "
        "blocking it: AI turn processing appears stuck. "
        f"{_NOT_RESTARTED}\n"
        "A long AI turn can look like this. Call end_turn again to keep "
        "waiting, and check get_pending_diplomacy and dismiss_popup.\n"
        f'If the game is frozen: restart_and_load("{save}") kills it, '
        "relaunches it and loads the autosave for this turn." + missing
    )


def _hang_save_exists(save: str) -> bool:
    """MCP saves (0_MCP_*) live in SINGLE_SAVE_DIR, game autosaves in SAVE_DIR."""
    if (scope := current_scope()) is not None:
        from civ_mcp.autosave import resolve_bound_save

        try:
            return resolve_bound_save(save, scope) == save
        except ValueError:
            return False
    return any(
        os.path.exists(os.path.join(d, f"{save}.Civ6Save"))
        for d in (game_launcher.SINGLE_SAVE_DIR, game_launcher.SAVE_DIR)
    )


async def _logged(
    ctx: Context,
    tool_name: str,
    params: dict[str, Any],
    fn: Callable[[], Awaitable[str]],
    *,
    tiles: set[tuple[int, int]] | None = None,
) -> str:
    """Run a tool function with timing, error handling, and logging."""
    logger = _get_logger(ctx)
    turn = logger._turn or "?"
    start = time.monotonic()
    try:
        result = await fn()
    except asyncio.CancelledError:
        if tool_name in {"end_turn", "recover_turn"}:
            from civ_mcp.end_turn import request_state

            elapsed = int((time.monotonic() - start) * 1000)
            state = request_state(_get_game(ctx))
            try:
                async with asyncio.timeout(0.5):
                    await logger.log_tool_call(
                        tool_name,
                        {},
                        f"Error: TURN_INTERRUPTED | MCP={state}",
                        elapsed,
                    )
            except (OSError, RuntimeError):
                log.warning("Interrupted end_turn at %s after %d ms", state, elapsed)
        raise
    except (LuaError, ValueError) as e:
        if isinstance(e, LuaError) and tool_name in {"end_turn", "recover_turn"}:
            result = f"TURN_CHECK_REQUIRED | {e}. Check get_turn_status before issuing orders. Do not resubmit."
        elif isinstance(e, LuaError) and tool_name in PLAYER_ORDERS | {
            "respond_to_trade",
            "respond_to_diplomacy",
            "city_attack",
            "resolve_city_capture",
            "queue_wc_votes",
        }:
            result = f"ACTION_UNCONFIRMED | {e}. Check the game state before another order. No command replayed."
        else:
            result = f"Error: {e}"
        ms = int((time.monotonic() - start) * 1000)
        log.info(
            "[T%s] %s(%s) ERR %dms: %s",
            turn,
            tool_name,
            _param_summary(params),
            ms,
            _result_summary(result),
        )
        await logger.log_error(tool_name, result)
        return result
    except ConnectionError as e:
        result = str(e)
        ms = int((time.monotonic() - start) * 1000)
        log.info(
            "[T%s] %s(%s) ERR %dms: %s",
            turn,
            tool_name,
            _param_summary(params),
            ms,
            _result_summary(result),
        )
        await logger.log_error(tool_name, result)

        # A load can drop the connection as the old session exits. Never
        # turn a failed verification into permission to kill the game.
        if tool_name in {
            "load_save",
            "load_game_save",
            "get_turn_status",
            "recover_turn",
        }:
            return result

        # Connection-loss recovery: after consecutive failures,
        # the game has likely crashed. With CIV_MCP_AUTO_RECOVER set,
        # auto-restart from autosave; otherwise say how to recover and
        # leave the game process alone.
        app = ctx.request_context.lifespan_context
        app.connection_errors = getattr(app, "connection_errors", 0) + 1
        if app.connection_errors >= _CONN_ERROR_THRESHOLD:
            if not auto_recover_enabled():
                return _connection_lost_help(
                    result, app.connection_errors, logger._turn
                )
            log.error(
                "CONNECTION RECOVERY: %d consecutive connection failures "
                "— triggering restart_and_load",
                app.connection_errors,
            )
            app.connection_errors = 0
            try:
                from civ_mcp.autosave import get_autosave_for_turn, get_latest_autosave

                turn_num = logger._turn
                save = (
                    get_autosave_for_turn(int(turn_num))
                    if turn_num
                    else get_latest_autosave()
                )
                restart_result = await game_launcher.restart_and_load(save)
                log.info("CONNECTION RECOVERY: %s", restart_result)
                gs = _get_game(ctx)
                for rc_attempt in range(30):
                    try:
                        await gs.conn.reconnect()
                        if gs.conn.gamecore_index is not None:
                            log.info("CONNECTION RECOVERY: reconnected")
                            break
                    except ConnectionError:
                        pass
                    await asyncio.sleep(1)
            except Exception:
                log.error("CONNECTION RECOVERY: restart failed", exc_info=True)

        return result
    if tool_name in {"load_save", "load_game_save"} and _load_failed(result):
        await logger.log_error(tool_name, result)
        return result
    # Success — reset connection error counter + refresh heartbeat
    ctx.request_context.lifespan_context.connection_errors = 0
    phase = (
        "waiting_for_user"
        if result.startswith(("WAITING_FOR_USER|", "Turn paused — WAITING_FOR_USER|"))
        else "playing"
    )
    heartbeat.write(phase, turn=turn or 0)
    ms = int((time.monotonic() - start) * 1000)
    log.info(
        "[T%s] %s(%s) OK %dms: %s",
        turn,
        tool_name,
        _param_summary(params),
        ms,
        _result_summary(result),
    )
    await logger.log_tool_call(tool_name, params, result, ms)
    try:
        await _get_spatial(ctx).record(tool_name, params, result, ms, tiles=tiles)
    except Exception:
        pass
    return result


# ---------------------------------------------------------------------------
# Query tools (read-only)
# ---------------------------------------------------------------------------


@mcp.tool(annotations=READ_ONLY)
async def get_turn_status(ctx: Context) -> str:
    """Check end_turn after a timeout without submitting, skipping or dismissing.

    Reports the UI and simulation turns, pending MCP dispatch, native player
    control and current blocker. LUA_REPLIED confirms the Lua call returned,
    not that the turn ended. Follow the returned guidance before any retry.
    """
    from civ_mcp.end_turn import describe_turn_status

    return await _logged(
        ctx, "get_turn_status", {}, lambda: describe_turn_status(_get_game(ctx))
    )


@mcp.tool()
async def recover_turn(ctx: Context) -> str:
    """Recover from interrupted turns without submitting a new turn.

    After a timeout first check get_turn_status. If stuck, call recover_turn once.
    It waits briefly, rechecks native control, and can close verified reports,
    a farewell or an idle leader overview. It never sends an answer, loads a save,
    restarts the game, skips units or issues orders. For TURN_ADVANCED call
    end_turn() with no notes to collect the report. For local control, review
    get_game_overview and remaining orders. Stop on WAITING_FOR_USER.
    """
    from civ_mcp.turn_recovery import recover_turn as recover

    return await _logged(ctx, "recover_turn", {}, lambda: recover(_get_game(ctx)))


@mcp.tool(annotations=READ_ONLY)
async def get_game_overview(ctx: Context) -> str:
    """Get a high-level summary of the current game state.

    Returns turn number, civilization, yields (gold/science/culture/faith),
    current research and civic, and counts of cities and units.
    Call this first to orient yourself. TURN_CHANGED means the UI and simulation
    are out of sync. Follow the report before issuing orders or skipping units.
    WAITING_FOR_USER|CONTINUE_GAME means
    ask the user to click 继续游戏 once and wait for their reply before retrying.
    """
    gs = _get_game(ctx)

    async def _run():
        ov = await gs.get_game_overview()
        if ov.core_turn is not None and ov.core_turn != ov.turn:
            return nr.narrate_overview(ov, zh=simplified_chinese())
        logger = _get_logger(ctx)
        logger.set_turn(ov.turn)
        spatial = _get_spatial(ctx)
        spatial.set_turn(ov.turn)
        try:
            civ, seed = await gs.get_game_identity()
            logger.bind_game(civ, seed)
            spatial.bind_game(civ, seed)
            heartbeat.bind_game(civ, seed)
            gs.spatial = spatial
        except Exception:
            pass
        if ov.core_turn == ov.turn:
            gs._observed_turn = ov.turn
        # Seed revealed tiles for visibility diff (once per session)
        if not spatial._revealed_seeded:
            try:
                seed_lines = await gs.conn.execute_read(
                    lq.build_revealed_tiles_seed_query()
                )
                seed_tiles = lq.parse_revealed_tiles_seed(seed_lines)
                spatial.seed_revealed(seed_tiles)
                log.info(
                    "Seeded spatial tracker with %d revealed tiles", len(seed_tiles)
                )
            except Exception:
                log.debug("Failed to seed revealed tiles", exc_info=True)
        zh = simplified_chinese()
        text = nr.narrate_overview(ov, zh=zh)
        pending = gs._pending_end_turn_from
        if isinstance(gs._unreported_advance, tuple) or (
            isinstance(pending, int) and gs._pending_end_turn and ov.turn > pending
        ):
            if isinstance(gs._unreported_advance, tuple):
                pending = gs._unreported_advance[0]
            text += (
                f"\nTURN_ADVANCED | 第 {pending} 回合已推进。先调用一次 end_turn 补齐上回合报告，"
                "此调用不会提交新回合。随后再处理新回合的单位。"
                if zh
                else f"\nTURN_ADVANCED | Call end_turn once to collect the pending report for turn {pending} "
                "before issuing orders. This will not submit another turn."
            )
        elif gs._pending_end_turn:
            text += (
                "\nTURN_PENDING | 尚有结算请求待核实。先查 get_turn_status，不要重复提交或跳过单位。"
                if zh
                else "\nTURN_PENDING | Check get_turn_status before issuing orders. Do not resubmit or skip units."
            )
        # Check for game-over state
        gameover = await gs.check_game_over()
        if gameover is not None:
            gs._last_game_over = gameover
            vtype = (
                gameover.victory_type.replace("VICTORY_", "").replace("_", " ").title()
            )
            if zh:
                text += "\n\n" + nr.narrate_game_over_zh(gameover)
            elif gameover.is_defeat:
                text += (
                    f"\n\n*** GAME OVER — DEFEAT ***\n"
                    f"{gameover.winner_leader} of {gameover.winner_name} won a {vtype} victory.\n"
                    f"No further actions are possible."
                )
            else:
                text += f"\n\n*** GAME OVER — VICTORY ***\nYou won a {vtype} victory!"
            try:
                await logger.log_game_over(
                    is_defeat=gameover.is_defeat,
                    winner_civ=gameover.winner_name,
                    winner_leader=gameover.winner_leader,
                    victory_type=vtype,
                    player_alive=gameover.player_alive,
                )
            except Exception:
                log.warning("Failed to log game-over in overview", exc_info=True)
        return text

    return await _logged(ctx, "get_game_overview", {}, _run)


@mcp.tool(annotations=READ_ONLY)
async def get_units(ctx: Context) -> str:
    """List all your units with position, type, movement, and health.

    Use the full id for actions. READY indicates active movement orders are possible.
    Units may retain movement points without requiring orders.
    Consumed units (e.g. settlers that founded cities) are excluded.
    """
    gs = _get_game(ctx)
    unit_tiles: set[tuple[int, int]] = set()

    async def _run():
        units = await gs.get_units()
        unit_tiles.update((u.x, u.y) for u in units if u.x >= 0)
        try:
            threats = await gs.get_threat_scan()
        except Exception:
            threats = None
        trade_status = None
        if any(unit.unit_type == "UNIT_TRADER" for unit in units):
            try:
                trade_status = await gs.get_trade_routes()
            except Exception:
                log.debug("Trade routes unavailable for unit overview", exc_info=True)
        return nr.narrate_units(units, threats, trade_status, zh=simplified_chinese())

    return await _logged(ctx, "get_units", {}, _run, tiles=unit_tiles)


@mcp.tool(annotations=READ_ONLY)
async def get_spies(ctx: Context) -> str:
    """List all your spy units with position, rank, city, and available missions.

    Shows each spy's composite id (needed for spy_action), current location,
    rank (Recruit/Agent/Special Agent/Senior Agent), XP, and which operations
    are available at their current position.

    Note: offensive missions only become available once the spy has physically
    arrived in the target city. Use spy_action with action='travel' first.
    """
    gs = _get_game(ctx)

    async def _run():
        spies = await gs.get_spies()
        return nr.narrate_spies(spies)

    return await _logged(ctx, "get_spies", {}, _run)


@mcp.tool()
async def spy_action(
    ctx: Context,
    unit_id: int,
    action: str,
    target_x: int,
    target_y: int,
) -> str:
    """Send a spy to a city or launch a spy mission.

    Args:
        unit_id: The spy's composite ID (from get_spies output)
        action: 'travel' to move spy to a city, or a mission type to launch a mission.
            Mission types: COUNTERSPY, GAIN_SOURCES, SIPHON_FUNDS, STEAL_TECH_BOOST,
            SABOTAGE_PRODUCTION, GREAT_WORK_HEIST, RECRUIT_PARTISANS,
            NEUTRALIZE_GOVERNOR, FABRICATE_SCANDAL
        target_x: X coordinate of the target city tile
        target_y: Y coordinate of the target city tile

    Travel notes:
        - Valid targets: your own cities and city-states only.
        - Allied civ cities are NOT valid travel targets.
        - Travel is queued end-of-turn; spy position updates after turn ends.

    Mission notes:
        - Spy must be physically IN the target city to launch any offensive mission.
        - Use 'travel' first, then end the turn, then launch the mission.
        - COUNTERSPY defends your own city (spy must be in your city).
        - get_spies shows which ops are available at the spy's current location.
    """
    gs = _get_game(ctx)
    params = {
        "unit_id": unit_id,
        "action": action,
        "target_x": target_x,
        "target_y": target_y,
    }

    async def _run():
        if action.lower() == "travel":
            return await gs.spy_travel(unit_id, target_x, target_y)
        return await gs.spy_mission(unit_id, action.upper(), target_x, target_y)

    result = await _logged(ctx, "spy_action", params, _run)
    _get_camera(ctx).push(target_x, target_y, f"spy {action}")
    return result


@mcp.tool(annotations=READ_ONLY)
async def get_cities(ctx: Context) -> str:
    """List all your cities with yields, population, production, growth, and loyalty.

    Each city shows its id (needed for production commands).
    Cities losing loyalty show warnings with flip timers.
    """
    gs = _get_game(ctx)

    async def _run():
        cities, distances = await gs.get_cities()
        return nr.narrate_cities(cities, distances)

    return await _logged(ctx, "get_cities", {}, _run)


@mcp.tool(annotations=READ_ONLY)
async def get_city_production(ctx: Context, city_id: int) -> str:
    """List what a city can produce right now.

    Args:
        city_id: City ID (from get_cities output)

    Returns available units, buildings, and districts with production costs.
    Call this when a city finishes building or to decide what to produce next.
    """
    gs = _get_game(ctx)

    async def _run():
        options = await gs.list_city_production(city_id)
        return nr.narrate_city_production(options)

    return await _logged(ctx, "get_city_production", {"city_id": city_id}, _run)


@mcp.tool(annotations=READ_ONLY)
async def get_map_area(
    ctx: Context, center_x: int, center_y: int, radius: int = 2
) -> str:
    """Get terrain info for tiles around a point.

    Args:
        center_x: X coordinate of center tile
        center_y: Y coordinate of center tile. Higher Y is north (up), lower Y is south.
        radius: How many tiles out from center (default 2, max 4)
    """
    radius = min(radius, 4)
    gs = _get_game(ctx)
    tile_coords: set[tuple[int, int]] = set()

    async def _run():
        tiles = await gs.get_map_area(center_x, center_y, radius)
        tile_coords.update((t.x, t.y) for t in tiles)
        return nr.narrate_map(tiles, zh=simplified_chinese())

    result = await _logged(
        ctx,
        "get_map_area",
        {"center_x": center_x, "center_y": center_y, "radius": radius},
        _run,
        tiles=tile_coords,
    )
    _get_camera(ctx).push(center_x, center_y, f"map_area ({center_x},{center_y})")
    return result


@mcp.tool(annotations=READ_ONLY)
async def get_settle_advisor(ctx: Context, unit_id: int) -> str:
    """List best settle locations near a settler unit.

    Args:
        unit_id: The settler's composite ID (from get_units output)

    Scores locations by yields, water, defense, and resource value.
    Returns top 5 candidates sorted by score.
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx,
        "get_settle_advisor",
        {"unit_id": unit_id},
        lambda: gs.get_settle_advisor(unit_id),
    )


@mcp.tool(annotations=READ_ONLY)
async def get_pathing_estimate(
    ctx: Context, unit_id: int, target_x: int, target_y: int
) -> str:
    """Estimate how many turns a unit needs to reach a destination.

    Args:
        unit_id: The unit's composite ID (from get_units output)
        target_x: Destination X coordinate
        target_y: Destination Y coordinate (increases northward)

    Returns estimated turns, path length, and reachable tiles this turn.
    """
    gs = _get_game(ctx)

    async def _run():
        est = await gs.get_pathing_estimate(unit_id, target_x, target_y)
        return nr.narrate_pathing_estimate(est)

    return await _logged(
        ctx,
        "get_pathing_estimate",
        {"unit_id": unit_id, "target_x": target_x, "target_y": target_y},
        _run,
    )


@mcp.tool(annotations=READ_ONLY)
async def get_global_settle_advisor(ctx: Context) -> str:
    """Find the best settle locations across the entire revealed map.

    Unlike get_settle_advisor (which searches near a specific settler),
    this scans all revealed land for the top 10 settle candidates.
    Use this when deciding WHERE to send a settler, not just where to settle.
    """
    gs = _get_game(ctx)

    async def _run():
        candidates = await gs.get_global_settle_scan()
        if not candidates:
            return "No valid settle locations found on revealed map."
        return nr.narrate_settle_candidates(candidates)

    return await _logged(ctx, "get_global_settle_advisor", {}, _run)


@mcp.tool(annotations=READ_ONLY)
async def get_builder_tasks(ctx: Context) -> str:
    """Get a prioritized task board for all your builders.

    Scans your territory for tiles needing improvements and matches them
    with idle builders. Like the builder lens in the UI — shows what to
    build where and which builder is closest.

    Priority tiers:
    - URGENT: Pillaged improvements (yield loss), unimproved strategic resources
    - HIGH: Unimproved luxury/bonus resources
    - NORMAL: Empty tiles that could benefit from farms/mines/lumber mills

    Call this before issuing builder orders each turn.
    """
    gs = _get_game(ctx)

    async def _run():
        tasks, builders = await gs.get_builder_tasks()
        return nr.narrate_builder_tasks(tasks, builders)

    return await _logged(ctx, "get_builder_tasks", {}, _run)


@mcp.tool(annotations=READ_ONLY)
async def get_empire_resources(ctx: Context) -> str:
    """Get a summary of all resources in and near your empire.

    Shows owned resources (improved/unimproved) grouped by type,
    and unclaimed resources near your cities.
    """
    gs = _get_game(ctx)

    async def _run():
        stockpiles, owned, nearby, luxuries = await gs.get_empire_resources()
        return nr.narrate_empire_resources(stockpiles, owned, nearby, luxuries)

    return await _logged(ctx, "get_empire_resources", {}, _run)


@mcp.tool(annotations=READ_ONLY)
async def get_strategic_map(ctx: Context) -> str:
    """Get fog-of-war boundaries and unclaimed resources across the map.

    Scans up to 15 steps from each city along NE, E, SE, SW, W and NW.
    Higher Y is north. Also lists unclaimed luxury
    and strategic resources on revealed but unowned land.
    """
    gs = _get_game(ctx)

    async def _run():
        return nr.narrate_strategic_map(
            await gs.get_strategic_map(), zh=simplified_chinese()
        )

    return await _logged(ctx, "get_strategic_map", {}, _run)


@mcp.tool(annotations=READ_ONLY)
async def get_diplomacy(ctx: Context) -> str:
    """Get diplomatic status with all known civilizations.

    Shows diplomatic state (Friendly/Neutral/Unfriendly), relationship modifiers
    with scores and reasons, grievances, delegations/embassies, and available
    diplomatic actions you can take. Also shows visible enemy city details
    (name, population, loyalty, walls).
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx,
        "get_diplomacy",
        {},
        lambda: _narrate(gs.get_diplomacy, nr.narrate_diplomacy),
    )


@mcp.tool(annotations=READ_ONLY)
async def get_tech_civics(ctx: Context) -> str:
    """Get technology and civic research status.

    Shows current research, current civic, turns remaining,
    and lists of available technologies and civics to choose from.
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx,
        "get_tech_civics",
        {},
        lambda: _narrate(gs.get_tech_civics, nr.narrate_tech_civics),
    )


@mcp.tool(annotations=READ_ONLY)
async def get_pending_trades(ctx: Context) -> str:
    """Check for pending trade deal offers from other civilizations.

    Shows what each civ is offering and what they want in return.
    Only use respond_to_trade to answer a visible offer. PENDING without
    actionable terms is a status report. Do not accept or submit again.
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx,
        "get_pending_trades",
        {},
        lambda: _narrate(
            lambda: gs.get_pending_deals(include_waiting=True, review=True),
            nr.narrate_pending_deals,
        ),
    )


@mcp.tool(annotations=READ_ONLY)
async def get_policies(ctx: Context) -> str:
    """Get current government, policy slots, and available policies.

    Shows current government type, each policy slot with its type and current
    policy (if any), and all unlocked policies grouped by compatible slot type.
    Wildcard slots accept any policy type.
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx, "get_policies", {}, lambda: _narrate(gs.get_policies, nr.narrate_policies)
    )


@mcp.tool(annotations=READ_ONLY)
async def get_notifications(ctx: Context) -> str:
    """Get all active game notifications.

    Shows action-required items (need your decision) and informational
    notifications. Action-required items include which MCP tool to use
    to resolve them. Call this to check what needs attention without
    ending the turn.
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx,
        "get_notifications",
        {},
        lambda: _narrate(gs.get_notifications, nr.narrate_notifications),
    )


@mcp.tool(annotations=READ_ONLY)
async def get_pending_diplomacy(ctx: Context) -> str:
    """Check for pending diplomacy encounters (e.g. first meeting with a civ).

    Returns open sessions and visible choices. A hidden negotiation can
    outlive a preview. Do not reply to it. When ready to finish the turn,
    end_turn checks the game for an actual decision before proceeding.
    DIPLOMACY_OVERVIEW means an idle leader information screen. Use
    dismiss_popup to return to the map without sending a reply or offer.
    """
    gs = _get_game(ctx)

    async def _run():
        sessions = await gs.get_diplomacy_sessions()
        if not sessions:
            overview = await diplomacy_overview(gs.conn)
            if overview:
                return overview
        return nr.narrate_diplomacy_sessions(sessions)

    return await _logged(ctx, "get_pending_diplomacy", {}, _run)


# ---------------------------------------------------------------------------
# Action tools (mutating)
# ---------------------------------------------------------------------------


@mcp.tool(annotations=READ_ONLY)
async def get_governors(ctx: Context) -> str:
    """Get governor status, appointed governors, and available types.

    Shows governor points, currently appointed governors with assignments,
    and governors available to appoint. Use appoint_governor to appoint one.
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx,
        "get_governors",
        {},
        lambda: _narrate(gs.get_governors, nr.narrate_governors),
    )


@mcp.tool()
async def appoint_governor(ctx: Context, governor_type: str) -> str:
    """Appoint a new governor.

    Args:
        governor_type: e.g. GOVERNOR_THE_EDUCATOR (Pingala), GOVERNOR_THE_DEFENDER (Victor)

    Requires available governor points. Use get_governors to see options.
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx,
        "appoint_governor",
        {"governor_type": governor_type},
        lambda: gs.appoint_governor(governor_type),
    )


@mcp.tool()
async def assign_governor(ctx: Context, governor_type: str, city_id: int) -> str:
    """Assign an appointed governor to a city.

    Args:
        governor_type: The governor type (from get_governors output)
        city_id: The city ID (from get_cities output)

    Governor must already be appointed. Takes several turns to establish.
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx,
        "assign_governor",
        {"governor_type": governor_type, "city_id": city_id},
        lambda: gs.assign_governor(governor_type, city_id),
    )


@mcp.tool()
async def promote_governor(
    ctx: Context, governor_type: str, promotion_type: str
) -> str:
    """Promote a governor with a new ability.

    Args:
        governor_type: The governor type (from get_governors output)
        promotion_type: The promotion type (from get_governors output, shown under each governor)

    Requires available governor points. Use get_governors to see available promotions.
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx,
        "promote_governor",
        {"governor_type": governor_type, "promotion_type": promotion_type},
        lambda: gs.promote_governor(governor_type, promotion_type),
    )


@mcp.tool(annotations=READ_ONLY)
async def get_unit_promotions(ctx: Context, unit_id: int) -> str:
    """List available promotions for a unit.

    Args:
        unit_id: The unit's composite ID (from get_units output)

    Shows promotions filtered by the unit's promotion class.
    Only units with enough XP will have promotions available.
    """
    gs = _get_game(ctx)

    async def _run():
        status = await gs.get_unit_promotions(unit_id)
        return nr.narrate_unit_promotions(status)

    return await _logged(ctx, "get_unit_promotions", {"unit_id": unit_id}, _run)


@mcp.tool()
async def promote_unit(ctx: Context, unit_id: int, promotion_type: str) -> str:
    """Apply a promotion to a unit.

    Args:
        unit_id: The unit's composite ID (from get_units output)
        promotion_type: e.g. PROMOTION_BATTLECRY, PROMOTION_TORTOISE

    Use get_unit_promotions first to see available options.
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx,
        "promote_unit",
        {"unit_id": unit_id, "promotion_type": promotion_type},
        lambda: gs.promote_unit(unit_id, promotion_type),
    )


@mcp.tool(annotations=READ_ONLY)
async def get_city_states(ctx: Context) -> str:
    """List known city-states with envoy counts and types.

    Shows envoy tokens available, each city-state's type (Scientific,
    Industrial, etc.), how many envoys you've sent, and who is suzerain.
    Use send_envoy to send an envoy.
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx,
        "get_city_states",
        {},
        lambda: _narrate(gs.get_city_states, nr.narrate_city_states),
    )


@mcp.tool()
async def send_envoy(ctx: Context, player_id: int) -> str:
    """Send an envoy to a city-state.

    Args:
        player_id: The city-state's player ID (from get_city_states)

    Requires available envoy tokens. Use get_city_states to see options.
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx, "send_envoy", {"player_id": player_id}, lambda: gs.send_envoy(player_id)
    )


@mcp.tool(annotations=READ_ONLY)
async def get_pantheon_beliefs(ctx: Context) -> str:
    """Get pantheon status and available beliefs for selection.

    Shows current pantheon (if any), faith balance, and all available
    pantheon beliefs with their bonuses. Use choose_pantheon to found one.
    """
    gs = _get_game(ctx)

    async def _run():
        status = await gs.get_pantheon_status()
        return nr.narrate_pantheon_status(status)

    return await _logged(ctx, "get_pantheon_beliefs", {}, _run)


@mcp.tool()
async def choose_pantheon(ctx: Context, belief_type: str) -> str:
    """Found a pantheon with the specified belief.

    Args:
        belief_type: e.g. BELIEF_GOD_OF_THE_FORGE, BELIEF_DIVINE_SPARK

    Use get_pantheon_beliefs first to see options. Requires enough faith
    and no existing pantheon.
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx,
        "choose_pantheon",
        {"belief_type": belief_type},
        lambda: gs.choose_pantheon(belief_type),
    )


@mcp.tool()
async def get_religion_beliefs(ctx: Context) -> str:
    """Get religion founding status, available religions, and available beliefs.

    Shows whether you've founded a religion, available religion types to choose,
    and beliefs grouped by class (Follower, Founder, Enhancer, Worship).
    Use found_religion to found a religion after your Great Prophet activates.
    """
    gs = _get_game(ctx)

    async def _run():
        status = await gs.get_religion_founding_status()
        return nr.narrate_religion_founding_status(status)

    return await _logged(ctx, "get_religion_beliefs", {}, _run)


@mcp.tool()
async def found_religion(
    ctx: Context, religion_type: str, follower_belief: str, founder_belief: str
) -> str:
    """Found a religion with a chosen name, follower belief, and founder belief.

    Args:
        religion_type: e.g. RELIGION_HINDUISM, RELIGION_BUDDHISM, RELIGION_ISLAM
        follower_belief: e.g. BELIEF_WORK_ETHIC, BELIEF_CHORAL_MUSIC
        founder_belief: e.g. BELIEF_STEWARDSHIP, BELIEF_CHURCH_PROPERTY

    Requires your Great Prophet to have already activated on a Holy Site
    (via UNITOPERATION_FOUND_RELIGION). Use get_religion_beliefs
    first to see available options.
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx,
        "found_religion",
        {
            "religion_type": religion_type,
            "follower_belief": follower_belief,
            "founder_belief": founder_belief,
        },
        lambda: gs.found_religion(religion_type, follower_belief, founder_belief),
    )


@mcp.tool()
async def upgrade_unit(ctx: Context, unit_id: int) -> str:
    """Upgrade a unit to its next type (e.g. Slinger -> Archer).

    Args:
        unit_id: The unit's composite ID (from get_units output)

    Requires the right technology, enough gold, and the unit must have
    moves remaining. The unit's movement is consumed by upgrading.
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx, "upgrade_unit", {"unit_id": unit_id}, lambda: gs.upgrade_unit(unit_id)
    )


@mcp.tool()
async def get_dedications(ctx: Context) -> str:
    """Get current era age, available dedications, and active ones.

    Shows era score thresholds, whether you're in a Golden/Dark/Normal age,
    and lists available dedication choices with their bonuses.
    Use choose_dedication to select one when required.
    """
    gs = _get_game(ctx)

    async def _run():
        status = await gs.get_dedications()
        return nr.narrate_dedications(status)

    return await _logged(ctx, "get_dedications", {}, _run)


@mcp.tool()
async def choose_dedication(ctx: Context, dedication_index: int) -> str:
    """Choose a dedication/commemoration for the current era.

    Args:
        dedication_index: The index of the dedication (from get_dedications output)

    Use get_dedications first to see available options and their bonuses.
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx,
        "choose_dedication",
        {"dedication_index": dedication_index},
        lambda: gs.choose_dedication(dedication_index),
    )


@mcp.tool(annotations=READ_ONLY)
async def get_trade_options(ctx: Context, other_player_id: int) -> str:
    """See what both sides can trade — like opening the trade screen.

    Args:
        other_player_id: The player ID (from get_diplomacy output)

    Shows gold, resources, favor, open borders status, and alliance eligibility
    for both you and the other civilization. Use before propose_trade to see
    what's available.
    """
    gs = _get_game(ctx)

    async def _run():
        opts = await gs.get_deal_options(other_player_id)
        return nr.narrate_deal_options(opts)

    return await _logged(
        ctx, "get_trade_options", {"other_player_id": other_player_id}, _run
    )


@mcp.tool()
async def respond_to_trade(ctx: Context, other_player_id: int, accept: bool) -> str:
    """Accept or reject a pending trade deal.

    Args:
        other_player_id: The player ID of the civilization (from get_pending_trades)
        accept: True to accept the deal, False to reject it

    Use get_pending_trades first. A change in terms or session invalidates that review.
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx,
        "respond_to_trade",
        {"other_player_id": other_player_id, "accept": accept},
        lambda: gs.respond_to_deal(other_player_id, accept),
    )


@mcp.tool()
async def propose_trade(
    ctx: Context,
    other_player_id: int,
    offer_gold: int = 0,
    offer_gold_per_turn: int = 0,
    offer_resources: str = "",
    offer_favor: int = 0,
    offer_open_borders: bool = False,
    request_gold: int = 0,
    request_gold_per_turn: int = 0,
    request_resources: str = "",
    request_favor: int = 0,
    request_open_borders: bool = False,
    joint_war_target: int = 0,
    mode: str = "send",
) -> str:
    """Propose a trade deal to another civilization.

    Args:
        other_player_id: The player ID (from get_diplomacy output)
        offer_gold: Lump sum gold to give them
        offer_gold_per_turn: Gold per turn to give them (30-turn duration)
        offer_resources: Comma-separated resource types to offer, e.g. "RESOURCE_SILK,RESOURCE_TEA"
        offer_favor: Diplomatic favor to offer
        offer_open_borders: True to offer our open borders
        request_gold: Lump sum gold to request from them
        request_gold_per_turn: Gold per turn to request (30-turn duration)
        request_resources: Comma-separated resource types to request
        request_favor: Diplomatic favor to request from them
        request_open_borders: True to request their open borders
        joint_war_target: Positive ID of a third civ. Zero omits war. Requires a unique native war option.
        mode: "send" to submit once, "test" to preview AI's counter-offer without committing

    PROPOSED or PENDING means the trade is unconfirmed. Check get_pending_trades
    and get_pending_diplomacy before acting. Do not submit it again.
    Examples: Gift 100 gold: offer_gold=100. Trade silk for 3 gpt: offer_resources="RESOURCE_SILK", request_gold_per_turn=3.
    Mutual open borders: offer_open_borders=True, request_open_borders=True.
    Use mode="test" to see what the AI thinks is fair, then mode="send" to submit.
    """
    gs = _get_game(ctx)

    if mode not in {"test", "send"}:
        return "Error: mode must be 'test' or 'send'. No negotiation opened."
    amounts = (
        offer_gold,
        offer_gold_per_turn,
        offer_favor,
        request_gold,
        request_gold_per_turn,
        request_favor,
    )
    if any(type(n) is not int or not 0 <= n < 2**31 for n in amounts):
        return "Error: invalid trade amount. No negotiation opened."
    if not 0 <= joint_war_target <= 62 or (
        joint_war_target and joint_war_target == other_player_id
    ):
        return "Error: invalid joint war target. No negotiation opened."

    def resources(raw: str) -> list[str]:
        return [name.strip() for name in raw.split(",")] if raw else []

    offered, requested = resources(offer_resources), resources(request_resources)
    names = offered + requested
    if len(names) != len(set(names)) or any(
        not re.fullmatch(r"RESOURCE_[A-Z0-9_]+", name) for name in names
    ):
        return "Error: use distinct RESOURCE_ names separated by commas. No negotiation opened."
    offer_items: list[dict] = []
    request_items: list[dict] = []
    if offer_gold > 0:
        offer_items.append({"type": "GOLD", "amount": offer_gold, "duration": 0})
    if offer_gold_per_turn > 0:
        offer_items.append(
            {"type": "GOLD", "amount": offer_gold_per_turn, "duration": 30}
        )
    for res in offered:
        offer_items.append(
            {"type": "RESOURCE", "name": res, "amount": 1, "duration": 30}
        )
    if offer_favor > 0:
        offer_items.append({"type": "FAVOR", "amount": offer_favor})
    if offer_open_borders:
        offer_items.append({"type": "AGREEMENT", "subtype": "OPEN_BORDERS"})
    if request_gold > 0:
        request_items.append({"type": "GOLD", "amount": request_gold, "duration": 0})
    if request_gold_per_turn > 0:
        request_items.append(
            {"type": "GOLD", "amount": request_gold_per_turn, "duration": 30}
        )
    for res in requested:
        request_items.append(
            {"type": "RESOURCE", "name": res, "amount": 1, "duration": 30}
        )
    if request_favor > 0:
        request_items.append({"type": "FAVOR", "amount": request_favor})
    if request_open_borders:
        request_items.append({"type": "AGREEMENT", "subtype": "OPEN_BORDERS"})
    if joint_war_target > 0:
        # The agreement picker adds one parameterized item. The game handles the other side.
        offer_items.append(
            {"type": "AGREEMENT", "subtype": "JOINT_WAR", "target": joint_war_target}
        )

    if not offer_items and not request_items:
        return "Error: must specify at least one offer or request item"

    if mode == "test":
        return await _logged(
            ctx,
            "test_trade",
            {
                "other_player_id": other_player_id,
                "offer_items": offer_items,
                "request_items": request_items,
            },
            lambda: gs.test_trade(other_player_id, offer_items, request_items),
        )

    return await _logged(
        ctx,
        "propose_trade",
        {
            "other_player_id": other_player_id,
            "offer_items": offer_items,
            "request_items": request_items,
        },
        lambda: gs.propose_trade(other_player_id, offer_items, request_items),
    )


@mcp.tool()
async def propose_peace(ctx: Context, other_player_id: int) -> str:
    """Propose white peace to a civilization you're at war with.

    Args:
        other_player_id: The player ID (from get_diplomacy output)

    Requires being at war and past the 10-turn war cooldown.
    On PENDING check get_pending_trades and get_pending_diplomacy. Do not resend.
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx,
        "propose_peace",
        {"other_player_id": other_player_id},
        lambda: gs.propose_peace(other_player_id),
    )


@mcp.tool()
async def set_policies(ctx: Context, assignments: str) -> str:
    """Set policy cards in government slots.

    Args:
        assignments: Comma-separated slot assignments, e.g.
            "0=POLICY_AGOGE,1=POLICY_URBAN_PLANNING"
            Slots not listed keep their current policy. Use NONE to
            explicitly clear a slot (e.g. "2=NONE"). Use get_policies to
            see available policies and slot indices.

    Wildcard slots can accept any policy type. Military slots accept
    military policies, economic slots accept economic policies, etc.
    """
    gs = _get_game(ctx)

    async def _run():
        parsed: dict[int, str] = {}
        for pair in assignments.split(","):
            pair = pair.strip()
            if pair.count("=") != 1:
                return "Error: invalid assignment. Use get_policies and supply slot=POLICY_TYPE."
            idx_str, policy = pair.split("=", 1)
            idx = int(idx_str.strip())
            if idx in parsed or not policy.strip():
                return "Error: empty policy or duplicate slot. No change submitted."
            parsed[idx] = policy.strip()
        if not parsed:
            return "Error: no valid assignments. Format: '0=POLICY_AGOGE,1=POLICY_URBAN_PLANNING'"
        return await gs.set_policies(parsed)

    return await _logged(ctx, "set_policies", {"assignments": assignments}, _run)


@mcp.tool()
async def respond_to_diplomacy(
    ctx: Context, other_player_id: int, response: str
) -> str:
    """Respond to a pending diplomacy encounter.

    Args:
        other_player_id: The player ID of the other civilization (from get_pending_diplomacy)
        response: "POSITIVE" (friendly), "NEGATIVE" (dismissive), or "EXIT" for a verified Goodbye

    The tool closes a verified, sole Goodbye for the same session. For
    SESSION_CONTINUES, recheck get_pending_diplomacy and the current choices
    before replying. Do not repeat a response to unchanged dialogue.
    Use respond_to_trade only for a confirmed live offer.
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx,
        "respond_to_diplomacy",
        {"other_player_id": other_player_id, "response": response},
        lambda: gs.diplomacy_respond(other_player_id, response),
    )


@mcp.tool()
async def send_diplomatic_action(
    ctx: Context, other_player_id: int, action: str
) -> str:
    """Send a proactive diplomatic action to another civilization.

    Args:
        other_player_id: The player ID (from get_diplomacy output)
        action: One of: DIPLOMATIC_DELEGATION, DECLARE_FRIENDSHIP, DENOUNCE,
                RESIDENT_EMBASSY, OPEN_BORDERS,
                DECLARE_SURPRISE_WAR, DECLARE_FORMAL_WAR, DECLARE_HOLY_WAR,
                DECLARE_LIBERATION_WAR, DECLARE_RECONQUEST_WAR,
                DECLARE_PROTECTORATE_WAR, DECLARE_COLONIAL_WAR,
                DECLARE_TERRITORIAL_WAR

    Delegations cost 25 gold and can be rejected if the civ dislikes you.
    Embassies require Writing tech. Use get_diplomacy to see available actions.
    Surprise war is always available if not allied/friends. Other war types
    (casus belli) require specific civics and conditions.
    On PENDING check get_pending_diplomacy and get_pending_trades. Do not resend.
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx,
        "send_diplomatic_action",
        {"other_player_id": other_player_id, "action": action},
        lambda: gs.send_diplomatic_action(other_player_id, action),
    )


@mcp.tool()
async def form_alliance(
    ctx: Context, other_player_id: int, alliance_type: str = "MILITARY"
) -> str:
    """Form an alliance with another civilization.

    Args:
        other_player_id: The player ID (from get_diplomacy output)
        alliance_type: One of: MILITARY, RESEARCH, CULTURAL, ECONOMIC, RELIGIOUS

    Requires declared friendship and Diplomatic Service civic.
    Use get_trade_options to check alliance eligibility first.
    On PENDING inspect get_pending_trades and get_pending_diplomacy. Do not resend.
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx,
        "form_alliance",
        {"other_player_id": other_player_id, "alliance_type": alliance_type},
        lambda: gs.form_alliance(other_player_id, alliance_type.upper()),
    )


@mcp.tool()
async def city_action(
    ctx: Context,
    city_id: int,
    action: str,
    target_x: Optional[int] = None,
    target_y: Optional[int] = None,
) -> str:
    """Issue a command to a city.

    Args:
        city_id: City ID (from get_cities output)
        action: Currently supported: 'attack' (city ranged attack)
        target_x: Target X coordinate (required for attack)
        target_y: Target Y coordinate (required for attack)

    For attack: city must have walls and not have fired this turn.
    Range is 2 tiles from city center.

    For captured/disloyal city decisions supply the exact pending city_id shown by end_turn.
    - 'keep': Keep the city (works for both captured and loyalty-flipped cities)
    - 'reject': Reject/free a disloyal city (loyalty flip only)
    - 'raze': Raze a captured city (military conquest only)
    - 'liberate_founder': Liberate to original founder
    - 'liberate_previous': Liberate to previous owner
    """
    gs = _get_game(ctx)
    match action:
        case "attack":
            if target_x is None or target_y is None:
                return "Error: attack requires target_x and target_y"
            result = await _logged(
                ctx,
                "city_attack",
                {"city_id": city_id, "x": target_x, "y": target_y},
                lambda: gs.city_attack(city_id, target_x, target_y),
            )
            if "CITY_RANGE_ATTACK|" in result and "Error:" not in result:
                _get_camera(ctx).push(target_x, target_y, "city attack")
            return result
        case "keep" | "reject" | "raze" | "liberate_founder" | "liberate_previous":
            return await _logged(
                ctx,
                "resolve_city_capture",
                {"city_id": city_id, "action": action},
                lambda: gs.resolve_city_capture(city_id, action),
            )
        case _:
            return f"Error: Unknown city action '{action}'. Available: attack, keep, reject, raze, liberate_founder, liberate_previous"


@mcp.tool()
async def unit_action(
    ctx: Context,
    unit_id: int,
    action: str,
    target_x: Optional[int] = None,
    target_y: Optional[int] = None,
    improvement: Optional[str] = None,
) -> str:
    """Issue a command to a unit.

    Args:
        unit_id: The unit's composite ID (from get_units output)
        action: One of: move, attack, fortify, skip, found_city, improve, repair, remove_improvement, remove_feature, build_route, automate, heal, alert, sleep, delete, trade_route, activate, sacrifice_charges, teleport, spread_religion
        target_x: Target X coordinate (required for move/attack/trade_route/teleport)
        target_y: Native tile Y, increasing northward (required for move/attack/trade_route/teleport)
        improvement: Improvement type for builders (required for improve), e.g.
            IMPROVEMENT_FARM, IMPROVEMENT_MINE, IMPROVEMENT_QUARRY,
            IMPROVEMENT_PLANTATION, IMPROVEMENT_CAMP, IMPROVEMENT_PASTURE,
            IMPROVEMENT_FISHING_BOATS, IMPROVEMENT_LUMBER_MILL

    For move/attack: provide target_x and target_y.
    For trade_route: provide target_x and target_y of destination city.
    For teleport: provide target_x and target_y of destination city. Traders only, must be idle (not on active route).
    For improve: provide improvement name. Builder must be on the tile.
    For repair: repairs a pillaged improvement on the builder's current tile. No improvement name needed.
    For remove_improvement: demolishes an intact improvement on the builder's current tile (e.g. to replace a farm with a mine). Costs one charge.
    For activate: activates a Great Person on their matching district.
    For sacrifice_charges: Royal Society builder sacrifice — spends ALL builder charges to boost a district project (2% of cost per charge). Builder must be on the district tile.
    For spread_religion: spreads religion at current tile. Missionaries/Apostles only.
    For build_route: builds road/railroad on current tile. Military Engineers only. No charges used; costs 1 Iron + 1 Coal per railroad tile.
    For fortify/skip/found_city/automate/heal/alert/sleep/delete: no target needed.
    heal = fortify until healed (auto-wake at full HP).
    alert = sleep but auto-wake when enemy enters sight range.
    delete = permanently disband the unit.
    """
    gs = _get_game(ctx)
    params: dict[str, Any] = {"unit_id": unit_id, "action": action}
    if target_x is not None:
        params["target_x"] = target_x
    if target_y is not None:
        params["target_y"] = target_y
    if improvement:
        params["improvement"] = improvement

    async def _run():
        match action.lower():
            case "move":
                if target_x is None or target_y is None:
                    return "Error: move requires target_x and target_y"
                return await gs.move_unit(unit_id, target_x, target_y)
            case "attack":
                if target_x is None or target_y is None:
                    return "Error: attack requires target_x and target_y"
                return await gs.attack_unit(unit_id, target_x, target_y)
            case "fortify":
                return await gs.fortify_unit(unit_id)
            case "skip":
                return await gs.skip_unit(unit_id)
            case "found_city":
                return await gs.found_city(unit_id)
            case "improve":
                if not improvement:
                    return "Error: improve requires improvement name (e.g. IMPROVEMENT_FARM). To repair a pillaged improvement, use action='repair' instead."
                return await gs.improve_tile(unit_id, improvement)
            case "repair":
                return await gs.repair_improvement(unit_id)
            case "remove_improvement":
                return await gs.remove_improvement(unit_id)
            case "remove_feature":
                return await gs.remove_feature(unit_id)
            case "build_route":
                return await gs.build_route(unit_id)
            case "automate":
                return await gs.automate_explore(unit_id)
            case "heal":
                return await gs.heal_unit(unit_id)
            case "alert":
                return await gs.alert_unit(unit_id)
            case "sleep":
                return await gs.sleep_unit(unit_id)
            case "delete":
                return await gs.delete_unit(unit_id)
            case "trade_route":
                if target_x is None or target_y is None:
                    return "Error: trade_route requires target_x and target_y of destination city"
                return await gs.make_trade_route(unit_id, target_x, target_y)
            case "activate":
                return await gs.activate_great_person(unit_id)
            case "sacrifice_charges":
                return await gs.sacrifice_builder_charges(unit_id)
            case "spread_religion":
                return await gs.spread_religion(unit_id)
            case "teleport":
                if target_x is None or target_y is None:
                    return "Error: teleport requires target_x and target_y of the destination city"
                return await gs.teleport_to_city(unit_id, target_x, target_y)
            case _:
                return f"Error: Unknown action '{action}'. Valid: move, attack, fortify, skip, found_city, improve, repair, remove_improvement, remove_feature, build_route, automate, heal, alert, sleep, delete, trade_route, activate, sacrifice_charges, teleport, spread_religion"

    result = await _logged(ctx, "unit_action", params, _run)
    if (
        action.lower() in ("move", "attack", "trade_route", "teleport")
        and not any(
            s in result
            for s in (
                "Error:",
                "_UNCONFIRMED",
                "ORDER_PAUSED",
                "TURN_CHANGED",
                "WAITING_FOR_USER",
            )
        )
        and target_x is not None
        and target_y is not None
    ):
        _get_camera(ctx).push(target_x, target_y, f"{action}→({target_x},{target_y})")
    return result


@mcp.tool()
async def skip_remaining_units(ctx: Context) -> str:
    """Skip all units that still have moves remaining.

    Useful after diplomacy encounters invalidate all standing orders.
    Never use this to recover a turn mismatch or while a report is open.
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx, "skip_remaining_units", {}, lambda: gs.skip_remaining_units()
    )


@mcp.tool()
async def set_city_production(
    ctx: Context,
    city_id: int,
    item_type: str,
    item_name: str,
    target_x: int | None = None,
    target_y: int | None = None,
) -> str:
    """Set what a city should produce.

    Args:
        city_id: City ID (from get_cities output)
        item_type: UNIT (单位), BUILDING (建筑), DISTRICT (区域), or PROJECT (项目)
        item_name: Internal ID (UNIT_WARRIOR, BUILDING_MONUMENT, DISTRICT_CAMPUS)
            or exact Simplified Chinese display name (勇士、纪念碑、学院) in a Chinese game.
        target_x: X coordinate for district/wonder placement (required for districts — use get_district_advisor to find best tile)
        target_y: Y coordinate for district/wonder placement

    Tip: call get_cities first to see your cities and their IDs.
    """
    gs = _get_game(ctx)
    params: dict = {"city_id": city_id, "item_type": item_type, "item_name": item_name}
    if target_x is not None:
        params["target_x"] = target_x
        params["target_y"] = target_y
    return await _logged(
        ctx,
        "set_city_production",
        params,
        lambda: gs.set_city_production(
            city_id, item_type, item_name, target_x, target_y
        ),
    )


@mcp.tool()
async def purchase_item(
    ctx: Context,
    city_id: int,
    item_type: str,
    item_name: str,
    yield_type: str = "YIELD_GOLD",
) -> str:
    """Purchase a unit or building instantly with gold or faith.

    Args:
        city_id: City ID (from get_cities output)
        item_type: UNIT (单位) or BUILDING (建筑)
        item_name: Internal ID (UNIT_WARRIOR, BUILDING_MONUMENT) or exact
            Simplified Chinese display name (勇士、纪念碑) in a Chinese game.
        yield_type: YIELD_GOLD (金币, default) or YIELD_FAITH (信仰值)

    Costs gold/faith immediately. Use get_city_production to see what's available.
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx,
        "purchase_item",
        {
            "city_id": city_id,
            "item_type": item_type,
            "item_name": item_name,
            "yield_type": yield_type,
        },
        lambda: gs.purchase_item(city_id, item_type, item_name, yield_type),
    )


@mcp.tool()
async def set_research(ctx: Context, tech_or_civic: str, category: str = "tech") -> str:
    """Choose a technology or civic to research.

    Args:
        tech_or_civic: Internal ID (TECH_POTTERY, CIVIC_CODE_OF_LAWS) or exact
            Simplified Chinese display name (制陶术、法典) in a Chinese game.
        category: "tech" (科技, default) or "civic" (市政)

    Tip: call get_tech_civics first to see available options.
    """
    gs = _get_game(ctx)

    async def _run():
        kind = category.strip().lower()
        if kind in ("civic", "市政"):
            return await gs.set_civic(tech_or_civic)
        if kind not in ("tech", "科技"):
            raise ValueError("Expected tech (科技) or civic (市政).")
        return await gs.set_research(tech_or_civic)

    return await _logged(
        ctx,
        "set_research",
        {"tech_or_civic": tech_or_civic, "category": category},
        _run,
    )


@mcp.tool(annotations=DESTRUCTIVE)
async def end_turn(
    ctx: Context,
    tactical: str = "",
    strategic: str = "",
    tooling: str = "",
    planning: str = "",
    hypothesis: str = "",
    expected_turn: int | None = None,
) -> str:
    """End the current turn.

    Make sure you've moved all units, set production, and chosen research
    before ending the turn.

    Supply expected_turn from get_game_overview to reject stale submissions.
    All 5 reflection parameters are required for a new request.
    For TURN_RECHECK or TURN_ADVANCED with a pending request, call end_turn()
    without reflections. This only collects the previous result and cannot
    submit a new turn.
    These form the per-turn diary — your persistent memory across sessions:
        tactical: What happened this turn — combat, movements, improvements.
        strategic: Current standing vs rivals — yields, city count, victory path.
        tooling: Tool issues or observations. Write "No issues" if none.
        planning: Concrete actions for the next 5-10 turns.
        hypothesis: Predictions — enemy behavior, resource needs, timelines.

    IMPORTANT: Reflections are recorded BEFORE the AI processes its turn.
    Anything that surfaces after end_turn (diplomacy proposals, AI movements,
    events reported in the turn result) belongs in the NEXT turn's diary.
    TURN_RETURNED means the native turn request was cancelled. Verify the
    same turn and any orders before submitting once more. TURN_PROCESSING
    means the previous request is preserved, so another call resumes waiting.
    TURN_IN_PROGRESS means a concurrent call was refused. Wait for the
    original tool call to return, then check get_game_overview.
    After REQUEST_TIMEOUT or TURN_CHECK_REQUIRED call get_turn_status first.
    TURN_CHANGED means the observed turn numbers differed. Do not resubmit.
    Check get_game_overview and play the new turn if it advanced. Only a
    verified report indicates a popup. For WAITING_FOR_USER|NATURAL_DISASTER
    ask the player to close the visible report and wait for their reply.
    If end_turn is blocked and you call it again after resolving the blocker,
    the diary entry from the first call is kept — do not repeat reflections.
    """
    gs = _get_game(ctx)

    if isinstance(getattr(gs, "_unreported_advance", None), tuple):
        before, after = gs._unreported_advance
        gs._unreported_advance = None
        gs._observed_turn = after
        hint = (
            "上一份结算报告被中断，未提交新回合。请查 get_game_overview、get_notifications 和 get_units。"
            if simplified_chinese()
            else "The previous report was interrupted. No new turn submitted. "
            "Check get_game_overview, get_notifications and get_units."
        )
        return f"Turn {before} -> {after}\nTURN_ADVANCED | {hint}"

    resuming = gs._pending_end_turn is True
    if resuming and type(gs._pending_end_turn_from) is not int:
        return "TURN_UNCONFIRMED | Check get_turn_status. No request submitted."
    reflections = {
        "tactical": tactical,
        "strategic": strategic,
        "tooling": tooling,
        "planning": planning,
        "hypothesis": hypothesis,
    }
    missing = [k for k, v in reflections.items() if not v.strip()]
    if missing and not resuming:
        return (
            f"Empty reflections: {', '.join(missing)}. "
            "Provide non-empty entries for all 5 fields: "
            "tactical, strategic, tooling, planning, hypothesis."
        )

    # Model ID comes from CIV_MCP_AGENT_MODEL env var (set by eval runner)
    env_model = os.environ.get("CIV_MCP_AGENT_MODEL", "")
    if env_model:
        _get_logger(ctx).set_agent_model(env_model)

    # Capture diary state and write BEFORE advancing the turn.
    # This ensures the entry is saved even if the session is interrupted
    # during AI turn processing.
    #
    # A retry may arrive after the game has moved on. In that case it
    # reconciles the outstanding request without writing either turn.
    _diary_turn = gs._pending_end_turn_from if resuming else 0
    _diary_player_id = -1
    _diary_civ_type = None
    _diary_seed = None
    _diary_run_id = _get_logger(ctx).session_id
    _diary_snapshot = None
    if resuming:
        # Even if the agent repeats its notes, polling an outstanding turn
        # must never record events from the AI phase as player decisions.
        if gs._game_identity:
            _diary_civ_type, _diary_seed = gs._game_identity
    else:
        try:
            ov = await gs.get_game_overview()
        except BindingError:
            raise
        except (LuaError, OSError, EOFError, ValueError, IndexError):
            log.warning("Failed to verify the turn before submission", exc_info=True)
            return "TURN_UNCONFIRMED | Check get_game_overview. No end-turn request submitted."
        _diary_player_id = ov.player_id
        _diary_turn = ov.turn
        core = getattr(ov, "core_turn", ov.turn)
        if core is None or type(ov.turn) is not int or ov.turn < 0:
            return "TURN_UNCONFIRMED | Check get_game_overview. No end-turn request submitted."
        previous = getattr(gs, "_observed_turn", None)
        if core != ov.turn or any(
            type(n) is int and n != ov.turn for n in (expected_turn, previous)
        ):
            return (
                f"TURN_CHANGED | expected={expected_turn}, previous={previous}, "
                f"InGame={ov.turn}, GameCore={core}. Check get_game_overview. "
                "No diary update or end-turn request submitted."
            )
        _get_logger(ctx).set_turn(ov.turn)
        _get_spatial(ctx).set_turn(ov.turn)
        try:
            _diary_civ_type, _diary_seed = await gs.get_game_identity()
        except BindingError:
            raise
        except (LuaError, OSError, EOFError, ValueError, IndexError):
            log.warning("Diary: failed to get game identity", exc_info=True)
            return "TURN_UNCONFIRMED | Unable to confirm game identity. Check get_game_overview."

    record_turn = not resuming and _diary_civ_type is not None and _diary_turn > 0
    diary_warning = ""
    if record_turn:
        # The file is authoritative across reconnects, restarts and reloads.
        # Do not duplicate its player/city snapshots on a same-turn retry.
        try:
            path = _diary_path(_diary_civ_type, _diary_seed, _diary_run_id)
            merged_row = _merge_agent_reflections(
                path, _diary_turn, reflections, index=gs.diary_index
            )
            if merged_row:
                gs._diary_written_turn = _diary_turn
                # The local entry was already updated in place.
                if not strict_mode():
                    await _get_logger(ctx)._emitter.emit(
                        EVENT_DIARY_ROW, merged_row, skip_local=True
                    )
            else:
                gs._diary_written_turn = None
        except Exception:
            log.warning("Diary: failed to merge reflections", exc_info=True)
            record_turn = False
            diary_warning = "DIARY_UNCONFIRMED | Could not update the local diary."
    if record_turn and gs._diary_written_turn != _diary_turn:
        try:
            _diary_snapshot = await gs.get_diary_snapshot()
        except BindingError:
            raise
        except Exception:
            log.warning("Diary: failed to capture snapshot", exc_info=True)
        if _diary_snapshot:
            game_id = f"{_diary_civ_type}_{_diary_seed}"
            ts = datetime.now(timezone.utc).isoformat()
            # MCP client metadata (from handshake)
            agent_client = ""
            agent_client_ver = ""
            try:
                ci = ctx.session.client_params.client_info
                agent_client = ci.name or ""
                agent_client_ver = ci.version or ""
            except Exception:
                pass
            try:
                _emitter = _get_logger(ctx)._emitter
                # Write one row per player (emitter routes to sinks)
                for pr in _diary_snapshot.players:
                    row = asdict(pr)
                    row["v"] = 1
                    row["turn"] = _diary_turn
                    row["game"] = game_id
                    row["timestamp"] = ts
                    if pr.pid == _diary_player_id:
                        row["is_agent"] = True
                        # Merge agent extras
                        ag = _diary_snapshot.agent
                        row["diplo_states"] = ag.diplo_states
                        row["suzerainties"] = ag.suzerainties
                        row["envoys_available"] = ag.envoys_available
                        row["envoys_sent"] = ag.envoys_sent
                        row["gp_points"] = ag.gp_points
                        row["governors"] = ag.governors
                        row["trade_routes"] = {
                            "capacity": ag.trade_capacity,
                            "active": ag.trade_active,
                            "domestic": ag.trade_domestic,
                            "international": ag.trade_international,
                        }
                        row["reflections"] = reflections
                        row["agent_client"] = agent_client
                        row["agent_client_ver"] = agent_client_ver
                        row["agent_model"] = env_model
                        # Eval metadata from emitter (only non-empty)
                        for _mk, _mv in _emitter.metadata.items():
                            if _mv:
                                row[_mk] = _mv
                    await _emitter.emit(EVENT_DIARY_ROW, row)
                # Write one row per city
                for cr in _diary_snapshot.cities:
                    row = asdict(cr)
                    row["v"] = 1
                    row["turn"] = _diary_turn
                    row["game"] = game_id
                    await _emitter.emit(EVENT_CITY_ROW, row)
                if gs.diary_index.offset(path, _diary_turn, appended=True) is not None:
                    gs._diary_written_turn = _diary_turn
            except Exception:
                log.warning("Diary: failed to write entry", exc_info=True)
        if gs._diary_written_turn != _diary_turn:
            diary_warning = (
                "DIARY_UNCONFIRMED | 本回合日记写入未确认。请用 get_diary 核对，不要为了补写日记重新结算。"
                if simplified_chinese()
                else "DIARY_UNCONFIRMED | Check get_diary. Do not repeat the turn to write notes."
            )

    # Advance the turn
    # A delayed UI callback can advance the map while the diary is written.
    # The request must not then be applied to the following turn.
    result = await _logged(
        ctx,
        "end_turn",
        {"expected_turn": _diary_turn, "resume": resuming},
        lambda: gs.end_turn(expected_turn=_diary_turn),
    )

    # ---------------------------------------------------------------
    # Auto-recover from AI turn hangs (transparent to agent).
    # end_turn returns "HANG:{turn}:{save}|..." when AI processing is
    # stuck after ~39s of polling with no blockers found.
    # Recovery: restart_and_load the MCP autosave, reconnect, retry
    # up to _MAX_HANG_RETRIES times with escalating waits.
    # Only with CIV_MCP_AUTO_RECOVER set; otherwise the game is left
    # alone and the agent is told how to recover (hang_advice, applied
    # after the game-over recheck below, which keys on the HANG marker).
    # ---------------------------------------------------------------
    _MAX_HANG_RETRIES = 3
    _HANG_EXTRA_WAIT = [0, 15, 30]  # extra seconds before retry per attempt

    hang_advice: str | None = None
    if result.startswith("HANG:") and not auto_recover_enabled():
        hang_advice = _hang_help(
            result, _hang_save_exists(result.split("|", 1)[0].split(":")[2])
        )
    elif result.startswith("HANG:") and not gs._hang_retry_active:
        parts = result.split("|", 1)
        hang_info = parts[
            0
        ]  # "HANG:57:AutoSave_0057" (Linux) or "HANG:57:0_MCP_0057" (Windows)
        _, hang_turn, hang_save = hang_info.split(":")
        hang_turn_int = int(hang_turn)

        # Check save file exists before attempting recovery.
        # MCP saves (0_MCP_*) are in SINGLE_SAVE_DIR; game autosaves
        # (AutoSave_*) are in SAVE_DIR (auto/ subdir).
        save_path = os.path.join(game_launcher.SINGLE_SAVE_DIR, f"{hang_save}.Civ6Save")
        if not os.path.exists(save_path):
            save_path = os.path.join(game_launcher.SAVE_DIR, f"{hang_save}.Civ6Save")
        if not os.path.exists(save_path):
            log.error(
                "HANG RECOVERY: Save file %s not found, cannot auto-recover",
                save_path,
            )
            # Fall through — return the hang message to agent
        else:
            identity_before = gs._game_identity
            gs._hang_retry_active = True
            try:
                for attempt in range(1, _MAX_HANG_RETRIES + 1):
                    extra_wait = _HANG_EXTRA_WAIT[
                        min(attempt - 1, len(_HANG_EXTRA_WAIT) - 1)
                    ]
                    log.warning(
                        "HANG RECOVERY: attempt %d/%d for T%s "
                        "(extra wait: %ds, save: %s)",
                        attempt,
                        _MAX_HANG_RETRIES,
                        hang_turn,
                        extra_wait,
                        hang_save,
                    )

                    # Step 1: Kill + relaunch + OCR load
                    restart_result = await game_launcher.restart_and_load(hang_save)
                    log.info("HANG RECOVERY: restart_and_load: %s", restart_result)

                    # Step 2: Reconnect
                    conn = gs.conn
                    reconnected = False
                    for rc_attempt in range(30):
                        try:
                            await conn.reconnect()
                            if conn.gamecore_index is not None:
                                reconnected = True
                                break
                        except ConnectionError:
                            pass
                        await asyncio.sleep(1)

                    if not reconnected:
                        log.error(
                            "HANG RECOVERY: could not reconnect (attempt %d)",
                            attempt,
                        )
                        continue  # try the whole cycle again

                    # Step 2b: Verify correct game loaded (with retries).
                    # The game may still be on the leader screen after
                    # restart — Lua states exist but game APIs aren't
                    # fully initialized. Retry the check rather than
                    # restarting the entire recovery cycle.
                    if identity_before is not None:
                        identity_ok = False
                        for id_check in range(3):
                            try:
                                actual = await gs.get_game_identity()
                                if actual == identity_before:
                                    identity_ok = True
                                    break
                                log.warning(
                                    "HANG RECOVERY: wrong identity %s vs %s "
                                    "(check %d/3)",
                                    actual,
                                    identity_before,
                                    id_check + 1,
                                )
                            except Exception:
                                log.debug(
                                    "HANG RECOVERY: identity check failed "
                                    "(check %d/3), waiting...",
                                    id_check + 1,
                                )
                            await asyncio.sleep(5)
                        if not identity_ok:
                            log.warning(
                                "HANG RECOVERY: identity check inconclusive "
                                "— proceeding anyway (attempt %d)",
                                attempt,
                            )

                    # Step 3: Reset state flags
                    gs._pending_end_turn = False
                    gs._pending_end_turn_from = None
                    gs._end_turn_blocked = False

                    # Step 4: Extra wait to give AI more processing time
                    if extra_wait > 0:
                        log.info(
                            "HANG RECOVERY: waiting %ds before retry...",
                            extra_wait,
                        )
                        await asyncio.sleep(extra_wait)

                    # Step 5: Retry end_turn
                    log.info(
                        "HANG RECOVERY: retrying end_turn for T%s...",
                        hang_turn,
                    )
                    result = await gs.end_turn()
                    log.info("HANG RECOVERY: retry result: %s", result[:200])

                    if not result.startswith("HANG:"):
                        log.info(
                            "HANG RECOVERY: T%s resolved on attempt %d",
                            hang_turn,
                            attempt,
                        )
                        break  # success — fall through to normal processing
                else:
                    # All retries exhausted
                    earlier = max(1, hang_turn_int - 3)
                    log.error(
                        "HANG RECOVERY: all %d attempts failed for T%s",
                        _MAX_HANG_RETRIES,
                        hang_turn,
                    )
                    return (
                        f"AI turn hung at T{hang_turn} after "
                        f"{_MAX_HANG_RETRIES} automatic restart attempts "
                        f"with escalating waits. The hang may be "
                        f"probabilistic — another attempt could work. "
                        f"Try restart_and_load('{autosave.get_autosave_for_turn(earlier)}') "
                        f"to skip back a few turns."
                    )
            except Exception:
                log.error("HANG RECOVERY: failed", exc_info=True)
                return (
                    f"HANG RECOVERY FAILED at T{hang_turn}: "
                    f"restart_and_load threw an exception. "
                    f"Try restart_and_load('{hang_save}') manually."
                )
            finally:
                gs._hang_retry_active = False

    # Clear stale camera events on successful turn advance
    advance = re.search(r"^Turn (\d+) -> (\d+)\b", result, re.MULTILINE)
    if advance and int(advance[2]) > int(advance[1]):
        _get_camera(ctx).clear()
        gs._end_turn_blocked = False
        # Update logger/spatial turn from result ("Turn X -> Y")
        new_turn = int(advance[2])
        gs._observed_turn = new_turn
        _get_logger(ctx).set_turn(new_turn)
        _get_spatial(ctx).set_turn(new_turn)
        heartbeat.write("playing", turn=new_turn)
        # Map capture — record terrain (first turn) + ownership delta
        if _diary_civ_type and _diary_seed:
            try:
                mc = _get_map_capture(ctx)
                mc.bind_game(_diary_civ_type, _diary_seed)
                await mc.capture(gs.conn, new_turn)
            except Exception:
                log.debug("Map capture failed", exc_info=True)
    elif "Turn paused" in result or "World Congress fires" in result:
        gs._end_turn_blocked = True

    # Log structured game-over entry.
    # Also check on HANG — the game may have ended during AI processing but
    # InGame Lua froze, so end_turn returned HANG instead of GAME OVER.
    # The GameCore fallback in check_game_over can detect this.
    if "HANG:" in result and "GAME OVER" not in result:
        try:
            hang_check = await gs.check_game_over()
            if hang_check is not None:
                gs._last_game_over = hang_check
                vtype = (
                    hang_check.victory_type.replace("VICTORY_", "")
                    .replace("_", " ")
                    .title()
                )
                if hang_check.is_defeat:
                    result = (
                        f"GAME OVER — DEFEAT. {hang_check.winner_leader} "
                        f"of {hang_check.winner_name} won a {vtype} victory. "
                        f"The game has ended. No further actions are possible."
                    )
                else:
                    result = (
                        f"GAME OVER — VICTORY! You won a {vtype} victory! "
                        f"The game has ended."
                    )
        except Exception:
            log.debug("HANG game-over recheck failed", exc_info=True)

    if hang_advice is not None and result.startswith("HANG:"):
        result = hang_advice

    if "GAME OVER" in result:
        heartbeat.write("finished", turn=_diary_turn or 0)
        try:
            gameover = gs._last_game_over
            if gameover is None:
                gameover = await gs.check_game_over()
            if gameover is not None:
                gs._last_game_over = gameover
                vtype = (
                    gameover.victory_type.replace("VICTORY_", "")
                    .replace("_", " ")
                    .title()
                )
                await _get_logger(ctx).log_game_over(
                    is_defeat=gameover.is_defeat,
                    winner_civ=gameover.winner_name,
                    winner_leader=gameover.winner_leader,
                    victory_type=vtype,
                    player_alive=gameover.player_alive,
                )
            else:
                log.error(
                    "GAME OVER detected but no GameOverStatus available "
                    "— outcome will be missing from log"
                )
        except Exception:
            log.warning("Failed to log game-over entry", exc_info=True)

    # Arm the watchdog after first successful end_turn so it starts
    # polling for game-over independently of future tool calls.
    if "GAME OVER" not in result:
        _get_watchdog(ctx).arm()

    gs._unreported_advance = None
    return f"{result}\n{diary_warning}" if diary_warning else result


# ---------------------------------------------------------------------------
# Diary
# ---------------------------------------------------------------------------


@mcp.tool(annotations=READ_ONLY)
async def get_diary(
    ctx: Context,
    last_n: int = 5,
    turn: Optional[int] = None,
    from_turn: Optional[int] = None,
    to_turn: Optional[int] = None,
) -> str:
    """Read diary entries for game memory.

    Args:
        last_n: Number of most recent entries to return (default 5, max 50).
                Used when turn/from_turn/to_turn are not specified.
        turn: Return the single entry for this turn number.
        from_turn: Return entries from this turn onward (inclusive).
        to_turn: Return entries up to this turn (inclusive).

    Verifies the current game. In a bound workspace only the diary of this
    thread's game is accessible, including after restarting the MCP server.

    Call this at the start of a session or after context compaction to
    restore strategic memory from previous turns.
    """
    gs = _get_game(ctx)
    try:
        civ_type, seed = await gs.get_game_identity()
    except Exception:
        return "Could not detect current game. Is the game running?"

    run_id = _get_logger(ctx).session_id
    path = _diary_path(civ_type, seed, run_id)
    if not path.exists():
        return f"No diary entries yet for this game ({civ_type}, seed {seed})."

    entries = gs.diary_index.entries(
        path, last_n=last_n, turn=turn, from_turn=from_turn, to_turn=to_turn
    )

    if not entries:
        return "No diary entries match the query."

    return "\n\n".join(_format_diary_entry(e) for e in entries)


# ---------------------------------------------------------------------------
# Trade routes
# ---------------------------------------------------------------------------


@mcp.tool(annotations=READ_ONLY)
async def get_trade_routes(ctx: Context) -> str:
    """Get trade route capacity, active routes, and trader status.

    Shows how many routes are active vs capacity, and lists all trader
    units with their positions and whether they're idle or on a route.
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx,
        "get_trade_routes",
        {},
        lambda: _narrate(gs.get_trade_routes, nr.narrate_trade_routes),
    )


@mcp.tool(annotations=READ_ONLY)
async def get_trade_destinations(ctx: Context, unit_id: int) -> str:
    """List valid trade route destinations for a trader unit.

    Args:
        unit_id: The trader's composite ID (from get_units output)

    Shows domestic and international destinations. Use unit_action
    with action='trade_route' and target_x/target_y to start a route.
    """
    gs = _get_game(ctx)

    async def _run():
        dests = await gs.get_trade_destinations(unit_id)
        return nr.narrate_trade_destinations(dests)

    return await _logged(ctx, "get_trade_destinations", {"unit_id": unit_id}, _run)


# ---------------------------------------------------------------------------
# District advisor
# ---------------------------------------------------------------------------


@mcp.tool(annotations=READ_ONLY)
async def get_district_advisor(ctx: Context, city_id: int, district_type: str) -> str:
    """Show best tiles to place a district with adjacency bonuses.

    Args:
        city_id: City ID (from get_cities)
        district_type: e.g. DISTRICT_CAMPUS, DISTRICT_HOLY_SITE, DISTRICT_INDUSTRIAL_ZONE

    Returns valid placement tiles ranked by adjacency bonus.
    Use set_city_production with target_x/target_y to build the district.
    """
    gs = _get_game(ctx)

    async def _run():
        result = await gs.get_district_advisor(city_id, district_type)
        if isinstance(result, str):
            return f"Error: {result}"  # propagate specific error reason
        narrated = nr.narrate_district_advisor(result, district_type)
        if gs._advisor_budget_warning:
            warn = gs._advisor_budget_warning
            gs._advisor_budget_warning = None
            return f"!! {warn}\n\n{narrated}"
        return narrated

    return await _logged(
        ctx,
        "get_district_advisor",
        {"city_id": city_id, "district_type": district_type},
        _run,
    )


@mcp.tool(annotations=READ_ONLY)
async def get_wonder_advisor(ctx: Context, city_id: int, wonder_name: str) -> str:
    """Show best tiles to place a wonder with displacement cost analysis.

    Args:
        city_id: City ID (from get_cities output)
        wonder_name: Wonder building type, e.g. BUILDING_CHICHEN_ITZA, BUILDING_ORSZAGHAZ

    Returns valid placement tiles ranked by displacement cost (lowest = best):
    tiles with no improvements or resources are preferred over productive tiles.
    Also shows terrain, feature, river/coastal status, and any resources/improvements
    that would be removed by placing the wonder there.
    Use set_city_production with target_x/target_y to build the wonder.
    """
    gs = _get_game(ctx)

    async def _run():
        placements = await gs.get_wonder_advisor(city_id, wonder_name)
        if isinstance(placements, str):
            return f"Error: {placements}"  # propagate budget/error string
        narrated = nr.narrate_wonder_advisor(placements, wonder_name)
        if gs._advisor_budget_warning:
            warn = gs._advisor_budget_warning
            gs._advisor_budget_warning = None
            return f"!! {warn}\n\n{narrated}"
        return narrated

    return await _logged(
        ctx,
        "get_wonder_advisor",
        {"city_id": city_id, "wonder_name": wonder_name},
        _run,
    )


# ---------------------------------------------------------------------------
# Tile purchase tools
# ---------------------------------------------------------------------------


@mcp.tool(annotations=READ_ONLY)
async def get_purchasable_tiles(ctx: Context, city_id: int) -> str:
    """List tiles a city can purchase with gold.

    Args:
        city_id: City ID (from get_cities)

    Shows cost, terrain, and resources for each purchasable tile.
    Tiles with luxury/strategic resources are listed first.
    """
    gs = _get_game(ctx)

    async def _run():
        tiles = await gs.get_purchasable_tiles(city_id)
        return nr.narrate_purchasable_tiles(tiles)

    return await _logged(ctx, "get_purchasable_tiles", {"city_id": city_id}, _run)


@mcp.tool()
async def purchase_tile(ctx: Context, city_id: int, x: int, y: int) -> str:
    """Buy a tile for a city with gold.

    Args:
        city_id: City ID
        x: Tile X coordinate
        y: Tile Y coordinate

    Use get_purchasable_tiles first to see costs and options.
    """
    gs = _get_game(ctx)
    result = await _logged(
        ctx,
        "purchase_tile",
        {"city_id": city_id, "x": x, "y": y},
        lambda: gs.purchase_tile(city_id, x, y),
    )
    _get_camera(ctx).push(x, y, f"purchase tile ({x},{y})")
    return result


# ---------------------------------------------------------------------------
# Government change
# ---------------------------------------------------------------------------


@mcp.tool()
async def change_government(ctx: Context, government_type: str) -> str:
    """Switch to a different government type.

    Args:
        government_type: e.g. GOVERNMENT_CLASSICAL_REPUBLIC, GOVERNMENT_OLIGARCHY

    Use get_policies to see current government. First switch after
    unlocking a new tier is free (no anarchy).
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx,
        "change_government",
        {"government_type": government_type},
        lambda: gs.change_government(government_type),
    )


# ---------------------------------------------------------------------------
# Great People
# ---------------------------------------------------------------------------


@mcp.tool(annotations=READ_ONLY)
async def get_great_people(ctx: Context) -> str:
    """See available Great People and recruitment progress.

    Shows which Great People are available, their recruitment cost,
    and which civilization (if any) is recruiting them.
    """
    gs = _get_game(ctx)

    async def _run():
        gp = await gs.get_great_people()
        return nr.narrate_great_people(gp)

    return await _logged(ctx, "get_great_people", {}, _run)


@mcp.tool()
async def get_gp_advisor(ctx: Context, unit_index: int) -> str:
    """Show best cities to activate a Great Person, ranked by suitability.

    Args:
        unit_index: The Great Person unit's index (from get_units output).

    Lists all cities with the matching district (e.g., campuses for Great Scientists),
    showing which ones the GP can activate on, distance, city yield, and great work
    slot availability for cultural GPs.
    """
    gs = _get_game(ctx)

    async def _run():
        result = await gs.get_gp_advisor(unit_index)
        if result is None:
            return "Could not get GP advisor info. Is this a Great Person unit?"
        return nr.narrate_gp_advisor(result)

    return await _logged(ctx, "get_gp_advisor", {"unit": unit_index}, _run)


@mcp.tool()
async def recruit_great_person(ctx: Context, individual_id: int) -> str:
    """Recruit a Great Person using accumulated GP points.

    Args:
        individual_id: The individual's ID (from get_great_people output, shown after ability)

    Requires enough Great Person points for that class.
    The GP spawns in your capital. Use get_great_people to check [CAN RECRUIT] status.
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx,
        "recruit_great_person",
        {"id": individual_id},
        lambda: gs.recruit_great_person(individual_id),
    )


@mcp.tool()
async def patronize_great_person(
    ctx: Context, individual_id: int, yield_type: str = "YIELD_GOLD"
) -> str:
    """Buy a Great Person instantly with gold or faith.

    Args:
        individual_id: The individual's ID (from get_great_people output)
        yield_type: YIELD_GOLD (default) or YIELD_FAITH

    Costs shown in get_great_people output under "Patronize:".
    Requires enough gold/faith to cover the cost.
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx,
        "patronize_great_person",
        {"id": individual_id, "yield": yield_type},
        lambda: gs.patronize_great_person(individual_id, yield_type),
    )


@mcp.tool()
async def reject_great_person(ctx: Context, individual_id: int) -> str:
    """Pass on a Great Person (skip to the next one in that class).

    Args:
        individual_id: The individual's ID (from get_great_people output)

    Costs faith. The next Great Person in that class becomes available.
    Use when you don't want the current GP and want to save points for a better one.
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx,
        "reject_great_person",
        {"id": individual_id},
        lambda: gs.reject_great_person(individual_id),
    )


# ---------------------------------------------------------------------------
# World Congress
# ---------------------------------------------------------------------------


@mcp.tool(annotations=READ_ONLY)
async def get_world_congress(ctx: Context) -> str:
    """Read Congress stage, native page, selected counts, costs, targets and last published votes.

    On WorldCrisisPopup read the event, available actions and crisis ticket.
    Check the actual selected count. Unchanged favor cannot verify free votes.
    Never repeat a ballot after a submission attempt or an uncertain reply.
    """
    gs = _get_game(ctx)

    async def _run():
        # Long-lived clients may cache tool names. Keep the same public
        # entry point for a session and its subsequent emergency screen.
        current = await world_crisis.inspect_crisis(gs)
        if not current.startswith("NO_WORLD_CRISIS"):
            return current
        status = await gs.get_world_congress()
        return nr.narrate_world_congress(status, zh=simplified_chinese())

    return await _logged(ctx, "get_world_congress", {}, _run)


@mcp.tool()
async def queue_wc_votes(
    ctx: Context,
    votes: str,
    allow_free_defaults: bool = False,
    proposal_votes: str = "[]",
    confirm_empty_legacy: bool = False,
    open_only: bool = False,
    crisis_ticket: str = "",
    crisis_action: str = "",
) -> str:
    """Select a Congress ballot, register a plan or respond to a separate World Crisis.

    Args:
        votes: JSON array, e.g. '[{"hash":-513644209,"option":1,"target":2,"votes":1}]'.
            Copy the hash and target from get_world_congress. Use 1 for A or 2 for B.
            Player targets use player IDs. Other targets use the displayed zero-based index.
            Votes is a maximum per resolution. One vote is free.
        allow_free_defaults: Explicitly allow one free A vote on the first target
            of each unlisted resolution. Never applies to proposals.
        proposal_votes: JSON array with sender, target, type and signed votes
            for each eligible proposal. Use the displayed type as an integer
            or a quoted native ID. Positive supports, negative opposes.
        open_only: With votes="[]" and no proposals, open a verified introduction
            without selecting anything. The game can advance an ineligible player.
        crisis_ticket: One-use ticket from get_world_congress for WorldCrisisPopup only.
        crisis_action: Use acknowledge for OK, or join/reject for an invitation.
            Requires votes="[]" with no other selections or flags. Cannot cast a vote.
        confirm_empty_legacy: Only after WC_LEGACY_EMPTY and verification of an
            empty native voting page. Requires one explicit free vote per resolution.

    WC_REGISTERED only stores intent. Resume end_turn when ready. WC_VOTING_EXITED
    verifies the page transition. Review results separately. On an uncertain
    submission or an existing selection, stop. Never send a second ballot.
    """
    gs = _get_game(ctx)

    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("Duplicate keys in vote entry")
        return obj

    invalid = "Error: votes and proposal_votes must be JSON arrays with unique keys. No vote submitted."
    try:
        vote_list = json.loads(votes, object_pairs_hook=unique)
        proposals = json.loads(proposal_votes, object_pairs_hook=unique)
    except (ValueError, TypeError, RecursionError):
        return invalid
    if not isinstance(vote_list, list) or not isinstance(proposals, list):
        return invalid

    if crisis_ticket or crisis_action:
        if (
            not crisis_ticket
            or not crisis_action
            or vote_list
            or proposals
            or allow_free_defaults
            or confirm_empty_legacy
            or open_only
        ):
            return "Error: supply crisis_ticket and crisis_action with empty votes and no other choices."
        return await _logged(
            ctx,
            "queue_wc_votes",
            {"crisis_action": crisis_action},
            lambda: world_crisis.respond(gs, crisis_ticket, crisis_action),
        )

    async def _run():
        return await gs.queue_wc_votes(
            vote_list,
            allow_free_defaults=allow_free_defaults,
            proposal_votes=proposals,
            confirm_empty_legacy=confirm_empty_legacy,
            open_only=open_only,
        )

    return await _logged(
        ctx,
        "queue_wc_votes",
        {
            "votes": vote_list,
            "allow_free_defaults": allow_free_defaults,
            "proposal_votes": proposals,
            "confirm_empty_legacy": confirm_empty_legacy,
            "open_only": open_only,
        },
        _run,
    )


# ---------------------------------------------------------------------------
# Victory progress
# ---------------------------------------------------------------------------


@mcp.tool(annotations=READ_ONLY)
async def get_victory_progress(ctx: Context) -> str:
    """Get victory condition progress for all civilizations.

    Shows progress toward Science, Domination, Culture, Religious,
    Diplomatic, and Score victories. Includes space race VP, diplomatic VP,
    tourism vs domestic tourists, religion spread, capital ownership,
    and military strength. Uses the engine's team progress for religious
    victory and reports the official result once the game has ended.
    """
    gs = _get_game(ctx)

    async def _run():
        vp = await gs.get_victory_progress()
        return nr.narrate_victory_progress(vp, zh=simplified_chinese())

    return await _logged(ctx, "get_victory_progress", {}, _run)


# ---------------------------------------------------------------------------
# Religion status
# ---------------------------------------------------------------------------


@mcp.tool(annotations=READ_ONLY)
async def get_religion_spread(ctx: Context) -> str:
    """Get per-city religion breakdown across all visible cities.

    Shows city majorities and followers separately from the engine's team
    progress and final result. The spread count includes our own team.
    """
    gs = _get_game(ctx)

    async def _run():
        rs = await gs.get_religion_status()
        return nr.narrate_religion_status(rs, zh=simplified_chinese())

    return await _logged(ctx, "get_religion_spread", {}, _run)


# ---------------------------------------------------------------------------
# City yield focus
# ---------------------------------------------------------------------------


@mcp.tool()
async def set_city_focus(ctx: Context, city_id: int, focus: str) -> str:
    """Set a city's citizen yield priority.

    Args:
        city_id: City ID
        focus: One of: food, production, gold, science, culture, faith, default
               'default' clears all focus settings.

    Cities automatically assign citizens to tiles. This biases the AI
    toward the chosen yield type when assigning new citizens.
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx,
        "set_city_focus",
        {"city_id": city_id, "focus": focus},
        lambda: gs.set_city_focus(city_id, focus),
    )


# ---------------------------------------------------------------------------
# Utility tools
# ---------------------------------------------------------------------------


@mcp.tool()
async def dismiss_popup(ctx: Context) -> str:
    """Identify open panels and close verified informational popups only.

    Safe to check for a natural wonder or disaster report during a pending turn.
    A verified idle leader overview uses its normal close button.
    Dialogue, trade, voting, and confirmation screens are left to the player.
    If WAITING_FOR_USER is returned, stop and ask the user to inspect the screen.
    """
    gs = _get_game(ctx)
    return await _logged(ctx, "dismiss_popup", {}, gs.dismiss_popup)


@mcp.tool(annotations=DESTRUCTIVE)
async def run_lua(ctx: Context, code: str, context: str = "gamecore") -> str:
    """Run arbitrary Lua code in the game. Advanced escape hatch — prefer built-in tools.

    Args:
        code: Lua code to execute. Use print() for output, end with print("---END---").
        context: "gamecore" (default) for read-only state queries.
                 "ingame" for commands and UI-dependent queries.

    Context differences:
      gamecore: Players[], GameInfo.*, Map.*, Game.* — safe read-only access.
                CANNOT use: UI.*, UnitManager.*, CityManager.*, notifications.
      ingame:   All APIs including UI.*, UnitManager.*, CityManager.*.
                Use for: moving units, setting research, diplomacy actions.

    Always use print() for output (not return).
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx, "run_lua", {"context": context}, lambda: gs.execute_lua(code, context)
    )


# ---------------------------------------------------------------------------
# Save / Load
# ---------------------------------------------------------------------------


@mcp.tool(annotations=READ_ONLY)
async def list_saves(ctx: Context) -> str:
    """List available save files (normal, autosave).

    Returns indexed list of saves. Use load_save(save_index=N) to load one.
    Call this before load_save to see what's available.
    """
    gs = _get_game(ctx)
    return await _logged(ctx, "list_saves", {}, gs.list_saves)


@mcp.tool(annotations=DESTRUCTIVE)
async def load_save(ctx: Context, save_index: int) -> str:
    """Load a save file by index from the most recent list_saves() result.

    Args:
        save_index: Index number from list_saves output (1-based)

    The game will reload entirely. Wait ~10 seconds after calling this,
    then use get_game_overview to verify the loaded state.
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx, "load_save", {"save_index": save_index}, lambda: gs.load_save(save_index)
    )


@mcp.tool(annotations=DESTRUCTIVE)
async def load_game_save(ctx: Context, save_name: str) -> str:
    """Load a save file by name. No need to call list_saves first.

    Args:
        save_name: In bound mode use "0079" for turn 79 or a name from
                   list_saves. Other clients can also load "0_MCP_0079",
                   "AutoSave_0221" or "quicksave". A trailing ".Civ6Save"
                   is accepted.

    Uses Lua in-game and OCR only at a confirmed main menu. This tool
    never force-quits or relaunches an active game on failure. If the
    outcome is uncertain, check get_game_overview before retrying.
    On WAITING_FOR_USER|CONTINUE_GAME, tell the user to click 继续游戏
    on the leader screen. Wait for their reply, then verify the turn.
    普通读档失败时保留当前进程，不自动重启。
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx,
        "load_game_save",
        {"save_name": save_name},
        lambda: gs.load_game_save(save_name),
    )


# ---------------------------------------------------------------------------
# Game Lifecycle (kill / launch / load from menu)
# ---------------------------------------------------------------------------
# These tools do NOT require a FireTuner connection — they manage the game
# process itself. Hardcoded to Civ 6 only (no arbitrary system commands).


@mcp.tool(annotations=DESTRUCTIVE)
async def kill_game(ctx: Context) -> str:
    """Kill the Civ 6 game process and wait for Steam to deregister.

    Only kills Civ 6 processes. Waits ~10 seconds for Steam to deregister
    so the game can be relaunched cleanly.
    """
    return await game_launcher.kill_game()


@mcp.tool(annotations=DESTRUCTIVE)
async def launch_game(ctx: Context) -> str:
    """Launch Civ 6 via Steam.

    Waits for the process and FireTuner port. Reuses a running game and
    never kills it. At the main menu use load_save_from_menu with the
    desired save name. GameCore and InGame appear only after loading.
    """
    return await game_launcher.launch_game()


@mcp.tool(annotations=DESTRUCTIVE)
async def load_save_from_menu(ctx: Context, save_name: str | None = None) -> str:
    """Navigate the main menu to load a save via OCR-guided clicking.

    Args:
        save_name: In bound mode use a turn like "0221" or an exact name
                   from list_saves. Defaults to the latest available autosave.

    Use at the main menu. Supports Windows OCR (including Simplified
    Chinese), macOS Vision and Linux Tesseract. Never restarts the game.

    After loading, wait ~10 seconds then call get_game_overview to verify.
    """
    result = await game_launcher.load_save_from_menu(save_name)
    if strict_mode() and not _load_failed(result):
        _get_game(ctx)._record_save_load(save_name or "latest")
    return result


@mcp.tool(annotations=DESTRUCTIVE)
async def restart_and_load(ctx: Context, save_name: str | None = None) -> str:
    """Full game recovery: kill, relaunch, and load a save.

    Args:
        save_name: In bound mode use a turn like "0221" or an exact name
                   from list_saves. Defaults to the latest available autosave.

    Only use when a forced restart was explicitly requested. Unsaved
    progress will be lost. Do not use as an automatic load fallback.
    1. Kills the game process
    2. Waits for Steam to deregister (~10s)
    3. Relaunches via Steam (~15-30s for process start + main menu)
    4. Navigates menus via OCR to load the save (~30-60s)

    After completion, wait ~10 seconds then call get_game_overview to verify.
    """
    gs = _get_game(ctx)
    identity_before = gs._game_identity

    result = await game_launcher.restart_and_load(save_name)

    if result.startswith(load_screen.WAITING_FOR_USER):
        gs._record_save_load(save_name or "latest")
        return result
    if _load_failed(result):
        return result

    # An explicit restart authorizes one restart, even when the user is
    # loading a different game or the identity takes a few seconds to settle.
    conn = gs.conn
    for _ in range(30):
        try:
            await conn.reconnect()
            if conn.gamecore_index is not None and conn.ingame_index is not None:
                break
        except ConnectionError:
            pass
        await asyncio.sleep(1)
    else:
        return f"FAILED: Could not verify an active game after restarting. {result}"

    gs._record_save_load(save_name or "latest")
    if identity_before is not None:
        try:
            actual = await gs.get_game_identity()
            if actual != identity_before:
                return f"{result} | WARNING: Game identity changed. Verify with get_game_overview before playing."
        except Exception:
            log.debug("Post-load identity check failed", exc_info=True)
    return result


async def _narrate(
    query_fn: Callable[[], Awaitable[Any]], narrate_fn: Callable[..., str]
) -> str:
    """Helper: call a query function then narrate the result."""
    data = await query_fn()
    return narrate_fn(data)


def main():
    """Entry point for the MCP server."""
    import signal

    logging.basicConfig(level=logging.INFO)

    # Remap SIGTERM → SIGINT so asyncio's existing SIGINT handler triggers a
    # graceful shutdown (cancels all tasks → lifespan finally block runs →
    # conn.disconnect() closes the FireTuner TCP connection cleanly).
    # Without this, SIGTERM kills the process immediately, leaving the game
    # with an abrupt TCP RST which can cause it to crash.
    # SIGTERM is not available on Windows, so skip the remap there.
    if hasattr(signal, "SIGTERM"):
        signal.signal(
            signal.SIGTERM, lambda sig, frame: os.kill(os.getpid(), signal.SIGINT)
        )

    if strict_mode() or os.environ.get("CIV_MCP_DISABLE_LUA"):
        mcp._tool_manager.remove_tool("run_lua")

    mcp.run(transport="stdio")
