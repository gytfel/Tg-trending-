"""Тесты провайдеров Raydium / STON.fi и WebSocket-потока цен для слежек."""

from __future__ import annotations

import asyncio
import json

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from bot.db import Database
from bot.services.prices import PriceService
from bot.services.watches import Watcher
from bot.services.ws_prices import (
    BinancePriceStream,
    BybitPriceStream,
    bybit_subscribe_payloads,
    parse_bybit_ticker,
    parse_mini_ticker,
    ws_stream_url,
)
from bot.sources.base import Asset, NoData
from bot.sources.registry import Registry
from tests.conftest import FakeHttp

SOL_MINT = "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
TON_JETTON = "EQBlqsm144Dq6SjbPI4jjZvA1hqTIP3CvHovbIfW_t-SCALE"


def test_registry_includes_raydium_and_stonfi(registry):
    sol = Asset(symbol="BONK", contract=SOL_MINT, chain="solana")
    ton = Asset(symbol="SCALE", contract=TON_JETTON, chain="ton")
    assert "raydium" in {s.id for s in registry.for_asset(sol)}
    assert "stonfi" in {s.id for s in registry.for_asset(ton)}
    assert "stonfi" not in {s.id for s in registry.for_asset(sol)}
    assert "raydium" not in {s.id for s in registry.for_asset(ton)}
    assert registry.get("raydium").implemented
    assert registry.get("stonfi").implemented
    assert not registry.get("pumpfun").implemented
    assert not registry.get("dedust").implemented


async def test_raydium_stable_pair_and_inverted_pair(registry):
    http = FakeHttp().add(
        "api-v3.raydium.io/pools/info/mint",
        {
            "success": True,
            "data": {
                "count": 2,
                "hasNextPage": False,
                "data": [
                    {
                        "id": "pool-direct",
                        "mintA": {"address": SOL_MINT, "symbol": "BONK"},
                        "mintB": {"address": USDC_MINT, "symbol": "USDC"},
                        "price": 0.000025,
                        "tvl": 500_000,
                        "day": {"volume": 120_000},
                    },
                    {
                        "id": "pool-inverted",
                        "mintA": {"address": USDC_MINT, "symbol": "USDC"},
                        "mintB": {"address": SOL_MINT, "symbol": "BONK"},
                        "price": 50_000,
                        "tvl": 200_000,
                        "day": {"volume": 40_000},
                    },
                ],
            },
        },
    )
    res = await registry.get("raydium").fetch(http, Asset(contract=SOL_MINT, chain="solana"))
    assert len(res.dex_pairs) == 2
    p0, p1 = res.dex_pairs
    assert p0.pair_address == "pool-direct" and p0.price_usd == pytest.approx(0.000025)
    assert p0.liquidity_usd == 500_000 and p0.volume_24h == 120_000
    assert p1.pair_address == "pool-inverted" and p1.price_usd == pytest.approx(1 / 50_000)


async def test_raydium_uses_mint_price_fallback_for_non_stable_quote(registry):
    http = (
        FakeHttp()
        .add(
            "api-v3.raydium.io/pools/info/mint",
            {
                "success": True,
                "data": [
                    {
                        "id": "pool-sol",
                        "mintA": {"address": SOL_MINT, "symbol": "BONK"},
                        "mintB": {"address": "So11111111111111111111111111111111111111112", "symbol": "WSOL"},
                        "price": 0.00000015,
                        "tvl": 900_000,
                        "volumeDay": 300_000,
                    }
                ],
            },
        )
        .add("api-v3.raydium.io/mint/price", {"success": True, "data": {SOL_MINT: "0.000031"}})
    )
    res = await registry.get("raydium").fetch(http, Asset(contract=SOL_MINT, chain="solana"))
    assert res.dex_pairs[0].price_usd == pytest.approx(0.000031)
    assert res.dex_pairs[0].volume_24h == 300_000


async def test_raydium_empty_raises_nodata(registry):
    http = FakeHttp().add("api-v3.raydium.io/pools/info/mint", {"success": True, "data": {"data": []}})
    with pytest.raises(NoData):
        await registry.get("raydium").fetch(http, Asset(contract=SOL_MINT, chain="solana"))


