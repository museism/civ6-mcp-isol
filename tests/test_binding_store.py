"""Check durable, exclusive bindings without starting a game or a server."""

import asyncio
import json
import re
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from threading import Barrier
from uuid import uuid4

import pytest
from test_save_identity import _game, _host, _map, _save

from civ_mcp.binding import (
    BindingError,
    BindingStore,
    GameKey,
    current_scope,
    use_scope,
)

GAME = GameKey("china", 452367545, 452367546)
OTHER = GameKey("china", 452367545, -12)
FIRST, SECOND = str(uuid4()), str(uuid4())
RECORD = "CIV6_BIND|CIVILIZATION_CHINA|452367545|452367546"


@pytest.fixture
def store(tmp_path):
    return BindingStore(tmp_path / "state" / "bindings.sqlite3")


def test_each_thread_and_each_game_has_one_owner(store):
    assert store.lookup(FIRST) is None
    first = store.claim(FIRST, GAME)
    assert store.claim(FIRST, GAME) == first
    with pytest.raises(BindingError):
        store.claim(FIRST, OTHER)
    with pytest.raises(BindingError):
        store.claim(SECOND, GAME)
    assert store.lookup(SECOND) is None
    second = store.claim(SECOND, OTHER)
    assert store.lookup(FIRST) == first
    assert store.lookup(SECOND) == second
    assert first.prefix != second.prefix and first.run_id != second.run_id
    assert re.fullmatch(r"\d{4}-\d\d-\d\d-\d\d-\d\d_", first.prefix)


def test_creation_minute_is_fixed_and_seconds_only_resolve_collisions(store):
    first = store.claim(FIRST, GAME, created_at=datetime(2026, 1, 2, 3, 4, 5))
    assert first.prefix == "2026-01-02-03-04_"
    second = store.claim(SECOND, OTHER, created_at=datetime(2026, 1, 2, 3, 4, 9))
    assert second.prefix == "2026-01-02-03-04-09_"
    later = datetime(2027, 12, 31, 23, 59)
    assert store.claim(FIRST, GAME, created_at=later) == first
    assert store.claim(SECOND, OTHER, created_at=later) == second
    with pytest.raises(BindingError):
        store.claim(
            str(uuid4()),
            GameKey("rome", 7, 8),
            created_at=datetime(2026, 1, 2, 3, 4, 9),
        )


def test_binding_persists_in_a_new_interpreter(store):
    first = store.claim(FIRST, GAME)
    code = """
import json, sys
from pathlib import Path
from civ_mcp.binding import BindingStore, GameKey
store = BindingStore(Path(sys.argv[1]))
game = GameKey.from_lines([sys.argv[3]])
scope = store.claim(sys.argv[2], game)
print(json.dumps([scope.run_id, scope.prefix]))
"""
    output = subprocess.check_output(
        [sys.executable, "-B", "-c", code, str(store.path), FIRST, RECORD],
        text=True,
        timeout=15,
    )
    assert json.loads(output) == [first.run_id, first.prefix]
    assert BindingStore(store.path).lookup(FIRST) == first


def test_legacy_log_can_only_be_adopted_once(store):
    legacy = "granite-flax-praetor-17"
    original = store.claim(FIRST, GAME, existing_run=legacy)
    assert original.run_id == legacy
    assert BindingStore(store.path).claim(FIRST, GAME) == original
    with pytest.raises(BindingError):
        store.claim(SECOND, OTHER, existing_run=legacy)
    assert store.lookup(SECOND) is None


