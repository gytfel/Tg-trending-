"""Тесты свечных графиков: ряды EMA/RSI, CandlesCard, PNG-отрисовка, /chart и кнопки переключения."""

from __future__ import annotations

import io
from datetime import UTC, datetime

import pytest
from aiogram.methods import EditMessageMedia, SendPhoto
from PIL import Image

from bot.handlers.ta_chart import clean_symbol, detect_request
from bot.query_parser import parse_query
from bot.render import Brand, CandlesCard, LevelLine, render
from bot.services import cards, ta
from tests.ta_fixtures import D1, H4, daily, four_hour, klines
from tests.test_bot_flow import GROUP, UID, cb, make_env, msg
from tests.test_html import assert_tg_html

BRAND = Brand("Trending", "trending_bot", datetime(2026, 12, 22, 14, 30, tzinfo=UTC))


def _png_ok(data: bytes) -> None:
    img = Image.open(io.BytesIO(data))
    assert img.format == "PNG" and img.size == (1280, 720)


def _multi_tf_http(symbol: str = "BTC"):
    days = daily(300, 30000, 0.0025, 0.05)
    h4 = klines(four_hour(days), H4)
    h1_closes = []
    for a, b in zip(days[-14:-1], days[-13:], strict=True):
        for k in range(1, 25):
            h1_closes.append((a + (b - a) * k / 24) * (1 + 0.003 * (1 if k % 2 else -1)))
    h1 = klines(h1_closes, 3600 * 1000)
    d1 = klines(days, D1)
    w1 = klines(days[::7] + [days[-1]], 7 * D1)
    from tests.conftest import FakeHttp

    return FakeHttp().add(
        "api.binance.com/api/v3/klines",
        lambda url, params, body: (
            {"1h": h1, "4h": h4, "1d": d1, "1w": w1}.get(params["interval"], [])
            if params["symbol"] == f"{symbol}USDT"
            else []
        ),
    )


async def test_frame_exposes_rsi_and_ema_series():
    http = _multi_tf_http()
    res = await ta.analyze_symbol(http, "BTC", "4h")
    assert res is not None
    b = res.base
    assert len(b.rsi_values) == len(b.cs)
    assert len(b.ema20_values) == len(b.cs)
    assert len(b.ema50_values) == len(b.cs)
    assert len(b.ema200_values) == len(b.cs)
    assert b.rsi_values[-1] == b.rsi
    assert b.ema20_values[-1] == b.ema20
    assert b.ema50_values[-1] == b.ema50
    assert b.ema200_values[-1] == b.ema200


async def test_candles_card_render_with_and_without_setup():
    res = await ta.analyze_symbol(_multi_tf_http(), "BTC", "4h")
    assert res is not None

    c_plain = cards.candles_card(res, "BTC", show_setup=False)
    assert isinstance(c_plain, CandlesCard)
    assert len(c_plain.opens) == 100
    assert all(lv.kind in ("sup", "res") for lv in c_plain.levels)
    _png_ok(render(c_plain, BRAND))

    c_setup = cards.candles_card(res, "BTC", show_setup=True)
    assert isinstance(c_setup, CandlesCard)
    assert c_setup.setup_label.startswith("Сетап:")
    kinds = {lv.kind for lv in c_setup.levels}
    assert {"entry", "stop", "tp"} <= kinds
    _png_ok(render(c_setup, BRAND))

    cap_plain = ta.chart_caption(res, "BTC", show_setup=False)
    cap_setup = ta.chart_caption(res, "BTC", show_setup=True)
    assert_tg_html(cap_plain)
    assert_tg_html(cap_setup)
    assert "🎯 <b>Сетап" in cap_setup and len(cap_setup) <= 1024


