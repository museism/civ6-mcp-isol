"""Spectator-mode background services for video recording.

Two asyncio tasks that run alongside the agent and share the GameConnection:

CameraController — hops the in-game camera to key locations as the agent acts.
  Tools push (x, y) events; the controller replays them at 1-second intervals.
  Pauses automatically when a diplomacy screen is active.

PopupWatcher — polls for non-critical popups and auto-dismisses them after 1 second,
  keeping the view uncluttered. Skips while diplomacy screens are showing.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable

from civ_mcp.binding import strict_mode
from civ_mcp.lua.popup import (
    NOTICE_POPUPS,
    POPUP_VISIBILITY,
    PROTECTED_VISIBLE,
    popup_check,
)

if TYPE_CHECKING:
    from civ_mcp.connection import GameConnection

log = logging.getLogger(__name__)

SENTINEL = "---END---"

# How long (seconds) the camera dwells at each location before the next hop.
CAMERA_DWELL = 1.0

# Maximum queued camera events — oldest dropped when full.
CAMERA_QUEUE_MAX = 6

# How often (seconds) the popup watcher polls for visible non-critical popups.
POPUP_POLL_INTERVAL = 0.5

# How long (seconds) a popup must be visible before it is auto-dismissed.
POPUP_DISMISS_DELAY = 1.0

# Keep observation and dismissal on the same exact set of UI controls.
# The natural wonder is handled separately, even during turn settlement.
_NOTICE_VISIBLE = "naturalWonderVisible() or " + " or ".join(
    popup_check(name) for name in NOTICE_POPUPS
)
_POPUP_POLL_LUA = (
    POPUP_VISIBILITY
    + f"""
if {PROTECTED_VISIBLE} then print("CRITICAL")
elseif {_NOTICE_VISIBLE} then print("POPUP")
else print("CLEAR") end
print("{SENTINEL}")
"""
)

# Do not redirect the camera during a cinematic or while a decision is open.
_CAMERA_GUARD = (
    POPUP_VISIBILITY
    + f"""
local active = {PROTECTED_VISIBLE} or {_NOTICE_VISIBLE}
    or UI.GetInterfaceMode() == InterfaceModeTypes.CINEMATIC
"""
)
_DIPLOMACY_CHECK_LUA = (
    _CAMERA_GUARD
    + f"""
print(active and "YES" or "NO")
print("{SENTINEL}")
"""
)


@dataclass
class CameraEvent:
    x: int
    y: int
    label: str = ""


class CameraController:
    """Hops the game camera to locations pushed by tool handlers.

    Call push(x, y) from any tool. The controller dequeues events in the
    background, fires UI.LookAtPlot, and waits CAMERA_DWELL seconds before
    the next hop. Pauses automatically during active diplomacy screens.
    """

    def __init__(
        self, conn: "GameConnection", *, paused: Callable[[], bool] | None = None
    ) -> None:
        self._conn = conn
        self._paused = paused
        self._queue: asyncio.Queue[CameraEvent] = asyncio.Queue(
            maxsize=CAMERA_QUEUE_MAX
        )
        self._task: asyncio.Task | None = None

    def push(self, x: int, y: int, label: str = "") -> None:
        """Push a camera event. Drops the oldest event if the queue is full."""
        event = CameraEvent(x, y, label)
        if self._queue.full():
            try:
                self._queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            self._queue.put_nowait(event)
        except asyncio.QueueFull:
            pass

    def clear(self) -> None:
        """Drain all pending events (call when a turn advances)."""
        while not self._queue.empty():
            try:
                self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break

    def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="camera-controller")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _is_diplomacy_active(self) -> bool:
        if self._paused and self._paused():
            return True
        try:
            lines = await self._conn.execute_write(_DIPLOMACY_CHECK_LUA, timeout=2.0)
            return not any(line.strip() == "NO" for line in lines)
        except Exception:
            return True

    async def _look_at(self, x: int, y: int) -> None:
        if self._paused and self._paused():
            return
        lua = (
            _CAMERA_GUARD + f"local p=not active and Map.GetPlot({x},{y}) "
            f"if p then pcall(function() UI.LookAtPlot(p) end) end "
            f"print('{SENTINEL}')"
        )
        try:
            await self._conn.execute_write(lua, timeout=2.0)
        except Exception:
            pass

    async def _run(self) -> None:
        while True:
            event = await self._queue.get()
            # Hold until diplomacy screen closes.
            while True:
                try:
                    if not await self._is_diplomacy_active():
                        break
                except Exception:
                    break
                await asyncio.sleep(0.5)
            await self._look_at(event.x, event.y)
            await asyncio.sleep(CAMERA_DWELL)


class PopupWatcher:
    """Auto-dismisses non-critical popups after POPUP_DISMISS_DELAY seconds.

    Polls the InGame UI every POPUP_POLL_INTERVAL seconds. Pauses completely
    while diplomacy screens are active (CRITICAL status).
    """

    def __init__(
        self, conn: "GameConnection", *, paused: Callable[[], bool] | None = None
    ) -> None:
        self._conn = conn
        self._paused = paused
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="popup-watcher")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    @staticmethod
    async def _dismiss_crash_dialogs() -> None:
        """Check for and dismiss Win32 crash reporter dialogs."""
        from civ_mcp.game_launcher import dismiss_crash_dialogs

        dismissed = await dismiss_crash_dialogs()
        if dismissed:
            log.warning("PopupWatcher: dismissed crash dialog: %s", dismissed)

    async def _poll(self) -> str:
        """Returns 'POPUP', 'CRITICAL', or 'CLEAR'."""
        if self._paused and self._paused():
            return "CRITICAL"
        try:
            lines = await self._conn.execute_write(_POPUP_POLL_LUA, timeout=2.0)
            for line in lines:
                s = line.strip()
                if s in ("POPUP", "CRITICAL", "CLEAR"):
                    return s
        except Exception:
            log.debug("Popup observation unavailable", exc_info=True)
        # A missing reply is not evidence that a failed dismissal succeeded.
        return "CRITICAL"

    async def _run(self) -> None:
        from civ_mcp.game_lifecycle import dismiss_popup

        first_seen: float | None = None
        waiting_for_clear = False
        # Check for Win32 crash dialogs every N iterations (not every 0.5s)
        _crash_check_interval = 6  # every ~3 seconds
        _iteration = 0

        while True:
            await asyncio.sleep(POPUP_POLL_INTERVAL)
            _iteration += 1
            try:
                status = await self._poll()
                now = asyncio.get_running_loop().time()

                if status == "POPUP" and not waiting_for_clear:
                    if first_seen is None:
                        first_seen = now
                    elif now - first_seen >= POPUP_DISMISS_DELAY:
                        log.debug(
                            "PopupWatcher: dismissing popup after %.1fs",
                            now - first_seen,
                        )
                        waiting_for_clear = True
                        # The player may have opened diplomacy since the last poll.
                        outcome = await dismiss_popup(self._conn, allow_overview=False)
                        waiting_for_clear = (
                            "WAITING_FOR_USER|" in outcome or "unconfirmed" in outcome
                        )
                        first_seen = None
                else:
                    if status == "CLEAR":
                        waiting_for_clear = False
                    first_seen = None

            except Exception:
                first_seen = None

            # Periodically check for Win32 crash reporter dialogs.
            # These are OS-level dialogs outside the game's Lua layer.
            if _iteration % _crash_check_interval == 0 and not strict_mode():
                await self._dismiss_crash_dialogs()
