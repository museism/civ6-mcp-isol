"""Bound process checks use fake Win32 handles and synthetic command output."""

import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from civ_mcp import binding
from civ_mcp import game_launcher as launcher

SYSTEM = b'"System","4","Services","0","100 K"\r\n'
GAME = b'"CivilizationVI_DX12.exe","123","Console","1","500 K"\r\n'
LISTENER = b"  TCP    0.0.0.0:4318    0.0.0.0:0    LISTENING    123\r\n"


@pytest.fixture
def bound(monkeypatch):
    scope = binding.SaveScope(
        "t", binding.GameKey("china", 1, 2), "r", "2026-12-21-23-41_"
    )
    state = SimpleNamespace(
        before=SYSTEM + GAME,
        after=SYSTEM,
        listeners=LISTENER,
        process=Mock(),
        terminate=Mock(),
        wait=Mock(return_value=0),
        image=Mock(return_value=r"C:\Steam\CivilizationVI_DX12.exe"),
    )
    state.open = Mock(return_value=state.process)
    modules = {
        "win32api": SimpleNamespace(
            GetSystemDirectory=lambda: "system",
            OpenProcess=state.open,
            TerminateProcess=state.terminate,
        ),
        "win32con": SimpleNamespace(
            PROCESS_QUERY_LIMITED_INFORMATION=1,
            SYNCHRONIZE=2,
            PROCESS_TERMINATE=4,
        ),
        "win32event": SimpleNamespace(WaitForSingleObject=state.wait, WAIT_OBJECT_0=0),
        "win32process": SimpleNamespace(GetModuleFileNameEx=state.image),
    }
    for name, stub in modules.items():
        monkeypatch.setitem(sys.modules, name, stub)

    def run(args, **kwargs):
        if args[0].endswith("tasklist.exe"):
            return SimpleNamespace(
                stdout=state.after if state.terminate.called else state.before
            )
        if args[0].endswith("netstat.exe"):
            return SimpleNamespace(stdout=state.listeners)
        pytest.fail(f"Unexpected command {args}")

    def unsafe(*args, **kwargs):
        pytest.fail("Unexpected game interaction")

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(
        launcher, "_PROCESS_NAMES", ("CivilizationVI.exe", "CivilizationVI_DX12.exe")
    )
    monkeypatch.setattr(launcher.subprocess, "run", run)
    monkeypatch.setattr(launcher.time, "sleep", lambda _: None)
    for method in (
        "_is_tuner_port_open",
        "dismiss_crash_dialogs",
        "launch_game",
        "_click",
    ):
        monkeypatch.setattr(launcher, method, unsafe)
    with binding.use_scope(scope):
        yield state


@pytest.mark.parametrize("address", [b"0.0.0.0", b"127.0.0.1"])
def test_verified_pid_only_uses_held_handle(bound, address):
    bound.listeners = LISTENER.replace(b"0.0.0.0:4318", address + b":4318")
    assert launcher._kill_game_sync() == launcher._KILL_CONFIRMED
    bound.open.assert_called_once_with(7, False, 123)
    bound.terminate.assert_called_once_with(bound.process, 1)
    bound.wait.assert_called_once_with(bound.process, 10000)
    bound.process.Close.assert_called_once()


def test_busy_port_diagnosis_reports_client_not_game_or_time_wait(bound):
    bound.listeners = (
        LISTENER
        + b" TCP 127.0.0.1:4318 127.0.0.1:57001 ESTABLISHED 123\r\n"
        + b" TCP 127.0.0.1:57000 127.0.0.1:4318 TIME_WAIT 0\r\n"
    )
    assert launcher.tuner_client_pid() is None
    bound.listeners += b" TCP 127.0.0.1:57001 127.0.0.1:4318 ESTABLISHED 456\r\n"
    assert launcher.tuner_client_pid() == 456
    bound.open.assert_not_called()
    bound.terminate.assert_not_called()


@pytest.mark.parametrize(
    "field,value",
    [
        ("before", SYSTEM),
        ("before", GAME + b'"CivilizationVI.exe","222","Console","1","500 K"'),
        ("listeners", b""),
        ("listeners", LISTENER.replace(b"123", b"333")),
        ("listeners", LISTENER + LISTENER.replace(b"123", b"333")),
        ("listeners", LISTENER.replace(b"LISTENING", b"ESTABLISHED")),
        ("listeners", LISTENER.replace(b"4318", b"14318")),
        ("listeners", LISTENER.replace(b"0.0.0.0:4318", b"10.0.0.1:4318")),
    ],
)
def test_unknown_process_or_listener_does_not_kill(bound, field, value):
    setattr(bound, field, value)
    assert launcher._kill_game_sync().startswith("Error:")
    bound.terminate.assert_not_called()


def test_pid_identity_changed_before_handle_open(bound):
    bound.image.return_value = "other.exe"
    assert launcher._kill_game_sync().startswith("Error:")
    bound.terminate.assert_not_called()
    bound.process.Close.assert_called_once()


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_no_unverified_platform_kill(bound, monkeypatch, platform):
    monkeypatch.setattr(sys, "platform", platform)
    assert launcher._kill_game_sync().startswith("Error:")
    bound.terminate.assert_not_called()


@pytest.mark.parametrize(
    "failure", ["unverified", "denied", "timeout", "still_running"]
)
def test_failed_kill_never_relaunches_or_loads(bound, monkeypatch, failure):
    if failure == "unverified":
        bound.listeners = b""
    elif failure == "denied":
        bound.open.side_effect = PermissionError()
    elif failure == "timeout":
        bound.wait.return_value = 258
    else:
        bound.after = SYSTEM + GAME
    load = AsyncMock()
    monkeypatch.setattr(launcher, "_resolve_menu_save", lambda name: ("bound", None))
    monkeypatch.setattr(launcher, "_require_gui_deps", lambda: None)
    monkeypatch.setattr(launcher, "load_save_from_menu", load)
    result = asyncio.run(launcher.restart_and_load("bound"))
    assert result.startswith("FAILED: Restart stopped before launch.")
    load.assert_not_awaited()


def test_navigation_skips_extra_tuner_connection(bound, monkeypatch):
    monkeypatch.setattr(launcher, "_require_gui_deps", lambda: None)
    monkeypatch.setattr(launcher, "is_game_running", lambda: True)
    monkeypatch.setattr(launcher, "_dismiss_crash_dialog", lambda: False)
    monkeypatch.setattr(launcher, "_click_aspyr_launcher_sync", lambda: None)
    monkeypatch.setattr(launcher, "_wait_for_main_menu", lambda **kwargs: True)
    monkeypatch.setattr(launcher, "_select_save", lambda *args: None)
    monkeypatch.setattr(launcher, "_continue_after_load", lambda *args, **kwargs: True)
    assert launcher._navigate_to_save_sync("bound").startswith("Save loading")


def test_save_replaced_between_selection_and_load(bound, monkeypatch):
    verify = Mock(side_effect=["bound", ValueError("replaced")])
    click = Mock(return_value=True)
    monkeypatch.setattr(launcher.autosave, "resolve_bound_save", verify)
    monkeypatch.setattr(launcher, "_click_text", click)
    assert launcher._select_save("bound", None, []) == "Error: replaced"
    assert [c.args[0] for c in click.call_args_list] == [
        "Single Player",
        "Load Game",
        "bound",
    ]
