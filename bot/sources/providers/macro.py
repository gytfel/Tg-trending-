"""Макро-фон: доллар, фондовый рынок, золото, ставки, курсы валют."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

from bot.sources.base import Category, Ctx, Metric, NoData, Scope, need, num, only_symbols
from bot.sources.registry import planned, source

MACRO = {"category": Category.MACRO, "scope": Scope.GLOBAL}

YAHOO_TICKERS: dict[str, tuple[str, str, str]] = {
    # тикер Yahoo: (ключ, подпись, единица)
    "DX-Y.NYB": ("dxy", "Индекс доллара DXY", ""),
    "^GSPC": ("spx", "S&P 500", ""),
    "^IXIC": ("nasdaq", "Nasdaq", ""),
    "GC=F": ("gold", "Золото", "$"),
    "^VIX": ("vix", "VIX", ""),
    "^TNX": ("us10y", "Доходность 10-летних UST", "%"),
}


@source("yahoo_finance", "Yahoo Finance", homepage="https://finance.yahoo.com", **MACRO)
async def yahoo_finance(ctx: Ctx):
    async def one(ticker: str) -> Metric:
        d = await ctx.http.get_json(
            f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}",
            {"range": "5d", "interval": "1d"},
            ttl=900,
        )
        meta = d["chart"]["result"][0]["meta"]
        price = need(meta.get("regularMarketPrice"), ticker)
        prev = num(meta.get("chartPreviousClose")) or num(meta.get("previousClose"))
        key, label, unit = YAHOO_TICKERS[ticker]
        return Metric(
            key=key,
            label=label,
            value=round(price, 2),
            unit=unit,
            change=(price - prev) / prev * 100 if prev else None,
        )

    results = await asyncio.gather(*(one(t) for t in YAHOO_TICKERS), return_exceptions=True)
    metrics = [r for r in results if isinstance(r, Metric)]
    if not metrics:
        raise NoData("Yahoo не ответил")
    return metrics


@source("frankfurter", "Frankfurter (ECB)", homepage="https://frankfurter.dev", **MACRO)
async def frankfurter(ctx: Ctx):
    d = await ctx.http.get_json("https://api.frankfurter.dev/v1/latest", {"base": "USD", "symbols": "EUR"}, ttl=3600)
    eur = need((d.get("rates") or {}).get("EUR"), "EUR")
    return Metric(key="eurusd", label="EUR/USD", value=round(1 / eur, 4))


@source("cbr", "ЦБ РФ", homepage="https://www.cbr-xml-daily.ru", **MACRO)
async def cbr(ctx: Ctx):
    d = await ctx.http.get_json("https://www.cbr-xml-daily.ru/daily_json.js", ttl=3600)
    usd = (d.get("Valute") or {}).get("USD") or {}
    value, prev = need(usd.get("Value"), "USD"), num(usd.get("Previous"))
    return Metric(
        key="usdrub",
        label="USD/RUB (ЦБ РФ)",
        value=round(value, 2),
        change=(value - prev) / prev * 100 if prev else None,
    )


@source("fred", "FRED (ФРС Сент-Луиса)", homepage="https://fred.stlouisfed.org", key="FRED_API_KEY", **MACRO)
async def fred(ctx: Ctx):
    async def series(series_id: str) -> float | None:
        d = await ctx.http.get_json(
            "https://api.stlouisfed.org/fred/series/observations",
            {"series_id": series_id, "api_key": ctx.key, "file_type": "json", "sort_order": "desc", "limit": 5},
            ttl=6 * 3600,
        )
        for obs in d.get("observations") or []:
            v = num(obs.get("value"))  # пропуски у FRED обозначены точкой
            if v is not None:
                return v
        return None

    fed, curve = await asyncio.gather(series("FEDFUNDS"), series("T10Y2Y"))
    out = []
    if fed is not None:
        out.append(Metric(key="fed_rate", label="Ставка ФРС", value=fed, unit="%"))
    if curve is not None:
        out.append(Metric(key="yield_curve", label="Спред 10Y–2Y", value=curve, unit="%"))
    if not out:
        raise NoData("нет данных")
    return out


def _fmt_usd_compact(x: float) -> str:
    ax = abs(x)
    for div, suf in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if ax >= div:
            return f"${ax / div:.1f}{suf}"
    return f"${ax:.0f}"


def _etf_coin(sym: str):
    return lambda a: not a.contract and only_symbols(*sym.split(","))(a)


@source(
    "treasury", "US Treasury FiscalData", homepage="https://fiscaldata.treasury.gov", note="ликвидность (TGA)", **MACRO
)
async def treasury(ctx: Ctx):
    d = await ctx.http.get_json(
        "https://api.fiscaldata.treasury.gov/services/api/fiscal_service/v1/accounting/dts/operating_cash_balance",
        {"page[size]": 25, "sort": "-record_date"},
        ttl=3600,
    )
    rows = d.get("data") or []
    closing: list[tuple[str, float]] = []
    opening: dict[str, float] = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        acc = str(r.get("account_type") or "")
        day = str(r.get("record_date") or "")
        bal = num(r.get("close_today_bal")) or num(r.get("open_today_bal"))
        if not day or bal is None:
            continue
        if "TGA" in acc and "Closing Balance" in acc:
            closing.append((day, bal))
        elif "TGA" in acc and "Opening Balance" in acc:
            opening.setdefault(day, bal)
    if not closing:
        raise NoData("нет данных TGA")
    day, bal_m = closing[0]
    prev_m = opening.get(day) or (closing[1][1] if len(closing) > 1 else None)
    chg = (bal_m - prev_m) / prev_m * 100 if prev_m else None
    return Metric(
        key="tga_balance", label="Счёт Минфина США (TGA)", value=round(bal_m * 1e6), unit="$", change=chg, note=day
    )


@source(
    "ff_calendar",
    "Экономический календарь (USD)",
    homepage="https://www.forexfactory.com/calendar",
    note="ближайшие важные события USD (CPI, FOMC, GDP)",
    **MACRO,
)
async def ff_calendar(ctx: Ctx):
    rows = await ctx.http.get_json("https://nfs.faireconomy.media/ff_calendar_thisweek.json", ttl=1800)
    if not isinstance(rows, list):
        raise NoData("нет календаря")
    now = datetime.now(UTC)
    horizon_lo, horizon_hi = now - timedelta(hours=6), now + timedelta(days=7)

    def collect_events(impacts: tuple[str, ...]) -> list[tuple[datetime, str]]:
        found: list[tuple[datetime, str]] = []
        for r in rows:
            if not isinstance(r, dict) or r.get("country") != "USD" or r.get("impact") not in impacts:
                continue
            raw_dt = str(r.get("date") or "")
            try:
                dt = datetime.fromisoformat(raw_dt)
            except ValueError:
                continue
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            if not (horizon_lo <= dt <= horizon_hi):
                continue
            title = str(r.get("title") or "").strip()
            if not title:
                continue
            fc, pv = str(r.get("forecast") or "").strip(), str(r.get("previous") or "").strip()
            details = f" ({fc} vs {pv})" if fc and pv else (f" (прогноз {fc})" if fc else "")
            found.append((dt, f"{dt.astimezone(UTC).strftime('%d.%m')} {title}{details}"))
        found.sort(key=lambda x: x[0])
        return found

    events = collect_events(("High",)) or collect_events(("Medium",))
    if not events:
        raise NoData("нет ближайших событий")
    return Metric(key="macro_calendar", label="Макро-календарь USD", value=" · ".join(t for _, t in events[:3]))


async def _sosovalue_one(ctx: Ctx, sym: str) -> Metric | None:
    d = await ctx.http.get_json(
        "https://openapi.sosovalue.com/openapi/v1/etfs/summary-history",
        {"symbol": sym, "country_code": "US", "limit": 5},
        headers={"x-soso-api-key": ctx.key or ""},
        ttl=1800,
    )
    rows = d.get("data") if isinstance(d, dict) else None
    if not isinstance(rows, list):
        return None
    for row in rows:
        if not isinstance(row, dict):
            continue
        flow = num(row.get("total_net_inflow"))
        if flow is None:  # T+1 settlement: свежий незакрытый день может быть null
            continue
        assets = num(row.get("total_net_assets"))
        note = str(row.get("date") or "")
        if assets:
            note = f"{note} · AUM {_fmt_usd_compact(assets)}".strip(" ·")
        return Metric(
            key=f"etf_flow_{sym.lower()}", label=f"Приток ETF {sym}", value=round(flow), unit="$", note=note or None
        )
    return None


@source(
    "sosovalue",
    "SoSoValue (ETF)",
    category=Category.MACRO,
    scope=Scope.ANY,
    homepage="https://sosovalue.com",
    key="SOSOVALUE_API_KEY",
    when=_etf_coin("BTC,ETH,SOL,XRP"),
    note="спотовые ETF в США (есть бесплатный лимит)",
)
async def sosovalue(ctx: Ctx):
    syms = [ctx.sym] if (ctx.asset and ctx.asset.symbol) else ["BTC", "ETH"]
    items = [m for m in await asyncio.gather(*(_sosovalue_one(ctx, s) for s in syms)) if m is not None]
    if not items:
        raise NoData("нет данных ETF")
    return items


# --- в каталоге, ещё не подключены ---------------------------------------------
planned("farside", "Farside (потоки ETF)", Category.MACRO, "https://farside.co.uk", note="защита Cloudflare")
planned(
    "cme_fedwatch",
    "CME FedWatch",
    Category.MACRO,
    "https://www.cmegroup.com/markets/interest-rates/cme-fedwatch-tool.html",
)
planned(
    "tradingeconomics",
    "Trading Economics",
    Category.MACRO,
    "https://tradingeconomics.com",
    key="TRADINGECONOMICS_API_KEY",
    note="экономический календарь",
)
