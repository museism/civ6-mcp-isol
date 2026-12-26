"""At-most-once turn submission through an explicit reservation."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from civ_mcp import end_turn
from civ_mcp.game_state import GameState


@pytest.mark.parametrize(
    "receipt,acknowledged,pending",
    [
        (["OK:TURN_ENDED"], True, True),
        (["TURN_BLOCKED|ENDTURN_BLOCKING_PRODUCTION"], False, False),
        (["OK:TURN_ENDED", "TURN_BLOCKED|REFUSED"], False, True),
        (["TURN_BLOCKED|REFUSED", "ERR:unknown"], False, True),
        (["TURN_BLOCKED|REFUSED", "TURN_BLOCKED|REFUSED"], False, True),
        (["OK:TURN_ENDED", "OK:TURN_ENDED"], False, True),
        (["TURN_BLOCKED|"], False, True),
        ([], False, True),
    ],
)
def test_only_one_positive_or_negative_receipt_is_decisive(
    receipt, acknowledged, pending
):
    gs = GameState(AsyncMock())
    gs.get_core_turn = AsyncMock(return_value=207)

    async def send(_):
        assert gs._pending_end_turn and gs._pending_end_turn_from == 207
        return receipt

    gs.conn.execute_write.side_effect = send
    request = end_turn._Preflight(207, None, "CLEAR", False)
    baseline = end_turn._Baseline(None, [])
    report = asyncio.run(end_turn._submit_once(gs, request, baseline))
    assert gs._turn_acknowledged is acknowledged
    assert gs._pending_end_turn is pending
    if pending:
        if not acknowledged:
            assert report.startswith("TURN_CHECK_REQUIRED")
        blocked = asyncio.run(end_turn._submit_once(gs, request, baseline))
        assert blocked.startswith("TURN_CHECK_REQUIRED")
    else:
        assert "ENDTURN_BLOCKING_PRODUCTION" in report
    gs.conn.execute_write.assert_awaited_once()
