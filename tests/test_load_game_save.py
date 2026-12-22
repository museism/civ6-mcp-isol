"""load_game_save: save-name matching and the Lua-vs-menu routing.

No game is involved: the connection is a scripted fake and the launcher's
kill/relaunch/menu entry points are replaced with recorders.
"""

import ast
import asyncio
from pathlib import Path

import pytest

from civ_mcp import game_launcher, game_lifecycle
from civ_mcp.game_launcher import bare_save_name

REPO = Path(__file__).resolve().parents[1]
PIN = "CIV_MCP_LINUX_SKIP_LUA_LOAD"


class FakeConn:
    """Answers load_game_save's Lua calls from a script.

    ``query`` is the reply to the save-list poll ("FOUND", "NOT_FOUND" or
    "PENDING"); ``marker`` scripts the read-backs made after a FOUND on
    Linux — a list of replies, where an Exception instance is raised.
    """

    def __init__(self, query="FOUND", marker=(), in_game=True, raises=None):
        self.gamecore_index = 1 if in_game else None
        self.ingame_index = 2 if in_game else None
        self.lua_states = (
            {1: "GameCore_Tuner", 2: "InGame"} if in_game else {4: "MainMenu"}
        )
        self.query = query
        self.marker = list(marker)
        self.raises = raises
        self.sent: list[str] = []
        self.refreshes = 0

    async def reconnect(self):
        self.refreshes += 1

    async def execute_write(self, lua, timeout=5.0):
        if self.raises is not None:
            raise self.raises
        self.sent.append(lua)
        if "QuerySaveGameList" in lua:
            return ["QUERY_SENT"]
        if "MARKER|" in lua:
            reply = self.marker.pop(0) if self.marker else "MARKER|FOUND"
            if isinstance(reply, Exception):
                raise reply
            return [reply] if reply else []
        return ["PENDING"] if self.query == "PENDING" else [f"RESULT|{self.query}"]


@pytest.fixture
def env(monkeypatch, tmp_path):
    """Temp save dirs, instant sleeps, and recorded launcher calls."""
    auto = tmp_path / "auto"
    auto.mkdir()
    monkeypatch.setattr(game_launcher, "SAVE_DIR", str(auto))
    monkeypatch.setattr(game_launcher, "SINGLE_SAVE_DIR", str(tmp_path))
    monkeypatch.delenv(PIN, raising=False)
    monkeypatch.delenv("CIV_MCP_LANGUAGE", raising=False)

    async def no_sleep(_):
        return None

    monkeypatch.setattr(asyncio, "sleep", no_sleep)

    calls: list[tuple[str, str]] = []

    async def fake_menu(name=None):
        calls.append(("load_save_from_menu", name))
        return "menu-load"

    async def unexpected_restart(*args, **kwargs):
        pytest.fail("Ordinary loading must never kill or restart the game")

    monkeypatch.setattr(game_launcher, "load_save_from_menu", fake_menu)
    monkeypatch.setattr(game_launcher, "restart_and_load", unexpected_restart)
    monkeypatch.setattr(game_launcher, "kill_game", unexpected_restart)

    class Env:
        def platform(self, name):
            monkeypatch.setattr("sys.platform", name)

        def pin(self):
            monkeypatch.setenv(PIN, "1")

        def save(self, name, autosave=False):
            (auto if autosave else tmp_path).joinpath(f"{name}.Civ6Save").touch()

    e = Env()
    e.calls = calls
    return e


def load(conn, name):
    return asyncio.run(game_lifecycle.load_game_save(conn, name))


class TestBareSaveName:
    @pytest.mark.parametrize(
        "given,expected",
        [
            ("AutoSave_0002", "AutoSave_0002"),
            ("AutoSave_0002.Civ6Save", "AutoSave_0002"),
            ("AutoSave_0002.civ6save", "AutoSave_0002"),
            ("AutoSave_0002.CIV6SAVE", "AutoSave_0002"),
            ("my.save", "my.save"),
            ("a.Civ6Save.Civ6Save", "a.Civ6Save"),
            ("Zoë 存档.Civ6Save", "Zoë 存档"),
            ("", ""),
        ],
    )
    def test_strips_one_trailing_extension(self, given, expected):
        assert bare_save_name(given) == expected


