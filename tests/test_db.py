import sqlite3

import pytest

from bot.db import Database
from bot.services.quota import Quota
from bot.services.trending import Trending


@pytest.fixture
async def db():
    d = Database(":memory:")
    await d.connect()
    yield d
    await d.close()


async def test_users_and_usage(db):
    await db.upsert_user(1, "alice", "Alice")
    await db.upsert_user(1, "alice2", "Alice")
    u = await db.get_user(1)
    assert u.username == "alice2" and u.plan == "free"
    await db.add_usage(1)
    await db.add_usage(1, 2)
    assert await db.get_usage(1) == 3
    assert await db.total_usage(1) == 3


async def test_quota(db):
    q = Quota(db, daily_limit=4, admins={99})
    await q.spend(1)
    st = await q.status(1)
    assert (st.used, st.left, st.pct) == (1, 3, 75)
    admin = await q.status(99)
    assert admin.unlimited and admin.pct == 100


async def test_skills_unique_case_insensitive(db):
    sid = await db.add_skill(1, "Тейки", "три тейка")
    assert await db.skill_exists(1, "тейки")
    with pytest.raises(sqlite3.IntegrityError):
        await db.add_skill(1, "ТЕЙКИ", "дубль")
    await db.add_skill(2, "тейки", "у другого пользователя можно")
    assert [s.name for s in await db.list_skills(1)] == ["Тейки"]
    assert await db.get_skill(2, sid) is None  # чужой навык не виден
    assert await db.delete_skill(1, sid)
    assert await db.count_skills(1) == 0


async def test_watches(db):
    wid = await db.add_watch(1, "BTC", "above", 120000, 100000)
    await db.add_watch(1, "ETH", "move", 5, 3000)
    assert await db.count_watches(1) == 2
    await db.mark_triggered(wid, 120500)
    assert [w.symbol for w in await db.active_watches()] == ["ETH"]
    assert not await db.delete_watch(2, 2)  # чужая
    assert await db.delete_watch(1, 2)
    assert await db.count_watches(1) == 0


async def test_trending(db):
    for uid, sym in [(1, "SOL"), (2, "SOL"), (3, "SOL"), (1, "PEPE"), (1, "PEPE"), (2, "BTC")]:
        await db.log_query(uid, sym)
    top = await Trending(db, hours=12).top(4)
    assert top[0] == ("SOL", True)
    assert ("BTC", True) in top and ("PEPE", True) in top
    assert top[-1] == ("ETH", False)  # добили популярными


async def test_mark_triggered_is_atomic(db):
    wid = await db.add_watch(1, "BTC", "above", 120000, 100000)
    assert await db.mark_triggered(wid, 121000) is True
    assert await db.mark_triggered(wid, 122000) is False  # повторный тик не отправит дубль


class UniqueViolationError(Exception):
    """Имитация asyncpg.UniqueViolationError."""


