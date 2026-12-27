"""Децентрализованные биржи: пулы, ликвидность, сделки, тренды DEX."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

from bot.sources.base import (
    TON_RE,
    Category,
    Ctx,
    DexPair,
    Market,
    Metric,
    NoData,
    Scope,
    Series,
    first,
    need,
    num,
)
from bot.sources.chains import GECKOTERMINAL_NETWORKS
from bot.sources.registry import planned, source

DEX = {"category": Category.DEX, "scope": Scope.TOKEN}
MIN_SYMBOL_LIQUIDITY = 50_000  # по тикеру берём только заметные пулы — меньше скам-клонов
GT_HEADERS = {"Accept": "application/json;version=20230302"}
GT_TO_CHAIN = {v: k for k, v in GECKOTERMINAL_NETWORKS.items()}


def _same(a: str | None, b: str | None) -> bool:
    if not a or not b:
        return False
    return a.lower() == b.lower() if a.startswith("0x") else a == b


def _ds_pair(p: dict) -> DexPair:
    base = p.get("baseToken") or {}
    txns = (p.get("txns") or {}).get("h24") or {}
    created = p.get("pairCreatedAt")
    return DexPair(
        chain=p.get("chainId", ""),
        dex=p.get("dexId", ""),
        pair_address=p.get("pairAddress", ""),
        base_symbol=str(base.get("symbol", "")),
        base_address=base.get("address"),
        price_usd=num(p.get("priceUsd")),
        liquidity_usd=num((p.get("liquidity") or {}).get("usd")),
        volume_24h=num((p.get("volume") or {}).get("h24")),
        change_24h=num((p.get("priceChange") or {}).get("h24")),
        fdv=num(p.get("fdv")),
        market_cap=num(p.get("marketCap")),
        created_at=datetime.fromtimestamp(created / 1000, UTC) if created else None,
        buys_24h=txns.get("buys"),
        sells_24h=txns.get("sells"),
        url=p.get("url"),
    )


@source("dexscreener", "DexScreener", homepage="https://dexscreener.com", **DEX)
async def dexscreener(ctx: Ctx):
    a = ctx.asset
    if a and a.contract:
        d = await ctx.http.get_json(f"https://api.dexscreener.com/latest/dex/tokens/{a.contract}", ttl=60)
        pairs = [p for p in d.get("pairs") or [] if _same((p.get("baseToken") or {}).get("address"), a.contract)]
    else:
        d = await ctx.http.get_json("https://api.dexscreener.com/latest/dex/search", {"q": ctx.sym}, ttl=120)
        pairs = [
            p
            for p in d.get("pairs") or []
            if str((p.get("baseToken") or {}).get("symbol", "")).upper() == ctx.sym
            and ((p.get("liquidity") or {}).get("usd") or 0) >= MIN_SYMBOL_LIQUIDITY
        ]
    if not pairs:
        raise NoData("нет пулов")
    pairs.sort(key=lambda p: (p.get("liquidity") or {}).get("usd") or 0, reverse=True)
    return [_ds_pair(p) for p in pairs[:5]]


# длинные первыми: «polygon_pos» раньше, чем гипотетический «polygon»
_GT_NETS = sorted(GT_TO_CHAIN, key=len, reverse=True)


def gt_split(gid: str) -> tuple[str, str]:
    """id GeckoTerminal «сеть_адрес» → (сеть, адрес). В id сети бывает «_» (polygon_pos), в адресе TON — тоже."""
    for net in _GT_NETS:
        if gid.startswith(net + "_"):
            return net, gid[len(net) + 1 :]
    net, _, addr = gid.partition("_")
    return net, addr


def gt_pool(pool: dict) -> DexPair:
    at = pool.get("attributes") or {}
    rel = pool.get("relationships") or {}
    net = gt_split(str(pool.get("id", "")))[0]
    base_id = str(((rel.get("base_token") or {}).get("data") or {}).get("id", ""))
    tx = ((at.get("transactions") or {}).get("h24")) or {}
    created = at.get("pool_created_at")
    return DexPair(
        chain=GT_TO_CHAIN.get(net, net),
        dex=str(((rel.get("dex") or {}).get("data") or {}).get("id", "")),
        pair_address=at.get("address", ""),
        base_symbol=str(at.get("name", "")).split(" / ")[0],
        base_address=gt_split(base_id)[1] or None,
        price_usd=num(at.get("base_token_price_usd")),
        liquidity_usd=num(at.get("reserve_in_usd")),
        volume_24h=num((at.get("volume_usd") or {}).get("h24")),
        change_24h=num((at.get("price_change_percentage") or {}).get("h24")),
        fdv=num(at.get("fdv_usd")),
        market_cap=num(at.get("market_cap_usd")),
        created_at=datetime.fromisoformat(created.replace("Z", "+00:00")) if created else None,
        buys_24h=tx.get("buys"),
        sells_24h=tx.get("sells"),
    )


@source("geckoterminal", "GeckoTerminal", homepage="https://www.geckoterminal.com", **DEX)
async def geckoterminal(ctx: Ctx):
    a = ctx.asset
    if a and a.contract:
        net = GECKOTERMINAL_NETWORKS.get(a.chain or "")
        if not net:
            raise NoData("сеть не поддерживается")
        d = await ctx.http.get_json(
            f"https://api.geckoterminal.com/api/v2/networks/{net}/tokens/{a.contract}/pools",
            {"page": 1},
            headers=GT_HEADERS,
            ttl=120,
        )
        pools = [gt_pool(p) for p in d.get("data") or []]
        pools = [p for p in pools if _same(p.base_address, a.contract)]
    else:
        d = await ctx.http.get_json(
            "https://api.geckoterminal.com/api/v2/search/pools",
            {"query": ctx.sym, "page": 1},
            headers=GT_HEADERS,
            ttl=300,
        )
        pools = [gt_pool(p) for p in d.get("data") or []]
        pools = [
            p for p in pools if p.base_symbol.upper() == ctx.sym and (p.liquidity_usd or 0) >= MIN_SYMBOL_LIQUIDITY
        ]
    if not pools:
        raise NoData("нет пулов")
    pools.sort(key=lambda p: p.liquidity_usd or 0, reverse=True)
    return pools[:5]


@source(
    "jupiter",
    "Jupiter Price",
    category=Category.DEX,
    scope=Scope.CONTRACT,
    homepage="https://jup.ag",
    when=lambda a: a.is_solana,
)
async def jupiter(ctx: Ctx):
    mint = ctx.contract
    d = await ctx.http.get_json("https://lite-api.jup.ag/price/v3", {"ids": mint}, ttl=30)
    row = d.get(mint) if isinstance(d, dict) else None
    if not row:
        raise NoData("нет цены")
    return Market(price=need(row.get("usdPrice")), change_24h=num(row.get("priceChange24h")))


@source(
    "birdeye",
    "Birdeye",
    category=Category.DEX,
    scope=Scope.CONTRACT,
    homepage="https://birdeye.so",
    key="BIRDEYE_API_KEY",
)
async def birdeye(ctx: Ctx):
    chain = ctx.asset.chain if ctx.asset and ctx.asset.chain else "solana"
    d = await ctx.http.get_json(
        "https://public-api.birdeye.so/defi/token_overview",
        {"address": ctx.contract},
        headers={"X-API-KEY": ctx.key or "", "x-chain": chain},
        ttl=60,
    )
    t = d.get("data") or {}
    out: list = [
        Market(
            price=need(t.get("price")),
            change_24h=num(t.get("priceChange24hPercent")),
            market_cap=num(t.get("mc")) or num(t.get("marketCap")),
            volume_24h=num(t.get("v24hUSD")),
        )
    ]
    if t.get("holder"):
        out.append(Metric(key="holders", label="Держателей", value=int(t["holder"])))
    return out


@source(
    "geckoterminal_chart",
    "GeckoTerminal — график пула",
    category=Category.DEX,
    scope=Scope.CONTRACT,
    homepage="https://www.geckoterminal.com",
    when=lambda a: (a.chain or "") in GECKOTERMINAL_NETWORKS,
)
async def geckoterminal_chart(ctx: Ctx):
    a = ctx.asset
    d = await ctx.http.get_json(f"https://api.dexscreener.com/latest/dex/tokens/{a.contract}", ttl=60)
    pairs = [p for p in d.get("pairs") or [] if _same((p.get("baseToken") or {}).get("address"), a.contract)]
    pair = max(pairs, key=lambda p: (p.get("liquidity") or {}).get("usd") or 0) if pairs else None
    if not pair or not pair.get("pairAddress"):
        raise NoData("нет пула")
    net = GECKOTERMINAL_NETWORKS[pair.get("chainId") or a.chain]
    o = await ctx.http.get_json(
        f"https://api.geckoterminal.com/api/v2/networks/{net}/pools/{pair['pairAddress']}/ohlcv/hour",
        {"aggregate": 1, "limit": 168},
        headers=GT_HEADERS,
        ttl=600,
    )
    rows = (((o.get("data") or {}).get("attributes") or {}).get("ohlcv_list")) or []
    closes = [num(r[4]) for r in reversed(rows) if len(r) > 4]  # от новых к старым → разворачиваем
    return Series(points=[c for c in closes if c], interval="1h")


# --- тренды DEX (общий фон) ---------------------------------------------------------


@source(
    "geckoterminal_trending",
    "GeckoTerminal Trending",
    category=Category.DEX,
    scope=Scope.GLOBAL,
    homepage="https://www.geckoterminal.com",
)
async def geckoterminal_trending(ctx: Ctx):
    d = await ctx.http.get_json(
        "https://api.geckoterminal.com/api/v2/networks/trending_pools",
        {"page": 1},
        headers=GT_HEADERS,
        ttl=600,
    )
    names: list[str] = []
    for pool in d.get("data") or []:
        base = str((pool.get("attributes") or {}).get("name", "")).split(" / ")[0].strip()
        if base and base not in names:
            names.append(base)
    if not names:
        raise NoData("нет трендов")
    return Metric(key="dex_trending", label="Тренды DEX (GeckoTerminal)", value=" · ".join(names[:7]))


@source(
    "dexscreener_boosts",
    "DexScreener Boosts",
    category=Category.DEX,
    scope=Scope.GLOBAL,
    homepage="https://dexscreener.com",
)
async def dexscreener_boosts(ctx: Ctx):
    boosts = await ctx.http.get_json("https://api.dexscreener.com/token-boosts/top/v1", ttl=600)
    top = boosts[:8] if isinstance(boosts, list) else []
    if not top:
        raise NoData("нет бустов")
    by_chain: dict[str, list[str]] = {}
    for b in top:
        by_chain.setdefault(b.get("chainId", ""), []).append(b.get("tokenAddress", ""))

    async def fetch_chain(chain: str, addrs: list[str]):
        return await ctx.http.get_json(f"https://api.dexscreener.com/tokens/v1/{chain}/{','.join(addrs)}", ttl=600)

    results = await asyncio.gather(*(fetch_chain(c, a) for c, a in by_chain.items()), return_exceptions=True)
    symbols: list[str] = []
    first_err: BaseException | None = None
    for res in results:
        if isinstance(res, BaseException):
            if first_err is None:
                first_err = res
            continue
        for p in res if isinstance(res, list) else []:
            sym = str((p.get("baseToken") or {}).get("symbol", ""))
            if sym and sym not in symbols:
                symbols.append(sym)
    if not symbols and first_err is not None:
        raise first_err
    first(symbols, "символы")
    return Metric(key="dex_boosted", label="Продвигаемые на DexScreener", value=" · ".join(symbols[:7]))


_USD_STABLES = {"USDC", "USDT", "USDS", "USD1", "PYUSD"}


@source(
    "raydium",
    "Raydium",
    category=Category.DEX,
    scope=Scope.CONTRACT,
    homepage="https://raydium.io",
    when=lambda a: a.is_solana,
)
async def raydium(ctx: Ctx):
    mint = ctx.contract
    d = await ctx.http.get_json(
        "https://api-v3.raydium.io/pools/info/mint",
        {
            "mint1": mint,
            "poolType": "all",
            "poolSortField": "liquidity",
            "sortType": "desc",
            "pageSize": 5,
            "page": 1,
        },
        ttl=120,
    )
    if not isinstance(d, dict) or not d.get("success", False):
        raise NoData("нет пулов")
    raw_data = d.get("data")
    rows = raw_data.get("data") if isinstance(raw_data, dict) else raw_data
    if not isinstance(rows, list) or not rows:
        raise NoData("нет пулов")
    need_fallback = any(
        str(
            (p.get("mintB") or {}).get("symbol", "")
            if (p.get("mintA") or {}).get("address") == mint
            else (p.get("mintA") or {}).get("symbol", "")
        ).upper()
        not in _USD_STABLES
        for p in rows[:5]
    )
    fallback_price: float | None = None
    if need_fallback:
        try:
            pr = await ctx.http.get_json("https://api-v3.raydium.io/mint/price", {"mints": mint}, ttl=30)
            pdata = pr.get("data") if isinstance(pr, dict) else None
            fallback_price = num(pdata.get(mint)) if isinstance(pdata, dict) else None
        except Exception:  # noqa: BLE001 — fallback цена необязательна при наличии пулов
            fallback_price = None
    pairs: list[DexPair] = []
    for p in rows[:5]:
        ma, mb = p.get("mintA") or {}, p.get("mintB") or {}
        is_a = ma.get("address") == mint
        base = ma if is_a else mb
        quote = mb if is_a else ma
        raw_price = num(p.get("price"))
        price_usd: float | None = None
        if str(quote.get("symbol", "")).upper() in _USD_STABLES and raw_price and raw_price > 0:
            price_usd = raw_price if is_a else (1.0 / raw_price)
        elif fallback_price is not None:
            price_usd = fallback_price
        day = p.get("day") or {}
        vol_24h = num(day.get("volume")) or num(p.get("volumeDay")) or num(p.get("volume"))
        pairs.append(
            DexPair(
                chain="solana",
                dex="raydium",
                pair_address=str(p.get("id", "")),
                base_symbol=str(base.get("symbol", "")),
                base_address=str(base.get("address", "")) or mint,
                price_usd=price_usd,
                liquidity_usd=num(p.get("tvl")),
                volume_24h=vol_24h,
            )
        )
    pairs.sort(key=lambda x: x.liquidity_usd or 0, reverse=True)
    return pairs


@source(
    "stonfi",
    "STON.fi",
    category=Category.DEX,
    scope=Scope.CONTRACT,
    homepage="https://ston.fi",
    when=lambda a: a.chain == "ton" or bool(a.contract and TON_RE.match(a.contract)),
)
async def stonfi(ctx: Ctx):
    d = await ctx.http.get_json(f"https://api.ston.fi/v1/assets/{ctx.contract}", ttl=60)
    asset = d.get("asset") if isinstance(d, dict) else None
    if not isinstance(asset, dict):
        raise NoData("нет токена")
    price = num(asset.get("dex_price_usd")) or num(asset.get("third_party_price_usd"))
    return Market(price=need(price))


# --- в каталоге, ещё не подключены ---------------------------------------------
planned(
    "pumpfun",
    "Pump.fun",
    Category.DEX,
    "https://pump.fun",
    note="frontend-api закрыт Cloudflare; нужен ключ / индексатор",
)
planned("dedust", "DeDust", Category.DEX, "https://dedust.io", note="TON; /v2/pools без фильтра по токену")
planned("oneinch", "1inch", Category.DEX, "https://1inch.io", key="ONEINCH_API_KEY")
planned("zerox", "0x", Category.DEX, "https://0x.org", key="ZEROX_API_KEY")
planned("uniswap_subgraph", "Uniswap Subgraph", Category.DEX, "https://thegraph.com", key="THEGRAPH_API_KEY")
planned("moralis", "Moralis", Category.DEX, "https://moralis.io", key="MORALIS_API_KEY")
planned("codex", "Codex (Defined.fi)", Category.DEX, "https://www.codex.io", key="CODEX_API_KEY")
planned("bitquery", "Bitquery", Category.DEX, "https://bitquery.io", key="BITQUERY_API_KEY")
