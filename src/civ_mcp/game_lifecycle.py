"""Game lifecycle — popup dismissal, save/load, raw Lua execution."""

from __future__ import annotations

import asyncio
import logging
import sys
from collections.abc import Mapping
from uuid import uuid4

from civ_mcp import autosave, binding, load_screen
from civ_mcp import lua as lq
from civ_mcp.connection import GameConnection, LuaError
from civ_mcp.diplomacy_overview import diplomacy_overview
from civ_mcp.lua.popup import (
    NOTICE_POPUPS,
    POPUP_VISIBILITY,
    PROTECTED_POPUPS,
    popup_check,
)
from civ_mcp.natural_wonder import handle_natural_disaster, handle_natural_wonder
from civ_mcp.settings import env_flag, prune_old_saves_enabled, simplified_chinese

log = logging.getLogger(__name__)


# Recheck in each target VM too. A follow-up popup or a diplomacy screen
# may have appeared between the read-only preflight and the callback.
_POPUP_GUARD = (
    POPUP_VISIBILITY
    + f'if naturalWonderVisible() then print("NATURAL_WONDER_VISIBLE"); print("{lq.SENTINEL}"); return end\n'
    + "local pending = false\n"
    + "".join(
        f'if {popup_check(name)} then print("PENDING|{name}"); pending = true end\n'
        for name in PROTECTED_POPUPS
    )
    + f"""
if not pending and naturalDisasterVisible() then
    print("NATURAL_DISASTER_VISIBLE|" .. tostring(Game.GetCurrentGameTurn()))
    print("{lq.SENTINEL}")
    return
end
local me = Game.GetLocalPlayer()
if pending or not Players[me] or Players[me]:IsTurnActive() ~= true or UI.HasSentTurnComplete() ~= false then
    print("{lq.SENTINEL}")
    return
end
"""
)


