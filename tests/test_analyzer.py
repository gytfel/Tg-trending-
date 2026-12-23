"""Конвейер целиком на подставных ответах API (без сети и без ИИ)."""

import time
from datetime import UTC, datetime

import pytest

from bot.ai import AIHub
from bot.db import Skill
from bot.query_parser import parse_query
from bot.services.analyzer import Analyzer
from bot.services.llm import LLM
from bot.services.progress import Progress
from bot.sources.registry import Registry
from tests.conftest import FakeHttp

PEPE = "0x6982508145454Ce325dDbE47a25d4ec3d2311933"


def small_registry(full, ids):
    r = Registry()
    for i in ids:
        r.add(full.get(i))
    return r


def btc_http() -> FakeHttp:
    now = datetime.now(UTC).strftime("%a, %d %b %Y %H:%M:%S GMT")
    return (
        FakeHttp()
        .add(
            "api.coingecko.com/api/v3/search",
            {
                "coins": [
                    {"id": "bitcoin", "name": "Bitcoin", "symbol": "BTC", "market_cap_rank": 1},
                    {"id": "fake-btc", "name": "Fake", "symbol": "BTC", "market_cap_rank": None},
                ]
            },
        )
        .add(
            "api.coingecko.com/api/v3/coins/bitcoin",
            {
                "market_cap_rank": 1,
                "market_data": {
                    "current_price": {"usd": 100000},
                    "market_cap": {"usd": 2e12},
                    "total_volume": {"usd": 5e10},
                    "price_change_percentage_24h": 9.5,
                },
            },
        )
        .add(
            "api.binance.com/api/v3/ticker/24hr",
            {"lastPrice": "100100", "openPrice": "92000", "quoteVolume": "2000000000"},
        )
        .add(
            "api.bybit.com/v5/market/tickers",
            {
                "result": {
                    "list": [
                        {
                            "lastPrice": "100000",
                            "price24hPcnt": "0.09",
                            "turnover24h": "900000000",
                            "fundingRate": "0.0004",
                            "openInterestValue": "8000000000",
                        }
                    ]
                }
            },
        )
        .add("api.alternative.me/fng/", {"data": [{"value": "80", "value_classification": "Extreme Greed"}]})
        .add(
            "coindesk.com",
            f"<rss><channel><item><title>Bitcoin rallies past $100K</title><link>https://cd/1</link><pubDate>{now}</pubDate></item></channel></rss>",
        )
    )


@pytest.fixture
def llm_off():
    return LLM(AIHub({}), "claude-opus-5-5", "medium", "Test")


async def test_symbol_analysis_without_llm(registry, llm_off):
    reg = small_registry(registry, ["binance", "bybit", "coingecko", "bybit_linear", "fear_greed", "coindesk"])
    progress = Progress()
    an = Analyzer(btc_http(), reg, llm_off, deadline=3)
    res = await an.analyze(parse_query("разбери BTC"), [], progress)
    assert res.kind == "asset" and res.symbols == ["BTC"]
    assert "<b>Bitcoin</b> · BTC · #1" in res.text
    assert "$100" in res.text and "Бирж: 2" in res.text
    assert "фандинг +0.0400%/8ч" in res.text
    assert "Bitcoin rallies past $100K" in res.text
    assert "F&amp;G 80" in res.text
    assert "🧭 <b>Коротко</b>" in res.text and "сильный рост" in res.text and "жадности" in res.text
    assert res.ok == res.asked == 6
    assert progress.lines() == [
        "🧩 Понял задачу: разбор BTC",
        "🔎 Нашёл: Bitcoin (BTC) #1",
        "📡 Собрал данные: 6 из 6 · биржи 2, агрегаторы 1, деривативы 1, новости 1",
        "🧮 Считаю: средняя цена, спред, фандинг, риски",
        "✍️ Пишу ответ",
    ]


async def test_unknown_symbol_is_nothing(registry, llm_off):
    reg = small_registry(registry, ["binance", "coingecko"])
    http = FakeHttp().add("api.coingecko.com/api/v3/search", {"coins": []}).add("coinpaprika", {"currencies": []})
    res = await Analyzer(http, reg, llm_off, deadline=3).analyze(parse_query("ZZZQ"), [])
    assert res.kind == "nothing"


