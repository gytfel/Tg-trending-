"""Быстрые цены, ликвидность DEX-контрактов и рыночные метрики для слежек."""

from __future__ import annotations

import asyncio
import logging

from bot.sources.base import Asset, is_contract
from bot.sources.http import Http
from bot.sources.registry import Registry
from bot.sources.resolver import guess_chain, resolve_contract

log = logging.getLogger(__name__)

PRICE_CHAIN = ("binance", "bybit", "okx", "coinbase", "kucoin", "gate", "mexc", "bitget", "cryptocompare")
DERIV_CHAIN = ("binance_futures", "bybit_linear", "okx_swap", "bitget_futures", "gate_futures")
DEX_CHAIN = ("dexscreener", "geckoterminal", "jupiter")


class PriceService:
    def __init__(self, http: Http, registry: Registry, timeout: float = 5.0) -> None:
        self.http = http
        self.registry = registry
        self.timeout = timeout

    async def _fetch_first(self, chain_ids: tuple[str, ...], asset: Asset | None):
        for sid in chain_ids:
            src = self.registry.get(sid)
            if src is None or not self.registry.is_active(src) or not src.supports(asset):
                continue
            try:
                res = await asyncio.wait_for(src.fetch(self.http, asset), self.timeout)
            except Exception as e:  # noqa: BLE001
                log.debug("%s for %s failed: %r", sid, asset.label if asset else "global", e)
                continue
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
            if src is None or not self.registry.is_active(src):
                continue
            target = asset
            if sid == "geckoterminal" and target.chain is None:
                target = await resolve_contract(self.http, contract)
            if not src.supports(target):
                continue
            try:
                res = await asyncio.wait_for(src.fetch(self.http, target), self.timeout)
            except Exception as e:  # noqa: BLE001
                log.debug("dex %s for %s failed: %r", sid, contract, e)
                continue
            if res is None:
                continue
            if res.dex_pairs:
                price = next((p.price_usd for p in res.dex_pairs if p.price_usd), None)
                liqs = [p.liquidity_usd for p in res.dex_pairs if p.liquidity_usd is not None]
                return price, (sum(liqs) if liqs else None)
            if res.market and res.market.price:
                return res.market.price, None
        return None, None

    async def many(self, symbols: set[str], concurrency: int = 8) -> dict[str, float]:
        sem = asyncio.Semaphore(concurrency)

        async def one(sym: str) -> tuple[str, float | None]:
            async with sem:
                return sym, await self.price(sym)

        pairs = await asyncio.gather(*(one(s) for s in symbols))
        return {s: p for s, p in pairs if p is not None}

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