async def dismiss_popup(
    conn: GameConnection,
    *,
    allow_overview: bool = True,
    expected_notice: tuple[int, str] | None = None,
) -> str:
    """Report decisions, then use native handlers for visible notifications.

    During turn recovery restrict all callbacks to the single identified notice.
    Never follow it to another screen, context or turn.
    """
    dismissed = []
    guard = _POPUP_GUARD
    if expected_notice:
        turn, name = expected_notice
        if name not in NOTICE_POPUPS or name == "NaturalDisasterPopup":
            raise ValueError("Expected an ordinary notification")
        guard = (
            f"""
if Game.GetCurrentGameTurn() ~= {lq.lua_int(turn)} then
    print("NOTICE_CHANGED"); print("{lq.SENTINEL}"); return
end
"""
            + guard
        )
    # Phase 1 is read-only. Never force-hide a generic modal, pop the input
    # stack or reset a cinematic camera: those do not release engine locks.
    visibility_query = (
        guard
        + "".join(
            f'if {popup_check(name)} then print("EXCL_VISIBLE|{name}") end\n'
            for name in NOTICE_POPUPS
            if name != "NaturalDisasterPopup"
        )
        + f"""
if UI.GetInterfaceMode() == InterfaceModeTypes.CINEMATIC then print("CINEMATIC") end
print("POPUP_CHECKED")
print("{lq.SENTINEL}")
"""
    )
    try:
        lines = await conn.execute_write(visibility_query)
    except binding.BindingError:
        raise
    except (LuaError, OSError, EOFError, RuntimeError) as exc:
        log.debug("Could not inspect popups: %s", exc)
        return "Popup visibility unconfirmed. No action taken."

    if expected_notice:
        visible = [line for line in lines if line.startswith("EXCL_VISIBLE|")]
        if "POPUP_CHECKED" not in lines or visible != [
            f"EXCL_VISIBLE|{expected_notice[1]}"
        ]:
            return "NOTICE_CHANGED | Verify the active panel."
    if "NATURAL_WONDER_VISIBLE" in lines:
        wonder = await handle_natural_wonder(conn, visible_hint=True)
        return (
            wonder.message
            if wonder
            else "Natural wonder screen changed. Recheck the turn."
        )
    pending = [name for name in PROTECTED_POPUPS if f"PENDING|{name}" in lines]
    if "DiplomacyDealView" in pending:
        return "Trade view active. Check get_pending_trades before replying."
    if "DiplomacyActionView" in pending:
        if allow_overview and set(pending) <= {"DiplomacyActionView", "LeaderScene"}:
            outcome = await diplomacy_overview(conn, close=True)
            if outcome:
                return outcome
        return (
            "Screen left open for review: DiplomacyActionView. "
            "Check get_pending_diplomacy and get_pending_trades. "
            "If only the leader overview is visible, ask the player to close it. Do not resend."
        )
    if pending:
        return "Screen left open for review: " + ", ".join(pending)
    reports = [
        line.split("|", 1)[1]
        for line in lines
        if line.startswith("NATURAL_DISASTER_VISIBLE|")
    ]
    if reports:
        if len(reports) != 1 or not (
            reports[0].isascii() and reports[0].isdigit() and len(reports[0]) <= 10
        ):
            return "Popup visibility unconfirmed. No action taken."
        disaster = await handle_natural_disaster(
            conn, int(reports[0]), visible_hint=True
        )
        return (
            disaster.message
            if disaster
            else "Disaster report changed. Recheck get_game_overview."
        )
    if "POPUP_CHECKED" not in lines:
        return "Popup visibility unconfirmed or turn in progress. No action taken."

    # Phase 2: match only a confirmed visible context. InvitePopup, for
    # example, can stay visible for the entire game and is not a notice.
    def matching_popups(observations: list[str]) -> set[str]:
        return {
            name for name in NOTICE_POPUPS if f"EXCL_VISIBLE|{name}" in observations
        }

    async def visible_popups() -> set[str]:
        try:
            observations = await conn.execute_write(visibility_query)
        except binding.BindingError:
            raise
        except (LuaError, OSError, EOFError, RuntimeError) as exc:
            log.debug("Exclusive popup pre-check failed: %s", exc)
            return set()
        return matching_popups(observations)

    async def close_visible(index: int, name: str) -> None:
        # An index may have been reused since the handshake. Verify it again
        # in the same VM and frame as the close, and never brute-force hide a
        # control or clear its private queue. Close may already have run some
        # cleanup before throwing, so never retry it via a second callback.
        # The standard TechCivic Close() clears the entire queue. TryClose
        # follows the player's Close button and advances only one entry.
        handler = {
            "TechCivicCompletedPopup": "TryClose or Close or OnClose",
            "BoostUnlockedPopup": "OnClose",
            "GreatWorkShowcase": "OnHideScreen",
            "WorldCongressIntro": "OnClose",
        }.get(name, "OnClose or Close")
        # The gallery and timeline also open on explicit player request.
        # Only their original localized discovery titles authorize closing.
        notice = {
            "GreatWorkShowcase": 'Controls.GreatWorkHeader:GetText() == Locale.Lookup("LOC_GREAT_WORKS_NEW_GREAT_WORK")',
            "HistoricMoments": 'Controls.ModalScreenTitle:GetText() == Locale.ToUpper(Locale.Lookup("LOC_HISTORY_NEW_MOMENT", PlayerConfigurations[me]:GetCivilizationDescription()))',
        }.get(name, "true")
        script = (
            guard
            + f"""
if ContextPtr:GetID() == "{name}" and ContextPtr:IsHidden() == false and {notice} then
    local close = {handler}
    if type(close) == "function" then
        local ok, result = pcall(close)
        if ok and result ~= false then print("CLOSE_REQUESTED|{name}") end
    end
end
print("{lq.SENTINEL}")
"""
        )
        try:
            reply = await conn.execute_in_state(index, script, timeout=2.0)
            if f"CLOSE_REQUESTED|{name}" in reply:
                requested.add(name)
        except binding.BindingError:
            raise
        except (LuaError, OSError, EOFError, RuntimeError) as exc:
            log.debug("Could not close %s in state %d: %s", name, index, exc)

    requested: set[str] = set()
    visible = matching_popups(lines)
    missing = set()
    for name in sorted(visible):
        indexes = [i for i, n in conn.lua_states.items() if n == name]
        if len(indexes) == 1:
            await close_visible(indexes[0], name)
        elif not indexes:
            missing.add(name)

    # Phase 3: a truncated state list can omit a popup. Only probe gaps in
    # the list, and bound the work even if the popup disappears mid-scan.
    # A known state with an ineffective callback is never a missing state.
    if missing:
        gaps = [i for i in range(50, 200) if i not in conn.lua_states]
        for index in gaps[:4]:
            missing.intersection_update(await visible_popups())
            if not missing:
                break
            try:
                probe = await conn.execute_in_state(
                    index,
                    'print("EXCL_CONTEXT|" .. ContextPtr:GetID()); '
                    f'print("{lq.SENTINEL}")',
                    timeout=1.0,
                )
            except binding.BindingError:
                raise
            except (LuaError, OSError, EOFError, RuntimeError) as exc:
                log.debug("Could not identify popup state %d: %s", index, exc)
                break
            matches = {n for n in missing if f"EXCL_CONTEXT|{n}" in probe}
            if len(matches) == 1:
                name = matches.pop()
                missing.remove(name)
                await close_visible(index, name)

    # DequeuePopup can take a frame. Require positive confirmation from
    # InGame and leave any queued successor to a fresh visibility check.
    unconfirmed = visible.copy()
    if requested:
        confirm = (
            guard
            + " ".join(
                f'if {popup_check(name)} == false then print("EXCL_HIDDEN|{name}") end'
                for name in sorted(requested)
            )
            + f' print("{lq.SENTINEL}")'
        )
        try:
            for delay in (0.0, 0.12, 0.3, 0.55):
                if delay:
                    await asyncio.sleep(delay)
                observed = await conn.execute_write(confirm)
                for name in sorted(requested.intersection(unconfirmed)):
                    if f"EXCL_HIDDEN|{name}" in observed:
                        dismissed.append(name)
                        unconfirmed.discard(name)
                if not requested.intersection(unconfirmed) or any(
                    line.startswith(("PENDING|", "NATURAL_", "NOTICE_CHANGED"))
                    for line in observed
                ):
                    break
        except binding.BindingError:
            raise
        except (LuaError, OSError, EOFError, RuntimeError) as exc:
            log.debug("Could not verify popup dismissal: %s", exc)

    # Final phase: dismiss Windows-level crash dialogs (Firaxis Crash
    # Reporter, Unhandled Exception).  These are Win32 dialogs that appear
    # on top of the game after EXCEPTION_ACCESS_VIOLATION crashes — the
    # game keeps running but Lua calls return degraded data until dismissed.
    from . import game_launcher

    if not expected_notice and not binding.strict_mode():
        dismissed.extend(await game_launcher.dismiss_crash_dialogs())

    if unconfirmed:
        detail = "Popup closure unconfirmed: " + ", ".join(sorted(unconfirmed))
        return f"Dismissed: {', '.join(dismissed)}. {detail}" if dismissed else detail
    if dismissed:
        return f"Dismissed: {', '.join(dismissed)}"
    if "CINEMATIC" in lines:
        return (
            "Cinematic view active. No matching popup confirmed. Camera left unchanged."
        )
    return "No popups to dismiss."


