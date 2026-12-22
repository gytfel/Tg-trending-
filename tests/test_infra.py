"""Тесты инфраструктуры: Redis-кеш и блокировки, AI/HTTP L2, перезапуск отчётов, webhook и run_mode."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass

import pytest
from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.fsm.storage.redis import RedisStorage
from aiohttp.test_utils import TestClient, TestServer

from bot.ai import AIHub
from bot.app import build_storage, build_webhook_app, webhook_endpoint
from bot.cache import Cache
from bot.config import Settings
from bot.db import Database
from bot.query_parser import parse_query
from bot.services import Services
from bot.services.analyzer import Analyzer
from bot.services.llm import LLM
from bot.services.prices import PriceService
from bot.services.progress import Progress
from bot.services.quota import Quota
from bot.services.swarm import Swarm
from bot.services.trending import Trending
from bot.sources.http import Http
from bot.sources.registry import Registry
from tests.conftest import FakeHttp
from tests.test_bot_flow import UID, FakeSession, api, cb, msg


class FakeRedis:
    """Минимальный async-совместимый Redis в памяти (для Cache, HTTP, AI, отчётов и блокировок)."""

    def __init__(self) -> None:
        self.store: dict[str, tuple[str, float | None]] = {}
        self.now = 1000.0
        self.closed = False
        self.fail = False

    def _alive(self, key: str) -> str | None:
        hit = self.store.get(key)
        if hit is None:
            return None
        val, exp = hit
        if exp is not None and exp <= self.now:
            self.store.pop(key, None)
            return None
        return val

    async def ping(self) -> bool:
        if self.fail:
            raise ConnectionError("redis down")
        return True

    async def get(self, key: str) -> str | None:
        if self.fail:
            raise ConnectionError("redis down")
        return self._alive(key)

    async def set(self, key: str, value: str, *, px: int | None = None, nx: bool = False):
        if self.fail:
            raise ConnectionError("redis down")
        if nx and self._alive(key) is not None:
            return False
        exp = (self.now + px / 1000.0) if px is not None else None
        self.store[key] = (value, exp)
        return True

    async def eval(self, script: str, numkeys: int, key: str, token: str):
        if self.fail:
            raise ConnectionError("redis down")
        if self._alive(key) == token:
            self.store.pop(key, None)
            return 1
        return 0

    async def aclose(self) -> None:
        self.closed = True


async def test_cache_json_ttl_locks_and_degradation():
    r = FakeRedis()
    c = Cache(r)
    assert c.enabled and await c.ping()

    # пустые/falsy значения не путаются с cache miss
    for empty in ([], {}, "", 0, False):
        await c.set_json("k", empty, ttl=10)
        assert await c.get_json("k") == (True, empty)

    # несериализуемый Python-объект (dataclass) тихо пропускается
    @dataclass
    class _Obj:
        x: int

    assert await c.set_json("bad", [_Obj(1)], ttl=10) is False

    # TTL истекает
    await c.set_json("exp", {"a": 1}, ttl=5)
    r.now += 6
    assert await c.get_json("exp") == (False, None)

    # распределённая блокировка
    tok = await c.acquire_lock("tg:busy:1", ttl=30)
    assert tok is not None
    assert await c.acquire_lock("tg:busy:1", ttl=30) is None
    await c.release_lock("tg:busy:1", "wrong-token")
    assert await c.acquire_lock("tg:busy:1", ttl=30) is None
    await c.release_lock("tg:busy:1", tok)
    assert await c.acquire_lock("tg:busy:1", ttl=30) is not None

    # при сбое Redis — безопасная деградация без исключений
    r.fail = True
    assert not await c.ping()
    assert await c.get_json("k") == (False, None)
    assert await c.set_json("k", {"v": 1}, ttl=10) is False
    assert await c.acquire_lock("tg:busy:2") == "local"


async def test_http_shares_cache_through_redis():
    r = FakeRedis()
    c = Cache(r)
    calls = 0

    async def load():
        nonlocal calls
        calls += 1
        return {"price": 100500}

    h1 = Http(cache=c)
    h2 = Http(cache=c)  # новый процесс / второй инстанс
    assert await h1.memo("btc:spot", 60, load) == {"price": 100500}
    assert await h2.memo("btc:spot", 60, load) == {"price": 100500}
    assert calls == 1  # второй инстанс взял из Redis

    # несериализуемый объект (как list[ModelRef] в ai/routing.py) работает в L1 без падения
    @dataclass(frozen=True)
    class _Ref:
        name: str

    assert await h1.memo("refs", 60, lambda: asyncio.sleep(0, result=[_Ref("a")])) == [_Ref("a")]


class _MockHub(AIHub):
    def __init__(self):
        super().__init__({"ANTHROPIC_API_KEY": "k"})
        self.calls = 0

    async def complete(self, ref, system, prompt, **kw):
        self.calls += 1
        if "верни JSON" in system or "строго JSON-объектом" in system:
            return '{"signal": "positive", "confidence": 80, "headline": "Рост", "points": ["Объём растёт"], "watch": "$100K"}'
        return "Итог аналитика: **BTC** стабилен."


async def test_analyzer_shares_ai_and_swarm_cache_via_redis(registry):
    r = FakeRedis()
    c = Cache(r)
    http = api()
    reg = Registry()
    for sid in ("binance", "coingecko", "fear_greed"):
        reg.add(registry.get(sid))

    hub1 = _MockHub()
    llm1 = LLM(hub1, "claude-opus-5-5", "medium", "Trending")
    sw1 = Swarm(hub1, default_model="claude-haiku-5-5", bot_name="Trending", mode="always")
    a1 = Analyzer(http, reg, llm1, swarm=sw1, ai_cache_seconds=120, cache=c)

    q = parse_query("разбери BTC", [])
    res1 = await a1.analyze(q, [], Progress())
    calls_after_first = hub1.calls
    assert calls_after_first >= 2 and "Итог аналитика:" in res1.text

    # Второй Analyzer (как после рестарта процесса или на другом воркере)
    hub2 = _MockHub()
    llm2 = LLM(hub2, "claude-opus-5-5", "medium", "Trending")
    sw2 = Swarm(hub2, default_model="claude-haiku-5-5", bot_name="Trending", mode="always")
    a2 = Analyzer(http, reg, llm2, swarm=sw2, ai_cache_seconds=120, cache=c)
    res2 = await a2.analyze(q, [], Progress())
    assert hub2.calls == 0  # ни рой, ни главный аналитик не вызывались повторно
    assert "Итог аналитика:" in res2.text and "Рой агентов" in res2.text


async def test_reports_and_busy_lock_survive_restart_with_redis(registry, dispatcher):
    redis = FakeRedis()
    cache = Cache(redis)
    db = Database(":memory:")
    await db.connect()
    reg = Registry()
    for sid in ("binance", "coingecko", "fear_greed", "coingecko_markets", "binance_klines"):
        reg.add(registry.get(sid))

    def make_svc(http: FakeHttp) -> Services:
        settings = Settings(bot_token="1:TEST", database_path=":memory:", admin_ids=str(UID), report_style="card")
        llm = LLM(AIHub({}), "claude-opus-5-5", "medium", "Trending")
        return Services(
            settings=settings,
            db=db,
            http=http,
            registry=reg,
            llm=llm,
            analyzer=Analyzer(http, reg, llm, deadline=3, cache=cache),
            prices=PriceService(http, reg),
            quota=Quota(db, 10, {UID}),
            trending=Trending(db, 12),
            cache=cache,
        )

    dp = dispatcher
    dp.fsm.storage.storage.clear()
    session = FakeSession()
    bot = Bot("1:TEST", session=session, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    try:
        svc1 = make_svc(api())
        await dp.feed_update(bot, msg("разбери BTC"), svc=svc1)
        msg_id = max(svc1.reports)[1]

        # Имитируем перезапуск: свежий Services без памяти reports/last, но с тем же Redis
        svc2 = make_svc(api())
        assert svc2.reports == {} and svc2.last == {}

        # 1) «📋 Подробно» и «📊 Источники» на сообщении до рестарта работают из Redis
        await dp.feed_update(bot, cb("rp:details", message_id=msg_id), svc=svc2)
        assert "✱ <b>Bitcoin</b> · BTC · #1" in session.last().text
        await dp.feed_update(bot, cb("rp:sources", message_id=msg_id), svc=svc2)
        assert "📊 <b>Кто ответил</b>" in session.last().text
        await dp.feed_update(bot, cb("rp:refresh", message_id=msg_id), svc=svc2)
        assert (await svc2.quota.status(UID)).used == 2

        # 2) Распределённая блокировка не пускает параллельный разбор с другого воркера
        tok = await svc1.acquire_busy(UID)
        assert tok is not None
        await dp.feed_update(bot, msg("ETH"), svc=svc2)
        assert "Ещё разбираю прошлый запрос" in session.last().text
        await svc1.release_busy(UID, tok)
        assert await svc2.acquire_busy(UID) is not None
    finally:
        await db.close()


async def test_build_storage_and_settings_validation():
    assert isinstance(build_storage(Settings(bot_token="1:T")), MemoryStorage)
    st = build_storage(Settings(bot_token="1:T", redis_url="redis://localhost:6379/0"))
    assert isinstance(st, RedisStorage)
    await st.close()

    assert Settings(bot_token="1:T", run_mode="web").effective_run_mode == "updates"
    assert Settings(bot_token="1:T", run_mode="worker").effective_run_mode == "worker"
    with pytest.raises(ValueError, match="RUN_MODE"):
        _ = Settings(bot_token="1:T", run_mode="broken").effective_run_mode


def test_webhook_endpoint_parsing():
    assert webhook_endpoint("https://bot.example.com", "/webhook") == ("https://bot.example.com/webhook", "/webhook")
    assert webhook_endpoint("https://bot.example.com/", "tg/hook") == ("https://bot.example.com/tg/hook", "/tg/hook")
    assert webhook_endpoint("https://bot.example.com/custom/hook/", "/webhook") == (
        "https://bot.example.com/custom/hook",
        "/custom/hook",
    )
    with pytest.raises(ValueError, match="WEBHOOK_URL"):
        webhook_endpoint("bot.example.com", "/webhook")


async def test_webhook_http_server_verifies_secret_and_processes_update(registry, dispatcher):
    db = Database(":memory:")
    await db.connect()
    reg = Registry()
    for sid in ("binance", "coingecko", "fear_greed", "coingecko_markets", "binance_klines"):
        reg.add(registry.get(sid))
    settings = Settings(
        bot_token="1:TEST",
        database_path=":memory:",
        webhook_url="https://bot.example.com",
        webhook_path="/tg-hook",
        webhook_secret="top-secret",
        health_path="/healthz",
    )
    llm = LLM(AIHub({}), "claude-opus-5-5", "medium", "Trending")
    svc = Services(
        settings=settings,
        db=db,
        http=api(),
        registry=reg,
        llm=llm,
        analyzer=Analyzer(api(), reg, llm),
        prices=PriceService(api(), reg),
        quota=Quota(db, 4, set()),
        trending=Trending(db, 12),
    )
    dp = dispatcher
    dp.fsm.storage.storage.clear()
    session = FakeSession()
    bot = Bot("1:TEST", session=session, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    app, public_url, route_path = build_webhook_app(dp, bot, settings, svc=svc)
    assert public_url == "https://bot.example.com/tg-hook" and route_path == "/tg-hook"

    async with TestClient(TestServer(app)) as client:
        h = await client.get("/healthz")
        assert h.status == 200 and await h.json() == {"ok": True, "mode": "webhook"}

        upd = msg("/start").model_dump(mode="json", exclude_none=True)
        bad = await client.post("/tg-hook", json=upd, headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"})
        assert bad.status == 401

        ok = await client.post("/tg-hook", json=upd, headers={"X-Telegram-Bot-Api-Secret-Token": "top-secret"})
        assert ok.status == 200

        # Фоновая обработка апдейта отвечает /start меню
        deadline = time.monotonic() + 2.0
        while not session.texts() and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert session.texts() and "ИИ-аналитик" in session.last().text

    await db.close()
