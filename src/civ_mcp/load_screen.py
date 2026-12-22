"""Recognize the single-player leader screen without clicking it.

FireTuner can accept TCP connections without answering APP/LSQ until the
player dismisses the loading screen. The game logs the completion event
before enabling its Continue Game button. Use only a load by this session.
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

from civ_mcp.binding import SaveScope

WAITING_FOR_USER = (
    "WAITING_FOR_USER|CONTINUE_GAME\n"
    "读档已完成，正在等待玩家确认。请立即告诉用户「请在文明 VI 领袖画面点击一次"
    "“继续游戏”，进入地图后告诉我。」\n"
    "暂停操作，等待用户回复。不要自动点击、反复轮询、重新读档或重启游戏。"
    "用户确认后调用 get_game_overview 核实对局和回合，再继续游戏。"
)

_DONE = "LoadScreen: OnLoadGameViewStateDone"
_REQUEST = "InGame: CIV6_MCP_LOAD|"
_FOUND = "InGame: RESULT|FOUND"


def _lua_log() -> Path:
    relative = (
        Path("Firaxis Games") / "Sid Meier's Civilization VI" / "Logs" / "Lua.log"
    )
    # Sandboxed processes may see a package-specific LOCALAPPDATA while
    # the Steam game writes under the user's regular local profile.
    if local := os.environ.get("LOCALAPPDATA"):
        candidate = Path(local) / relative
        if candidate.is_file():
            return candidate
    return Path.home() / "AppData" / "Local" / relative


def _tail() -> list[str]:
    # The game keeps the log open. On Windows its directory entry can
    # report an old length, so seek relative to the live file handle.
    path = _lua_log()
    try:
        if path.is_symlink() or not path.is_file():
            return []
        with path.open("rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            stream.seek(max(0, size - 512 * 1024))
            return stream.read(512 * 1024).decode("utf-8", "replace").splitlines()
    except OSError:
        return []


def waiting_for_continue(
    scope: SaveScope | None, *, request: str | None = None
) -> bool:
    """Only a matching request followed by one completion is evidence.

    A successful map probe or a subsequent load supersedes older events.
    For older servers, recognize the identity + RESULT|FOUND sequence they
    printed immediately before leaving the original game.
    """
    if not scope or sys.platform != "win32":
        return False
    game = scope.game
    identity = f"InGame: CIV6_BIND|CIVILIZATION_{game.civ.upper()}|{game.game_seed}|{game.map_seed}"
    done = found = False
    for line in reversed(_tail()):
        if line == _DONE:
            if done or found:
                return False
            done = True
        elif line == _FOUND:
            if not done or found:
                return False
            found = True
        elif line.startswith(_REQUEST):
            expected = f"{_REQUEST}{scope.run_id}|"
            return (
                done
                and found
                and (
                    line == expected + request if request else line.startswith(expected)
                )
            )
        elif line.startswith("InGame: CIV6_BIND|"):
            return not request and done and found and line == identity
        elif (
            line.startswith(("InGame: CIV6_BIND_", "LoadScreen:", "MainMenu:"))
            and not done
        ):
            return False
    return False


async def wait_after_request(scope: SaveScope, request: str) -> bool:
    """Watch the log briefly. Never reconnect or repeat a load while it runs."""
    if not _lua_log().is_file():
        return False
    for _ in range(20):
        await asyncio.sleep(1)
        if await asyncio.to_thread(waiting_for_continue, scope, request=request):
            return True
    return False