# ------------------------------------------------------------------
# Save / Load
# ------------------------------------------------------------------


# Saves this server process has asked the game to write: normalised name ->
# time of the first request. Cleanup only treats a 0_MCP_* file as its own
# if it is listed here and has been modified since, so a same-named save
# left by an earlier run that we failed to overwrite is not ours.
_saves_requested: dict[str, float] = {}
_MTIME_SLACK_SECONDS = 2.0  # some filesystems keep coarse timestamps


def _written_by_this_process(path: str) -> bool:
    import os

    name = os.path.splitext(os.path.basename(path))[0]
    requested = _saves_requested.get(os.path.normcase(name))
    if requested is None:
        return False
    try:
        return os.path.getmtime(path) >= requested - _MTIME_SLACK_SECONDS
    except OSError:
        return False


async def save_game(conn: GameConnection, name: str) -> str:
    """Create a named save. Used for MCP per-turn autosaves."""
    import os
    import time

    if (scope := binding.current_scope()) is not None:
        try:
            name = autosave.resolve_bound_save(name, scope, writing=True)
        except ValueError as exc:
            return f"Error: {exc}"
    _saves_requested.setdefault(os.path.normcase(name), time.time())
    lines = await conn.execute_write(
        f"local gf = {{}}; "
        f"gf.Name = {lq.lua_str(name)}; "
        f"gf.Location = SaveLocations.LOCAL_STORAGE; "
        f"gf.Type = SaveTypes.SINGLE_PLAYER; "
        f"gf.IsAutosave = false; "
        f"gf.IsQuicksave = false; "
        f"Network.SaveGame(gf); "
        f"print({lq.lua_str('OK|' + name)}); "
        f'print("{lq.SENTINEL}")'
    )
    if any("OK|" in l for l in lines):
        return f"Saved: {name}"
    return f"Save may have failed: {' '.join(lines)}"