async def test_greeting_without_llm_is_nothing(registry, llm_off):
    res = await Analyzer(FakeHttp(), registry, llm_off).analyze(parse_query("привет как дела"), [])
    assert res.kind == "nothing"


async def test_compare(registry, llm_off):
    def by_symbol(url, params, body):
        price = {"ARBUSDT": "0.5", "OPUSDT": "1.8"}[params["symbol"]]
        return {"lastPrice": price, "openPrice": price, "quoteVolume": "1000"}

    http = (
        FakeHttp()
        .add("api.coingecko.com/api/v3/search", {"coins": []})
        .add("coinpaprika", {"currencies": []})
        .add("api.binance.com", by_symbol)
    )
    reg = small_registry(registry, ["binance"])
    res = await Analyzer(http, reg, llm_off, deadline=3).analyze(parse_query("сравни ARB и OP"), [])
    assert res.kind == "compare"
    assert "⚖️ <b>Сравнение</b>" in res.text and "<pre>" in res.text
    assert res.symbols == ["ARB", "OP"]


async def test_contract_analysis(registry, llm_off):
    pair = {
        "chainId": "ethereum",
        "dexId": "uniswap",
        "pairAddress": "0xpool",
        "baseToken": {"address": PEPE, "symbol": "PEPE", "name": "Pepe"},
        "priceUsd": "0.00001234",
        "liquidity": {"usd": 30000},
        "volume": {"h24": 100000},
        "txns": {"h24": {"buys": 120, "sells": 80}},
        "url": "https://dexscreener.com/ethereum/0xpool",
    }
    http = (
        FakeHttp()
        .add("api.dexscreener.com/latest/dex/tokens/", {"pairs": [pair]})
        .add(
            "api.gopluslabs.io/api/v1/token_security/1",
            {"result": {PEPE.lower(): {"is_mintable": "1", "is_proxy": "1"}}},
        )
    )
    reg = small_registry(registry, ["dexscreener", "goplus", "binance"])
    res = await Analyzer(http, reg, llm_off, deadline=3).analyze(parse_query(PEPE), [])
    assert res.kind == "contract"
    assert res.symbols == []  # контракты не попадают в «чаще спрашивают»
    assert "<b>Pepe</b> · PEPE · ethereum" in res.text
    assert "$0.00001234" in res.text
    assert "🛡 Риск: 🟠 средний" in res.text
    assert "ликвидность ниже $50K" in res.text
    assert not any("binance" in c[1] for c in http.calls)  # CEX по тикеру контракта не дёргаем


class StubLLM:
    enabled = True

    def __init__(self):
        self.seen = None

    async def verdict(self, question, context, skills, agents=None, on_text=None):
        self.seen = (question, context, skills)
        return "**Импульс** сильный <script>\n• держим"


async def test_llm_verdict_is_used_and_escaped(registry):
    reg = small_registry(registry, ["binance", "coingecko"])
    llm = StubLLM()
    skill = Skill(id=1, user_id=1, name="мой стиль", content="свинг без плеча", created_at="")
    q = parse_query("BTC навык мой стиль", ["мой стиль"])
    res = await Analyzer(btc_http(), reg, llm, deadline=3).analyze(q, [skill])
    assert res.used_llm
    assert "🤖 <b>Вывод</b> · навык: мой стиль" in res.text
    assert "<b>Импульс</b> сильный &lt;script&gt;" in res.text
    q, ctx, skills = llm.seen
    assert skills == [skill]
    assert ctx["assets"][0]["symbol"] == "BTC" and ctx["assets"][0]["price_usd"] == pytest.approx(
        100100
    )  # только Binance