@pytest.mark.parametrize("race", ["same_game", "same_thread", "identical"])
def test_concurrent_claims_are_atomic(store, race):
    count = 6
    gate = Barrier(count, timeout=10)
    contenders = [
        (
            str(uuid4()) if race == "same_game" else FIRST,
            GameKey("china", i, 75) if race == "same_thread" else GAME,
        )
        for i in range(count)
    ]

    def claim(pair):
        client = BindingStore(store.path)
        gate.wait()
        try:
            return client.claim(*pair)
        except BindingError:
            return None

    with ThreadPoolExecutor(max_workers=count) as pool:
        results = list(pool.map(claim, contenders))
    accepted = [result for result in results if result is not None]
    assert len(accepted) == (count if race == "identical" else 1)
    assert len(set(accepted)) == 1
    owner = accepted[0]
    assert store.lookup(owner.thread_id) == owner
    for thread, game in contenders:
        if (thread, game) != (owner.thread_id, owner.game):
            with pytest.raises(BindingError):
                store.claim(thread, game)


def test_identity_from_tuner_retains_both_signed_seeds():
    lines = [
        "UI debug output",
        "CIV6_BIND|CIVILIZATION_GRAN_COLOMBIA|-2147483648|2147483647",
    ]
    assert GameKey.from_lines(lines) == GameKey("gran_colombia", -(2**31), 2**31 - 1)


@pytest.mark.parametrize(
    "lines",
    [
        [],
        ["Loading UnitFlagManager.lua as base file"],
        [RECORD, RECORD],
        [RECORD, "CIV6_BIND|CIVILIZATION_FRANCE|10|11"],
        [RECORD + "|12"],
        ["CIV6_BIND|CHINA|10|11"],
        ["CIV6_BIND|CIVILIZATION_UNKNOWN|0|0"],
        ["CIV6_BIND|CIVILIZATION_RANDOM|1|2"],
        ["CIV6_BIND|CIVILIZATION_NONE|1|2"],
        ["CIV6_BIND|CIVILIZATION_0|1|2"],
        ["CIV6_BIND|CIVILIZATION_CHINA|1_2|3"],
        ["CIV6_BIND|CIVILIZATION_CHINA|1| 3"],
        ["CIV6_BIND|CIVILIZATION_../BAD|10|11"],
        ["CIV6_BIND|CIVILIZATION_CHINA|10"],
        ["CIV6_BIND|CIVILIZATION_CHINA|nil|1"],
        ["CIV6_BIND|CIVILIZATION_CHINA|1|nil"],
        ["CIV6_BIND|CIVILIZATION_CHINA|2147483648|1"],
        ["CIV6_BIND|CIVILIZATION_CHINA|1|-2147483649"],
    ],
)
def test_ambiguous_or_unknown_identity_is_rejected(lines):
    with pytest.raises(BindingError):
        GameKey.from_lines(lines)


@pytest.mark.parametrize("bad_seed", [None, True, 1.5, "7"])
def test_missing_or_coerced_seeds_are_not_keys(bad_seed):
    with pytest.raises(BindingError):
        GameKey("china", 123, bad_seed)


@pytest.mark.parametrize("thread, run", [("", None), (FIRST, ""), (FIRST, "../other")])
def test_invalid_binding_never_claims_game(store, thread, run):
    with pytest.raises(BindingError):
        store.claim(thread, GAME, existing_run=run)
    assert store.claim(SECOND, GAME).thread_id == SECOND


@pytest.mark.parametrize("field", ["prefix", "run_id"])
def test_invalid_persisted_path_component_is_rejected(store, field):
    store.claim(FIRST, GAME)
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute(f"UPDATE games SET {field} = ? WHERE thread_id = ?", ("../x", FIRST))
    with pytest.raises(BindingError):
        store.lookup(FIRST)
    with pytest.raises(BindingError):
        store.claim(FIRST, GAME)


def test_nested_scope_restores_even_after_an_error(store, monkeypatch):
    first = store.claim(FIRST, GAME)
    second = store.claim(SECOND, OTHER)
    monkeypatch.delenv("CIV_MCP_BIND_SESSION", raising=False)
    assert current_scope() is None
    monkeypatch.setenv("CIV_MCP_BIND_SESSION", "1")
    with pytest.raises(BindingError):
        current_scope()
    with use_scope(first):
        with pytest.raises(BindingError), use_scope(second):
            assert current_scope() == second
            current_scope().check(GAME)
        assert current_scope() == first
    with pytest.raises(BindingError):
        current_scope()