def _prune_autosaves(keep: int) -> int:
    """Rotate within the current game, even when cross-process pruning is on."""
    import glob
    import os
    from pathlib import Path

    from .game_launcher import SINGLE_SAVE_DIR

    scope = binding.current_scope()
    if scope is not None:
        saves = [str(p) for p in autosave.bound_save_paths(scope, autosaves_only=True)]
    else:
        saves = glob.glob(os.path.join(SINGLE_SAVE_DIR, "0_MCP_*.Civ6Save"))
    if not prune_old_saves_enabled():
        saves = [s for s in saves if _written_by_this_process(s)]
    if len(saves) <= keep:
        return 0
    if scope is None:  # bound_save_paths already sorts by modification time
        saves.sort(key=os.path.getmtime, reverse=True)
    deleted = 0
    for old in saves[keep:]:
        try:
            if scope is not None:
                autosave.resolve_bound_save(Path(old).stem, scope)
            os.remove(old)
            deleted += 1
            log.debug("Deleted old MCP autosave: %s", old)
        except (OSError, ValueError) as e:
            log.debug("Failed to delete %s: %s", old, e)
    return deleted


def cleanup_old_autosaves(keep: int = 5) -> None:
    """Keep the newest MCP autosaves, normally only rotating this process's files."""
    _prune_autosaves(keep)


def clear_mcp_autosaves() -> int | None:
    """Clear eligible MCP autosaves on explicit benchmark opt-in only."""
    if not prune_old_saves_enabled():
        return None
    return _prune_autosaves(0)


async def list_saves(conn: GameConnection) -> str:
    """List available saves (normal + autosave).

    Uses filesystem scan (reliable — finds all save types including
    autosaves and quicksaves). Falls back to Lua query if filesystem
    scan finds nothing.
    """
    if (scope := binding.current_scope()) is not None:
        # Keep stable indices even when another save appears between calls.
        # A cached name must pass the ownership check again at load time.
        conn._bound_save_names = ()
        files = autosave.bound_save_paths(scope)[:25]
        conn._bound_save_names = tuple(p.stem for p in files)
        zh = simplified_chinese()
        if not files:
            return "本局尚无可用存档。" if zh else "No verified saves for this game."
        header = (
            "本局存档（按时间从新到旧）" if zh else "Saves for this game (newest first)"
        )
        return "\n".join(
            [header] + [f"  {i}. {p.stem}" for i, p in enumerate(files, 1)]
        )

    result = _list_saves_filesystem()
    if "No saves found" not in result:
        return result

    # Fallback: Lua-based query (may miss autosaves/quicksaves)
    lua_result = await _list_saves_lua(conn)
    if lua_result is not None:
        return lua_result
    return result


