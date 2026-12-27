"""Хранилище на SQLite (aiosqlite) или PostgreSQL (asyncpg): пользователи, лимиты, навыки, слежки, статистика."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import aiosqlite

_PG_PREFIXES = ("postgresql://", "postgres://")
_PLACEHOLDER_RE = re.compile(r"\?")

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id           INTEGER PRIMARY KEY,
    username     TEXT,
    first_name   TEXT,
    plan         TEXT NOT NULL DEFAULT 'free',
    created_at   TEXT NOT NULL,
    last_seen_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS usage (
    user_id INTEGER NOT NULL,
    day     TEXT NOT NULL,
    count   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, day)
);
CREATE TABLE IF NOT EXISTS skills (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL,
    name       TEXT NOT NULL,
    name_key   TEXT NOT NULL,
    content    TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (user_id, name_key)
);
CREATE TABLE IF NOT EXISTS watches (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         INTEGER NOT NULL,
    symbol          TEXT NOT NULL,
    kind            TEXT NOT NULL,   -- above | below | up | down | move | news | listings
    target          REAL NOT NULL,   -- уровень цены или % для up/down/move
    base_price      REAL,            -- цена при создании (для %)
    created_at      TEXT NOT NULL,
    active          INTEGER NOT NULL DEFAULT 1,
    triggered_at    TEXT,
    triggered_price REAL
);
CREATE INDEX IF NOT EXISTS idx_watches_active ON watches (active);
CREATE INDEX IF NOT EXISTS idx_watches_user ON watches (user_id, active);
CREATE TABLE IF NOT EXISTS queries (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL,
    symbol     TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_queries_created ON queries (created_at);
CREATE TABLE IF NOT EXISTS alerts (          -- уже отправленные уведомления о новостях и листингах
    user_id    INTEGER NOT NULL,
    key        TEXT NOT NULL,                -- история новости или листинг: второй раз не шлём
    symbol     TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (user_id, key)
);
CREATE INDEX IF NOT EXISTS idx_alerts_user ON alerts (user_id, symbol, created_at);
CREATE TABLE IF NOT EXISTS kv (               -- настройки, которые админ меняет из бота (модель ИИ)
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tg_channels (     -- правки админа к списку новостных Telegram-каналов
    name       TEXT PRIMARY KEY,             -- имя канала в нижнем регистре
    display    TEXT NOT NULL,                -- как ввёл админ: WatcherGuru
    enabled    INTEGER NOT NULL,             -- 1 — добавлен, 0 — убран из списка по умолчанию
    created_at TEXT NOT NULL
);
"""

