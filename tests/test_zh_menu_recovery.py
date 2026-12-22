"""Exercise the Windows OCR retry with in-memory frames and no desktop access."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PIL import Image

from civ_mcp import game_launcher as launcher

WIN = launcher.WindowInfo(window_id=42, x=-1200, y=75, w=800, h=450, pid=123)
RECT = (WIN.x, WIN.y, WIN.w, WIN.h)
SINGLE = ("单 人 模 式", -825, 250, 80, 18)
MULTI = ("多 人 模 式", -825, 290, 80, 18)
SAVE = ("上 海", -880, 360, 40, 17)


@pytest.fixture(autouse=True)
def windows(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Menu OCR must not access the real desktop or send input")

    monkeypatch.setattr(launcher, "sys", SimpleNamespace(platform="win32"))
    for name in (
        "_find_game_window_win32",
        "_capture_window_win32",
        "_ocr_fullscreen",
        "_ocr_fullscreen_win32",
        "_bring_to_front",
        "_click",
    ):
        monkeypatch.setattr(launcher, name, forbidden)


@pytest.fixture
def frame():
    # Keep the captured image dimensions distinct from the destination rect.
    return Image.linear_gradient("L").resize((640, 360)).convert("RGB")


@pytest.mark.parametrize(
    "target,kwargs,first,retry",
    [
        ("Single Player", {"exact": True}, [MULTI], [SINGLE, MULTI]),
        ("Continue", {"exact": True}, [], [("继 续", -800, 410, 42, 16)]),
        ("上海", {"is_save": True}, [("上海北", -880, 330, 60, 17)], [SAVE]),
    ],
    ids=["single-player", "splash", "similar-save"],
)
def test_retry_scales_pixels_but_keeps_the_original_screen_rect(
    monkeypatch, frame, target, kwargs, first, retry
):
    calls = []

    def recognize(image, origin_x, origin_y, extent_w, extent_h):
        calls.append((image.size, (origin_x, origin_y, extent_w, extent_h)))
        return first if len(calls) == 1 else retry

    monkeypatch.setattr(launcher, "_ocr_winrt", recognize)
    rows = launcher._ocr_winrt_menu(frame, WIN, target, **kwargs)
    assert calls == [((640, 360), RECT), ((1280, 720), RECT)]
    assert rows == retry  # no duplicated rows from the first pass


@pytest.mark.parametrize(
    "target,kwargs,rows",
    [
        ("Single Player", {"exact": True}, [SINGLE, MULTI]),
        ("上海", {"is_save": True}, [SAVE]),
        ("QuickSave", {"is_save": True}, [("（快速存档）", -880, 360, 80, 17)]),
    ],
    ids=["single-player", "save", "quicksave"],
)
def test_no_retry_when_the_original_frame_matches(
    monkeypatch, frame, target, kwargs, rows
):
    recognize = Mock(return_value=rows)
    monkeypatch.setattr(launcher, "_ocr_winrt", recognize)
    assert launcher._ocr_winrt_menu(frame, WIN, target, **kwargs) == rows
    recognize.assert_called_once_with(frame, *RECT)


@pytest.mark.parametrize(
    "target,kwargs,rows",
    [
        ("Single Player", {"exact": True}, [("继 续", -800, 410, 42, 16)]),
        ("CONTINUE", {}, [MULTI, ("继续游戏", -870, 260, 80, 18)]),
        ("上海", {"is_save": True}, [SAVE, ("上海", -880, 390, 40, 17)]),
    ],
    ids=["splash-visible", "resume-on-menu", "ambiguous-save"],
)
def test_retry_cannot_discard_the_context_that_prevents_a_wrong_click(
    monkeypatch, frame, target, kwargs, rows
):
    recognize = Mock(side_effect=[rows])
    monkeypatch.setattr(launcher, "_ocr_winrt", recognize)
    assert launcher._ocr_winrt_menu(frame, WIN, target, **kwargs) == rows
    assert recognize.call_count == 1


def test_no_enlargement_beyond_the_winrt_image_limit(monkeypatch):
    frame = Image.new("RGB", (5200, 100))
    recognize = Mock(return_value=[])
    monkeypatch.setattr(launcher, "_ocr_winrt", recognize)
    assert launcher._ocr_winrt_menu(frame, WIN, "Single Player", exact=True) == []
    recognize.assert_called_once_with(frame, *RECT)


def test_unreadable_target_is_retried_only_once(monkeypatch, frame):
    recognize = Mock(return_value=[MULTI])
    monkeypatch.setattr(launcher, "_ocr_winrt", recognize)
    rows = launcher._ocr_winrt_menu(frame, WIN, "Single Player", exact=True)
    assert recognize.call_count == 2
    assert launcher._find_text(rows, "Single Player", exact=True) is None


def test_page_title_does_not_suppress_retry_for_the_bottom_load_button(
    monkeypatch, frame
):
    title = ("加 载 游 戏", -820, 95, 90, 18)
    button = ("加 载 游 戏", -570, 470, 90, 18)
    recognize = Mock(side_effect=[[title], [title, button]])
    monkeypatch.setattr(launcher, "_ocr_winrt", recognize)
    rows = launcher._ocr_winrt_menu(frame, WIN, "Load Game", min_y_fraction=0.7)
    assert launcher._find_text(rows, "Load Game", min_y_fraction=0.7, win=WIN) == button


def test_missing_game_window_never_uses_desktop_ocr():
    assert launcher._read_menu_frame(None, "Single Player", exact=True) == []


@pytest.mark.parametrize(
    "error", [RuntimeError("empty client area"), OSError("capture")]
)
def test_failed_capture_never_uses_desktop_ocr(monkeypatch, error):
    capture = Mock(side_effect=error)
    monkeypatch.setattr(launcher, "_capture_window_win32", capture)
    assert launcher._read_menu_frame(WIN, "Continue", exact=True) == []
    capture.assert_called_once_with(WIN.window_id)


@pytest.mark.parametrize(
    "target,exact,is_save,rows",
    [("Single Player", True, False, [SINGLE]), ("上海", False, True, [SAVE])],
)
def test_reads_only_the_game_client_and_forwards_match_mode(
    monkeypatch, frame, target, exact, is_save, rows
):
    capture = Mock(return_value=frame)
    recognize = Mock(return_value=rows)
    monkeypatch.setattr(launcher, "_capture_window_win32", capture)
    monkeypatch.setattr(launcher, "_ocr_winrt_menu", recognize)
    result = launcher._read_menu_frame(WIN, target, exact=exact, is_save=is_save)
    assert result == rows
    capture.assert_called_once_with(WIN.window_id)
    recognize.assert_called_once_with(
        frame, WIN, target, exact=exact, is_save=is_save, min_y_fraction=0.0
    )
