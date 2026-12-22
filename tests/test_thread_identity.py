"""Isolated Codex metadata and shell pairing, independent of game state."""

import json
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from civ_mcp import thread_identity as ti

FIRST = str(uuid4())
SECOND = str(uuid4())


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.setenv("CODEX_SESSION_ID", SECOND)


def challenge(identity, meta=None):
    with pytest.raises(ValueError) as error:
        identity.resolve(meta)
    match = re.search(
        r"^\.\\\.venv\\Scripts\\python\.exe -m civ_mcp\.thread_identity ([0-9a-f]{32})$",
        str(error.value),
        re.MULTILINE,
    )
    assert match, error.value
    return match[1]


def reply_file(nonce):
    return Path(".tools") / "civ6-pairing" / nonce / "thread_id"


def pair(monkeypatch, *args, thread=FIRST):
    with monkeypatch.context() as sandbox:
        if thread is not None:
            sandbox.setenv("CODEX_THREAD_ID", thread)
        sandbox.setattr(sys, "argv", ["civ_mcp.thread_identity", *args])
        return ti.main()


@pytest.mark.parametrize(
    "key",
    [
        "openai/threadId",
        "openai/thread_id",
        "codexThreadId",
        "codex_thread_id",
        "threadId",
        "thread_id",
    ],
)
def test_pins_metadata_without_writing_files(key):
    identity = ti.ThreadIdentity()
    assert identity.resolve({key: FIRST.upper()}) == FIRST
    assert identity.resolve(None) == FIRST
    assert identity.resolve({"session_id": SECOND, "turn_id": SECOND}) == FIRST
    with pytest.raises(ValueError, match="冲突"):
        identity.resolve({key: SECOND})
    assert identity.resolve(None) == FIRST
    assert not Path(".tools").exists()


@pytest.mark.parametrize("as_string", [False, True])
def test_turn_envelope_and_top_level_fields_must_agree(as_string):
    turn = {"thread_id": FIRST, "turn_id": SECOND}
    meta = {"x-codex-turn-metadata": json.dumps(turn) if as_string else turn}
    identity = ti.ThreadIdentity()
    with pytest.raises(ValueError, match="冲突"):
        identity.resolve({**meta, "threadId": SECOND})
    assert identity.resolve(meta) == FIRST
    assert identity.resolve({**meta, "codex_thread_id": FIRST.upper()}) == FIRST


def test_environment_can_identify_but_cannot_override_a_thread(monkeypatch):
    identity = ti.ThreadIdentity()
    monkeypatch.setenv("CODEX_THREAD_ID", FIRST)
    with pytest.raises(ValueError, match="冲突"):
        identity.resolve({"threadId": SECOND})
    assert identity.resolve(None) == FIRST
    assert identity.resolve({"threadId": FIRST}) == FIRST
    monkeypatch.setenv("CODEX_THREAD_ID", SECOND)
    with pytest.raises(ValueError, match="冲突"):
        identity.resolve(None)
    monkeypatch.delenv("CODEX_THREAD_ID")
    assert identity.resolve({}) == FIRST


@pytest.mark.parametrize(
    "meta",
    [
        {"thread_id": "../bogus"},
        {"threadId": "00000000-0000-0000-0000-000000000000"},
        {"x-codex-turn-metadata": "invalid JSON"},
        {"x-codex-turn-metadata": ["unexpected"]},
        {"x-codex-turn-metadata": {"thread_id": 17}},
    ],
)
def test_invalid_fields_cannot_be_hidden_by_valid_environment(monkeypatch, meta):
    monkeypatch.setenv("CODEX_THREAD_ID", FIRST)
    with pytest.raises(ValueError):
        ti.ThreadIdentity().resolve(meta)