PG_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id           BIGINT PRIMARY KEY,
    username     TEXT,
    first_name   TEXT,
    plan         TEXT NOT NULL DEFAULT 'free',
    created_at   TEXT NOT NULL,
    last_seen_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS usage (
    user_id BIGINT NOT NULL,
    day     TEXT NOT NULL,
    count   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, day)
);
CREATE TABLE IF NOT EXISTS skills (
    id         BIGSERIAL PRIMARY KEY,
    user_id    BIGINT NOT NULL,
    name       TEXT NOT NULL,
    name_key   TEXT NOT NULL,
    content    TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (user_id, name_key)
);
CREATE TABLE IF NOT EXISTS watches (
    id              BIGSERIAL PRIMARY KEY,
    user_id         BIGINT NOT NULL,
    symbol          TEXT NOT NULL,
    kind            TEXT NOT NULL,
    target          DOUBLE PRECISION NOT NULL,
    base_price      DOUBLE PRECISION,
    created_at      TEXT NOT NULL,
    active          INTEGER NOT NULL DEFAULT 1,
    triggered_at    TEXT,
    triggered_price DOUBLE PRECISION
);
CREATE INDEX IF NOT EXISTS idx_watches_active ON watches (active);
CREATE INDEX IF NOT EXISTS idx_watches_user ON watches (user_id, active);
CREATE TABLE IF NOT EXISTS queries (
    id         BIGSERIAL PRIMARY KEY,
    user_id    BIGINT NOT NULL,
    symbol     TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_queries_created ON queries (created_at);
CREATE TABLE IF NOT EXISTS alerts (
    user_id    BIGINT NOT NULL,
    key        TEXT NOT NULL,
    symbol     TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (user_id, key)
);
CREATE INDEX IF NOT EXISTS idx_alerts_user ON alerts (user_id, symbol, created_at);
CREATE TABLE IF NOT EXISTS kv (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tg_channels (
    name       TEXT PRIMARY KEY,
    display    TEXT NOT NULL,
    enabled    INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
"""


class DuplicateError(sqlite3.IntegrityError):
    """Единое исключение нарушения уникальности для SQLite и PostgreSQL."""


def is_postgres_dsn(target: str) -> bool:
    return target.strip().lower().startswith(_PG_PREFIXES)


def _to_pg(sql: str) -> str:
    idx = 0

    def repl(_: re.Match[str]) -> str:
        nonlocal idx
        idx += 1
        return f"${idx}"

    return _PLACEHOLDER_RE.sub(repl, sql)


def _pg_rowcount(status: str) -> int:
    last = (status or "").rsplit(" ", 1)[-1]
    return int(last) if last.isdigit() else 0


class _DbDriver(Protocol):
    async def connect(self) -> None: ...
    async def close(self) -> None: ...
    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int: ...
    async def insert_id(self, sql: str, params: tuple[Any, ...] = ()) -> int: ...
    async def fetchone(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None: ...
    async def fetchall(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]: ...
    async def scalar(self, sql: str, params: tuple[Any, ...] = ()) -> Any: ...


class _SqliteDriver:
    def __init__(self, path: str) -> None:
        self.path = path
        self._conn: aiosqlite.Connection | None = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database.connect() не вызван")
        return self._conn

    async def connect(self) -> None:
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self.path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL")
        await self._conn.execute("PRAGMA foreign_keys=ON")
        await self._conn.executescript(SCHEMA)
        await self._conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        cur = await self.conn.execute(sql, params)
        await self.conn.commit()
        return cur.rowcount

    async def insert_id(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        cur = await self.conn.execute(sql, params)
        await self.conn.commit()
        return cur.lastrowid or 0

    async def fetchone(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        async with self.conn.execute(sql, params) as cur:
            row = await cur.fetchone()
        return dict(row) if row is not None else None

    async def fetchall(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        async with self.conn.execute(sql, params) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def scalar(self, sql: str, params: tuple[Any, ...] = ()) -> Any:
        async with self.conn.execute(sql, params) as cur:
            row = await cur.fetchone()
        return row[0] if row is not None else None


class _PostgresDriver:
    def __init__(self, dsn: str, *, pool: Any = None) -> None:
        self.dsn = dsn
        self._pool = pool

    @property
    def pool(self) -> Any:
        if self._pool is None:
            raise RuntimeError("Database.connect() не вызван")
        return self._pool

    async def connect(self) -> None:
        if self._pool is None:
            import asyncpg

            self._pool = await asyncpg.create_pool(self.dsn, min_size=1, max_size=10)
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                for stmt in PG_SCHEMA.split(";"):
                    clean = stmt.strip()
                    if clean:
                        await conn.execute(clean)

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    @staticmethod
    def _wrap_integrity(exc: Exception) -> DuplicateError | None:
        if type(exc).__name__ in ("UniqueViolationError", "ForeignKeyViolationError", "NotNullViolationError"):
            return DuplicateError(str(exc))
        return None

    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        pg_sql = _to_pg(sql)
        async with self.pool.acquire() as conn:
            try:
                status = await conn.execute(pg_sql, *params)
            except Exception as e:
                if wrapped := self._wrap_integrity(e):
                    raise wrapped from e
                raise
        return _pg_rowcount(status)

    async def insert_id(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        pg_sql = _to_pg(sql) + " RETURNING id"
        async with self.pool.acquire() as conn:
            try:
                val = await conn.fetchval(pg_sql, *params)
            except Exception as e:
                if wrapped := self._wrap_integrity(e):
                    raise wrapped from e
                raise
        return int(val or 0)

    async def fetchone(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(_to_pg(sql), *params)
        return dict(row) if row is not None else None

    async def fetchall(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(_to_pg(sql), *params)
        return [dict(r) for r in rows]

    async def scalar(self, sql: str, params: tuple[Any, ...] = ()) -> Any:
        async with self.pool.acquire() as conn:
            return await conn.fetchval(_to_pg(sql), *params)


def now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S")


def today() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d")


@dataclass(slots=True)
class User:
    id: int
    username: str | None
    first_name: str | None
    plan: str
    created_at: str


@dataclass(slots=True)
class Skill:
    id: int
    user_id: int
    name: str
    content: str
    created_at: str


@dataclass(slots=True)
class Watch:
    id: int
    user_id: int
    symbol: str
    kind: str
    target: float
    base_price: float | None
    created_at: str
    active: bool


class Database:
    def __init__(self, path: str = "data/bot.sqlite3", *, driver: _DbDriver | None = None) -> None:
        self.path = path
        self.is_postgres = is_postgres_dsn(path)
        self._driver: _DbDriver = driver or (_PostgresDriver(path) if self.is_postgres else _SqliteDriver(path))

    @property
    def db(self) -> aiosqlite.Connection:
        if isinstance(self._driver, _SqliteDriver):
            return self._driver.conn
        raise RuntimeError("Прямой доступ .db поддерживается только для SQLite")

    async def connect(self) -> None:
        await self._driver.connect()

    async def close(self) -> None:
        await self._driver.close()

    # -- пользователи -------------------------------------------------------------

    async def upsert_user(self, user_id: int, username: str | None, first_name: str | None) -> None:
        ts = now_iso()
        await self._driver.execute(
            """
            INSERT INTO users (id, username, first_name, created_at, last_seen_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                username = excluded.username,
                first_name = excluded.first_name,
                last_seen_at = excluded.last_seen_at
            """,
            (user_id, username, first_name, ts, ts),
        )

    async def get_user(self, user_id: int) -> User | None:
        row = await self._driver.fetchone(
            "SELECT id, username, first_name, plan, created_at FROM users WHERE id = ?", (user_id,)
        )
        return User(**row) if row else None

    async def count_users(self) -> int:
        return int(await self._driver.scalar("SELECT COUNT(*) FROM users") or 0)

    # -- лимиты -------------------------------------------------------------------

    async def get_usage(self, user_id: int, day: str | None = None) -> int:
        val = await self._driver.scalar(
            "SELECT count FROM usage WHERE user_id = ? AND day = ?", (user_id, day or today())
        )
        return int(val) if val is not None else 0

    async def add_usage(self, user_id: int, n: int = 1, day: str | None = None) -> None:
        await self._driver.execute(
            """
            INSERT INTO usage (user_id, day, count) VALUES (?, ?, ?)
            ON CONFLICT(user_id, day) DO UPDATE SET count = usage.count + excluded.count
            """,
            (user_id, day or today(), n),
        )

    async def total_usage(self, user_id: int) -> int:
        val = await self._driver.scalar("SELECT COALESCE(SUM(count), 0) FROM usage WHERE user_id = ?", (user_id,))
        return int(val or 0)

    # -- навыки -------------------------------------------------------------------

    async def list_skills(self, user_id: int) -> list[Skill]:
        rows = await self._driver.fetchall(
            "SELECT id, user_id, name, content, created_at FROM skills WHERE user_id = ? ORDER BY id",
            (user_id,),
        )
        return [Skill(**r) for r in rows]

    async def get_skill(self, user_id: int, skill_id: int) -> Skill | None:
        row = await self._driver.fetchone(
            "SELECT id, user_id, name, content, created_at FROM skills WHERE user_id = ? AND id = ?",
            (user_id, skill_id),
        )
        return Skill(**row) if row else None

    async def skill_exists(self, user_id: int, name: str) -> bool:
        val = await self._driver.scalar(
            "SELECT 1 FROM skills WHERE user_id = ? AND name_key = ?", (user_id, name.casefold())
        )
        return val is not None

    async def add_skill(self, user_id: int, name: str, content: str) -> int:
        return await self._driver.insert_id(
            "INSERT INTO skills (user_id, name, name_key, content, created_at) VALUES (?, ?, ?, ?, ?)",
            (user_id, name, name.casefold(), content, now_iso()),
        )

    async def delete_skill(self, user_id: int, skill_id: int) -> bool:
        return await self._driver.execute("DELETE FROM skills WHERE user_id = ? AND id = ?", (user_id, skill_id)) > 0

    async def count_skills(self, user_id: int) -> int:
        return int(await self._driver.scalar("SELECT COUNT(*) FROM skills WHERE user_id = ?", (user_id,)) or 0)

    # -- слежки -------------------------------------------------------------------

    @staticmethod
    def _watch(row: dict[str, Any]) -> Watch:
        row["active"] = bool(row["active"])
        return Watch(**row)

    _WATCH_COLS = "id, user_id, symbol, kind, target, base_price, created_at, active"

    async def list_watches(self, user_id: int) -> list[Watch]:
        rows = await self._driver.fetchall(
            f"SELECT {self._WATCH_COLS} FROM watches WHERE user_id = ? AND active = 1 ORDER BY id",
            (user_id,),
        )
        return [self._watch(r) for r in rows]

    async def active_watches(self) -> list[Watch]:
        rows = await self._driver.fetchall(f"SELECT {self._WATCH_COLS} FROM watches WHERE active = 1")
        return [self._watch(r) for r in rows]

    async def add_watch(self, user_id: int, symbol: str, kind: str, target: float, base_price: float | None) -> int:
        return await self._driver.insert_id(
            "INSERT INTO watches (user_id, symbol, kind, target, base_price, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (user_id, symbol, kind, target, base_price, now_iso()),
        )

    async def delete_watch(self, user_id: int, watch_id: int) -> bool:
        return (
            await self._driver.execute(
                "UPDATE watches SET active = 0 WHERE user_id = ? AND id = ? AND active = 1", (user_id, watch_id)
            )
            > 0
        )

    async def mark_triggered(self, watch_id: int, price: float) -> bool:
        return (
            await self._driver.execute(
                "UPDATE watches SET active = 0, triggered_at = ?, triggered_price = ? WHERE id = ? AND active = 1",
                (now_iso(), price, watch_id),
            )
            > 0
        )

    async def deactivate_user_watches(self, user_id: int) -> None:
        await self._driver.execute("UPDATE watches SET active = 0 WHERE user_id = ?", (user_id,))

    async def find_watch(self, user_id: int, symbol: str, kind: str) -> Watch | None:
        row = await self._driver.fetchone(
            f"SELECT {self._WATCH_COLS} FROM watches WHERE user_id = ? AND symbol = ? AND kind = ? AND active = 1",
            (user_id, symbol, kind),
        )
        return self._watch(row) if row else None

    async def watches_of(self, kinds: tuple[str, ...]) -> list[Watch]:
        marks = ", ".join("?" * len(kinds))
        rows = await self._driver.fetchall(
            f"SELECT {self._WATCH_COLS} FROM watches WHERE active = 1 AND kind IN ({marks})", kinds
        )
        return [self._watch(r) for r in rows]

    # -- уведомления о новостях и листингах ----------------------------------------------

    async def add_alert(self, user_id: int, key: str, symbol: str) -> bool:
        """Запомнить отправку. False — это уведомление пользователь уже получал."""
        return (
            await self._driver.execute(
                "INSERT INTO alerts (user_id, key, symbol, created_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(user_id, key) DO NOTHING",
                (user_id, key, symbol, now_iso()),
            )
            > 0
        )

    async def count_alerts(self, user_id: int, symbol: str, since: str) -> int:
        val = await self._driver.scalar(
            "SELECT COUNT(*) FROM alerts WHERE user_id = ? AND symbol = ? AND created_at >= ?", (user_id, symbol, since)
        )
        return int(val or 0)

    async def count_watches(self, user_id: int) -> int:
        val = await self._driver.scalar("SELECT COUNT(*) FROM watches WHERE user_id = ? AND active = 1", (user_id,))
        return int(val or 0)

    # -- настройки из бота ---------------------------------------------------------------

    async def get_kv(self, key: str) -> str | None:
        row = await self._driver.fetchone("SELECT value FROM kv WHERE key = ?", (key,))
        return row["value"] if row else None

    async def set_kv(self, key: str, value: str | None) -> None:
        """None — удалить (вернуть настройку из .env)."""
        if value is None:
            await self._driver.execute("DELETE FROM kv WHERE key = ?", (key,))
        else:
            await self._driver.execute(
                "INSERT INTO kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    # -- новостные Telegram-каналы ---------------------------------------------------

    async def tg_channel_overrides(self) -> dict[str, tuple[str, bool]]:
        """Имя в нижнем регистре -> (как писать, включён ли)."""
        rows = await self._driver.fetchall("SELECT name, display, enabled FROM tg_channels")
        return {r["name"]: (r["display"], bool(r["enabled"])) for r in rows}

    async def set_tg_channel(self, display: str, enabled: bool) -> None:
        await self._driver.execute(
            "INSERT INTO tg_channels (name, display, enabled, created_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(name) DO UPDATE SET display = excluded.display, enabled = excluded.enabled",
            (display.lower(), display, int(enabled), now_iso()),
        )

    # -- статистика запросов --------------------------------------------------------

    async def log_query(self, user_id: int, symbol: str) -> None:
        await self._driver.execute(
            "INSERT INTO queries (user_id, symbol, created_at) VALUES (?, ?, ?)", (user_id, symbol, now_iso())
        )

    async def trending(self, since: str, limit: int = 4) -> list[str]:
        rows = await self._driver.fetchall(
            """
            SELECT symbol FROM queries WHERE created_at >= ?
            GROUP BY symbol
            ORDER BY COUNT(DISTINCT user_id) DESC, COUNT(*) DESC, MAX(created_at) DESC
            LIMIT ?
            """,
            (since, limit),
        )
        return [r["symbol"] for r in rows]

    # -- обслуживание ----------------------------------------------------------------

    async def prune(self, *, queries_days: int = 30, alerts_days: int = 14) -> tuple[int, int]:
        """Удаляет старую историю запросов и отправленных алертов, чтобы БД не росла бесконечно."""
        now = datetime.now(UTC)
        q_cutoff = (now - timedelta(days=queries_days)).strftime("%Y-%m-%dT%H:%M:%S")
        a_cutoff = (now - timedelta(days=alerts_days)).strftime("%Y-%m-%dT%H:%M:%S")
        deleted_q = await self._driver.execute("DELETE FROM queries WHERE created_at < ?", (q_cutoff,))
        deleted_a = await self._driver.execute("DELETE FROM alerts WHERE created_at < ?", (a_cutoff,))
        return deleted_q, deleted_a