async def _list_saves_lua(conn: GameConnection) -> str | None:
    """Try Lua-based save enumeration. Returns None on failure."""
    try:
        await conn.execute_write(
            f"if not ExposedMembers then ExposedMembers = {{}} end; "
            f"ExposedMembers.MCPSaveList = nil; "
            f"ExposedMembers.MCPSaveQueryDone = false; "
            f"local function OnResults(fileList, qid) "
            f"  ExposedMembers.MCPSaveList = fileList; "
            f"  ExposedMembers.MCPSaveQueryDone = true; "
            f"  UI.CloseFileListQuery(qid); "
            f"  LuaEvents.FileListQueryResults.Remove(OnResults); "
            f"end; "
            f"LuaEvents.FileListQueryResults.Add(OnResults); "
            f"local opts = SaveLocationOptions.NORMAL + SaveLocationOptions.AUTOSAVE + SaveLocationOptions.QUICKSAVE + SaveLocationOptions.LOAD_METADATA; "
            f"UI.QuerySaveGameList(SaveLocations.LOCAL_STORAGE, SaveTypes.SINGLE_PLAYER, opts); "
            f'print("QUERY_SENT"); '
            f'print("{lq.SENTINEL}")'
        )

        import asyncio

        for _ in range(20):
            await asyncio.sleep(0.25)
            check_lines = await conn.execute_write(
                f"if ExposedMembers.MCPSaveQueryDone then "
                f"  local fl = ExposedMembers.MCPSaveList; "
                f"  if fl and #fl > 0 then "
                f'    print("COUNT|" .. #fl); '
                f"    for i, s in ipairs(fl) do "
                f'      if i <= 20 then print("SAVE|" .. i .. "|" .. tostring(s.Name)) end '
                f"    end "
                f'  else print("EMPTY") end '
                f'else print("PENDING") end; '
                f'print("{lq.SENTINEL}")'
            )
            if any(l.startswith("COUNT|") or l == "EMPTY" for l in check_lines):
                results = [l for l in check_lines if l.startswith("SAVE|")]
                if not results:
                    return None  # empty — fall through to filesystem
                lines_out = ["Available saves (use load_save with the index number):"]
                for r in results:
                    parts = r.split("|", 2)
                    idx = parts[1]
                    name = parts[2] if len(parts) > 2 else "?"
                    lines_out.append(f"  {idx}. {name}")
                return "\n".join(lines_out)
    except Exception:
        pass
    return None  # timed out or error — fall through to filesystem


def _list_saves_filesystem() -> str:
    """Scan the save directory on disk (always works)."""
    import glob
    import os

    from .game_launcher import SAVE_DIR

    save_base = os.path.dirname(SAVE_DIR)  # .../Saves/Single
    all_saves: list[tuple[float, str]] = []

    # Autosaves
    for f in glob.glob(os.path.join(SAVE_DIR, "*.Civ6Save")):
        all_saves.append((os.path.getmtime(f), os.path.basename(f)))

    # Normal saves (parent directory)
    for f in glob.glob(os.path.join(save_base, "*.Civ6Save")):
        all_saves.append((os.path.getmtime(f), os.path.basename(f)))

    all_saves.sort(reverse=True)  # newest first
    if not all_saves:
        return "No saves found on filesystem."

    lines = ["Available saves (filesystem scan, sorted by date):"]
    for i, (_mtime, name) in enumerate(all_saves[:25], 1):
        lines.append(f"  {i}. {name.replace('.Civ6Save', '')}")
    return "\n".join(lines)