class TestNameMatching:
    @pytest.mark.parametrize("platform", ["win32", "darwin", "linux"])
    @pytest.mark.parametrize("given", ["AutoSave_0002", "AutoSave_0002.Civ6Save"])
    def test_lua_accepts_the_name_with_or_without_extension(self, env, platform, given):
        env.platform(platform)
        conn = FakeConn(query="FOUND", marker=["MARKER|nil"])
        load(conn, given)
        assert (
            'if s.Name == "AutoSave_0002" or s.Name == "AutoSave_0002.Civ6Save" then'
            in conn.sent[0]
        )

    @pytest.mark.parametrize("given", ["0_MCP_0007", "0_MCP_0007.Civ6Save"])
    def test_save_on_disk_does_not_authorize_in_game_restart(self, env, given):
        env.platform("win32")
        env.save("0_MCP_0007")
        result = load(FakeConn(query="NOT_FOUND"), given)
        assert result.startswith("Error: Save '0_MCP_0007' exists on disk")
        assert 'load_save_from_menu("0_MCP_0007")' in result
        assert env.calls == []

    def test_autosave_directory_is_checked(self, env):
        env.platform("win32")
        env.save("AutoSave_0002", autosave=True)
        load(FakeConn(query="NOT_FOUND", in_game=False), "AutoSave_0002.Civ6Save")
        assert env.calls == [("load_save_from_menu", "AutoSave_0002")]

    def test_missing_save_is_an_error(self, env):
        env.platform("win32")
        result = load(FakeConn(query="NOT_FOUND"), "nope.Civ6Save")
        assert result.startswith("Error: Save 'nope' not found")
        assert env.calls == []

    def test_menu_loader_strips_the_extension(self, monkeypatch, tmp_path):
        auto = tmp_path / "auto"
        auto.mkdir()
        (auto / "AutoSave_0002.Civ6Save").touch()
        monkeypatch.setattr(game_launcher, "SAVE_DIR", str(auto))
        monkeypatch.setattr(game_launcher, "SINGLE_SAVE_DIR", str(tmp_path))
        seen = []
        monkeypatch.setattr(
            game_launcher,
            "_navigate_to_save_sync",
            lambda name, tab: seen.append((name, tab)) or "navigated",
        )
        result = asyncio.run(
            game_launcher.load_save_from_menu("AutoSave_0002.Civ6Save")
        )
        assert result == "navigated"
        assert seen == [("AutoSave_0002", "Autosaves")]


class TestWindowsAndMac:
    @pytest.mark.parametrize("platform", ["win32", "darwin"])
    def test_found_returns_immediately_without_probing(self, env, platform):
        env.platform(platform)
        env.pin()  # the Linux pin must not affect other platforms
        conn = FakeConn(query="FOUND")
        result = load(conn, "0_MCP_0079")
        assert result == (
            "Loading save: 0_MCP_0079. Game will reload — "
            "wait ~10 seconds then call get_game_overview to verify."
        )
        assert len(conn.sent) == 2  # query + one poll, no marker read-back
        assert env.calls == []

    def test_main_menu_goes_to_menu_navigation(self, env):
        env.platform("win32")
        env.save("0A_SCENARIO")
        conn = FakeConn(in_game=False, raises=ConnectionError("no InGame state"))
        assert load(conn, "0A_SCENARIO") == "menu-load"
        assert conn.refreshes == 1
        assert conn.sent == []
        assert env.calls == [("load_save_from_menu", "0A_SCENARIO")]