async def test_stonfi_asset_price_and_missing(registry):
    http = FakeHttp().add(
        f"api.ston.fi/v1/assets/{TON_JETTON}",
        {"asset": {"contract_address": TON_JETTON, "symbol": "SCALE", "dex_price_usd": "0.425"}},
    )
    res = await registry.get("stonfi").fetch(http, Asset(contract=TON_JETTON, chain="ton"))
    assert res.market.price == pytest.approx(0.425)

    http_empty = FakeHttp().add(f"api.ston.fi/v1/assets/{TON_JETTON}", {"asset": {"symbol": "SCALE"}})
    with pytest.raises(NoData):
        await registry.get("stonfi").fetch(http_empty, Asset(contract=TON_JETTON, chain="ton"))


def test_ws_stream_url_and_parse_mini_ticker():
    assert ws_stream_url(["ETH", "btc", "BTC"]) == (
        "wss://stream.binance.com:9443/stream?streams=btcusdt@miniTicker/ethusdt@miniTicker"
    )
    msg = json.dumps({"stream": "btcusdt@miniTicker", "data": {"s": "BTCUSDT", "c": "98500.25"}})
    assert parse_mini_ticker(msg) == ("BTC", pytest.approx(98500.25))
    assert parse_mini_ticker(json.dumps({"s": "ETHUSDT", "c": "3400"})) == ("ETH", pytest.approx(3400.0))
    assert parse_mini_ticker(json.dumps({"s": "BTCEUR", "c": "90000"})) is None
    assert parse_mini_ticker("{bad json") is None


async def test_ws_stream_fires_price_watch_once_and_skips_contracts():
    class DummyBot:
        def __init__(self) -> None:
            self.sent: list[tuple[int, str]] = []

        async def send_message(self, chat_id: int, text: str, reply_markup=None):
            self.sent.append((chat_id, text))

    db = Database(":memory:")
    await db.connect()
    try:
        await db.add_watch(1, "BTC", "above", 100_000, 95_000)
        await db.add_watch(1, SOL_MINT, "above", 0.01, 0.005)
        await db.add_watch(1, "FNG", "fg_below", 25, 40)
        bot = DummyBot()
        watcher = Watcher(bot, db, PriceService(FakeHttp(), Registry()))
        stream = BinancePriceStream(watcher, db)
        symbols = await stream.load_watches()
        assert symbols == ["BTC"]  # контракт и FNG не попадают в WS

        assert await stream.handle_message(json.dumps({"data": {"s": "BTCUSDT", "c": "99000"}})) == 0
        assert await stream.handle_message(json.dumps({"data": {"s": "BTCUSDT", "c": "100500"}})) == 1
        assert await stream.handle_message(json.dumps({"data": {"s": "BTCUSDT", "c": "101000"}})) == 0
        assert len(bot.sent) == 1 and "$100" in bot.sent[0][1]
        assert {w.symbol for w in await db.active_watches()} == {SOL_MINT, "FNG"}
    finally:
        await db.close()


def test_bybit_subscribe_payloads_chunks_and_filters():
    symbols = [f"COIN{i}" for i in range(12)] + ["coin0", "../bad", "BAD?X=1"]
    payloads = bybit_subscribe_payloads(symbols)
    assert len(payloads) == 2
    assert payloads[0]["op"] == "subscribe" and len(payloads[0]["args"]) == 10
    assert payloads[1]["op"] == "subscribe" and len(payloads[1]["args"]) == 2
    all_args = payloads[0]["args"] + payloads[1]["args"]
    assert all(a.startswith("tickers.COIN") and a.endswith("USDT") for a in all_args)
    assert len(all_args) == 12


