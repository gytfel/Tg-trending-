"""Потоки цен Binance и Bybit Spot WebSocket для почти мгновенных ценовых слежек.

Слушают только тикеры с активными ценовыми слежками (above/below/up/down/move):
- Binance combined stream `@miniTicker`;
- Bybit v5 public spot `tickers.{SYMBOL}USDT` (подписка батчами по 10 топиков).

При отключении или ошибке каждый поток переподключается независимо с
экспоненциальной задержкой; срабатывание атомарно в БД (без дублей), а фоновый
HTTP-опрос Watcher продолжает работать как резервный канал и для контрактов,
метрик и монет вне этих бирж.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import defaultdict
from collections.abc import Iterable

import aiohttp

from bot.db import Database, Watch
from bot.formatting import fmt_price
from bot.services.watches import PRICE_KINDS, Watcher, is_triggered
from bot.sources.base import is_contract, num

log = logging.getLogger(__name__)

WS_URL = "wss://stream.binance.com:9443/stream"
BYBIT_WS_URL = "wss://stream.bybit.com/v5/public/spot"
BYBIT_SUBSCRIBE_CHUNK = 10  # лимит Bybit Spot на число топиков в одном subscribe-запросе
_TICKER_RE = re.compile(r"^[A-Z0-9]{1,15}$")


def _clean_tickers(symbols: Iterable[str]) -> list[str]:
    return sorted({s for x in symbols if (s := (x or "").strip().upper()) and _TICKER_RE.match(s)})


def ws_stream_url(symbols: Iterable[str], base_url: str = WS_URL) -> str:
    clean = _clean_tickers(symbols)
    streams = "/".join(f"{s.lower()}usdt@miniTicker" for s in clean)
    return f"{base_url}?streams={streams}"


def bybit_subscribe_payloads(symbols: Iterable[str], chunk_size: int = BYBIT_SUBSCRIBE_CHUNK) -> list[dict]:
    """Формирует JSON-запросы подписки Bybit v5 Spot с разбивкой по chunk_size топиков."""
    clean = _clean_tickers(symbols)
    size = max(1, chunk_size)
    return [
        {"op": "subscribe", "args": [f"tickers.{s}USDT" for s in clean[i : i + size]]}
        for i in range(0, len(clean), size)
    ]


def parse_mini_ticker(raw: str | bytes) -> tuple[str, float] | None:
    """Извлекает (BASE_SYMBOL, price) из сообщения Binance miniTicker (combined или raw)."""
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    pair = str(data.get("s") or "").upper()
    if not pair.endswith("USDT") or len(pair) <= 4:
        return None
    price = num(data.get("c"))
    if price is None or price <= 0:
        return None
    return pair[:-4], price


def parse_bybit_ticker(raw: str | bytes) -> tuple[str, float] | None:
    """Извлекает (BASE_SYMBOL, price) из сообщения Bybit v5 Spot `tickers.{PAIR}`."""
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    topic = str(payload.get("topic") or "")
    if not topic.startswith("tickers."):
        return None
    data = payload.get("data")
    if isinstance(data, list):
        data = data[0] if data else None
    if not isinstance(data, dict):
        return None
    pair = str(data.get("symbol") or topic.removeprefix("tickers.")).upper()
    if not pair.endswith("USDT") or len(pair) <= 4:
        return None
    price = num(data.get("lastPrice"))
    if price is None or price <= 0:
        return None
    return pair[:-4], price


class _BasePriceStream:
    """Общая логика загрузки ценовых слежек и атомарного срабатывания."""

    def __init__(
        self,
        watcher: Watcher,
        db: Database,
        *,
        refresh: float = 15.0,
        max_streams: int = 100,
        ws_url: str,
    ) -> None:
        self.watcher = watcher
        self.db = db
        self.refresh = refresh
        self.max_streams = max_streams
        self.ws_url = ws_url
        self._watches: dict[str, list[Watch]] = {}

    async def load_watches(self) -> list[str]:
        """Загружает активные ценовые слежки по тикерам (без контрактов и метрик)."""
        rows = await self.db.active_watches()
        grouped: dict[str, list[Watch]] = defaultdict(list)
        for w in rows:
            sym = (w.symbol or "").strip().upper()
            if w.kind in PRICE_KINDS and not is_contract(w.symbol) and _TICKER_RE.match(sym):
                grouped[sym].append(w)
        syms = sorted(grouped)[: self.max_streams]
        self._watches = {s: grouped[s] for s in syms}
        return syms

    async def _dispatch_tick(self, sym: str, price: float) -> int:
        candidates = list(self._watches.get(sym, ()))
        if not candidates:
            return 0
        fired = 0
        fired_ids: set[int] = set()
        for w in candidates:
            if is_triggered(w, price):
                fired_ids.add(w.id)
                fired += await self.watcher._fire(w, price, fmt_price(price))
        if fired_ids:
            left = [w for w in self._watches.get(sym, ()) if w.id not in fired_ids]
            if left:
                self._watches[sym] = left
            else:
                self._watches.pop(sym, None)
        return fired


class BinancePriceStream(_BasePriceStream):
    """Поддерживает WebSocket-подписку на цены Binance для активных слежек."""

    def __init__(
        self,
        watcher: Watcher,
        db: Database,
        *,
        refresh: float = 15.0,
        max_streams: int = 100,
        ws_url: str = WS_URL,
    ) -> None:
        super().__init__(watcher, db, refresh=refresh, max_streams=max_streams, ws_url=ws_url)

    async def handle_message(self, raw: str | bytes) -> int:
        parsed = parse_mini_ticker(raw)
        if parsed is None:
            return 0
        return await self._dispatch_tick(*parsed)

    async def run(self) -> None:
        backoff = 2.0
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=10)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            while True:
                try:
                    symbols = await self.load_watches()
                    if not symbols:
                        backoff = 2.0
                        await asyncio.sleep(self.refresh)
                        continue
                    url = ws_stream_url(symbols, self.ws_url)
                    log.info("binance ws connecting: %d symbols", len(symbols))
                    async with session.ws_connect(url, heartbeat=20.0) as ws:
                        backoff = 2.0
                        active_set = set(symbols)
                        next_refresh = time.monotonic() + self.refresh
                        while True:
                            now = time.monotonic()
                            if now >= next_refresh:
                                latest = set(await self.load_watches())
                                if latest != active_set:
                                    log.info("binance ws watch set changed (%d -> %d)", len(active_set), len(latest))
                                    break
                                next_refresh = now + self.refresh
                            wait = max(0.1, next_refresh - time.monotonic())
                            try:
                                msg = await asyncio.wait_for(ws.receive(), timeout=wait)
                            except TimeoutError:
                                continue
                            if msg.type == aiohttp.WSMsgType.TEXT:
                                await self.handle_message(msg.data)
                            elif msg.type in (
                                aiohttp.WSMsgType.CLOSE,
                                aiohttp.WSMsgType.CLOSED,
                                aiohttp.WSMsgType.ERROR,
                            ):
                                break
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001 — fallback на HTTP polling в Watcher
                    log.warning("binance ws error: %r (retry in %.0fs)", e, backoff)
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 60.0)


class BybitPriceStream(_BasePriceStream):
    """Поддерживает WebSocket-подписку на цены Bybit v5 Spot для активных слежек."""

    def __init__(
        self,
        watcher: Watcher,
        db: Database,
        *,
        refresh: float = 15.0,
        ping_interval: float = 20.0,
        max_streams: int = 100,
        ws_url: str = BYBIT_WS_URL,
    ) -> None:
        super().__init__(watcher, db, refresh=refresh, max_streams=max_streams, ws_url=ws_url)
        self.ping_interval = ping_interval

    async def handle_message(self, raw: str | bytes) -> int:
        parsed = parse_bybit_ticker(raw)
        if parsed is None:
            return 0
        return await self._dispatch_tick(*parsed)

    async def run(self) -> None:
        backoff = 2.0
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=10)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            while True:
                try:
                    symbols = await self.load_watches()
                    if not symbols:
                        backoff = 2.0
                        await asyncio.sleep(self.refresh)
                        continue
                    log.info("bybit ws connecting: %d symbols", len(symbols))
                    async with session.ws_connect(self.ws_url, heartbeat=None) as ws:
                        backoff = 2.0
                        for payload in bybit_subscribe_payloads(symbols):
                            await ws.send_json(payload)
                        active_set = set(symbols)
                        now = time.monotonic()
                        next_refresh = now + self.refresh
                        next_ping = now + self.ping_interval
                        while True:
                            now = time.monotonic()
                            if now >= next_refresh:
                                latest = set(await self.load_watches())
                                if latest != active_set:
                                    log.info("bybit ws watch set changed (%d -> %d)", len(active_set), len(latest))
                                    break
                                next_refresh = now + self.refresh
                            if now >= next_ping:
                                await ws.send_json({"op": "ping"})
                                next_ping = now + self.ping_interval
                            wait = max(0.1, min(next_refresh, next_ping) - time.monotonic())
                            try:
                                msg = await asyncio.wait_for(ws.receive(), timeout=wait)
                            except TimeoutError:
                                continue
                            if msg.type == aiohttp.WSMsgType.TEXT:
                                await self.handle_message(msg.data)
                            elif msg.type in (
                                aiohttp.WSMsgType.CLOSE,
                                aiohttp.WSMsgType.CLOSED,
                                aiohttp.WSMsgType.ERROR,
                            ):
                                break
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001 — fallback на Binance WS и HTTP polling
                    log.warning("bybit ws error: %r (retry in %.0fs)", e, backoff)
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 60.0)
