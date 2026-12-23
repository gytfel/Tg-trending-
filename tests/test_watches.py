import pytest

from bot.db import Database, Watch
from bot.services.prices import PriceService
from bot.services.watches import Watcher, describe, is_already_met, is_triggered, parse_number, parse_watch
from bot.sources.registry import Registry
from tests.conftest import FakeHttp

EVM = "0x6982508145454Ce325dDbE47a25d4ec3d2311933"
SOL_MINT = "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"


@pytest.mark.parametrize(
    ("raw", "value"),
    [
        ("120000", 120000),
        ("120 000", 120000),
        ("120,000", 120000),
        ("2,5", 2.5),
        ("120k", 120000),
        ("1.5m", 1.5e6),
        ("2.5b", 2.5e9),
        ("0.00001234", 0.00001234),
    ],
)
def test_parse_number(raw, value):
    assert parse_number(raw) == pytest.approx(value)


@pytest.mark.parametrize(
    ("text", "symbol", "kind", "target"),
    [
        ("BTC > 120000", "BTC", "above", 120000),
        ("btc>120k", "BTC", "above", 120000),
        ("ETH < 3000", "ETH", "below", 3000),
        ("$SOL выше 250", "SOL", "above", 250),
        ("SOL ±5%", "SOL", "move", 5),
        ("SOL 5%", "SOL", "move", 5),
        ("TON +10%", "TON", "up", 10),
        ("DOGE -7,5%", "DOGE", "down", 7.5),
        (f"{EVM} > 0.001", EVM, "above", 0.001),
        (f"{SOL_MINT} ±20%", SOL_MINT, "move", 20),
        (f"{EVM} ликв < 50k", EVM, "liq_below", 50000),
        ("BTC фандинг > 0.05%", "BTC", "funding_above", 0.05),
        ("ETH funding < -0.02%", "ETH", "funding_below", -0.02),
        ("SOL фандинг ±0.04%", "SOL", "funding_move", 0.04),
        ("|фандинг| >= 0.05%", "*", "funding_move", 0.05),
        ("фандинг ±0.05%", "*", "funding_move", 0.05),
        ("BTC oi > 5b", "BTC", "oi_above", 5e9),
        ("ETH ОИ +15%", "ETH", "oi_up", 15),
        ("F&G < 25", "FNG", "fg_below", 25),
        ("fg >= 75", "FNG", "fg_above", 75),
        ("жадность > 80", "FNG", "fg_above", 80),
    ],
)
def test_parse_watch(text, symbol, kind, target):
    spec = parse_watch(text)
    assert spec is not None
    assert (spec.symbol, spec.kind) == (symbol, kind)
    assert spec.target == pytest.approx(target)


def test_parse_watch_with_default_symbol():
    spec = parse_watch("> 95000", default_symbol="BTC")
    assert spec and spec.symbol == "BTC" and spec.kind == "above"
    spec = parse_watch("+/-3%", default_symbol="ETH")
    assert spec and spec.kind == "move" and spec.target == 3
    spec = parse_watch("ликв < 50k", default_symbol=EVM)
    assert spec and spec.symbol == EVM and spec.kind == "liq_below" and spec.target == 50000
    spec = parse_watch("фандинг > 0.05%", default_symbol="BTC")
    assert spec and spec.symbol == "BTC" and spec.kind == "funding_above"


@pytest.mark.parametrize(
    "text",
    ["привет", "BTC", "> abc", "BTC > 0", "", "%", "BTC ликв < 50k", "F&G > 120", "F&G < 0", f"{EVM} oi +10%"],
)
def test_parse_watch_rejects(text):
    assert parse_watch(text) is None


def _w(kind, target, base=100.0):
    return Watch(id=1, user_id=1, symbol="X", kind=kind, target=target, base_price=base, created_at="", active=True)


def test_is_triggered():
    assert is_triggered(_w("above", 110), 111)
    assert not is_triggered(_w("above", 110), 109)
    assert is_triggered(_w("below", 90), 89)
    assert is_triggered(_w("up", 5), 105.1)
    assert not is_triggered(_w("up", 5), 94)
    assert is_triggered(_w("down", 5), 94.9)
    assert is_triggered(_w("move", 5), 94.9)
    assert is_triggered(_w("move", 5), 105.1)
    assert not is_triggered(_w("move", 5), 103)
    assert is_triggered(_w("liq_below", 50_000), 40_000)
    assert is_triggered(_w("funding_above", 0.05), 0.06)
    assert is_triggered(_w("funding_below", -0.02), -0.03)
    assert is_triggered(_w("funding_move", 0.05), -0.06)
    assert not is_triggered(_w("funding_move", 0.05), 0.03)
    assert is_triggered(_w("oi_up", 15, base=1e9), 1.2e9)
    assert is_triggered(_w("fg_below", 25), 20)
    assert is_already_met("liq_below", 40_000, 50_000)
    assert is_already_met("funding_move", -0.06, 0.05)