def test_parse_bybit_ticker():
    snap = json.dumps(
        {"topic": "tickers.BTCUSDT", "type": "snapshot", "data": {"symbol": "BTCUSDT", "lastPrice": "91234.50"}}
    )
    assert parse_bybit_ticker(snap) == ("BTC", pytest.approx(91234.5))
    as_list = json.dumps({"topic": "tickers.ETHUSDT", "data": [{"lastPrice": "3456.7"}]})
    assert parse_bybit_ticker(as_list) == ("ETH", pytest.approx(3456.7))
    assert parse_bybit_ticker(json.dumps({"op": "ping", "success": True, "ret_msg": "pong"})) is None
    assert parse_bybit_ticker(json.dumps({"op": "subscribe", "success": True})) is None
    assert parse_bybit_ticker(json.dumps({"topic": "tickers.BTCEUR", "data": {"lastPrice": "80000"}})) is None
    assert parse_bybit_ticker(json.dumps({"topic": "tickers.BTCUSDT", "data": {"symbol": "BTCUSDT"}})) is None
    assert parse_bybit_ticker("{bad json") is None


async def test_bybit_and_binance_double_fire_sends_single_alert():
    class DummyBot:
        def __init__(self) -> None:
            self.sent: list[tuple[int, str]] = []

        async def send_message(self, chat_id: int, text: str, reply_markup=None):
            self.sent.append((chat_id, text))

    db = Database(":memory:")
    await db.connect()
    try:
        await db.add_watch(1, "BTC", "above", 100_000, 95_000)
        await db.add_watch(1, SOL_MINT, "above", 0.01, 0.005)
        await db.add_watch(1, "FNG", "fg_below", 25, 40)
        bot = DummyBot()
        watcher = Watcher(bot, db, PriceService(FakeHttp(), Registry()))
        binance = BinancePriceStream(watcher, db)
        bybit = BybitPriceStream(watcher, db)
        assert await binance.load_watches() == ["BTC"]
        assert await bybit.load_watches() == ["BTC"]

        bybit_msg = json.dumps({"topic": "tickers.BTCUSDT", "data": {"symbol": "BTCUSDT", "lastPrice": "100250"}})
        binance_msg = json.dumps({"data": {"s": "BTCUSDT", "c": "100500"}})
        assert await bybit.handle_message(bybit_msg) == 1
        assert await binance.handle_message(binance_msg) == 0
        assert len(bot.sent) == 1
        assert {w.symbol for w in await db.active_watches()} == {SOL_MINT, "FNG"}
    finally:
        await db.close()


async def test_bybit_stream_run_subscribes_pings_and_fires():
    class DummyBot:
        def __init__(self) -> None:
            self.sent: list[tuple[int, str]] = []
            self.done = asyncio.Event()

        async def send_message(self, chat_id: int, text: str, reply_markup=None):
            self.sent.append((chat_id, text))
            self.done.set()

    received: list[dict] = []
    got_ping = asyncio.Event()

    async def ws_handler(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for msg in ws:
            data = json.loads(msg.data)
            received.append(data)
            if data.get("op") == "subscribe":
                await ws.send_json({"op": "subscribe", "success": True})
            elif data.get("op") == "ping":
                got_ping.set()
                await ws.send_json({"topic": "tickers.BTCUSDT", "data": {"symbol": "BTCUSDT", "lastPrice": "101500"}})
        return ws

    app = web.Application()
    app.router.add_get("/v5/public/spot", ws_handler)
    db = Database(":memory:")
    await db.connect()
    try:
        await db.add_watch(1, "BTC", "above", 100_000, 95_000)
        bot = DummyBot()
        watcher = Watcher(bot, db, PriceService(FakeHttp(), Registry()))
        async with TestServer(app) as server:
            url = str(server.make_url("/v5/public/spot")).replace("http://", "ws://")
            stream = BybitPriceStream(watcher, db, refresh=5.0, ping_interval=0.15, ws_url=url)
            task = asyncio.create_task(stream.run())
            try:
                await asyncio.wait_for(got_ping.wait(), timeout=2.0)
                await asyncio.wait_for(bot.done.wait(), timeout=2.0)
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
        assert {"op": "subscribe", "args": ["tickers.BTCUSDT"]} in received
        assert {"op": "ping"} in received
        assert len(bot.sent) == 1 and "$101" in bot.sent[0][1]
    finally:
        await db.close()
