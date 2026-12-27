"""Быстрые цены, ликвидность DEX-контрактов и рыночные метрики для слежек."""

from __future__ import annotations

import asyncio
import logging

import aiohttp

from bot.sources.base import Asset, NoData, is_contract, num
from bot.sources.health import Health
from bot.sources.http import Http, HttpError
from bot.sources.registry import Registry
from bot.sources.resolver import guess_chain, resolve_contract

log = logging.getLogger(__name__)

PRICE_CHAIN = ("binance", "bybit", "okx", "coinbase", "kucoin", "gate", "mexc", "bitget", "cryptocompare")
DERIV_CHAIN = ("binance_futures", "bybit_linear", "okx_swap", "bitget_futures", "gate_futures")
DEX_CHAIN = ("dexscreener", "geckoterminal", "jupiter", "raydium", "stonfi")


def _err_label(exc: BaseException) -> str | None:
    if isinstance(exc, NoData):
        return None
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, HttpError):
        return None if exc.status in (400, 404) else f"HTTP {exc.status}"
    if isinstance(exc, aiohttp.ClientConnectionError):
        return "нет соединения"
    if isinstance(exc, aiohttp.ClientResponseError):
        return f"битый ответ {exc.status}"
    return type(exc).__name__


class PriceService:
    def __init__(
        self,
        http: Http,
        registry: Registry,
        timeout: float = 5.0,
        *,
        health: Health | None = None,
    ) -> None:
        self.http = http
        self.registry = registry
        self.timeout = timeout
        self.health = health

    def _paused(self, sid: str) -> bool:
        return self.health is not None and self.health.is_paused(sid)

    def _mark(self, sid: str, err: str | None) -> None:
        if self.health is not None:
            self.health.record([(sid, err)])

    async def _fetch_first(self, chain_ids: tuple[str, ...], asset: Asset | None):
        for sid in chain_ids:
            src = self.registry.get(sid)
            if src is None or not self.registry.is_active(src) or not src.supports(asset) or self._paused(sid):
                continue
            try:
                res = await asyncio.wait_for(src.fetch(self.http, asset), self.timeout)
            except NoData:
                self._mark(sid, None)
                continue
            except Exception as e:  # noqa: BLE001
                err = _err_label(e)
                if err is not None:
                    self._mark(sid, err)
                log.debug("%s for %s failed: %r", sid, asset.label if asset else "global", e)
                continue
            self._mark(sid, None)
            if res is not None:
                yield sid, res

    async def price(self, symbol: str) -> float | None:
        if is_contract(symbol):
            price, _ = await self.dex_info(symbol)
            return price
        asset = Asset(symbol=symbol.upper())
        async for _, res in self._fetch_first(PRICE_CHAIN, asset):
            if res.quotes:
                return res.quotes[0].price
            if res.market and res.market.price:
                return res.market.price
        return None

    async def dex_info(self, contract: str) -> tuple[float | None, float | None]:
        """(цена USD, суммарная ликвидность пулов USD) для DEX-контракта."""
        chain = guess_chain(contract)
        asset = Asset(contract=contract, chain=chain)
        for sid in DEX_CHAIN:
            src = self.registry.get(sid)
            if src is None or not self.registry.is_active(src) or self._paused(sid):
                continue
            target = asset
            if sid == "geckoterminal" and target.chain is None:
                target = await resolve_contract(self.http, contract)
            if not src.supports(target):
                continue
            try:
                res = await asyncio.wait_for(src.fetch(self.http, target), self.timeout)
            except NoData:
                self._mark(sid, None)
                continue
            except Exception as e:  # noqa: BLE001
                err = _err_label(e)
                if err is not None:
                    self._mark(sid, err)
                log.debug("dex %s for %s failed: %r", sid, contract, e)
                continue
            self._mark(sid, None)
            if res is None:
                continue
            if res.dex_pairs:
                price = next((p.price_usd for p in res.dex_pairs if p.price_usd), None)
                liqs = [p.liquidity_usd for p in res.dex_pairs if p.liquidity_usd is not None]
                return price, (sum(liqs) if liqs else None)
            if res.market and res.market.price:
                return res.market.price, None
        return None, None

    async def _binance_batch_prices(self, tickers: set[str]) -> dict[str, float]:
        """Один запрос за ценами всех USDT-пар Binance вместо N отдельных запросов."""
        src = self.registry.get("binance")
        if src is None or not self.registry.is_active(src) or self._paused("binance"):
            return {}
        try:
            rows = await asyncio.wait_for(
                self.http.get_json("https://api.binance.com/api/v3/ticker/price", ttl=5), self.timeout
            )
        except Exception as e:  # noqa: BLE001
            err = _err_label(e)
            if err is not None:
                self._mark("binance", err)
            log.debug("binance batch prices failed: %r", e)
            return {}
        if not isinstance(rows, list):
            return {}
        self._mark("binance", None)
        out: dict[str, float] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            pair = str(row.get("symbol", ""))
            if pair.endswith("USDT"):
                base = pair[:-4]
                if base in tickers and (val := num(row.get("price"))) is not None and val > 0:
                    out[base] = val
        return out

    async def many(self, symbols: set[str], concurrency: int = 8) -> dict[str, float]:
        out: dict[str, float] = {}
        missing: list[str] = []
        tickers = {s.upper() for s in symbols if not is_contract(s)}
        batch = await self._binance_batch_prices(tickers) if tickers else {}
        for sym in symbols:
            if not is_contract(sym) and (price := batch.get(sym.upper())) is not None:
                out[sym] = price
            else:
                missing.append(sym)
        if not missing:
            return out
        sem = asyncio.Semaphore(concurrency)

        async def one(sym: str) -> tuple[str, float | None]:
            async with sem:
                return sym, await self.price(sym)

        for s, p in await asyncio.gather(*(one(sym) for sym in missing)):
            if p is not None:
                out[s] = p
        return out

    async def many_dex(self, contracts: set[str], concurrency: int = 8) -> dict[str, tuple[float | None, float | None]]:
        sem = asyncio.Semaphore(concurrency)

        async def one(addr: str) -> tuple[str, tuple[float | None, float | None]]:
            async with sem:
                return addr, await self.dex_info(addr)

        return dict(await asyncio.gather(*(one(a) for a in contracts)))

    async def funding(self, symbol: str) -> float | None:
        asset = Asset(symbol=symbol.upper())
        async for _, res in self._fetch_first(DERIV_CHAIN, asset):
            if res.derivatives and res.derivatives.funding_8h is not None:
                return res.derivatives.funding_8h
        return None

    async def all_funding(self, *, min_turnover: float = 0) -> dict[str, float]:
        """Сводный фандинг (% за 8ч) по перпам Binance/Bybit."""
        from bot.services import screener

        try:
            items = await screener.perps(self.http)
        except Exception as e:  # noqa: BLE001
            log.debug("perps funding failed: %r", e)
            return {}
        return {
            base: avg for base, p in items.items() if p.turnover >= min_turnover and (avg := p.avg_funding) is not None
        }

    async def open_interest(self, symbol: str) -> float | None:
        asset = Asset(symbol=symbol.upper())
        async for _, res in self._fetch_first(DERIV_CHAIN, asset):
            if res.derivatives and res.derivatives.open_interest_usd:
                return res.derivatives.open_interest_usd
        return None

    async def many_oi(self, symbols: set[str], concurrency: int = 8) -> dict[str, float]:
        sem = asyncio.Semaphore(concurrency)

        async def one(sym: str) -> tuple[str, float | None]:
            async with sem:
                return sym, await self.open_interest(sym)

        pairs = await asyncio.gather(*(one(s) for s in symbols))
        return {s: v for s, v in pairs if v is not None}

    async def fear_greed(self) -> int | None:
        async for _, res in self._fetch_first(("fear_greed", "cmc_fear_greed"), None):
            for m in res.metrics:
                if m.key in ("fear_greed", "fear_greed_cmc") and isinstance(m.value, (int, float)):
                    return int(round(m.value))
        return None