def test_describe():
    assert describe("BTC", "above", 120000) == "BTC выше $120 000"
    assert describe("SOL", "move", 5, 150) == "SOL ±5% от $150.00"
    assert "ликвидность ниже $50.0K" in describe(EVM, "liq_below", 50000)
    assert "фандинг выше +0.05%/8ч" in describe("BTC", "funding_above", 0.05)
    assert "Fear &amp; Greed ниже 25" in describe("FNG", "fg_below", 25)


class _DummyBot:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str, object]] = []

    async def send_message(self, chat_id: int, text: str, reply_markup=None):
        self.sent.append((chat_id, text, reply_markup))


async def test_watcher_triggers_contract_and_metric_watches(registry):
    db = Database(":memory:")
    await db.connect()
    reg = Registry()
    for sid in ("dexscreener", "binance_futures", "fear_greed"):
        reg.add(registry.get(sid))
    http = (
        FakeHttp()
        .add(
            f"api.dexscreener.com/latest/dex/tokens/{EVM}",
            {"pairs": [{"baseToken": {"address": EVM.lower()}, "priceUsd": "0.002", "liquidity": {"usd": 40_000}}]},
        )
        .add("fapi.binance.com/fapi/v1/premiumIndex", [{"symbol": "XYZUSDT", "lastFundingRate": "0.0008"}])
        .add("fapi.binance.com/fapi/v1/ticker/24hr", [{"symbol": "XYZUSDT", "quoteVolume": "20000000"}])
        .add("api.bybit.com/v5/market/tickers", {"result": {"list": []}})
        .add("fapi.binance.com/fapi/v1/openInterest", {"openInterest": "20000"})
        .add(
            "fapi.binance.com/fapi/v1/premiumIndex?symbol=BTCUSDT", {"markPrice": "100000", "lastFundingRate": "0.0001"}
        )
        .add("api.alternative.me/fng/", {"data": [{"value": "18", "value_classification": "Extreme Fear"}]})
    )
    bot = _DummyBot()
    prices = PriceService(http, reg)
    try:
        await db.add_watch(1, EVM, "above", 0.0015, 0.001)
        await db.add_watch(1, EVM, "liq_below", 50_000, 100_000)
        await db.add_watch(1, "*", "funding_move", 0.05, None)
        await db.add_watch(1, "FNG", "fg_below", 25, 40)

        fired = await Watcher(bot, db, prices).tick()
        assert fired == 4
        assert len(bot.sent) == 4
        texts_sent = "\n".join(t for _, t, _ in bot.sent)
        assert "$0.002" in texts_sent and "$40.0K" in texts_sent and "XYZ" in texts_sent and "18 / 100" in texts_sent
        assert await db.active_watches() == []
    finally:
        await db.close()


async def test_price_service_batch_binance_and_health(registry):
    from bot.sources.health import Health

    reg = Registry()
    for sid in ("binance", "bybit"):
        reg.add(registry.get(sid))

    http = (
        FakeHttp()
        .add(
            "api.binance.com/api/v3/ticker/price",
            [{"symbol": "BTCUSDT", "price": "95000.5"}, {"symbol": "ETHUSDT", "price": "3200.1"}],
        )
        .add(
            "api.bybit.com/v5/market/tickers",
            {"result": {"list": [{"symbol": "RAREXUSDT", "lastPrice": "1.25"}]}},
        )
    )
    health = Health(auth_limit=2)
    prices = PriceService(http, reg, health=health)
    got = await prices.many({"BTC", "ETH", "RAREX"})
    assert got == {"BTC": pytest.approx(95000.5), "ETH": pytest.approx(3200.1), "RAREX": pytest.approx(1.25)}
    assert sum(1 for _, u, _ in http.calls if "ticker/price" in u) == 1
    assert not any("ticker/24hr" in u and (p or {}).get("symbol") in ("BTCUSDT", "ETHUSDT") for _, u, p in http.calls)

    # Если Binance на паузе — сразу идём в Bybit без ожидания таймаута Binance
    health.record([("binance", "HTTP 403"), ("binance", "HTTP 403")])
    assert health.is_paused("binance")
    calls_before = len(http.calls)
    got2 = await prices.many({"RAREX"})
    assert got2 == {"RAREX": pytest.approx(1.25)}
    new_urls = [u for _, u, _ in http.calls[calls_before:]]
    assert not any("api.binance.com" in u for u in new_urls)
    assert any("api.bybit.com" in u for u in new_urls)
