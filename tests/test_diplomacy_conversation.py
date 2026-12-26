"""Exercise the conversation controls created by Civ VI's DiplomacyActionView."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from lupa import lua51

from civ_mcp import lua as lq
from civ_mcp.end_turn import _check_mid_turn_diplomacy
from civ_mcp.game_state import GameState


@pytest.fixture
def encounter(monkeypatch):
    lua = lua51.LuaRuntime()
    lines = []
    lua.globals().print = lines.append
    lua.execute("""
        Game = {GetLocalPlayer=function() return 0 end}
        Players = {
            [0]={GetDiplomacy=function() return {IsAtWarWith=function() return false end} end},
            [6]={IsAlive=function() return true end}
        }
        PlayerConfigurations = {[6]={
            GetCivilizationShortDescription=function() return "法国" end,
            GetLeaderName=function() return "埃莉诺" end
        }}
        farewell = "再见"
        Locale = {
            Lookup=function(key, leader)
                if key == "LOC_DIPLO_CHOICE_EXIT" then return farewell end
                if key == "LOC_DIPLOMACY_DEAL_OTHER_PLAYER_SAYS" then return leader .. "说" end
                return key
            end,
            ToUpper=string.upper
        }

        function button(text, hidden, disabled)
            local label = {
                GetID=function() return "SelectionText" end,
                GetText=function() return text end,
                IsHidden=function() return false end
            }
            return {
                IsHidden=function() return hidden or false end,
                IsDisabled=function() return disabled or false end,
                GetChildren=function() return {label} end
            }
        end
        sid, speaker, speech = 6, "埃莉诺说", "请收下我的礼物吧"
        choices = {button("非常欢迎您的代表团。"), button("我们的首都目前不对访客开放。"), button(farewell)}
        local root = "/InGame/DiplomacyActionView"
        local visible = {IsHidden=function() return false end}
        local stack = {
            IsHidden=function() return false end,
            GetChildren=function() return choices end
        }
        ContextPtr = {LookUpControl=function(_, path)
            if path == "/InGame/DiplomacyDealView" then
                return {IsHidden=function() return not trade end}
            end
            if path == root then return visible end
            if path == root.."/ConversationContainer" then
                return {IsHidden=function() return cinema end}
            end
            if path == root.."/ConversationSelectionStack" then return stack end
            if path == root.."/LeaderResponseName" then return {GetText=function() return speaker end} end
            if path == root.."/LeaderResponseText" then return {GetText=function() return speech end} end
        end}
        function onReply()
            speech = "太好了！"
            -- InstanceManager recycles the old response buttons by hiding them.
            choices = {button(farewell), button("上一轮的选项", true)}
        end
        replies, closes, resets = 0, 0, 0
        DiplomacyManager = {
            FindOpenSessionID=function(me, other)
                assert(me == 0 and other == 6)
                return sid
            end,
            AddResponse=function(id, me, response)
                assert(id == sid and me == 0)
                replies, lastReply = replies + 1, response
                onReply()
            end,
            CloseSession=function(id)
                assert(id == sid)
                closes, sid = closes + 1, -1
            end
        }
        local function reset() resets = resets + 1 end
        Events = {HideLeaderScreen=reset}
        LuaEvents = {DiplomacyActionView_ShowIngameUI=reset}
    """)

    def run(script):
        lines.clear()
        lua.execute(script)
        assert lines.pop() == lq.SENTINEL
        return lines.copy()

    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    conn = AsyncMock()
    conn.execute_write.side_effect = run
    return lua, GameState(conn)


@pytest.mark.parametrize("response", ["POSITIVE", "NEGATIVE"])
def test_turn_63_delegation_only_responds_once(encounter, response):
    lua, game = encounter
    (first,) = asyncio.run(game.get_diplomacy_sessions())
    assert first.buttons == "非常欢迎您的代表团。;我们的首都目前不对访客开放。;再见"
    result = asyncio.run(game.diplomacy_respond(6, response))
    assert "SESSION_CLOSED" in result
    assert lua.globals().replies == lua.globals().closes == 1
    assert lua.globals().lastReply == response
    assert lua.globals().resets == 0
    assert not asyncio.run(game.get_diplomacy_sessions())


def test_farewell_after_cinema_transition_does_not_repeat_the_answer(encounter):
    lua, game = encounter
    lua.execute("""
        local reply = onReply
        function onReply()
            reply()
            cinema = true
        end
        local lookup = ContextPtr.LookUpControl
        function ContextPtr:LookUpControl(path)
            if cinema and path:find("/ConversationContainer") then
                cinema = false
                return {IsHidden=function() return true end}
            end
            return lookup(self, path)
        end
    """)
    assert "SESSION_CLOSED" in asyncio.run(game.diplomacy_respond(6, "POSITIVE"))
    assert lua.globals().replies == lua.globals().closes == 1


def test_existing_farewell_needs_no_add_response(encounter):
    lua, game = encounter
    lua.execute('farewell = "Goodbye"; onReply()')
    (current,) = asyncio.run(game.get_diplomacy_sessions())
    assert current.buttons == "GOODBYE"
    assert asyncio.run(game.diplomacy_respond(6, "POSITIVE")) == "SESSION_CLOSED"
    assert lua.globals().replies == 0
    assert lua.globals().closes == 1


def test_delayed_farewell_resumes_turn_without_a_second_end_turn(encounter):
    lua, game = encounter
    lua.execute("onReply()")
    game._pending_end_turn = True
    game._pending_end_turn_from = 63
    game.conn.execute_read.side_effect = [["63"], ["64"]]
    message, turn = asyncio.run(_check_mid_turn_diplomacy(game, 63))
    assert message is None and turn == 64
    assert lua.globals().replies == 0 and lua.globals().closes == 1
    assert all(
        "ACTION_ENDTURN" not in call.args[0]
        for call in game.conn.execute_write.await_args_list
    )


def test_slow_ai_after_farewell_keeps_pending_turn(encounter):
    lua, game = encounter
    lua.execute("onReply()")
    game._pending_end_turn = True
    game._pending_end_turn_from = 63
    game.conn.execute_read.return_value = ["63"]
    message, turn = asyncio.run(_check_mid_turn_diplomacy(game, 63))
    assert "resume" in message and turn is None
    assert game._pending_end_turn and game._pending_end_turn_from == 63
    assert lua.globals().closes == 1


@pytest.mark.parametrize(
    "setup",
    [
        'speech = "太好了！"; onReply = function() end',
        'onReply = function() choices = {button("选择另一项"), button(farewell)} end',
        "onReply = function() choices = {button(farewell, false, true)} end",
        "onReply = function() choices = {} end",
        "onReply = function() choices = {button(farewell)}; cinema = true end",
    ],
)
def test_speech_or_missing_controls_cannot_end_an_exchange(encounter, setup):
    lua, game = encounter
    lua.execute(setup)
    assert "SESSION_CONTINUES" in asyncio.run(game.diplomacy_respond(6, "POSITIVE"))
    assert lua.globals().replies == 1
    assert lua.globals().closes == 0


@pytest.mark.parametrize(
    "setup, response, reason",
    [
        ("", "EXIT", "CHOICES_PENDING"),
        ("onReply(); trade = true", "EXIT", "DEAL_VIEW"),
        ("trade = true", "POSITIVE", "DEAL_VIEW"),
        ("onReply(); cinema = true", "EXIT", "NOT_READY"),
        ('onReply(); speaker = "另一位领袖说"', "POSITIVE", "NOT_READY"),
        ("choices = {}", "NEGATIVE", "NOT_READY"),
    ],
)
def test_conversation_cannot_bypass_another_screen(encounter, setup, response, reason):
    lua, game = encounter
    lua.execute(setup)
    assert reason in asyncio.run(game.diplomacy_respond(6, response))
    assert lua.globals().replies == lua.globals().closes == 0


def test_new_session_before_reply_is_not_answered(encounter):
    lua, game = encounter
    execute = game.conn.execute_write.side_effect

    def changed(script):
        if "DiplomacyManager.AddResponse(" in script:
            lua.execute("sid = 7")
        return execute(script)

    game.conn.execute_write.side_effect = changed
    assert "SESSION_CHANGED" in asyncio.run(game.diplomacy_respond(6, "POSITIVE"))
    assert lua.globals().replies == lua.globals().closes == 0


@pytest.mark.parametrize(
    "change", ["sid = 9", "trade = true", 'choices = {button("继续对话")}']
)
def test_revalidate_immediately_before_auto_close(encounter, change):
    lua, game = encounter
    execute = game.conn.execute_write.side_effect

    def changed(script):
        if "DiplomacyManager.CloseSession(sid)" in script and lua.globals().replies:
            lua.execute(change)
        return execute(script)

    game.conn.execute_write.side_effect = changed
    assert "SESSION_CLOSED" not in asyncio.run(game.diplomacy_respond(6, "POSITIVE"))
    assert lua.globals().replies == 1
    assert lua.globals().closes == lua.globals().resets == 0


def test_session_closed_by_engine_leaves_next_leader_visible(encounter):
    lua, game = encounter
    lua.execute("onReply = function() sid = -1 end")
    assert "SESSION_CLOSED" in asyncio.run(game.diplomacy_respond(6, "POSITIVE"))
    assert lua.globals().replies == 1
    assert lua.globals().closes == lua.globals().resets == 0


def test_changed_choices_within_one_session_are_not_answered(encounter):
    lua, game = encounter
    run = game.conn.execute_write.side_effect

    def changed(script):
        if "DiplomacyManager.AddResponse(" in script:
            lua.execute('choices={button("你愿意为此付费吗？"),button("拒绝")}')
        return run(script)

    game.conn.execute_write.side_effect = changed
    assert "CHOICES_CHANGED" in asyncio.run(game.diplomacy_respond(6, "POSITIVE"))
    assert lua.eval("replies==0 and closes==0")
