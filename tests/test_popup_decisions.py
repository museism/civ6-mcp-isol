"""Exercise popup callbacks without connecting to the game or a desktop."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from civ_mcp import game_launcher, game_lifecycle, spectator
from civ_mcp.lua import SENTINEL

lua51 = pytest.importorskip("lupa.lua51")


@pytest.fixture
def ui(monkeypatch):
    monkeypatch.setattr(
        game_launcher, "dismiss_crash_dialogs", AsyncMock(return_value=[])
    )
    vm = lua51.LuaRuntime()
    lines = []
    vm.globals().print = lines.append
    vm.execute("""
        visible, calls, mode, hits = {}, {}, 1, 0
        Game = {GetLocalPlayer=function() return 0 end, GetCurrentGameTurn=function() return 67 end}
        Players = {[0]={IsTurnActive=function() return true end}}
        InterfaceModeTypes = {CINEMATIC=2}
        local function forbidden()
            hits=hits+1
            error("a generic dismissal would hide a decision or bypass the game")
        end
        UI = {
            GetInterfaceMode=function() return mode end,
            HasSentTurnComplete=function() return false end,
            ClearTemporaryPlotVisibility=forbidden,
            SetInterfaceMode=forbidden, LookAtPlot=forbidden,
        }
        Map = {GetPlot=forbidden}
        Events = {StopAllCameraAnimations=forbidden, HideLeaderScreen=forbidden}
        Input = {PopContext=forbidden}
        UIManager = {DequeuePopup=forbidden}
        ContextPtr = {
            GetID=function() return current end,
            IsHidden=function() return not visible[currentPath] end,
            LookUpControl=function(_,path)
                if visible[path] == nil then return nil end
                return {IsHidden=function() return not visible[path] end, SetHide=forbidden}
            end
        }
        local function clicked(hook)
            table.insert(calls, hook)
            visible[currentPath] = false
        end
        function TryClose() clicked("TryClose") end
        function OnClose() clicked("OnClose") end
        function OnHideScreen() clicked("OnHideScreen") end
        Close = forbidden
        Locale = {Lookup=function(k) return k end, ToUpper=string.upper}
        PlayerConfigurations = {[0]={GetCivilizationDescription=function() return "china" end}}
        local title={GetText=function() return caption end}
        Controls={ModalScreenTitle=title, GreatWorkHeader=title, DisasterName=title,
            Close={IsHidden=function() return false end, IsDisabled=function() return false end}}
    """)

    def execute(script, **kwargs):
        lines.clear()
        vm.execute(script)
        assert lines.pop() == SENTINEL
        return lines.copy()

    conn = AsyncMock()
    conn.lua_states = {1: "InvitePopup"}
    conn.execute_write.side_effect = execute

    def in_state(index, script, **kwargs):
        vm.globals().current = conn.lua_states[index]
        vm.execute(vm.globals().interruption or "")
        return execute(script)

    conn.execute_in_state.side_effect = in_state
    yield vm, conn
    assert vm.globals().hits == 0


@pytest.mark.parametrize(
    "path",
    [
        "/InGame/NaturalWonderPopup",
        "/InGame/WorldPopups/NaturalWonderPopup",
    ],
)
def test_natural_wonder_has_priority_and_blocks_camera(ui, path):
    vm, conn = ui
    vm.globals().visible[path] = True
    vm.execute("UI.HasSentTurnComplete=function() return true end; mode=2")
    assert asyncio.run(spectator.PopupWatcher(conn)._poll()) == "POPUP"
    camera = spectator.CameraController(conn)
    assert asyncio.run(camera._is_diplomacy_active())
    asyncio.run(camera._look_at(1, 2))
    probe = game_lifecycle._POPUP_GUARD + 'print("unexpected")'
    assert asyncio.run(conn.execute_write(probe)) == ["NATURAL_WONDER_VISIBLE"]
    assert "NaturalWonderPopup" not in game_lifecycle.NOTICE_POPUPS


@pytest.mark.parametrize(
    "path",
    [
        "/InGame/Diplomacy/DiplomacyDealView",
        "/InGame/DiplomacyActionView",
        "/InGame/LeaderScene",
        "/InGame/FakePopups/InGamePopup",
        "/InGame/GenericPopup",
        "/InGame/PopupDialog",
        "/InGame/Diplomacy/WorldCongressPopup",
        "/InGame/Diplomacy/WorldCongressIntro",
        "/InGame/WorldCrisisPopup",
        "/InGame/Screens/qd_dealpopup",
    ],
)
def test_decisions_are_only_reported_even_with_another_notice(ui, path):
    vm, conn = ui
    vm.globals().visible[path] = True
    vm.globals().visible["/InGame/TechCivicCompletedPopup"] = True
    assert asyncio.run(spectator.PopupWatcher(conn)._poll()) == "CRITICAL"
    result = asyncio.run(game_lifecycle.dismiss_popup(conn))
    assert "Dismissed" not in result and "No popups" not in result
    conn.execute_in_state.assert_not_awaited()


def test_unknown_movie_does_not_fake_success_by_popping_input_or_resetting_camera(ui):
    vm, conn = ui
    vm.globals().mode = 2
    assert asyncio.run(spectator.PopupWatcher(conn)._poll()) == "CLEAR"
    assert asyncio.run(spectator.CameraController(conn)._is_diplomacy_active())
    result = asyncio.run(game_lifecycle.dismiss_popup(conn))
    assert "Cinematic" in result and "Dismissed" not in result


@pytest.mark.parametrize(
    "name, callback, caption",
    [
        ("TechCivicCompletedPopup", "TryClose", ""),
        ("BoostUnlockedPopup", "OnClose", ""),
        ("NaturalDisasterPopup", "OnClose", "Catastrophic Eruption"),
        ("HistoricMoments", "OnClose", "LOC_HISTORY_NEW_MOMENT"),
        ("GreatWorkShowcase", "OnHideScreen", "LOC_GREAT_WORKS_NEW_GREAT_WORK"),
    ],
)
def test_use_native_button_callback_and_confirm_actual_disappearance(
    ui, name, callback, caption
):
    vm, conn = ui
    path = f"/InGame/{game_lifecycle.NOTICE_POPUPS[name]}/{name}"
    vm.globals().currentPath = path
    vm.globals().visible[path] = True
    vm.globals().caption = caption
    conn.lua_states[2] = name
    assert asyncio.run(spectator.PopupWatcher(conn)._poll()) == "POPUP"
    result = asyncio.run(game_lifecycle.dismiss_popup(conn))
    if name == "NaturalDisasterPopup":
        assert result == f"Dismissed: {name} ({caption})."
    else:
        assert result == f"Dismissed: {name}"
    assert vm.eval("table.concat(calls)") == callback
    assert asyncio.run(spectator.PopupWatcher(conn)._poll()) == "CLEAR"


@pytest.mark.parametrize(
    "name, interrupt",
    [
        ("GreatWorkShowcase", ""),
        ("HistoricMoments", ""),
        ("TechCivicCompletedPopup", "visible['/InGame/WorldCongressPopup']=true"),
        (
            "BoostUnlockedPopup",
            "visible['/InGame/WorldPopups/NaturalWonderPopup']=true",
        ),
    ],
)
def test_open_gallery_or_new_overlay_preserves_the_visible_screen(ui, name, interrupt):
    vm, conn = ui
    path = f"/InGame/{name}"
    vm.globals().currentPath = path
    vm.globals().visible[path] = True
    vm.globals().interruption = interrupt
    vm.globals().caption = ""
    conn.lua_states[2] = name
    result = asyncio.run(game_lifecycle.dismiss_popup(conn))
    assert "unconfirmed" in result and vm.globals().visible[path]
    assert vm.eval("#calls") == 0


@pytest.mark.parametrize(
    "notice",
    [
        "WAITING_FOR_USER|NATURAL_WONDER",
        "Popup closure unconfirmed: TechCivicCompletedPopup",
    ],
)
def test_unconfirmed_callback_does_not_repeat_while_overlay_persists(
    monkeypatch, notice
):
    watcher = spectator.PopupWatcher(AsyncMock())
    monkeypatch.setattr(spectator, "POPUP_DISMISS_DELAY", 0)
    monkeypatch.setattr(spectator, "POPUP_POLL_INTERVAL", 0)
    monkeypatch.setattr(spectator, "strict_mode", lambda: True)
    watcher._poll = AsyncMock(
        side_effect=[
            "POPUP",
            "POPUP",
            "CRITICAL",
            "POPUP",
            "POPUP",
            "POPUP",
            "CLEAR",
            "POPUP",
            "POPUP",
            asyncio.CancelledError(),
        ]
    )
    action = AsyncMock(return_value=notice)
    monkeypatch.setattr(game_lifecycle, "dismiss_popup", action)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(watcher._run())
    assert action.await_count == 2
