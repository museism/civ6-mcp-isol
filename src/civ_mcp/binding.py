"""Persistent one-to-one ownership of a Civ VI game by a Codex thread."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from civ_mcp.save_identity import read_save_identity
from civ_mcp.settings import env_flag

SAVE_PREFIX = re.compile(r"[0-9]{4}(?:-[0-9]{2}){4,5}_")


class BindingError(RuntimeError):
    """Do not retry, log into a game, or attempt automatic recovery."""


def strict_mode() -> bool:
    return env_flag("CIV_MCP_BIND_SESSION")


@dataclass(frozen=True)
class GameKey:
    civ: str
    game_seed: int
    map_seed: int

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[a-z][a-z0-9_]*", self.civ) or self.civ in {
            "unknown",
            "random",
            "none",
        }:
            raise BindingError("无法确认当前文明，未绑定。")
        for seed in (self.game_seed, self.map_seed):
            if type(seed) is not int or not -(2**31) <= seed < 2**31:
                raise BindingError("无法确认当前对局的游戏种子和地图种子，未绑定。")

    @classmethod
    def from_lines(cls, lines: list[str]) -> GameKey:
        records = [line.split("|") for line in lines if line.startswith("CIV6_BIND|")]
        if len(records) == 1 and len(records[0]) == 4:
            _, civ, game, world = records[0]
            if civ.startswith("CIVILIZATION_") and all(
                re.fullmatch("-?[0-9]+", s) for s in (game, world)
            ):
                try:
                    return cls(
                        civ.removeprefix("CIVILIZATION_").lower(), int(game), int(world)
                    )
                except ValueError:
                    pass
        raise BindingError("未能确认对局身份。请先进入地图，再调用 get_game_overview。")


@dataclass(frozen=True)
class SaveScope:
    thread_id: str
    game: GameKey
    run_id: str
    prefix: str

    @property
    def game_seed(self) -> int:
        return self.game.game_seed

    @property
    def map_seed(self) -> int:
        return self.game.map_seed

    def owns_file(self, path: Path) -> bool:
        suffix = path.stem[len(self.prefix) :].casefold()
        return (
            path.name.startswith(self.prefix)
            and bool(suffix.strip())
            and not SAVE_PREFIX.match(suffix)
            and not suffix.endswith(".civ6save")
            and path.suffix.lower() == ".civ6save"
            and read_save_identity(path)
            == (self.game.civ, self.game_seed, self.map_seed)
        )

    def check(self, actual: GameKey) -> None:
        if actual != self.game:
            raise BindingError(
                "当前游戏与本会话绑定的对局不符。请切回原局，或为新局新建会话。"
            )


_active: ContextVar[SaveScope | None] = ContextVar("civ6_scope", default=None)


def current_scope(*, required: bool = True) -> SaveScope | None:
    scope = _active.get()
    if scope is None and required and strict_mode():
        raise BindingError(
            "本会话还没有绑定对局。请进入游戏后先调用 get_game_overview。"
        )
    return scope


@contextmanager
def use_scope(scope: SaveScope) -> Iterator[None]:
    token = _active.set(scope)
    try:
        yield
    finally:
        _active.reset(token)


@dataclass(frozen=True)
class TurnReceipt:
    """A possible ACTION_ENDTURN dispatch. It never proves game acceptance."""

    turn: int
    token: str


class BindingStore:
    """Both directions are unique even if two MCP processes claim simultaneously."""

    def __init__(self, path: Path | None = None):
        self.path = path or Path.home() / ".civ6-mcp" / "bindings.sqlite3"

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
                db.execute("""
                    CREATE TABLE IF NOT EXISTS games (
                        thread_id TEXT PRIMARY KEY NOT NULL,
                        civ TEXT NOT NULL, game_seed INTEGER NOT NULL, map_seed INTEGER NOT NULL,
                        run_id TEXT NOT NULL UNIQUE, prefix TEXT NOT NULL UNIQUE,
                        UNIQUE (civ, game_seed, map_seed)
                    )
                """)
                db.execute("""
                    CREATE TABLE IF NOT EXISTS pending_turns (
                        thread_id TEXT PRIMARY KEY NOT NULL,
                        run_id TEXT NOT NULL UNIQUE,
                        turn INTEGER NOT NULL CHECK(turn >= 0),
                        token TEXT NOT NULL
                    )
                """)
                yield db
        except (sqlite3.Error, OSError) as exc:
            raise BindingError(
                "无法读取或保存会话绑定，已停止访问。请检查本地绑定数据库。"
            ) from exc

    @staticmethod
    def _get(db: sqlite3.Connection, thread_id: str) -> SaveScope | None:
        row = db.execute(
            "SELECT civ, game_seed, map_seed, run_id, prefix FROM games WHERE thread_id = ?",
            (thread_id,),
        ).fetchone()
        if row is None:
            return None
        civ, seed, world, run_id, prefix = row
        if not re.fullmatch(
            r"[a-zA-Z0-9_-]{1,120}", run_id
        ) or not SAVE_PREFIX.fullmatch(prefix):
            raise BindingError("绑定记录格式异常，已停止访问。")
        return SaveScope(thread_id, GameKey(civ, seed, world), run_id, prefix)

    def lookup(self, thread_id: str) -> SaveScope | None:
        with self._db() as db:
            return self._get(db, thread_id)

    def claim(
        self,
        thread_id: str,
        game: GameKey,
        *,
        created_at: datetime | None = None,
        existing_run: str | None = None,
    ) -> SaveScope:
        """Claim once. existing_run is only for a verified, offline legacy migration."""
        if not thread_id or (
            existing_run is not None
            and not re.fullmatch(r"[a-zA-Z0-9_-]{1,120}", existing_run)
        ):
            raise BindingError("缺少有效的会话或记录标识。")
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = self._get(db, thread_id)
            if previous:
                previous.check(game)
                return previous
            if db.execute(
                "SELECT 1 FROM games WHERE civ=? AND game_seed=? AND map_seed=?",
                (game.civ, game.game_seed, game.map_seed),
            ).fetchone():
                raise BindingError("这个对局已经绑定其他会话，请回到原会话继续。")
            # Reserve the local start minute once, inside the same transaction.
            # Reopening the thread always returns the stored name above.
            started = created_at or datetime.now()
            stamp = started.strftime("%Y-%m-%d-%H-%M")
            if db.execute(
                "SELECT 1 FROM games WHERE prefix=?", (stamp + "_",)
            ).fetchone():
                stamp += started.strftime("-%S")
            scope = SaveScope(
                thread_id, game, existing_run or f"match-{stamp}", stamp + "_"
            )
            try:
                db.execute(
                    "INSERT INTO games (thread_id, civ, game_seed, map_seed, run_id, prefix) VALUES (?,?,?,?,?,?)",
                    (
                        thread_id,
                        game.civ,
                        game.game_seed,
                        game.map_seed,
                        scope.run_id,
                        scope.prefix,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise BindingError(
                    "对局时间或记录标识已被占用，未覆盖任何记录。"
                ) from exc
            return scope

    def pending_turn(self, scope: SaveScope) -> TurnReceipt | None:
        """Recover just this binding's unacknowledged request after reconnect."""
        with self._db() as db:
            if self._get(db, scope.thread_id) != scope:
                raise BindingError("对局绑定已变化，不能读取旧回合。")
            row = db.execute(
                "SELECT turn, token FROM pending_turns WHERE thread_id=? AND run_id=?",
                (scope.thread_id, scope.run_id),
            ).fetchone()
        if row is None:
            return None
        turn, token = row
        if (
            type(turn) is not int
            or not 0 <= turn <= 2**31 - 1
            or not isinstance(token, str)
            or not re.fullmatch(r"[a-f0-9]{32}", token)
        ):
            raise BindingError("待核实回合记录异常，已停止提交。")
        return TurnReceipt(turn, token)

    def reserve_turn(self, scope: SaveScope, turn: int) -> TurnReceipt:
        """Commit before sending Lua. A competing process cannot replace the marker."""
        if type(turn) is not int or not 0 <= turn <= 2**31 - 1:
            raise BindingError("TURN_UNCONFIRMED | 请先核对当前回合。")
        receipt = TurnReceipt(turn, uuid4().hex)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            if self._get(db, scope.thread_id) != scope:
                raise BindingError("对局绑定已变化，未提交回合。")
            try:
                db.execute(
                    "INSERT INTO pending_turns(thread_id,run_id,turn,token) VALUES(?,?,?,?)",
                    (scope.thread_id, scope.run_id, turn, receipt.token),
                )
            except sqlite3.IntegrityError as exc:
                raise BindingError(
                    "TURN_PENDING | 存在待核实的结算请求。请用 get_turn_status 核对，未重发。"
                ) from exc
        return receipt

    def finish_turn(self, scope: SaveScope, receipt: TurnReceipt) -> None:
        """Retire this request only. A late callback cannot erase a newer one."""
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            if self._get(db, scope.thread_id) != scope:
                raise BindingError("对局绑定已变化，未改动回合记录。")
            db.execute(
                "DELETE FROM pending_turns WHERE thread_id=? AND run_id=? AND turn=? AND token=?",
                (scope.thread_id, scope.run_id, receipt.turn, receipt.token),
            )