def test_cli_response_is_consumed_once_and_pinned(monkeypatch):
    identity = ti.ThreadIdentity()
    nonce = challenge(identity, {"session_id": FIRST, "turn_id": FIRST})
    assert nonce == challenge(identity)
    # Exercise the advertised module entry point in a separate, temporary cwd.
    result = subprocess.run(
        [sys.executable, "-B", "-m", "civ_mcp.thread_identity", nonce],
        check=False,
        env={
            **os.environ,
            "CODEX_THREAD_ID": FIRST,
            "PYTHONPATH": str(Path(ti.__file__).resolve().parents[1]),
        },
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert pair(monkeypatch, nonce, thread=SECOND) != 0
    assert reply_file(nonce).read_text() == FIRST
    assert identity.resolve({}) == FIRST
    assert not reply_file(nonce).parent.exists()
    assert pair(monkeypatch, nonce) != 0
    assert identity.resolve(None) == FIRST
    with pytest.raises(ValueError, match="冲突"):
        identity.resolve({"openai/threadId": SECOND})


def test_cli_needs_an_active_challenge_and_shell_uuid(monkeypatch):
    identity = ti.ThreadIdentity()
    nonce = challenge(identity)
    assert pair(monkeypatch, nonce, SECOND) != 0
    assert pair(monkeypatch, nonce, thread=None) != 0
    assert pair(monkeypatch, nonce, thread="bad id") != 0
    assert pair(monkeypatch, "../outside") != 0
    assert pair(monkeypatch, "0" * 32) != 0
    assert not reply_file(nonce).exists()
    assert challenge(identity) == nonce


def test_independent_process_challenges_do_not_cross(monkeypatch):
    first, second = ti.ThreadIdentity(), ti.ThreadIdentity()
    nonce1, nonce2 = challenge(first), challenge(second)
    assert nonce1 != nonce2
    assert pair(monkeypatch, nonce1) == 0
    assert challenge(second) == nonce2
    assert pair(monkeypatch, nonce2, thread=SECOND) == 0
    assert first.resolve(None) == FIRST
    assert second.resolve(None) == SECOND


def test_reply_cannot_contradict_new_metadata(monkeypatch):
    identity = ti.ThreadIdentity()
    nonce = challenge(identity)
    assert pair(monkeypatch, nonce) == 0
    with pytest.raises(ValueError, match="冲突"):
        identity.resolve({"threadId": SECOND})
    assert challenge(identity) != nonce


def test_metadata_arriving_before_a_reply_retires_the_challenge(monkeypatch):
    identity = ti.ThreadIdentity()
    nonce = challenge(identity)
    assert identity.resolve({"thread_id": FIRST}) == FIRST
    assert pair(monkeypatch, nonce, thread=SECOND) != 0
    assert identity.resolve(None) == FIRST


def test_malformed_reply_cannot_bind_or_prevent_a_new_challenge(monkeypatch):
    identity = ti.ThreadIdentity()
    nonce = challenge(identity)
    reply_file(nonce).write_bytes(FIRST.encode() + b"extra")
    with pytest.raises(ValueError, match="UUID"):
        identity.resolve(None)
    assert not reply_file(nonce).parent.exists()
    assert pair(monkeypatch, nonce) != 0
    replacement = challenge(identity)
    assert replacement != nonce
    assert pair(monkeypatch, replacement, thread=SECOND) == 0
    assert identity.resolve(None) == SECOND


def test_expired_challenge_or_reply_cannot_lock_an_id(monkeypatch):
    open_slot, filled_slot = ti.ThreadIdentity(), ti.ThreadIdentity()
    first, second = challenge(open_slot), challenge(filled_slot)
    assert pair(monkeypatch, second) == 0
    future = ti.time() + ti._TTL_SECONDS + 5
    later = ti.monotonic() + ti._TTL_SECONDS + 5
    monkeypatch.setattr(ti, "time", lambda: future)
    monkeypatch.setattr(ti, "monotonic", lambda: later)
    assert pair(monkeypatch, first) != 0
    assert challenge(open_slot) != first
    assert challenge(filled_slot) != second
    assert not reply_file(first).parent.exists()
    assert not reply_file(second).parent.exists()


def test_concurrent_callers_consume_the_same_reply_once(monkeypatch):
    identity = ti.ThreadIdentity()
    assert pair(monkeypatch, challenge(identity)) == 0
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(identity.resolve, [None] * 10)) == [FIRST] * 10


@pytest.mark.parametrize(
    ("component", "links"),
    [(".tools", 1), ("civ6-pairing", 1), ("thread_id", 1), ("thread_id", 2)],
)
def test_windows_reparse_points_and_hardlinks_are_rejected(
    monkeypatch, component, links
):
    identity = ti.ThreadIdentity()
    nonce = challenge(identity)
    assert pair(monkeypatch, nonce) == 0
    lstat = Path.lstat

    def substitute(path):
        if path.name == component:
            return SimpleNamespace(
                st_file_attributes=ti.stat.FILE_ATTRIBUTE_REPARSE_POINT
                if links == 1
                else 0,
                st_mode=ti.stat.S_IFREG,
                st_nlink=links,
            )
        return lstat(path)

    monkeypatch.setattr(Path, "lstat", substitute)
    with pytest.raises(ValueError, match="链接"):
        identity.resolve(None)
    assert reply_file(nonce).read_text() == FIRST