def test_concurrent_tasks_and_their_workers_inherit_only_their_scope(
    store, monkeypatch
):
    monkeypatch.setenv("CIV_MCP_BIND_SESSION", "1")
    scopes = [store.claim(FIRST, GAME), store.claim(SECOND, OTHER)]

    async def exercise():
        gate = asyncio.Barrier(2)

        async def worker(scope):
            with use_scope(scope):
                await gate.wait()
                assert current_scope() == scope
                assert await asyncio.to_thread(current_scope) == scope
            with pytest.raises(BindingError):
                current_scope()

        await asyncio.gather(*(worker(scope) for scope in scopes))
        with pytest.raises(BindingError):
            current_scope()

    asyncio.run(exercise())


def test_file_ownership_checks_prefix_extension_and_every_header_field(store, tmp_path):
    scope = store.claim(FIRST, GAME)
    other = store.claim(SECOND, OTHER)
    valid = _save(_host() + (_game() + _map()) * 2)
    path = tmp_path / (scope.prefix + "长安.Civ6Save")
    path.write_bytes(valid)
    assert scope.owns_file(path)
    for name in (
        "长安.Civ6Save",
        "0_MCP_0063.Civ6Save",
        other.prefix + "长安.Civ6Save",
        scope.prefix + ".Civ6Save",
        scope.prefix + other.prefix + "长安.Civ6Save",
        scope.prefix + "长安.Civ6Save.Civ6Save",
        scope.prefix + "长安.Civ6Save.backup",
    ):
        foreign = tmp_path / name
        foreign.write_bytes(valid)
        assert not scope.owns_file(foreign)
    for header in (
        _host(b"CIVILIZATION_FRANCE\0") + (_game() + _map()) * 2,
        _host() + (_game(-10) + _map()) * 2,
        _host() + (_game() + _map(-12)) * 2,
        _host() + _game() * 2,
        b"",
    ):
        path.write_bytes(_save(header))
        assert not scope.owns_file(path)


def test_one_pending_request_per_game_is_durable_and_compare_and_delete(store):
    a, b = store.claim(FIRST, GAME), store.claim(SECOND, OTHER)
    request = store.reserve_turn(a, 28)
    assert BindingStore(store.path).pending_turn(a) == request
    assert store.pending_turn(b) is None
    with pytest.raises(BindingError, match="TURN_PENDING"):
        store.reserve_turn(a, 29)
    store.finish_turn(b, request)
    assert store.pending_turn(a) == request
    store.finish_turn(a, request)
    replacement = store.reserve_turn(a, 28)
    assert replacement != request
    store.finish_turn(a, request)
    assert store.pending_turn(a) == replacement
    store.finish_turn(a, replacement)
    assert store.pending_turn(a) is None


def test_concurrent_reservations_have_one_winner(store):
    scope = store.claim(FIRST, GAME)
    barrier = Barrier(4)

    def submit(_):
        client = BindingStore(store.path)
        barrier.wait()
        try:
            return client.reserve_turn(scope, 28)
        except BindingError as exc:
            assert "TURN_PENDING" in str(exc)
            return None

    with ThreadPoolExecutor(max_workers=4) as pool:
        requests = list(pool.map(submit, range(4)))
    assert [r for r in requests if r] == [store.pending_turn(scope)]


def test_mismatched_scope_cannot_read_or_release_a_turn(store):
    from dataclasses import replace

    scope = store.claim(FIRST, GAME)
    receipt = store.reserve_turn(scope, 78)
    wrong = replace(scope, game=OTHER)
    for operation in (
        lambda: store.pending_turn(wrong),
        lambda: store.reserve_turn(wrong, 78),
        lambda: store.finish_turn(wrong, receipt),
    ):
        with pytest.raises(BindingError):
            operation()
    assert store.pending_turn(scope) == receipt