async def test_builtin_skill_goes_to_ai_with_bot_numbers(registry):
    from bot.services import skills_builtin

    reg = small_registry(registry, ["binance", "coingecko"])
    llm = StubLLM()
    q = parse_query("BTC навык риск депозит 2000 риск 2%", skills_builtin.names())
    res = await Analyzer(btc_http(), reg, llm, deadline=3).analyze(q, [])
    _, _, skills = llm.seen
    assert [s.name for s in skills] == ["риск"]
    assert skills[0].content.startswith("Ты — риск-менеджер") and "Депозит $2" in skills[0].content
    assert "⚖️ <b>Риск · BTC</b>" in res.text and "🤖 <b>Вывод</b> · навык: риск" in res.text
    assert res.caption.startswith("🧠 Навык: риск")  # с ИИ подпись пишет модель


class CountingLLM(StubLLM):
    def __init__(self):
        super().__init__()
        self.calls = 0

    async def verdict(self, question, context, skills, agents=None, on_text=None):
        self.calls += 1
        return await super().verdict(question, context, skills, agents, on_text)


async def test_ai_answer_cache(registry, monkeypatch):
    reg = small_registry(registry, ["binance", "coingecko"])
    llm = CountingLLM()
    an = Analyzer(btc_http(), reg, llm, deadline=3, ai_cache_seconds=180)
    first = await an.analyze(parse_query("разбери  BTC"), [])
    second = await an.analyze(parse_query("Разбери BTC"), [])  # регистр и пробелы не важны
    assert llm.calls == 1 and first.caption == second.caption and second.used_llm
    await an.analyze(parse_query("стоит ли брать BTC"), [])  # другой вопрос — новый ответ
    assert llm.calls == 2
    clock = time.monotonic() + 181
    monkeypatch.setattr("bot.services.analyzer.time.monotonic", lambda: clock)
    await an.analyze(parse_query("разбери BTC"), [])  # прошло 3 минуты — ответ устарел
    assert llm.calls == 3


async def test_ai_cache_off_and_failed_answers_not_cached(registry):
    reg = small_registry(registry, ["binance", "coingecko"])
    llm = CountingLLM()
    off = Analyzer(btc_http(), reg, llm, deadline=3, ai_cache_seconds=0)
    await off.analyze(parse_query("BTC"), [])
    await off.analyze(parse_query("BTC"), [])
    assert llm.calls == 2

    class Failing(CountingLLM):
        async def verdict(self, *a, **kw):
            self.calls += 1
            return None

    bad = Failing()
    an = Analyzer(btc_http(), reg, bad, deadline=3, ai_cache_seconds=180)
    await an.analyze(parse_query("BTC"), [])
    await an.analyze(parse_query("BTC"), [])
    assert bad.calls == 2  # неудачный ответ не запоминаем


async def test_synthesis_goes_to_ai(registry):
    from bot.services import skills_builtin

    reg = small_registry(registry, ["binance", "coingecko"])
    llm = StubLLM()
    q = parse_query("BTC навык перегрев навык новости", skills_builtin.names())
    res = await Analyzer(btc_http(), reg, llm, deadline=3).analyze(q, [])
    _, _, skills = llm.seen
    synth = [s for s in skills if s.name == "свод"]
    assert synth and synth[0].content.startswith("Пользователь вызвал несколько навыков")
    assert "Свод бота:" in synth[0].content and "🧠 <b>Свод · BTC</b>" in res.text


async def test_refresh_bypasses_ai_and_http_cache(registry):
    from bot.sources.http import Http, fresh_requests

    reg = small_registry(registry, ["binance", "coingecko"])
    llm = CountingLLM()
    an = Analyzer(btc_http(), reg, llm, deadline=3, ai_cache_seconds=180)
    await an.analyze(parse_query("разбери BTC"), [])
    await an.analyze(parse_query("разбери BTC"), [])
    assert llm.calls == 1
    await an.analyze(parse_query("разбери BTC"), [], fresh=True)
    assert llm.calls == 2

    http = Http()
    hits = [0]

    async def factory():
        hits[0] += 1
        return {"v": hits[0]}

    assert await http.memo("k", 60, factory) == {"v": 1}
    assert await http.memo("k", 60, factory) == {"v": 1}
    with fresh_requests(True):
        assert await http.memo("k", 60, factory) == {"v": 2}
    assert await http.memo("k", 60, factory) == {"v": 2}  # кеш обновился свежим значением
