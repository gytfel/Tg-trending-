"""Поток цен Binance Spot WebSocket для почти мгновенных ценовых слежек.

Слушает combined stream `@miniTicker` только для тикеров с активными ценовыми
слежками (above/below/up/down/move). При отключении или ошибке переподключается
с экспоненциальной задержкой; фоновый HTTP-опрос Watcher продолжает работать как
резервный канал и для контрактов, метрик и монет вне Binance.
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
_TICKER_RE = re.compile(r"^[A-Z0-9]{1,15}$")


def ws_stream_url(symbols: Iterable[str], base_url: str = WS_URL) -> str:
    clean = sorted({s for x in symbols if (s := (x or "").strip().upper()) and _TICKER_RE.match(s)})
    streams = "/".join(f"{s.lower()}usdt@miniTicker" for s in clean)
    return f"{base_url}?streams={streams}"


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


class BinancePriceStream:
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

    async def handle_message(self, raw: str | bytes) -> int:
        parsed = parse_mini_ticker(raw)
        if parsed is None:
            return 0
        sym, price = parsed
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
