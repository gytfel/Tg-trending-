"""«✱ Думаю…»: таймер, прореживание правок, остановка; шаги пишутся, но в чат не попадают."""

import asyncio

from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import EditMessageText

from bot.handlers.thinking import ThinkingMessage
from bot.services.progress import Progress
from tests.test_html import assert_tg_html


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class FakeMessage:
    def __init__(self, fail_with=None):
        self.edits: list[str] = []
        self.fail_with = fail_with

    async def edit_text(self, text, **kw):
        if self.fail_with is not None:
            err, self.fail_with = self.fail_with, None
            raise err
        self.edits.append(text)
        return self

    async def answer(self, text, **kw):
        self.edits.append(text)
        return self


async def test_progress_base_records_steps():
    p = Progress()
    await p.step("🧩", "Понял задачу")
    n = [3]
    await p.step("🔧", lambda: f"Работаю с данными: {n[0]} из 10")
    n[0] = 7
    assert p.lines() == ["🧩 Понял задачу", "🔧 Работаю с данными: 7 из 10"]
    await p.update("Собрал данные", icon="📡")
    assert p.lines()[-1] == "📡 Собрал данные"


async def test_render_like_ai_chat():
    clock = FakeClock()
    t = ThinkingMessage(FakeMessage(), clock=clock)
    assert t.render() == "✱ <b>Думаю.</b>\n<i>⏱ 0 с</i>"
    clock.t += 12
    t._frame = 2
    text = t.render()
    assert text == "✱ <b>Думаю...</b>\n<i>⏱ 12 с</i>"
    assert_tg_html(text)


async def test_steps_are_recorded_but_not_shown():
    t = ThinkingMessage(FakeMessage(), clock=FakeClock())
    await t.step("📰", "Читаю новости")
    await t.step(lambda: "💱", lambda: "Сверяю цены на биржах")
    assert "Читаю новости" not in t.render() and "Сверяю" not in t.render()
    assert t.current() == ("💱", "Сверяю цены на биржах")
    assert t.lines() == ["📰 Читаю новости", "💱 Сверяю цены на биржах"]


async def test_edits_only_when_timer_changes():
    clock, msg = FakeClock(), FakeMessage()
    t = ThinkingMessage(msg, clock=clock, min_gap=1.0)
    await t._flush(force=True)
    await t.step("🧩", "Понял задачу")  # шаг не меняет сообщение — правки нет
    assert len(msg.edits) == 1
    clock.t += 1.1
    t._frame += 1
    await t._flush(force=True)  # так делает тикер: точки и секунды
    assert len(msg.edits) == 2 and msg.edits[-1] == "✱ <b>Думаю..</b>\n<i>⏱ 1 с</i>"


async def test_flood_control_pauses_edits():
    clock = FakeClock()
    err = TelegramRetryAfter(method=EditMessageText(text="x"), message="Flood", retry_after=5)
    msg = FakeMessage(fail_with=err)
    t = ThinkingMessage(msg, clock=clock)
    await t.step("🧩", "a")  # получили 429 — ждём 5 с
    await t._flush(force=True)
    assert msg.edits == []
    clock.t += 6
    await t._flush(force=True)
    assert len(msg.edits) == 1


async def test_start_animates_and_close_stops():
    chat = FakeMessage()
    t = await ThinkingMessage.start(chat, interval=0.02, min_gap=0)
    assert chat.edits[0] == "✱ <b>Думаю.</b>\n<i>⏱ 0 с</i>"
    await asyncio.sleep(0.07)
    await t.close()
    frames = len(chat.edits)
    assert frames >= 2 and any("Думаю.." in e for e in chat.edits)
    await asyncio.sleep(0.05)
    await t.step("🔎", "после закрытия")
    assert len(chat.edits) == frames  # после close() сообщение больше не трогаем


async def test_tick_aligns_to_start_time_without_drift(monkeypatch):
    clock, msg = FakeClock(), FakeMessage()
    t = ThinkingMessage(msg, interval=1.0, min_gap=0, clock=clock)
    sleeps: list[float] = []
    # 1) раннее пробуждение на 8 мс — всё равно показывает 1 с, а не повторяет 0 с; HTTP идёт 0.3 с
    # 2) запрос завис на 1.4 с (до 3.4 с) — следующий тик ждёт 4.0 с (0.6 с) без пачки догоняющих правок
    plan = [(0.992, 0.3), (1.0, 1.4), (1.0, 0.0)]

    async def fake_sleep(delay):
        sleeps.append(round(delay, 3))
        wake, _ = plan[len(sleeps) - 1]
        if len(sleeps) == 1:
            clock.t += wake  # раннее пробуждение вместо полных 1.0 с
        else:
            clock.t += delay

    orig_flush = t._flush

    async def slow_flush(force=False):
        await orig_flush(force=force)
        _, latency = plan[len(sleeps) - 1]
        clock.t += latency
        if len(sleeps) >= len(plan):
            t._closed = True

    monkeypatch.setattr("bot.handlers.thinking.asyncio.sleep", fake_sleep)
    monkeypatch.setattr(t, "_flush", slow_flush)
    await t._tick()
    assert sleeps == [1.0, 0.708, 0.6]
    assert msg.edits == [
        "✱ <b>Думаю..</b>\n<i>⏱ 1 с</i>",
        "✱ <b>Думаю...</b>\n<i>⏱ 2 с</i>",
        "✱ <b>Думаю.</b>\n<i>⏱ 4 с</i>",
    ]


async def test_changed_does_not_race_ticker_and_start_compensates_rtt():
    clock = FakeClock()

    class SlowChat(FakeMessage):
        async def answer(self, text, **kw):
            clock.t += 0.24  # первичный запрос шёл 240 мс
            self.edits.append(text)
            return self

        async def edit_text(self, text, **kw):
            clock.t += 0.24
            self.edits.append(text)
            return self

    chat = SlowChat()
    t = await ThinkingMessage.start(chat, interval=1.0, min_gap=0, clock=clock)
    try:
        # _t0 сброшен на момент появления «0 с», половина RTT (0.12 с) учтена в упреждении
        assert t._t0 == 1000.24 and round(t._lead, 3) == 0.12
        # step() во время работы тикера не дёргает сеть и не сбивает расписание
        clock.t += 1.0
        await t.step("📡", "собираю")
        assert len(chat.edits) == 1
        # при упреждении 0.12 с первый тик стартует на 0.88 с и уже показывает «1 с»
        t._t0 = 1000.0
        clock.t = 1000.88
        t._frame = 1
        await t._flush(force=True)
        assert chat.edits[-1] == "✱ <b>Думаю..</b>\n<i>⏱ 1 с</i>"
        assert t._lead <= 0.15
    finally:
        await t.close()


async def test_lead_is_capped_and_disabled_for_fast_test_intervals():
    t = ThinkingMessage(FakeMessage(), interval=1.0, clock=FakeClock())
    t._update_lead(2.0)
    assert t._lead == 0.15
    fast = ThinkingMessage(FakeMessage(), interval=0.02, clock=FakeClock())
    fast._update_lead(0.5)
    assert fast._lead == 0.0