async def load_save(conn: GameConnection, save_index: int) -> str:
    """Load a save by index from the most recent list_saves() query.

    The game will reload — the FireTuner connection stays alive but
    all Lua state is wiped. Wait a few seconds after calling this.
    """
    if (scope := binding.current_scope()) is not None:
        index = lq.lua_int(save_index, "save_index")
        names = getattr(conn, "_bound_save_names", ())
        if not 1 <= index <= len(names) or not names[index - 1].startswith(
            scope.prefix
        ):
            return (
                "Error: 本局没有此存档编号，请先调用 list_saves()。"
                if simplified_chinese()
                else "Error: No such save index for this game. Call list_saves() first."
            )
        return await load_game_save(conn, names[index - 1])

    lines = await conn.execute_write(
        f"if not ExposedMembers or not ExposedMembers.MCPSaveList then "
        f'  print("ERR:NO_SAVE_LIST"); print("{lq.SENTINEL}"); return '
        f"end; "
        f"local fl = ExposedMembers.MCPSaveList; "
        f"local idx = {lq.lua_int(save_index, 'save_index')}; "
        f"if idx < 1 or idx > #fl then "
        f'  print("ERR:INDEX_OUT_OF_RANGE|" .. #fl); print("{lq.SENTINEL}"); return '
        f"end; "
        f"local save = fl[idx]; "
        f'print("LOADING|" .. tostring(save.Name)); '
        f'print("{lq.SENTINEL}"); '
        f"Network.LeaveGame(); "
        f"Network.LoadGame(save, ServerType.SERVER_TYPE_NONE)"
    )
    for line in lines:
        if line.startswith("ERR:NO_SAVE_LIST"):
            return "Error: No save list cached. Call list_saves() first."
        if line.startswith("ERR:INDEX_OUT_OF_RANGE"):
            count = line.split("|")[1] if "|" in line else "?"
            return f"Error: Index {save_index} out of range (1-{count}). Call list_saves() to see available saves."
        if line.startswith("LOADING|"):
            name = line.split("|", 1)[1]
            return f"Loading save: {name}. Game will reload — wait ~10 seconds then call get_game_overview to verify."
    return "Load command sent. Wait for game to reload."


def lua_load_enabled(
    platform: str | None = None, environ: Mapping[str, str] | None = None
) -> bool:
    """Whether load_game_save() may try Network.LoadGame before menu navigation.

    Always true on Windows and macOS. On Linux it is true unless
    CIV_MCP_LINUX_SKIP_LUA_LOAD is set, which restricts loading to the menu.
    """
    platform = sys.platform if platform is None else platform
    return not (
        platform == "linux" and env_flag("CIV_MCP_LINUX_SKIP_LUA_LOAD", environ)
    )


def _load_marker_alive(lines: list[str]) -> bool:
    """True if the Lua state that requested the load is still answering.

    ``lines`` is the read-back of the marker the load callback sets. Seeing
    it again means the game never left the session it was asked to leave.
    """
    return "MARKER|FOUND" in lines


async def _lua_load_left_session(
    conn: GameConnection, polls: int = 12, interval: float = 0.5
) -> bool:
    """After a load request, did the game leave the current session?

    Returns False only if the requesting Lua state kept answering for the
    whole window (LeaveGame/LoadGame did nothing at all). An error, a timeout
    or a fresh Lua state all count as having left. This cannot tell a load in
    progress from a game that dropped to the main menu without loading: both
    simply have no InGame state.
    """
    import asyncio

    for _ in range(polls):
        await asyncio.sleep(interval)
        try:
            lines = await conn.execute_write(
                'print("MARKER|" .. tostring('
                "ExposedMembers and ExposedMembers.MCPLoadResult)); "
                f'print("{lq.SENTINEL}")',
                timeout=2.0,
            )
        except Exception:
            return True
        if not _load_marker_alive(lines):
            return True
    return False


