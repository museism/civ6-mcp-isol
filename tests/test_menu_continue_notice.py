"""Bound menu loads must stop before any input on the leader screen."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from civ_mcp import binding
from civ_mcp import game_launcher as launcher
from civ_mcp.load_screen import WAITING_FOR_USER

SAVE = "2026-12-22-14-20_0057"
SCOPE = binding.SaveScope("t", binding.GameKey("china", 1, 2), "run", SAVE[:-4])


def rows(*labels):
    return [(label, 640, 760, 108, 22) for label in labels]


@pytest.fixture
def menu(monkeypatch):
    clock = SimpleNamespace(now=0.0)

    def advance(seconds):
        clock.now += seconds

    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected process, input, port or desktop access")

    monkeypatch.setattr(
        launcher, "time", SimpleNamespace(time=lambda: clock.now, sleep=advance)
    )
    monkeypatch.setattr(launcher, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(launcher, "_require_gui_deps", lambda: None)
    monkeypatch.setattr(launcher, "_dismiss_crash_dialog", lambda: False)
    monkeypatch.setattr(launcher, "_click_aspyr_launcher_sync", lambda: None)
    monkeypatch.setattr(launcher, "is_game_running", lambda: True)
    monkeypatch.setattr(launcher, "_wait_for_main_menu", lambda **kw: True)
    monkeypatch.setattr(launcher, "_resolve_menu_save", lambda name: (name, None))
    monkeypatch.setattr(
        launcher,
        "_find_game_window",
        lambda: launcher.WindowInfo(10, 0, 0, 1280, 820, 12),
    )
    for name in (
        "_launch_game_sync",
        "_kill_game_sync",
        "_capture_window_win32",
        "_click_continue_positional",
        "_click",
        "_bring_to_front",
        "_is_tuner_port_open",
    ):
        monkeypatch.setattr(launcher, name, forbidden)
    select = Mock(return_value=None)
    frame = Mock(return_value=rows("特征与能力", "继续游戏"))
    monkeypatch.setattr(launcher, "_select_save", select)
    monkeypatch.setattr(launcher, "_read_menu_frame", frame)
    return SimpleNamespace(frame=frame, select=select)


@pytest.fixture
def bound(menu, monkeypatch):
    monkeypatch.setenv("CIV_MCP_BIND_SESSION", "1")
    with binding.use_scope(SCOPE):
        yield menu


@pytest.mark.parametrize(
    "label", ["继续游戏", "继 续 游 戏", "CONTINUE GAME", "Continue Game"]
)
def test_menu_load_returns_prompt_verbatim_on_first_ready_frame(bound, label):
    bound.frame.side_effect = [rows("加载中，请稍候…"), rows(label)]
    assert asyncio.run(launcher.load_save_from_menu(SAVE)) == WAITING_FOR_USER
    assert bound.frame.call_count == 2
    bound.select.assert_called_once()


@pytest.mark.parametrize(
    "labels",
    [
        (),
        ("继续",),
        ("Continue",),
        ("Click here to continue game",),
        ("开始游戏",),
        ("BEGIN GAME",),
        ("单 人 模 式", "继续游戏"),
        ("多人游戏", "继续游戏"),
        ("Resume Game", "CONTINUE GAME"),
        ("继续游戏", "继续游戏"),
        ("继续游戏", "加载中，请稍候…"),
        ("CONTINUE GAME", "Please wait..."),
        ("C0NTINUE GAME",),
    ],
)
def test_distinct_or_ambiguous_screens_never_prompt_or_repeat_load(bound, labels):
    bound.frame.return_value = rows(*labels)
    assert asyncio.run(launcher.load_save_from_menu(SAVE)).startswith("Error:")
    bound.select.assert_called_once()


def test_explicit_restart_propagates_notice_after_a_single_load(bound, monkeypatch):
    kill = AsyncMock(return_value=launcher._KILL_CONFIRMED)
    launch = AsyncMock(return_value="started")
    monkeypatch.setattr(launcher, "kill_game", kill)
    monkeypatch.setattr(launcher, "launch_game", launch)
    monkeypatch.setattr(launcher, "dismiss_crash_dialogs", AsyncMock())
    assert asyncio.run(launcher.restart_and_load(SAVE)) == WAITING_FOR_USER
    kill.assert_awaited_once()
    launch.assert_awaited_once()
    bound.select.assert_called_once()
    bound.frame.assert_called_once()


def test_unbound_eval_keeps_automatic_continue(menu, monkeypatch):
    monkeypatch.delenv("CIV_MCP_BIND_SESSION", raising=False)
    click = Mock()
    monkeypatch.setattr(launcher, "_bring_to_front", lambda: True)
    monkeypatch.setattr(launcher, "_click", click)
    steps = []
    assert launcher._continue_after_load(steps, 5) is True
    assert steps == ["Clicked CONTINUE"]
    click.assert_called_once_with(640, 760)
