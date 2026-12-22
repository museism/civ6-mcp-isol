"""Drive the real menu navigator with scripted OCR, without touching a game."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from civ_mcp import game_launcher as launcher


@pytest.fixture
def menu(monkeypatch):
    """Each click advances one screen. Rows are 100 px apart, starting at y=100."""
    screens = []
    clicks = []
    now = 0.0

    def sleep(seconds):
        nonlocal now
        now += seconds

    def ocr(_win, _target, **kwargs):
        return [
            (label, 500, row * 100, 180, 30) for row, label in enumerate(screens[0], 1)
        ]

    def click(x, y):
        # Allow the submenu's slight vertical offset. Record the row as well
        # as its text to distinguish the page title from the bottom button.
        row = round(y / 100)
        assert x == 500 and 1 <= row <= len(screens[0])
        clicks.append((screens[0][row - 1], row))
        if len(screens) > 1:
            screens.pop(0)

    monkeypatch.setattr(
        launcher, "time", SimpleNamespace(time=lambda: now, sleep=sleep)
    )
    monkeypatch.setattr(launcher, "_require_gui_deps", lambda: None)
    monkeypatch.setattr(launcher, "is_game_running", lambda: True)
    monkeypatch.setattr(launcher, "_launch_game_sync", lambda: pytest.fail("launch"))
    monkeypatch.setattr(launcher, "_dismiss_crash_dialog", lambda: False)
    monkeypatch.setattr(launcher, "_click_aspyr_launcher_sync", lambda: None)
    monkeypatch.setattr(launcher, "_find_game_window", lambda: SimpleNamespace(pid=1))
    monkeypatch.setattr(launcher, "_bring_to_front", lambda pid=None: None)
    monkeypatch.setattr(launcher, "_read_menu_frame", ocr)
    monkeypatch.setattr(launcher, "_click", click)
    monkeypatch.setattr(launcher, "_is_tuner_port_open", lambda: True)
    monkeypatch.setattr(
        launcher, "_click_continue_positional", lambda: pytest.fail("blind click")
    )
    return screens, clicks


@pytest.mark.parametrize(
    ("splash", "single", "load", "autosaves", "leader", "save", "save_ocr"),
    [
        ("继续", "单人模式", "加载游戏", "自动保存", "继续游戏", "上海", "上海"),
        (
            "继 续",
            "单 人 模 式",
            "读 取 游 戏",
            "自 动 保 存",
            "继 续 游 戏",
            "上海",
            "上 海",
        ),
        (
            "Continue",
            "Single Player",
            "Load Game",
            "Autosaves",
            "CONTINUE GAME",
            "上海",
            "上海",
        ),
        (
            "Continue",
            "Single Player",
            "Load Game",
            "Autosaves",
            "CONTINUE GAME",
            "AutoSave_0123",
            "AutoSave 0123",
        ),
    ],
    ids=["zh", "zh-ocr-spaces", "en-zh-save", "en"],
)
def test_load_from_splash(
    menu, splash, single, load, autosaves, leader, save, save_ocr
):
    screens, clicks = menu
    screens.extend(
        [
            ["继续即表示同意", splash],
            [single, leader],
            [leader, load],
            [load, autosaves],
            [load, "北京", "上海北", save_ocr],
            [load, save_ocr, load],
            [leader],
        ]
    )
    result = launcher._navigate_to_save_sync(save)
    assert result.startswith("Save loading")
    assert clicks == [
        (splash, 2),
        (single, 1),
        (load, 2),
        (autosaves, 2),
        (save_ocr, 4),
        (load, 3),
        (leader, 1),
    ]


def test_leader_continue_is_not_a_copyright_splash(menu):
    screens, clicks = menu
    screens.append(["秦始皇", "继续游戏"])
    assert launcher._wait_for_main_menu(timeout=5) is None
    assert clicks == []


def test_missing_chinese_save_never_selects_a_similar_name(menu):
    screens, clicks = menu
    screens.extend([["单人模式"], ["加载游戏"], ["北京", "上海北", "旧上海"]])
    result = launcher._navigate_to_save_sync("上海", tab=None)
    assert result.startswith("FAILED: Save '上海'")
    assert clicks == [("单人模式", 1), ("加载游戏", 1)]


def test_ocr_failure_describes_the_stage_and_never_restarts(menu):
    screens, clicks = menu
    screens.append(["其他文字"])
    result = launcher._navigate_to_save_sync("0_MCP_0063", tab=None)
    assert result.startswith("FAILED:") and "单人模式" in result
    assert "1 行文字" in result and not clicks


def test_foreground_failure_does_not_click(menu, monkeypatch):
    screens, clicks = menu
    screens.append(["单人模式"])
    monkeypatch.setattr(launcher, "_bring_to_front", lambda *a, **kw: False)
    assert not launcher._click_text("Single Player", exact=True)
    assert not clicks


def test_retry_does_not_click_resume_game_on_main_menu(menu):
    # Both Resume Game and the leader's Continue Game read 继续游戏 in zh_Hans_CN.
    screens, clicks = menu
    path = [["单人模式", "继续游戏"], ["读取游戏"], ["南京"], ["加载游戏"]]
    screens.extend(path + path + [["继续游戏"]])
    result = launcher._navigate_to_save_sync("南京", tab=None)
    assert result.startswith("Save loading")
    attempt = [("单人模式", 1), ("读取游戏", 1), ("南京", 1), ("加载游戏", 1)]
    assert clicks == attempt * 2 + [("继续游戏", 1)]
    assert "Clicked CONTINUE" in result  # auto-boot must not click again


def test_retry_reopens_autosaves_and_stops_on_a_second_failed_load(menu):
    screens, clicks = menu
    path = [
        ["单人模式", "继续游戏"],
        ["加载游戏"],
        ["自动保存"],
        ["西安"],
        ["加载游戏"],
    ]
    screens.extend(path * 2 + [["继续游戏", "多人模式"]])
    assert launcher._navigate_to_save_sync("西安").startswith("FAILED:")
    assert [text for text, _ in clicks] == [row[0] for row in path] * 2


@pytest.mark.parametrize("label", ["单人模式", "多人模式", "创建游戏", "加载游戏"])
def test_auto_boot_never_uses_resume_as_leader_continue(menu, label):
    screens, clicks = menu
    screens.append(["继续游戏", label])
    assert not launcher._click_text("CONTINUE", timeout=3)
    assert not clicks


@pytest.mark.parametrize(
    "target, rows, expected",
    [
        ("文明6_北京_001", ["文 明 6 北 京 001"], "文 明 6 北 京 001"),
        ("上海001", ["北京001"], None),
        ("上海", ["上海", "上 海"], None),
        ("加载游戏", ["加载游戏"], None),
        ("Continue", ["继续", "继续游戏"], None),
        ("QuickSave", ["（ 快 速 存 档 ）"], "（ 快 速 存 档 ）"),
        ("AutoSave_0234", ["Aut0Save 0234"], "Aut0Save 0234"),
        ("0_MCP_0156", ["上海0156"], None),
        ("0_MCP_0156", ["VICP_0156"], "VICP_0156"),
        ("!!!", ["北京"], None),
    ],
)
def test_save_matching_is_independent_of_menu_translation(target, rows, expected):
    result = launcher._find_save_text([(t, 0, 0, 100, 30) for t in rows], target)
    assert (result[0] if result else None) == expected


def test_normalization_keeps_han_characters_and_ignores_empty_targets():
    assert launcher._normalize("【 单　人 模 式 】") == "单人模式"
    assert launcher._normalize("中 国 ＡＢＣ") == "中国abc"
    assert launcher._normalize(": Load Game =:") == "load game"
    assert launcher._find_text([("北京", 1, 2, 3, 4)], "！！！") is None


def test_localized_window_title_must_belong_to_civ(monkeypatch):
    process = Mock()
    modules = {
        "win32gui": SimpleNamespace(GetWindowText=lambda hwnd: "席德·梅尔的文明 VI"),
        "win32api": SimpleNamespace(OpenProcess=lambda *args: process, error=OSError),
        "win32con": SimpleNamespace(PROCESS_QUERY_LIMITED_INFORMATION=4096),
        "win32process": SimpleNamespace(
            GetWindowThreadProcessId=lambda hwnd: (1, 99),
            GetModuleFileNameEx=Mock(
                side_effect=["chrome.exe", "CivilizationVI_DX12.exe"]
            ),
        ),
    }
    for name, module in modules.items():
        monkeypatch.setitem(launcher.sys.modules, name, module)
    monkeypatch.setattr(launcher, "_PROCESS_NAMES", ("CivilizationVI_DX12.exe",))
    assert launcher._game_window_pid_win32(1) is None
    assert launcher._game_window_pid_win32(2) == 99
    assert process.Close.call_count == 2