async def _request_lua_load(
    conn: GameConnection, name: str, *, request_id: str | None = None
) -> str | None:
    """Request a named save. A missing reply is not evidence of a failed load."""
    import asyncio

    from .game_launcher import SAVE_EXT

    # The save list has been seen to report names both bare and with the
    # extension, so accept either.
    scope = binding.current_scope()
    marker = ""
    if scope is not None:
        name = autosave.resolve_bound_save(name, scope)
        if request_id:
            marker = f"CIV6_MCP_LOAD|{scope.run_id}|{request_id}"
    bare = lq.lua_str(name)
    with_ext = lq.lua_str(name + SAVE_EXT)
    locations = "SaveLocationOptions.NORMAL + SaveLocationOptions.LOAD_METADATA"
    if scope is None:
        locations += " + SaveLocationOptions.AUTOSAVE + SaveLocationOptions.QUICKSAVE"
    try:
        # The event is shared with other file-list queries. Only collect our
        # own result here. A callback arriving after timeout must never leave
        # the player's current game, even when it found a matching save.
        sent = await conn.execute_write(
            f"""
ExposedMembers = ExposedMembers or {{}}
local request = {{name = {bare}}}
ExposedMembers.MCPLoadRequest = request
local function OnResults(fileList, qid)
    if qid ~= request.id then return end
    LuaEvents.FileListQueryResults.Remove(OnResults)
    UI.CloseFileListQuery(qid)
    for _, s in ipairs(fileList) do
        if s.Name == {bare} or s.Name == {with_ext} then
            request.save = s
            break
        end
    end
    request.done = true
end
LuaEvents.FileListQueryResults.Add(OnResults)
local opts = {locations}
request.id = UI.QuerySaveGameList(SaveLocations.LOCAL_STORAGE, SaveTypes.SINGLE_PLAYER, opts)
if request.id == nil then
    LuaEvents.FileListQueryResults.Remove(OnResults)
else
    print("QUERY_SENT")
end
print("{lq.SENTINEL}")
"""
        )
        if "QUERY_SENT" not in sent:
            return None

        # Consume the matching request once, before LeaveGame invalidates
        # the InGame context. A retried poll cannot load the save twice.
        poll = f"""
local request = ExposedMembers and ExposedMembers.MCPLoadRequest
if not request or request.name ~= {bare} then
    print("RESULT|UNKNOWN")
elseif not request.done then
    print("PENDING")
else
    ExposedMembers.MCPLoadRequest = nil
    if not request.save then
        print("RESULT|NOT_FOUND")
    elseif Network and Network.LeaveGame and Network.LoadGame and ServerType
        and ServerType.SERVER_TYPE_NONE ~= nil then
        ExposedMembers.MCPLoadResult = "FOUND"
        {f"print({lq.lua_str(marker)})" if marker else ""}
        print("RESULT|FOUND")
        print("{lq.SENTINEL}")
        Network.LeaveGame()
        Network.LoadGame(request.save, ServerType.SERVER_TYPE_NONE)
        return
    else
        print("RESULT|UNKNOWN")
    end
end
print("{lq.SENTINEL}")
"""
        for _ in range(20):
            await asyncio.sleep(0.25)
            if scope is not None:
                autosave.resolve_bound_save(name, scope)
            check = await conn.execute_write(poll)
            if "RESULT|FOUND" in check:
                if marker and marker in check:
                    return "FOUND_TRACKED"
                return "FOUND"
            if "RESULT|NOT_FOUND" in check:
                return "NOT_FOUND"
            if "PENDING" not in check:
                return None
    except binding.BindingError:
        raise
    except Exception:
        log.debug("Lua load_game_save failed", exc_info=True)
    return None


