"""MCP server for Civilization VI — lets LLM agents read game state and play.

Uses MCPServer (MCP Python SDK 2) with the lifespan pattern to maintain a persistent TCP connection
to the running game via FireTuner protocol.
"""

import asyncio
import json
import logging
import os
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext
from dataclasses import dataclass, replace

import uvicorn
from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.server.mcpserver import Context, MCPServer
from mcp.types import CallToolResult, TextContent, ToolAnnotations

from civ_mcp import autosave, game_launcher, heartbeat, load_screen
from civ_mcp import lua as lq
from civ_mcp.binding import (
    BindingError,
    BindingStore,
    SaveScope,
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
from civ_mcp.game_over_watchdog import GameOverWatchdog
from civ_mcp.game_state import GameState
from civ_mcp.logger import GameLogger
from civ_mcp.map_capture import MapCapture
from civ_mcp.orders import (
    PLAYER_ORDERS,
    OrderPaused,
    PanelBeforeOrder,
    authorize_order,
    pin_order,
)
from civ_mcp.settings import (
    auto_recover_enabled,
    env_flag,
    simplified_chinese,
)
from civ_mcp.spatial import SpatialTracker
from civ_mcp.spectator import CameraController, PopupWatcher
from civ_mcp.telemetry import (
    AlertSink,
    CloudSink,
    LocalSink,
    TelemetryEmitter,
)
from civ_mcp.thread_identity import ThreadIdentity
from civ_mcp.tools import runtime
from civ_mcp.tools.cities import (
    city_action,
    get_cities,
    get_city_production,
    get_district_advisor,
    get_purchasable_tiles,
    get_wonder_advisor,
    purchase_item,
    purchase_tile,
    set_city_focus,
    set_city_production,
)
from civ_mcp.tools.congress import get_world_congress, queue_wc_votes
from civ_mcp.tools.diplomacy import (
    _preview_interruption,
    form_alliance,
    get_city_states,
    get_diplomacy,
    get_pending_diplomacy,
    get_pending_trades,
    get_trade_options,
    propose_peace,
    propose_trade,
    respond_to_diplomacy,
    respond_to_trade,
    send_diplomatic_action,
    send_envoy,
)
from civ_mcp.tools.empire import (
    choose_pantheon,
    found_religion,
    get_empire_resources,
    get_gp_advisor,
    get_great_people,
    get_pantheon_beliefs,
    get_religion_beliefs,
    get_religion_spread,
    get_trade_destinations,
    get_trade_routes,
    get_victory_progress,
    patronize_great_person,
    recruit_great_person,
    reject_great_person,
)
from civ_mcp.tools.government import (
    appoint_governor,
    assign_governor,
    change_government,
    choose_dedication,
    get_dedications,
    get_governors,
    get_policies,
    get_tech_civics,
    promote_governor,
    set_policies,
    set_research,
)
from civ_mcp.tools.lifecycle import (
    kill_game,
    launch_game,
    list_saves,
    load_game_save,
    load_save,
    load_save_from_menu,
    restart_and_load,
    run_lua,
)
from civ_mcp.tools.map import (
    get_builder_tasks,
    get_global_settle_advisor,
    get_map_area,
    get_pathing_estimate,
    get_settle_advisor,
    get_strategic_map,
)
from civ_mcp.tools.settlement import end_turn
from civ_mcp.tools.turn import (
    dismiss_popup,
    get_diary,
    get_game_overview,
    get_notifications,
    get_turn_status,
    recover_turn,
)
from civ_mcp.tools.units import (
    get_spies,
    get_unit_promotions,
    get_units,
    promote_unit,
    skip_remaining_units,
    spy_action,
    unit_action,
    upgrade_unit,
)
from civ_mcp.version import VERSION, describe_source, source_id
from civ_mcp.web_api import (
    DISABLE_WEB_ENV,
    ENABLE_WEB_ENV,
    create_app,
    web_api_settings,
)

# Compatibility aliases for integrations using the original server module.
_logged = runtime._logged
_load_failed = runtime._load_failed
_hang_help = runtime._hang_help

log = logging.getLogger(__name__)
_START_SOURCE = source_id()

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
            metadata = json.loads(eval_metadata)
            if isinstance(metadata, dict) and isinstance(
                metadata.get("scenario_id"), str
            ):
                eval_scenario = metadata["scenario_id"]
        except (ValueError, RecursionError):
            log.debug("Ignoring invalid optional evaluation metadata")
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
        and arguments.get("action") in ("attack", "district_attack")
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
        if (
            mutating
            and not ending
            and name not in _GAME_TRANSITIONS
            and name != "launch_game"
            and isinstance(
                getattr(authorized.lifespan_context.game, "_last_game_over", None),
                lq.GameOverStatus,
            )
        ):
            raise OrderPaused(
                "GAME OVER | No further game orders. Check get_game_overview for the outcome."
            )
        if not is_order:
            return await call_next(authorized)
        try:
            if (
                name == "unit_action"
                and isinstance(arguments, dict)
                and arguments.get("action") == "choose_artifact"
            ):
                window = await authorize_order(
                    authorized.lifespan_context.game, choosing_artifact=True
                )
            else:
                window = await authorize_order(authorized.lifespan_context.game)
        except PanelBeforeOrder as exc:
            preview = await _preview_interruption(authorized.lifespan_context.game, exc)
            if not preview:
                raise
            # The gameplay command was refused. Surface a real decision as a
            # normal result, keeping the refusal and all original panel details.
            message = f"DIPLOMACY_REVIEW | {exc}\n{preview}"
            return CallToolResult(
                content=[TextContent(type="text", text=message)],
                structured_content={"result": message},
            )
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
    """Check binding and compare startup and current source without accessing FireTuner."""
    build = describe_source(_START_SOURCE, source_id())
    scope = ctx.request_context.lifespan_context.scope
    if not scope:
        return (
            "此会话尚未绑定。进入新对局的地图后，首次调用 get_game_overview 将永久绑定本局。支持 recover_turn 和议会原生投票页核验。\n"
            + build
        )
    return (
        f"本会话已绑定 {scope.game.civ}，游戏种子 {scope.game_seed}，"
        f"地图种子 {scope.map_seed}。本局存档前缀为 {scope.prefix}。支持 recover_turn 和议会原生投票页核验。\n"
        + build
    )


if strict_mode():
    mcp.add_tool(get_session_binding, annotations=READ_ONLY)


# Deliberately preserve the public tool names and their registration order.
# Existing Codex threads can cache this list across server restarts.
mcp.add_tool(get_turn_status, annotations=READ_ONLY)
mcp.add_tool(recover_turn)
mcp.add_tool(get_game_overview, annotations=READ_ONLY)
mcp.add_tool(get_units, annotations=READ_ONLY)
mcp.add_tool(get_spies, annotations=READ_ONLY)
mcp.add_tool(spy_action)
mcp.add_tool(get_cities, annotations=READ_ONLY)
mcp.add_tool(get_city_production, annotations=READ_ONLY)
mcp.add_tool(get_map_area, annotations=READ_ONLY)
mcp.add_tool(get_settle_advisor, annotations=READ_ONLY)
mcp.add_tool(get_pathing_estimate, annotations=READ_ONLY)
mcp.add_tool(get_global_settle_advisor, annotations=READ_ONLY)
mcp.add_tool(get_builder_tasks, annotations=READ_ONLY)
mcp.add_tool(get_empire_resources, annotations=READ_ONLY)
mcp.add_tool(get_strategic_map, annotations=READ_ONLY)
mcp.add_tool(get_diplomacy, annotations=READ_ONLY)
mcp.add_tool(get_tech_civics, annotations=READ_ONLY)
mcp.add_tool(get_pending_trades, annotations=READ_ONLY)
mcp.add_tool(get_policies, annotations=READ_ONLY)
mcp.add_tool(get_notifications, annotations=READ_ONLY)
mcp.add_tool(get_pending_diplomacy, annotations=READ_ONLY)
mcp.add_tool(get_governors, annotations=READ_ONLY)
mcp.add_tool(appoint_governor)
mcp.add_tool(assign_governor)
mcp.add_tool(promote_governor)
mcp.add_tool(get_unit_promotions, annotations=READ_ONLY)
mcp.add_tool(promote_unit)
mcp.add_tool(get_city_states, annotations=READ_ONLY)
mcp.add_tool(send_envoy)
mcp.add_tool(get_pantheon_beliefs, annotations=READ_ONLY)
mcp.add_tool(choose_pantheon)
mcp.add_tool(get_religion_beliefs)
mcp.add_tool(found_religion)
mcp.add_tool(upgrade_unit)
mcp.add_tool(get_dedications)
mcp.add_tool(choose_dedication)
mcp.add_tool(get_trade_options, annotations=READ_ONLY)
mcp.add_tool(respond_to_trade)
mcp.add_tool(propose_trade)
mcp.add_tool(propose_peace)
mcp.add_tool(set_policies)
mcp.add_tool(respond_to_diplomacy)
mcp.add_tool(send_diplomatic_action)
mcp.add_tool(form_alliance)
mcp.add_tool(city_action)
mcp.add_tool(unit_action)
mcp.add_tool(skip_remaining_units)
mcp.add_tool(set_city_production)
mcp.add_tool(purchase_item)
mcp.add_tool(set_research)
mcp.add_tool(end_turn, annotations=DESTRUCTIVE)
mcp.add_tool(get_diary, annotations=READ_ONLY)
mcp.add_tool(get_trade_routes, annotations=READ_ONLY)
mcp.add_tool(get_trade_destinations, annotations=READ_ONLY)
mcp.add_tool(get_district_advisor, annotations=READ_ONLY)
mcp.add_tool(get_wonder_advisor, annotations=READ_ONLY)
mcp.add_tool(get_purchasable_tiles, annotations=READ_ONLY)
mcp.add_tool(purchase_tile)
mcp.add_tool(change_government)
mcp.add_tool(get_great_people, annotations=READ_ONLY)
mcp.add_tool(get_gp_advisor)
mcp.add_tool(recruit_great_person)
mcp.add_tool(patronize_great_person)
mcp.add_tool(reject_great_person)
mcp.add_tool(get_world_congress, annotations=READ_ONLY)
mcp.add_tool(queue_wc_votes)
mcp.add_tool(get_victory_progress, annotations=READ_ONLY)
mcp.add_tool(get_religion_spread, annotations=READ_ONLY)
mcp.add_tool(set_city_focus)
mcp.add_tool(dismiss_popup)
mcp.add_tool(run_lua, annotations=DESTRUCTIVE)
mcp.add_tool(list_saves, annotations=READ_ONLY)
mcp.add_tool(load_save, annotations=DESTRUCTIVE)
mcp.add_tool(load_game_save, annotations=DESTRUCTIVE)
mcp.add_tool(kill_game, annotations=DESTRUCTIVE)
mcp.add_tool(launch_game, annotations=DESTRUCTIVE)
mcp.add_tool(load_save_from_menu, annotations=DESTRUCTIVE)
mcp.add_tool(restart_and_load, annotations=DESTRUCTIVE)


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
