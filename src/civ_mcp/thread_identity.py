"""Bind one stdio server to a Codex thread, with a one-use shell fallback."""

from __future__ import annotations

import json
import os
import re
import secrets
import stat
import sys
from collections.abc import Mapping
from pathlib import Path
from threading import Lock
from time import monotonic, time
from uuid import UUID

_THREAD_KEYS = (
    "openai/threadId",
    "openai/thread_id",
    "codexThreadId",
    "codex_thread_id",
    "threadId",
    "thread_id",
)
_TTL_SECONDS = 300
_COMMAND = r".\.venv\Scripts\python.exe -m civ_mcp.thread_identity"


def _uuid(value: object) -> str:
    try:
        parsed = UUID(str(value))
    except ValueError:
        raise ValueError("无效的 Codex 线程 UUID。") from None
    if not parsed.int or str(parsed) != str(value).lower():
        raise ValueError("无效的 Codex 线程 UUID。")
    return str(parsed)


def _thread_ids(meta: Mapping | None) -> set[str]:
    """Use only thread fields. The session and turn IDs may change independently."""
    if meta is None:
        meta = {}
    elif not isinstance(meta, Mapping):
        raise ValueError("无法解析 Codex 请求元数据。")
    turn = meta.get("x-codex-turn-metadata")
    if isinstance(turn, str):
        try:
            turn = json.loads(turn)
        except ValueError:
            raise ValueError("无法解析 Codex 回合元数据。") from None
    ids = set()
    for source in (meta, turn):
        if source is not None:
            if not isinstance(source, Mapping):
                raise ValueError("无法解析 Codex 回合元数据。")
            ids.update(
                _uuid(source[k]) for k in _THREAD_KEYS if source.get(k) is not None
            )
    if env := os.environ.get("CODEX_THREAD_ID"):
        ids.add(_uuid(env))
    return ids


def _check_path(path: Path, *, directory: bool) -> os.stat_result:
    """Reject links, including Windows junctions and other reparse points."""
    info = path.lstat()
    reparse = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    if reparse or not (
        stat.S_ISDIR(info.st_mode)
        if directory
        else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    ):
        raise ValueError("配对路径不安全，拒绝使用链接或特殊文件。")
    return info


def _reply_path(nonce: str, *, create: bool = False) -> Path:
    if not re.fullmatch("[0-9a-f]{32}", nonce):
        raise ValueError("无效的配对码。")
    folder = Path.cwd()
    for name in (".tools", "civ6-pairing", nonce):
        folder /= name
        if create:
            try:
                folder.mkdir(mode=0o700)
            except FileExistsError:
                if name == nonce:
                    raise
        _check_path(folder, directory=True)
    return folder / "thread_id"


def _consume_reply(path: Path) -> str | None:
    try:
        info = _check_path(path, directory=False)
    except FileNotFoundError:
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            raise ValueError("配对文件已更换，请重试。")
        raw = stream.read(37)
    path.unlink()
    path.parent.rmdir()
    return _uuid(raw.decode("ascii"))


class ThreadIdentity:
    """The first verified UUID remains fixed for this server's lifetime."""

    def __init__(self) -> None:
        self._thread: str | None = None
        self._nonce: str | None = None
        self._deadline = 0.0
        self._lock = Lock()

    def resolve(self, meta: Mapping | None) -> str:
        with self._lock:
            try:
                return self._resolve(_thread_ids(meta))
            except OSError as exc:
                raise ValueError(f"无法访问工作区内的线程配对文件。{exc}") from exc

    def _resolve(self, ids: set[str]) -> str:
        if self._thread:
            ids.add(self._thread)
        if self._nonce:
            # Retire the challenge on consumption or failure. A malformed reply
            # must not leave the process permanently unable to pair.
            nonce, self._nonce = self._nonce, None
            path = _reply_path(nonce)
            expired = monotonic() >= self._deadline
            reply = _consume_reply(path)
            if reply:
                if not expired:
                    ids.add(reply)
            elif expired or ids:
                path.parent.rmdir()
            else:
                self._nonce = nonce
        if len(ids) > 1:
            raise ValueError("Codex 线程 ID 冲突，拒绝切换。请在原会话中重试。")
        if ids:
            self._thread = ids.pop()
            return self._thread
        if not self._nonce:
            nonce = secrets.token_hex(16)
            _reply_path(nonce, create=True)
            self._nonce = nonce
            self._deadline = monotonic() + _TTL_SECONDS
        raise ValueError(
            "未收到 Codex 线程 ID。请在本会话的项目 PowerShell 中于 5 分钟内运行下方命令，再重试原工具。\n"
            f"{_COMMAND} {self._nonce}"
        )


def main() -> int:
    if len(sys.argv) != 2:
        print(f"用法 {_COMMAND} <nonce>", file=sys.stderr)
        return 2
    try:
        thread = _uuid(os.environ.get("CODEX_THREAD_ID"))
        path = _reply_path(sys.argv[1])
        if time() - path.parent.lstat().st_mtime > _TTL_SECONDS:
            raise ValueError("配对码已过期，请重试原工具获取新配对码。")
        # Create exclusively so a second shell cannot replace the first reply.
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(thread.encode("ascii"))
    except (ValueError, OSError) as exc:
        print(f"Codex 线程配对失败。{exc}", file=sys.stderr)
        return 1
    print("已提交当前线程 ID，请重试原工具。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
