"""Version and git metadata — computed once at import time."""

import hashlib
import importlib.metadata
import subprocess
from pathlib import Path


def _get_version() -> str:
    try:
        return importlib.metadata.version("civ6-mcp")
    except importlib.metadata.PackageNotFoundError:
        pass
    # Fallback: read from pyproject.toml (uv run doesn't install metadata)
    pyproject = Path(__file__).resolve().parent.parent.parent / "pyproject.toml"
    if pyproject.exists():
        # pyproject.toml is UTF-8 (the description has an em dash). The locale
        # default cannot decode it on CJK Windows code pages such as GBK.
        for line in pyproject.read_text(encoding="utf-8").splitlines():
            if line.strip().startswith("version =") or line.strip().startswith(
                "version="
            ):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return "0.0.0-dev"


def _get_git_sha() -> str:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
    except Exception:
        return ""


def _get_git_describe() -> str:
    """Full version descriptor: tag + commits-since-tag + SHA + dirty flag.

    Example: ``v1.0.4-3-g2630adb-dirty``
    Falls back to short SHA if no tags exist, or empty string.
    """
    try:
        return subprocess.check_output(
            ["git", "describe", "--tags", "--always", "--dirty"],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
    except Exception:
        return ""


def source_id(root: Path | None = None) -> str | None:
    """Label the Python sources, including local edits outside Git's index."""
    folder = root or Path(__file__).parent
    digest = hashlib.sha256()
    try:
        modules = sorted(
            folder.rglob("*.py"), key=lambda p: p.relative_to(folder).as_posix()
        )
        if not modules:
            return None
        for module in modules:
            if module.is_symlink() or not module.resolve().is_relative_to(
                folder.resolve()
            ):
                return None
            data = module.read_bytes().replace(b"\r\n", b"\n")
            digest.update(module.relative_to(folder).as_posix().encode("utf8") + b"\0")
            digest.update(len(data).to_bytes(8, "big"))
            digest.update(data)
    except OSError:
        return None
    return digest.hexdigest()[:12]


def describe_source(started: str | None, now: str | None) -> str:
    if started is None or now is None:
        return "SOURCE_UNKNOWN | 无法核对启动时和当前的服务端源码。"
    if started == now:
        return f"SOURCE_MATCH | 启动时与当前源码一致，版本标记 {started}。"
    return (
        f"SOURCE_CHANGED | 启动时 {started}，当前源码 {now}。"
        "进程启动后源码有更新。建议等当前请求结束，再单独重连这个会话的 MCP。"
    )


VERSION = _get_version()
GIT_SHA = _get_git_sha()
GIT_DESCRIBE = _get_git_describe()