async def load_game_save(conn: GameConnection, save_name: str) -> str:
    """Load by name, using OCR only at a confirmed main menu.

    An in-game load can tear down the Lua context before its acknowledgement
    arrives. Never treat a timeout or a cached state index as permission to
    navigate the UI or restart the game.
    """
    import os

    from . import game_launcher

    zh = simplified_chinese()
    if (scope := binding.current_scope()) is not None:
        try:
            save_name = autosave.resolve_bound_save(save_name, scope)
        except ValueError as exc:
            if zh:
                return "Error: 未找到可验证的本局存档，请调用 list_saves() 核对。"
            return f"Error: {exc} Check list_saves()."
    else:
        save_name = game_launcher.bare_save_name(save_name)
    if error := game_launcher.save_name_error(save_name):
        return "Error: 存档名无效，请提供存档名称而非路径。" if zh else error

    menu_call = f"load_save_from_menu({lq.lua_str(save_name)})"
    unknown = (
        f"Error: 无法确认「{save_name}」的加载状态，未重启游戏。请稍候调用 "
        f"get_game_overview() 核对进度。若已在主菜单，可调用 {menu_call}。"
        if zh
        else f"Error: Could not confirm the load of '{save_name}'. Nothing was restarted. "
        f"Wait briefly and check get_game_overview(). If at the main menu, use {menu_call}."
    )

    if conn.gamecore_index is None or conn.ingame_index is None:
        # No states can also mean a lost connection or a loading screen.
        # Refresh stale indices and require a positive front-end signal.
        try:
            await conn.reconnect()
        except Exception:
            log.debug("Could not refresh game states before loading", exc_info=True)
            return unknown

    in_game = conn.gamecore_index is not None and conn.ingame_index is not None
    at_menu = (
        conn.gamecore_index is None
        and conn.ingame_index is None
        and not {"MainMenu", "FrontEnd"}.isdisjoint(conn.lua_states.values())
    )
    if not (in_game or at_menu):
        return unknown
    if in_game and lua_load_enabled():
        request_id = uuid4().hex if scope and sys.platform == "win32" else None
        status = await _request_lua_load(conn, save_name, request_id=request_id)
        if status in {"FOUND", "FOUND_TRACKED"}:
            if scope and request_id and status == "FOUND_TRACKED":
                if await load_screen.wait_after_request(scope, request_id):
                    return load_screen.WAITING_FOR_USER
                return (
                    f"正在加载「{save_name}」。稍后调用 get_game_overview。若仍未进入地图，"
                    "请提醒用户查看领袖画面，出现“继续游戏”时手动点击一次。"
                    "不要重复读档、重启或持续轮询。"
                )
            if sys.platform != "linux":
                return (
                    f"正在加载「{save_name}」。请等待约 10 秒，再调用 get_game_overview() 核对进度。"
                    if zh
                    else f"Loading save: {save_name}. Game will reload — "
                    "wait ~10 seconds then call get_game_overview to verify."
                )
            if await _lua_load_left_session(conn):
                return (
                    f"已请求加载「{save_name}」，请等待约 10 秒后调用 get_game_overview() "
                    f"核对进度。若已回到主菜单，可调用 {menu_call}。"
                    if zh
                    else f"Load requested for save: {save_name}. Wait ~10 seconds then "
                    f"call get_game_overview to verify. If at the main menu, call {menu_call}."
                )
            # Linux: the same Lua context kept answering after a reported load.
            return unknown
        if status != "NOT_FOUND":
            return unknown

    filename = save_name + game_launcher.SAVE_EXT
    if not any(
        os.path.isfile(os.path.join(folder, filename))
        for folder in (game_launcher.SINGLE_SAVE_DIR, game_launcher.SAVE_DIR)
    ):
        return (
            f"Error: 未找到存档「{save_name}」。请调用 list_saves() 核对名称。"
            if zh
            else f"Error: Save '{save_name}' not found. Check the name with list_saves()."
        )
    if at_menu:
        return await game_launcher.load_save_from_menu(save_name)

    return (
        f"Error: 磁盘上有「{save_name}」，但当前对局无法直接加载，未重启游戏。"
        f"请先保存进度，返回主菜单后调用 {menu_call}。"
        if zh
        else f"Error: Save '{save_name}' exists on disk but could not be loaded in-game. "
        f"Nothing was restarted. Save your progress, return to the main menu and use {menu_call}."
    )


async def execute_lua(
    conn: GameConnection, code: str, context: str = "gamecore"
) -> str:
    """Escape hatch: run arbitrary Lua code."""
    if context == "ingame":
        lines = await conn.execute_write(code)
    elif context.isdigit():
        lines = await conn.execute_in_state(int(context), code)
    else:
        lines = await conn.execute_read(code)
    return "\n".join(lines) if lines else "(no output)"