class TestConservativeFallback:
    @pytest.mark.parametrize("platform", ["win32", "darwin"])
    @pytest.mark.parametrize(
        "error", [None, TimeoutError(), ConnectionError(), RuntimeError()]
    )
    def test_unknown_result_never_starts_ocr_or_restarts(
        self, env, monkeypatch, platform, error
    ):
        env.platform(platform)
        env.save("北京")
        monkeypatch.setenv("CIV_MCP_AUTO_RECOVER", "1")
        result = load(FakeConn(query="PENDING", raises=error), "北京")
        assert result.startswith("Error:")
        assert "get_game_overview" in result and "Nothing was restarted" in result
        assert env.calls == []

    def test_disconnect_during_poll_does_not_click_through_loading_screen(self, env):
        class LostReply(FakeConn):
            async def execute_write(self, lua, timeout=5.0):
                if self.sent:
                    self.gamecore_index = self.ingame_index = None
                    self.lua_states = {0: "FrontEnd"}
                    raise ConnectionError("load in progress")
                return await super().execute_write(lua, timeout)

        env.save("北京")
        assert "Could not confirm" in load(LostReply(), "北京")
        assert env.calls == []

    def test_stale_menu_indices_are_refreshed_before_ocr(self, env):
        class NowPlaying(FakeConn):
            async def reconnect(self):
                self.gamecore_index = 3
                self.ingame_index = 4
                self.lua_states = {3: "GameCore_Tuner", 4: "InGame"}

        env.platform("win32")
        env.save("北京")
        conn = NowPlaying(in_game=False)
        assert "Loading save" in load(conn, "北京")
        assert len(conn.sent) == 2
        assert env.calls == []

    @pytest.mark.parametrize("states", [{}, {0: "Main State"}, {1: "LoadGameMenu"}])
    def test_missing_game_states_alone_do_not_prove_main_menu(self, env, states):
        env.save("北京")
        conn = FakeConn(in_game=False)
        conn.lua_states = states
        assert "Could not confirm" in load(conn, "北京")
        assert env.calls == []

    @pytest.mark.parametrize("core,ingame", [(1, None), (None, 2)])
    def test_partial_game_state_blocks_menu_automation(self, env, core, ingame):
        env.save("北京")
        conn = FakeConn(in_game=False)
        conn.gamecore_index, conn.ingame_index = core, ingame
        assert "Could not confirm" in load(conn, "北京")
        assert env.calls == [] and conn.sent == []

    def test_front_end_without_game_states_can_open_regular_save(self, env):
        env.save("北京")
        conn = FakeConn(in_game=False)
        conn.lua_states = {0: "FrontEnd"}
        assert load(conn, "北京.Civ6Save") == "menu-load"
        assert env.calls == [("load_save_from_menu", "北京")]

    def test_failed_refresh_does_not_trust_cached_main_menu(self, env):
        class Unreachable(FakeConn):
            async def reconnect(self):
                raise ConnectionError("lost connection")

        env.save("北京")
        assert "Could not confirm" in load(Unreachable(in_game=False), "北京")
        assert env.calls == []

    def test_chinese_guidance_keeps_error_prefix_and_save_name(self, env, monkeypatch):
        monkeypatch.setenv("CIV_MCP_LANGUAGE", "zh-CN")
        env.save("长安")
        result = load(FakeConn(query="NOT_FOUND"), "长安.Civ6Save")
        assert result.startswith("Error:") and "未重启" in result
        assert 'load_save_from_menu("长安")' in result
        assert "核对进度" in load(FakeConn(query="PENDING"), "长安")
        assert env.calls == []

    def test_late_save_list_callback_cannot_leave_game(self, env):
        """Only a live poll may use the save returned by its own query."""
        lua = pytest.importorskip("lupa.lua51").LuaRuntime()
        conn = FakeConn(query="PENDING")
        assert "Could not confirm" in load(conn, "长安")
        query, poll = conn.sent[:2]
        lua.execute("""
            LuaEvents = {FileListQueryResults = {
                Add = function(fn) callback = fn end,
                Remove = function(fn) callback = nil end,
            }}
            UI = {
                QuerySaveGameList = function() return 41 end,
                CloseFileListQuery = function(id) assert(id == 41) end,
            }
            SaveLocationOptions = {NORMAL=1, AUTOSAVE=2, QUICKSAVE=4, LOAD_METADATA=8}
            SaveLocations = {LOCAL_STORAGE=0}
            SaveTypes = {SINGLE_PLAYER=1}
            ServerType = {SERVER_TYPE_NONE=0}
            saves = {{Name="长安.Civ6Save"}}
            leaves = 0
            Network = {
                LeaveGame = function() leaves = leaves + 1 end,
                LoadGame = function(save, _) loaded = save.Name end,
            }
            print = function() end
        """)
        lua.execute(query)
        lua.execute("callback(saves, 41)")  # arrived after the last poll
        assert lua.globals().leaves == 0
        lua.execute(query)
        lua.execute("callback(saves, 99)")  # a different file-list request
        lua.execute(poll)
        assert lua.globals().leaves == 0
        lua.execute("callback(saves, 41)")
        lua.execute(poll)
        lua.execute(poll)  # a repeated poll cannot duplicate the load
        assert lua.globals().leaves == 1
        assert lua.globals().loaded == "长安.Civ6Save"