class _FakePgConn:
    """Адаптер над sqlite3, эмулирующий интерфейс asyncpg.Connection и $1-параметры."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    class _Tx:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    def transaction(self):
        return self._Tx()

    @staticmethod
    def _prep(sql: str) -> str:
        import re

        out = sql.replace("BIGSERIAL PRIMARY KEY", "INTEGER PRIMARY KEY AUTOINCREMENT")
        out = out.replace("BIGINT", "INTEGER").replace("DOUBLE PRECISION", "REAL")
        return re.sub(r"\$\d+", "?", out)

    async def execute(self, sql: str, *params):
        psql = self._prep(sql)
        try:
            cur = self._conn.execute(psql, params)
        except sqlite3.IntegrityError as e:
            raise UniqueViolationError(str(e)) from e
        self._conn.commit()
        verb = psql.lstrip().split(None, 1)[0].upper()
        if verb == "INSERT":
            return f"INSERT 0 {cur.rowcount}"
        if verb in ("UPDATE", "DELETE"):
            return f"{verb} {cur.rowcount}"
        return verb

    async def fetchval(self, sql: str, *params):
        psql = self._prep(sql)
        try:
            cur = self._conn.execute(psql, params)
        except sqlite3.IntegrityError as e:
            raise UniqueViolationError(str(e)) from e
        row = cur.fetchone()
        cur.close()
        self._conn.commit()
        return row[0] if row else None

    async def fetchrow(self, sql: str, *params):
        row = self._conn.execute(self._prep(sql), params).fetchone()
        return dict(row) if row is not None else None

    async def fetch(self, sql: str, *params):
        return [dict(r) for r in self._conn.execute(self._prep(sql), params).fetchall()]


class _FakePgPool:
    def __init__(self) -> None:
        self.raw = sqlite3.connect(":memory:")
        self.raw.row_factory = sqlite3.Row
        self.closed = False

    class _Acquire:
        def __init__(self, conn) -> None:
            self._conn = _FakePgConn(conn)

        async def __aenter__(self):
            return self._conn

        async def __aexit__(self, *args):
            return False

    def acquire(self):
        return self._Acquire(self.raw)

    async def close(self):
        self.closed = True
        self.raw.close()


def test_postgres_helpers():
    from bot.db import PG_SCHEMA, _pg_rowcount, _to_pg, is_postgres_dsn

    assert is_postgres_dsn("postgresql://u:p@localhost:5432/db")
    assert is_postgres_dsn("postgres://u:p@localhost/db")
    assert not is_postgres_dsn("data/bot.sqlite3")
    assert _to_pg("SELECT * FROM w WHERE user_id = ? AND kind IN (?, ?)") == (
        "SELECT * FROM w WHERE user_id = $1 AND kind IN ($2, $3)"
    )
    assert (_pg_rowcount("INSERT 0 1"), _pg_rowcount("INSERT 0 0"), _pg_rowcount("UPDATE 2")) == (1, 0, 2)
    assert "BIGSERIAL PRIMARY KEY" in PG_SCHEMA and "DOUBLE PRECISION" in PG_SCHEMA and "BIGINT" in PG_SCHEMA


async def test_postgres_driver_end_to_end():
    from bot.db import DuplicateError, _PostgresDriver

    pool = _FakePgPool()
    dsn = "postgresql://tgbot:secret@localhost:5432/tg_trending"
    db = Database(dsn, driver=_PostgresDriver(dsn, pool=pool))
    await db.connect()
    try:
        assert db.is_postgres
        await db.upsert_user(5_000_000_001, "whale", "BigID")
        assert (await db.get_user(5_000_000_001)).username == "whale"
        await db.add_usage(5_000_000_001, 2)
        assert await db.total_usage(5_000_000_001) == 2

        sid = await db.add_skill(1, "Тейки", "тело")
        with pytest.raises(DuplicateError):
            await db.add_skill(1, "тейки", "дубль")
        assert await db.delete_skill(1, sid)
        assert not await db.delete_skill(1, sid)

        wid = await db.add_watch(1, "BTC", "above", 120000.5, 100000.25)
        assert [w.id for w in await db.watches_of(("above",))] == [wid]
        assert await db.mark_triggered(wid, 121000.0) is True
        assert await db.mark_triggered(wid, 121000.0) is False

        assert await db.add_alert(1, "news:1", "BTC") is True
        assert await db.add_alert(1, "news:1", "BTC") is False

        await db.set_kv("llm_model", "gemini:flash")
        assert await db.get_kv("llm_model") == "gemini:flash"
        await db.set_tg_channel("ForkLog", True)
        assert (await db.tg_channel_overrides())["forklog"] == ("ForkLog", True)
        await db.log_query(1, "SOL")
        assert (await Trending(db).top(4))[0] == ("SOL", True)
        await db._driver.execute(
            "INSERT INTO queries (user_id, symbol, created_at) VALUES (?, ?, ?)", (1, "OLD", "2020-01-01T00:00:00")
        )
        await db._driver.execute(
            "INSERT INTO alerts (user_id, key, symbol, created_at) VALUES (?, ?, ?, ?)",
            (1, "old:1", "BTC", "2020-01-01T00:00:00"),
        )
        assert await db.prune() == (1, 1)
        assert await db.prune() == (0, 0)
        assert (await Trending(db).top(4))[0] == ("SOL", True)
    finally:
        await db.close()
        assert pool.closed
