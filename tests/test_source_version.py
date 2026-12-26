"""A server can compare sources without a map or a Git checkout."""

import asyncio
from types import SimpleNamespace

from civ_mcp import server
from civ_mcp.version import source_id


def test_source_id_is_portable_and_sees_uncommitted_changes(tmp_path):
    assert source_id(tmp_path) is None
    module = tmp_path / "sample.py"
    module.write_bytes(b"return_value=1\n")
    original = source_id(tmp_path)
    assert original and len(original) == 12
    module.write_bytes(b"return_value=1\r\n")
    (tmp_path / "unrelated.md").write_text("docs", encoding="utf8")
    assert source_id(tmp_path) == original
    module.write_bytes(b"return_value=2\n")
    assert source_id(tmp_path) != original


def test_no_map_claim_for_version_check(monkeypatch):
    ctx = SimpleNamespace(
        request_context=SimpleNamespace(lifespan_context=SimpleNamespace(scope=None))
    )
    monkeypatch.setattr(server, "_START_SOURCE", "old")
    monkeypatch.setattr(server, "source_id", lambda: "old")
    assert "SOURCE_MATCH" in asyncio.run(server.get_session_binding(ctx))
    monkeypatch.setattr(server, "source_id", lambda: "current")
    result = asyncio.run(server.get_session_binding(ctx))
    assert "SOURCE_CHANGED" in result and "old" in result and "current" in result
    monkeypatch.setattr(server, "source_id", lambda: None)
    assert "SOURCE_UNKNOWN" in asyncio.run(server.get_session_binding(ctx))