class TestLinux:
    def test_enabled_by_default_and_pinned_by_env(self):
        on = game_lifecycle.lua_load_enabled
        assert on("linux", {}) is True
        assert on("linux", {PIN: "1"}) is False
        assert on("linux", {PIN: "0"}) is True
        assert on("win32", {PIN: "1"}) is True
        assert on("darwin", {PIN: "1"}) is True

    def test_marker_read_back(self):
        alive = game_lifecycle._load_marker_alive
        assert alive(["MARKER|FOUND"]) is True
        assert alive(["MARKER|nil"]) is False
        assert alive(["MARKER|NOT_FOUND"]) is False
        assert alive([]) is False

    @pytest.mark.parametrize(
        "marker",
        [
            ["MARKER|nil"],  # fresh Lua state
            [ConnectionError("state gone")],  # no InGame state
            [""],  # no answer before the timeout
            ["MARKER|FOUND", "MARKER|FOUND", ConnectionError("gone")],
        ],
    )
    def test_load_that_leaves_the_session_is_reported_unconfirmed(self, env, marker):
        env.platform("linux")
        env.save("0_MCP_0079")
        result = load(FakeConn(query="FOUND", marker=marker), "0_MCP_0079")
        assert result.startswith("Load requested for save: 0_MCP_0079.")
        assert 'load_save_from_menu("0_MCP_0079")' in result
        # not an error prefix: game_state records the load for scumming checks
        assert not result.startswith(("Error", "ERR", "FAILED"))
        assert env.calls == []

    def test_load_with_no_effect_leaves_the_game_alone(self, env):
        env.platform("linux")
        env.save("0_MCP_0079")
        conn = FakeConn(query="FOUND")  # marker stays readable throughout
        assert "Nothing was restarted" in load(conn, "0_MCP_0079")
        assert env.calls == []
        assert sum("MARKER|" in lua for lua in conn.sent) == 12

    @pytest.mark.parametrize("query", ["NOT_FOUND", "PENDING"])
    def test_unsuccessful_load_leaves_the_game_alone(self, env, query):
        env.platform("linux")
        env.save("0_MCP_0079")
        assert "Nothing was restarted" in load(FakeConn(query=query), "0_MCP_0079")
        assert env.calls == []

    def test_main_menu_goes_to_menu_navigation(self, env):
        env.platform("linux")
        env.save("0A_SCENARIO")
        conn = FakeConn(in_game=False, raises=ConnectionError("no InGame state"))
        assert load(conn, "0A_SCENARIO") == "menu-load"
        assert env.calls == [("load_save_from_menu", "0A_SCENARIO")]


class TestLinuxPinned:
    """With the Linux pin, a confirmed menu is the only safe loading path."""

    def test_in_game_does_not_restart_or_send_lua(self, env):
        env.platform("linux")
        env.pin()
        env.save("0A_SCENARIO")
        conn = FakeConn(query="FOUND")
        assert "Nothing was restarted" in load(conn, "0A_SCENARIO")
        assert conn.sent == []
        assert env.calls == []

    def test_main_menu_navigates_without_sending_lua(self, env):
        env.platform("linux")
        env.pin()
        env.save("0A_SCENARIO")
        conn = FakeConn(in_game=False)
        assert load(conn, "0A_SCENARIO") == "menu-load"
        assert conn.sent == []
        assert env.calls == [("load_save_from_menu", "0A_SCENARIO")]

    def test_missing_save_is_an_error(self, env):
        env.platform("linux")
        env.pin()
        conn = FakeConn()
        assert load(conn, "nope").startswith("Error: Save 'nope' not found")
        assert conn.sent == []
        assert env.calls == []


def eval_server_env() -> dict[str, str]:
    """Constant ``env["NAME"] = "value"`` assignments in the benchmark's
    MCP-server launcher, read from source so the test needs no eval deps."""
    tree = ast.parse((REPO / "evals" / "civbench.py").read_text(encoding="utf-8"))
    fn = next(
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "_civ_mcp_server"
    )
    found: dict[str, str] = {}
    for node in fn.body:  # top level of the function only: unconditional
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = node.targets[0]
        if (
            isinstance(target, ast.Subscript)
            and isinstance(target.value, ast.Name)
            and target.value.id == "env"
            and isinstance(target.slice, ast.Constant)
            and isinstance(node.value, ast.Constant)
        ):
            found[target.slice.value] = node.value.value
    return found


def test_benchmark_harness_pins_linux_to_menu_loading():
    assert eval_server_env().get(PIN) == "1"
