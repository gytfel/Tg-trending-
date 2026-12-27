"""Тесты защитных проверок безопасности (URL, DTD/ENTITY, лимит HTTP, группы, секреты в логах, webhook)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import pytest
from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiohttp import web
from aiohttp.test_utils import TestServer

from bot.ai import AIHub
from bot.ai.providers import AIError, OpenAICompatProvider
from bot.app import _run_webhook
from bot.config import Settings
from bot.db import Database
from bot.formatting import safe_url
from bot.services import Services, report
from bot.services.analyzer import Analyzer
from bot.services.llm import LLM
from bot.services.prices import PriceService
from bot.services.quota import Quota
from bot.services.trending import Trending
from bot.services.ws_prices import ws_stream_url
from bot.sources.base import Asset, Category, NewsItem, SourceResult
from bot.sources.collector import Snapshot
from bot.sources.http import Http, HttpError
from bot.sources.providers.news import parse_feed
from bot.sources.registry import Registry
from tests.test_bot_flow import GROUP, UID, FakeSession, api, msg


def test_safe_url_allows_only_http_https():
    assert safe_url("https://example.com/news?a=1") == "https://example.com/news?a=1"
    assert safe_url("http://example.com/path") == "http://example.com/path"
    assert safe_url("  https://example.com  ") == "https://example.com"
    for bad in (
        None,
        "",
        "javascript:alert(1)",
        "JAVASCRIPT:alert(1)",
        "tg://resolve?domain=evil",
        "file:///etc/passwd",
        "https://example.com/\r\nInjected",
        "not-a-url",
        "https://",
    ):
        assert safe_url(bad) is None


def test_report_drops_unsafe_news_links():
    snap = Snapshot(
        asset=Asset(symbol="BTC"),
        results=[
            SourceResult(
                source_id="x",
                name="X",
                category=Category.NEWS,
                news=[
                    NewsItem("Bad", "javascript:alert(1)", datetime.now(UTC), "Evil"),
                    NewsItem("Good", "https://example.com/ok", datetime.now(UTC), "GoodSrc"),
                ],
            )
        ],
    )
    out = report.news_block(snap)
    assert "javascript:" not in out
    assert "• Bad — Evil" in out
    assert '<a href="https://example.com/ok">Good</a>' in out


def test_parse_feed_blocks_bypassed_doctype_and_entity():
    evil = (
        '<?xml version="1.0"?>'
        '<!DOCTYPE rss [<!ENTITY a "]>"><!ENTITY b "&a;&a;">]>'
        "<rss><channel><item><title>&b;</title><link>https://x</link></item></channel></rss>"
    )
    with pytest.raises(ValueError, match="unsafe XML"):
        parse_feed(evil, "Evil")


async def test_http_rejects_oversized_response():
    async def big(_request):
        return web.Response(text="x" * 2048)

    async def big_err(_request):
        return web.Response(status=500, text="e" * 200_000)

    app = web.Application()
    app.router.add_get("/big", big)
    app.router.add_get("/err", big_err)
    async with TestServer(app) as server:
        http = Http(max_bytes=512)
        try:
            with pytest.raises(HttpError) as exc:
                await http.get_text(str(server.make_url("/big")), ttl=0)
            assert exc.value.status == 413

            with pytest.raises(HttpError) as err_exc:
                await http.get_text(str(server.make_url("/err")), ttl=0)
            assert err_exc.value.status == 500
            assert len(err_exc.value.body) <= 512
        finally:
            await http.close()


async def test_openai_compat_redacts_secrets_in_logs_and_error(caplog):
    secret = "sk-super-secret-123456"

    async def fail(_request):
        return web.Response(status=401, text=f"Invalid key {secret} and Bearer abcdefgh12345678")

    app = web.Application()
    app.router.add_post("/v1/chat/completions", fail)
    async with TestServer(app) as server:
        prov = OpenAICompatProvider("openai", str(server.make_url("/v1")), secret, timeout=5)
        try:
            with caplog.at_level(logging.WARNING), pytest.raises(AIError) as exc:
                await prov.complete("gpt-5", "sys", "hi", max_tokens=10)
            assert secret not in exc.value.body
            assert "abcdefgh12345678" not in exc.value.body
            assert "***" in exc.value.body
            assert secret not in caplog.text
        finally:
            await prov.close()


def test_ws_stream_url_filters_invalid_tickers():
    url = ws_stream_url(["BTC", "eth", "BAD/PATH?x=1", "../hack", "SOL"])
    assert (
        url == "wss://stream.binance.com:9443/stream?streams=btcusdt@miniTicker/ethusdt@miniTicker/solusdt@miniTicker"
    )


async def test_admin_stats_and_health_hidden_in_groups(dispatcher):
    from bot.sources.health import Health

    db = Database(":memory:")
    await db.connect()
    reg = Registry()
    settings = Settings(bot_token="1:TEST", database_path=":memory:", admin_ids=str(UID))
    llm = LLM(AIHub({}), "claude-opus-5-5", "medium", "Trending")
    svc = Services(
        settings=settings,
        db=db,
        http=api(),
        registry=reg,
        llm=llm,
        analyzer=Analyzer(api(), reg, llm),
        prices=PriceService(api(), reg),
        quota=Quota(db, 10, {UID}),
        trending=Trending(db, 12),
        health=Health(),
    )
    dp = dispatcher
    dp.fsm.storage.storage.clear()
    session = FakeSession()
    bot = Bot("1:TEST", session=session, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    try:
        await dp.feed_update(bot, msg("/stats", chat=GROUP), svc=svc)
        await dp.feed_update(bot, msg("/health", chat=GROUP), svc=svc)
        assert session.texts() == []
        await dp.feed_update(bot, msg("/stats"), svc=svc)
        assert "Пользователей" in session.last().text
        await dp.feed_update(bot, msg("/health"), svc=svc)
        assert "Все источники отвечают" in session.last().text
    finally:
        await db.close()


async def test_run_webhook_requires_secret_by_default(dispatcher):
    settings = Settings(
        bot_token="1:TEST",
        webhook_url="https://bot.example.com",
        webhook_secret="",
    )
    bot = Bot("1:TEST", session=FakeSession())
    with pytest.raises(ValueError, match="WEBHOOK_SECRET"):
        await _run_webhook(dispatcher, bot, settings)