def test_candles_render_edge_cases():
    # Меньше 2 свечей — заглушка, не падаем
    _png_ok(render(CandlesCard("BTC", "4ч", [0], [100], [101], [99], [100], [1]), BRAND))
    # Плоская цена, нулевой объём, пустой RSI
    flat = CandlesCard(
        "PEPE",
        "1ч",
        [i * 3600000 for i in range(20)],
        [0.000012] * 20,
        [0.000012] * 20,
        [0.000012] * 20,
        [0.000012] * 20,
        [0.0] * 20,
        price="$0.000012",
        change_pct=0.0,
        levels=[LevelLine(0.000012, "S", "sup")],
    )
    _png_ok(render(flat, Brand("Бот")))


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("график BTC", ("BTC", "4h")),
        ("график SOL 1ч", ("SOL", "1h")),
        ("свечи ETH дневка", ("ETH", "1d")),
        ("chart AVAX 1d", ("AVAX", "1d")),
        ("разбери BTC", None),
        ("тейки по BTC", None),
        ("BTC навык теханализ", None),
        ("график BTC и ETH", None),
        ("что такое свечи", None),
    ],
)
def test_detect_chart_request(text, expected):
    parsed = parse_query(text, ["тейки", "теханализ"])
    assert detect_request(text, parsed) == expected


def test_clean_symbol():
    assert clean_symbol("$btcusdt") == "BTC"
    assert clean_symbol("ETH") == "ETH"
    assert clean_symbol("../evil") is None


async def test_chart_command_words_and_tf_switching(registry, dispatcher):
    session, feed, svc = await make_env(registry, dispatcher, report_style="card")
    svc.http.routes.insert(0, _multi_tf_http("BTC").routes[0])
    try:
        # 1) /chart без аргумента — подсказка
        await feed(msg("/chart"))
        assert "Укажи монету" in session.last().text

        # 2) /chart BTC 1ч — картинка и не тратим запас
        await feed(msg("/chart BTC 1ч"))
        photo = [r for r in session.requests if isinstance(r, SendPhoto)][-1]
        assert "📈 <b>График · BTC · 1ч</b>" in photo.caption
        assert ["1ч", "4ч", "1д"] == [b.text for b in photo.reply_markup.inline_keyboard[0]]
        assert photo.reply_markup.inline_keyboard[0][0].style == "primary"
        assert (await svc.quota.status(UID)).used == 0

        # 3) Переключение таймфрейма и включение сетапа редактируют то же сообщение
        await feed(cb("ch:tf:BTC:1d:0", message_id=999))
        edit = [r for r in session.requests if isinstance(r, EditMessageMedia)][-1]
        assert "📈 <b>График · BTC · 1д</b>" in edit.media.caption
        assert edit.reply_markup.inline_keyboard[0][2].style == "primary"

        await feed(cb("ch:tf:BTC:4h:1", message_id=999))
        edit2 = [r for r in session.requests if isinstance(r, EditMessageMedia)][-1]
        assert "🎯 <b>Сетап" in edit2.media.caption
        assert edit2.reply_markup.inline_keyboard[1][0].text == "🎯 Сетап: вкл"

        # 4) Запросом словами — тоже работает без списания запаса
        before_photos = sum(1 for r in session.requests if isinstance(r, SendPhoto))
        await feed(msg("график BTC 4ч"))
        assert sum(1 for r in session.requests if isinstance(r, SendPhoto)) == before_photos + 1
        assert (await svc.quota.status(UID)).used == 0

        # 5) Кнопка «📈 График» под отчётом о монете и работа в группе
        await feed(msg("разбери BTC"))
        report_photo = [r for r in session.requests if isinstance(r, SendPhoto)][-1]
        assert "📈 График" in [b.text for row in report_photo.reply_markup.inline_keyboard for b in row]
        await feed(cb("ch:show:BTC:4h:0", GROUP))
        grp_photo = [r for r in session.requests if isinstance(r, SendPhoto)][-1]
        assert grp_photo.chat_id == GROUP.id and grp_photo.reply_parameters is not None

        # 6) Неизвестная монета — честный ответ
        await feed(msg("/chart NOPECOIN"))
        assert "NOPECOIN/USDT" in session.last().text
    finally:
        await svc.db.close()
