"""Слежки: разбор условия (цена монеты, DEX-контракт/ликвидность, метрики), проверка и фоновый цикл."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError

from bot.db import Database, Watch
from bot.formatting import esc, fmt_big, fmt_price, short_addr
from bot.services.prices import PriceService
from bot.sources.base import is_contract

if TYPE_CHECKING:
    from aiogram import Bot

log = logging.getLogger(__name__)

PRICE_KINDS = ("above", "below", "up", "down", "move")
LIQ_KINDS = ("liq_above", "liq_below")
FUNDING_KINDS = ("funding_above", "funding_below", "funding_move")
OI_KINDS = ("oi_above", "oi_below", "oi_up", "oi_down", "oi_move")
FG_KINDS = ("fg_above", "fg_below")
KINDS = PRICE_KINDS + LIQ_KINDS + FUNDING_KINDS + OI_KINDS + FG_KINDS
NEWS_KINDS = ("news", "listings")  # новости по монете и все листинги — их проверяет NewsWatcher
ALL_LISTINGS = "*"  # symbol у слежки «все листинги» и market-wide фандинга
FNG_SYMBOL = "FNG"

_CONTRACT = r"0x[a-fA-F0-9]{40}|(?:EQ|UQ)[A-Za-z0-9_-]{46}|[1-9A-HJ-NP-Za-km-z]{32,44}"
_TICKER = r"\$?[A-Za-z][A-Za-z0-9]{1,14}"
_TARGET = rf"(?P<sym>{_CONTRACT}|{_TICKER})"
_OP = r"(?P<op>>=|<=|>|<|≥|≤|выше|ниже|above|below)"
_NUM = r"(?P<num>\d[\d\s.,_]*\s*[kкmмb]?)"
_SIGN = r"(?P<sign>[+\-−±]|\+/-)"

FG_RE = re.compile(rf"^(?:f\s*&\s*g|fng|fg|индекс\s+страха|страх|жадность)\s*{_OP}\s*(?P<num>\d+(?:[.,]\d+)?)$", re.I)
LIQ_RE = re.compile(rf"^(?:{_TARGET}\s+)?(?:liq|liquidity|ликвидность|ликв\.?)\s*{_OP}\s*\$?{_NUM}$", re.I)
FUNDING_MOVE_RE = re.compile(
    rf"^(?:{_TARGET}\s+)?\|?(?:funding|фандинг|ставка)\|?\s*(?:±|\+/-|>=|>|≥)?\s*(?P<pct>\d+(?:[.,]\d+)?)\s*%?$",
    re.I,
)
FUNDING_OP_RE = re.compile(
    rf"^(?:{_TARGET}\s+)?\|?(?:funding|фандинг|ставка)\|?\s*{_OP}\s*(?P<val>[+\-−]?\d+(?:[.,]\d+)?)\s*%?$",
    re.I,
)
OI_PCT_RE = re.compile(
    rf"^(?:{_TARGET}\s+)?(?:oi|ои|открытый\s+интерес)\s*{_SIGN}?\s*(?P<pct>\d+(?:[.,]\d+)?)\s*%$",
    re.I,
)
OI_LVL_RE = re.compile(
    rf"^(?:{_TARGET}\s+)?(?:oi|ои|открытый\s+интерес)\s*{_OP}\s*\$?{_NUM}$",
    re.I,
)
LEVEL_RE = re.compile(rf"^(?:{_TARGET}\s*)?{_OP}\s*\$?{_NUM}$", re.I)
PCT_RE = re.compile(rf"^(?:{_TARGET}\s*)?{_SIGN}?\s*(?P<pct>\d+(?:[.,]\d+)?)\s*%$", re.I)


@dataclass(slots=True)
class WatchSpec:
    symbol: str
    kind: str
    target: float


def _norm_target(raw: str | None, default_symbol: str | None) -> str:
    val = (raw or "").strip() or (default_symbol or "").strip()
    if not val:
        return ""
    if is_contract(val):
        return val
    return val.lstrip("$").upper()


def parse_number(raw: str) -> float | None:
    s = raw.strip().lower().replace(" ", "").replace("_", "").replace(" ", "")
    mult = 1.0
    if s and s[-1] in ("k", "к"):
        mult, s = 1e3, s[:-1]
    elif s and s[-1] in ("m", "м"):
        mult, s = 1e6, s[:-1]
    elif s and s[-1] == "b":
        mult, s = 1e9, s[:-1]
    if re.fullmatch(r"\d{1,3}(,\d{3})+(\.\d+)?", s):  # 120,000 или 1,234.5
        s = s.replace(",", "")
    else:
        s = s.replace(",", ".")
    try:
        value = float(s) * mult
    except ValueError:
        return None
    return value if value > 0 else None


def _signed_float(raw: str) -> float | None:
    s = raw.strip().replace("−", "-").replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def _op_dir(op: str) -> str:
    return "above" if op.lower() in (">", ">=", "≥", "выше", "above") else "below"


def _pct_dir(sign: str | None) -> str:
    return "up" if sign == "+" else "down" if sign in ("-", "−") else "move"


def parse_watch(text: str, default_symbol: str | None = None) -> WatchSpec | None:
    t = " ".join(text.strip().split())
    if not t:
        return None

    if m := FG_RE.match(t):
        val = float(m.group("num").replace(",", "."))
        if not 0 < val <= 100:
            return None
        return WatchSpec(FNG_SYMBOL, f"fg_{_op_dir(m.group('op'))}", val)

    if m := LIQ_RE.match(t):
        sym = _norm_target(m.group("sym"), default_symbol)
        val = parse_number(m.group("num"))
        if not is_contract(sym) or val is None:
            return None
        return WatchSpec(sym, f"liq_{_op_dir(m.group('op'))}", val)

    if m := FUNDING_OP_RE.match(t):
        sym = _norm_target(m.group("sym"), default_symbol) or ALL_LISTINGS
        val = _signed_float(m.group("val"))
        if (sym != ALL_LISTINGS and is_contract(sym)) or val is None or abs(val) > 5.0:
            return None
        direction = _op_dir(m.group("op"))
        if "|" in t and direction == "above" and val > 0:
            return WatchSpec(sym, "funding_move", val)
        return WatchSpec(sym, f"funding_{direction}", val)

    if m := FUNDING_MOVE_RE.match(t):
        has_bars = "|" in t or "±" in t or "+/-" in t
        if has_bars:
            sym = _norm_target(m.group("sym"), default_symbol) or ALL_LISTINGS
            pct = _signed_float(m.group("pct"))
            if (sym != ALL_LISTINGS and is_contract(sym)) or pct is None or not 0 < pct <= 5.0:
                return None
            return WatchSpec(sym, "funding_move", pct)

    if m := OI_PCT_RE.match(t):
        sym = _norm_target(m.group("sym"), default_symbol)
        pct = float(m.group("pct").replace(",", "."))
        if not sym or is_contract(sym) or not 0 < pct <= 1000:
            return None
        return WatchSpec(sym, f"oi_{_pct_dir(m.group('sign'))}", pct)

    if m := OI_LVL_RE.match(t):
        sym = _norm_target(m.group("sym"), default_symbol)
        val = parse_number(m.group("num"))
        if not sym or is_contract(sym) or val is None:
            return None
        return WatchSpec(sym, f"oi_{_op_dir(m.group('op'))}", val)

    if m := LEVEL_RE.match(t):
        sym = _norm_target(m.group("sym"), default_symbol)
        value = parse_number(m.group("num"))
        if not sym or value is None:
            return None
        return WatchSpec(sym, _op_dir(m.group("op")), value)

    if m := PCT_RE.match(t):
        sym = _norm_target(m.group("sym"), default_symbol)
        pct = float(m.group("pct").replace(",", "."))
        if not sym or not 0 < pct <= 1000:
            return None
        return WatchSpec(sym, _pct_dir(m.group("sign")), pct)

    return None


def _sym_label(symbol: str) -> str:
    if symbol == ALL_LISTINGS:
        return "любая монета"
    if is_contract(symbol):
        return esc(short_addr(symbol))
    return esc(symbol)


def _fmt_funding(val: float) -> str:
    sign = "+" if val > 0 else "−" if val < 0 else ""
    s = f"{abs(val):.4f}".rstrip("0").rstrip(".")
    return f"{sign}{s}%/8ч"


def describe(symbol: str, kind: str, target: float, base: float | None = None) -> str:
    sym = _sym_label(symbol)
    if kind == "news":
        return f"📰 Новости и листинги {sym}"
    if kind == "listings":
        return "🆕 Все листинги и делистинги Binance и Bybit"
    if kind == "dex":
        where = "все сети" if symbol == "*" else esc(symbol.capitalize())
        return f"🧪 Новые токены на DEX ({where}), прошедшие скам-чек"
    if kind in FG_KINDS:
        return f"🌡 Fear &amp; Greed {'выше' if kind == 'fg_above' else 'ниже'} {target:g}"
    if kind in LIQ_KINDS:
        return f"💧 {sym} ликвидность {'выше' if kind == 'liq_above' else 'ниже'} {fmt_big(target)}"
    if kind == "funding_move":
        return f"⚡ {sym}: |фандинг| ≥ {_fmt_funding(target).lstrip('+')}"
    if kind in FUNDING_KINDS:
        word = "выше" if kind == "funding_above" else "ниже"
        return f"⚡ {sym}: фандинг {word} {_fmt_funding(target)}"
    if kind in ("oi_above", "oi_below"):
        return f"📈 {sym} OI {'выше' if kind == 'oi_above' else 'ниже'} {fmt_big(target)}"
    if kind in OI_KINDS:
        sign = {"oi_up": "+", "oi_down": "−", "oi_move": "±"}[kind]
        tail = f" от {fmt_big(base)}" if base else ""
        return f"📈 {sym} OI {sign}{target:g}%{tail}"
    if kind == "above":
        return f"{sym} выше {fmt_price(target)}"
    if kind == "below":
        return f"{sym} ниже {fmt_price(target)}"
    sign = {"up": "+", "down": "−", "move": "±"}[kind]
    tail = f" от {fmt_price(base)}" if base else ""
    return f"{sym} {sign}{target:g}%{tail}"


def describe_watch(w: Watch) -> str:
    return describe(w.symbol, w.kind, w.target, w.base_price)


def is_already_met(kind: str, current: float, target: float) -> bool:
    """Условие мгновенно выполнено уже в момент создания слежки."""
    if kind in ("above", "liq_above", "fg_above", "funding_above", "oi_above"):
        return current >= target
    if kind in ("below", "liq_below", "fg_below", "funding_below", "oi_below"):
        return current <= target
    if kind == "funding_move":
        return abs(current) >= target
    return False


def is_triggered(w: Watch, current: float) -> bool:
    if w.kind == "funding_move":
        return abs(current) >= w.target
    op = w.kind.removeprefix("oi_").removeprefix("liq_").removeprefix("fg_").removeprefix("funding_")
    if op == "above":
        return current >= w.target
    if op == "below":
        return current <= w.target
    if not w.base_price:
        return False
    change = (current - w.base_price) / w.base_price * 100
    if op == "up":
        return change >= w.target
    if op == "down":
        return change <= -w.target
    return abs(change) >= w.target


class Watcher:
    """Раз в interval секунд проверяет активные слежки и шлёт уведомления."""

    def __init__(self, bot: Bot, db: Database, prices: PriceService, interval: int = 60) -> None:
        self.bot = bot
        self.db = db
        self.prices = prices
        self.interval = interval

    async def run(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("watcher tick failed")
            await asyncio.sleep(self.interval)

    async def _fire(
        self, w: Watch, val: float, display: str, *, ask_symbol: str | None = None, btn_label: str | None = None
    ) -> int:
        if not await self.db.mark_triggered(w.id, val):
            return 0
        await self._notify(w, display, ask_symbol=ask_symbol or w.symbol, btn_label=btn_label)
        return 1

    async def tick(self) -> int:
        watches = [w for w in await self.db.active_watches() if w.kind in KINDS]  # новости — у NewsWatcher
        if not watches:
            return 0
        price_w = [w for w in watches if w.kind in PRICE_KINDS]
        liq_w = [w for w in watches if w.kind in LIQ_KINDS]
        fund_w = [w for w in watches if w.kind in FUNDING_KINDS]
        oi_w = [w for w in watches if w.kind in OI_KINDS]
        fg_w = [w for w in watches if w.kind in FG_KINDS]

        async def empty_dict():
            return {}

        async def empty_none():
            return None

        need_liq_fund = any(w.symbol == ALL_LISTINGS for w in fund_w)
        need_all_fund = any(w.symbol != ALL_LISTINGS for w in fund_w)
        prices, infos, liquid_rates, all_rates, ois, fg = await asyncio.gather(
            self.prices.many({w.symbol for w in price_w}) if price_w else empty_dict(),
            self.prices.many_dex({w.symbol for w in liq_w}) if liq_w else empty_dict(),
            self.prices.all_funding(min_turnover=5_000_000) if need_liq_fund else empty_dict(),
            self.prices.all_funding(min_turnover=0) if need_all_fund else empty_dict(),
            self.prices.many_oi({w.symbol for w in oi_w}) if oi_w else empty_dict(),
            self.prices.fear_greed() if fg_w else empty_none(),
        )

        fired = 0
        for w in price_w:
            price = prices.get(w.symbol)
            if price is not None and is_triggered(w, price):
                label = f"токен {short_addr(w.symbol)}" if is_contract(w.symbol) else w.symbol
                fired += await self._fire(w, price, fmt_price(price), btn_label=label)

        for w in liq_w:
            price, liq = infos.get(w.symbol, (None, None))
            if liq is not None and is_triggered(w, liq):
                note = f"ликвидность {fmt_big(liq)}" + (f" · цена {fmt_price(price)}" if price else "")
                fired += await self._fire(w, liq, note, btn_label=f"токен {short_addr(w.symbol)}")

        for w in fund_w:
            if w.symbol == ALL_LISTINGS:
                matches = [(sym, r) for sym, r in liquid_rates.items() if is_triggered(w, r)]
                if matches:
                    sym, r = max(matches, key=lambda x: abs(x[1]))
                    fired += await self._fire(w, r, f"{esc(sym)}: {_fmt_funding(r)}", ask_symbol=sym, btn_label=sym)
                continue
            val = all_rates.get(w.symbol)
            if val is None:
                val = await self.prices.funding(w.symbol)
            if val is not None and is_triggered(w, val):
                fired += await self._fire(w, val, _fmt_funding(val))

        for w in oi_w:
            oi = ois.get(w.symbol)
            if oi is not None and is_triggered(w, oi):
                fired += await self._fire(w, oi, fmt_big(oi))

        if fg is not None:
            for w in fg_w:
                if is_triggered(w, float(fg)):
                    fired += await self._fire(
                        w, float(fg), f"{fg} / 100", ask_symbol="что на рынке?", btn_label="рынок"
                    )

        return fired

    async def _notify(self, w: Watch, formatted_value: str, *, ask_symbol: str, btn_label: str | None = None) -> None:
        from bot import keyboards, texts  # локально: избегаем циклического импорта

        try:
            await self.bot.send_message(
                w.user_id,
                texts.watch_triggered(describe_watch(w), formatted_value),
                reply_markup=keyboards.watch_triggered(ask_symbol, label=btn_label),
            )
        except TelegramForbiddenError:
            log.info("user %s blocked the bot; disabling their watches", w.user_id)
            await self.db.deactivate_user_watches(w.user_id)
        except TelegramBadRequest as e:
            log.warning("cannot notify %s: %s", w.user_id, e)
