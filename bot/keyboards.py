"""Inline-клавиатуры. Синие кнопки — style="primary" (Bot API 9.4+)."""

from __future__ import annotations

from aiogram.types import InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.callbacks import CANCEL, Ask, ChartCb, Nav, ReportCb, ScreenCb, SkillCb, WatchCb
from bot.db import Skill, Watch

PRIMARY = "primary"
DANGER = "danger"
BACK = "← Назад"


def main_menu() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="✱ Разобрать монету", callback_data=Nav(to="analyze"), style=PRIMARY)
    b.button(text="🔔 Слежки", callback_data=Nav(to="watches"))
    b.button(text="🧠 Навыки", callback_data=Nav(to="skills"))
    b.button(text="👤 Профиль", callback_data=Nav(to="profile"))
    b.button(text="❓ Помощь", callback_data=Nav(to="help"))
    b.adjust(1, 2, 2)
    return b.as_markup()


def group_menu(bot_username: str | None) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="✱ Разобрать монету", callback_data=Nav(to="analyze"), style=PRIMARY)
    b.button(text="❓ Помощь", callback_data=Nav(to="help"))
    if bot_username:
        b.button(text="👤 Мои настройки", url=private_link(bot_username, "menu"))
    b.adjust(1, 2)
    return b.as_markup()


def private_link(bot_username: str, payload: str) -> str:
    """Ссылка, которая открывает личный чат с ботом сразу на нужном разделе (/start <payload>)."""
    return f"https://t.me/{bot_username}?start={payload}"


def open_private(bot_username: str, payload: str, text: str = "👤 Открыть в личке") -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text=text, url=private_link(bot_username, payload))
    return b.as_markup()


def analyze(trending: list[tuple[str, bool]]) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for symbol, hot in trending:
        b.button(text=f"{'🔥' if hot else '⭐'} {symbol}", callback_data=Ask(symbol=symbol))
    b.button(text="📊 Скринер рынка", callback_data=ScreenCb(screen="menu"))
    b.button(text=BACK, callback_data=Nav(to="menu"))
    rows = [2] * (len(trending) // 2) + ([1] if len(trending) % 2 else []) + [1, 1]
    b.adjust(*rows)
    return b.as_markup()


def screener(current: str | None = None) -> InlineKeyboardMarkup:
    """Переключение экранов скринера; текущий — синим, плюс «обновить»."""
    from bot.services.screener import SCREENS

    b = InlineKeyboardBuilder()
    for s in SCREENS.values():
        kw = {"style": PRIMARY} if s.key == current else {}
        b.button(text=f"{s.icon} {s.button}", callback_data=ScreenCb(screen=s.key), **kw)
    if current in SCREENS:
        b.button(text="🔄 Обновить", callback_data=ScreenCb(screen=current))
    b.button(text="✱ Меню", callback_data=Nav(to="menu"))
    b.adjust(3, 3, 2 if current in SCREENS else 1)
    return b.as_markup()


def newpools(chain: str | None, tokens: list[tuple[str, str]], *, watching: bool | None) -> InlineKeyboardMarkup:
    """Экран «🧪 Новые на DEX»: разбор токена, фильтр сети, подписка (только в личке — watching не None)."""
    from bot.services import dexscan

    b = InlineKeyboardBuilder()
    for sym, addr in tokens:
        b.button(text=f"✱ {sym[:14]}", callback_data=Ask(symbol=addr))
    for net in (None, *dexscan.NETS):
        kw = {"style": PRIMARY} if net == chain else {}
        label = dexscan.chain_label(net) if net else "Все сети"
        b.button(text=label, callback_data=ScreenCb(screen=dexscan.screen_key(net)), **kw)
    if watching is not None:
        b.button(
            text=dex_watch_label(watching),
            callback_data=WatchCb(action="dex", symbol=chain or dexscan.ALL_CHAINS),
        )
    b.button(text="🔄 Обновить", callback_data=ScreenCb(screen=dexscan.screen_key(chain)))
    b.button(text="📊 Скринер", callback_data=ScreenCb(screen="menu"))
    n = len(tokens)
    b.adjust(*([2] * (n // 2) + ([1] if n % 2 else [])), 3, 2, *([1] if watching is not None else []), 2)
    return b.as_markup()


def dex_watch_label(watching: bool) -> str:
    return "🔕 Не присылать новые" if watching else "🔔 Присылать новые 🟢"


def dex_alert(token: tuple[str, str] | None, watch_id: int) -> InlineKeyboardMarkup:
    """Под уведомлением о новом токене."""
    b = InlineKeyboardBuilder()
    if token:
        b.button(text=f"✱ Разобрать {token[0][:14]}", callback_data=Ask(symbol=token[1]), style=PRIMARY)
    b.button(text="🧪 Все новые", callback_data=ScreenCb(screen="newpools"))
    b.button(text="🔕 Не присылать", callback_data=WatchCb(action="off", id=watch_id))
    b.adjust(*([1] if token else []), 2)
    return b.as_markup()


def skills(items: list[Skill]) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for s in items:
        b.button(text=f"📘 {s.name}", callback_data=SkillCb(action="view", id=s.id))
    b.button(text="+ Новый навык", callback_data=SkillCb(action="new"), style=PRIMARY)
    b.button(text=BACK, callback_data=Nav(to="menu"))
    b.adjust(*([2] * (len(items) // 2) + ([1] if len(items) % 2 else [])), 1, 1)
    return b.as_markup()


def skill_view(skill_id: int) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="🗑 Удалить", callback_data=SkillCb(action="del", id=skill_id), style=DANGER)
    b.button(text="← К навыкам", callback_data=Nav(to="skills"))
    b.adjust(2)
    return b.as_markup()


def skill_delete_confirm(skill_id: int) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="Да, удалить", callback_data=SkillCb(action="del_ok", id=skill_id), style=DANGER)
    b.button(text="Отмена", callback_data=SkillCb(action="view", id=skill_id))
    b.adjust(2)
    return b.as_markup()


def skill_saved() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="🧠 К навыкам", callback_data=Nav(to="skills"))
    b.button(text="✱ В меню", callback_data=Nav(to="menu"))
    b.adjust(2)
    return b.as_markup()


def cancel() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="✖ Отмена", callback_data=CANCEL)
    return b.as_markup()


def watches(items: list[tuple[Watch, str]]) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for w, desc in items:
        b.button(text=f"🗑 {desc}", callback_data=WatchCb(action="del", id=w.id))
    b.button(text="+ Новая слежка", callback_data=WatchCb(action="new"), style=PRIMARY)
    b.button(text="+ 📰 Новости монеты", callback_data=WatchCb(action="news"))
    listings = any(w.kind == "listings" for w, _ in items)
    b.button(text="🆕 Листинги: выключить" if listings else "🆕 Все листинги", callback_data=WatchCb(action="listings"))
    b.button(text=BACK, callback_data=Nav(to="menu"))
    b.adjust(*([1] * len(items)), 1, 2, 1)
    return b.as_markup()


def news_alert(symbol: str | None, watch_id: int) -> InlineKeyboardMarkup:
    """Под уведомлением о новости или листинге."""
    b = InlineKeyboardBuilder()
    if symbol:
        b.button(text=f"✱ Разобрать {symbol}", callback_data=Ask(symbol=symbol), style=PRIMARY)
        b.button(text="🔕 Не следить", callback_data=WatchCb(action="off", id=watch_id))
    else:
        b.button(text="🔕 Отключить листинги", callback_data=WatchCb(action="off", id=watch_id))
        b.button(text="🔔 Слежки", callback_data=Nav(to="watches"))
    b.adjust(2)
    return b.as_markup()


def watch_saved() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="🔔 Все слежки", callback_data=Nav(to="watches"))
    b.button(text="✱ В меню", callback_data=Nav(to="menu"))
    b.adjust(2)
    return b.as_markup()


def watch_triggered(symbol: str, *, label: str | None = None) -> InlineKeyboardMarkup:
    btn = "✱ Обзор рынка" if symbol == "что на рынке?" else f"✱ Разобрать {label or symbol}"
    b = InlineKeyboardBuilder()
    b.button(text=btn, callback_data=Ask(symbol=symbol), style=PRIMARY)
    b.button(text="🔔 Слежки", callback_data=Nav(to="watches"))
    b.adjust(2)
    return b.as_markup()


def report(
    symbol: str | None,
    details: bool = False,
    *,
    sources: bool = False,
    contract: bool = False,
    watch_label: str | None = None,
) -> InlineKeyboardMarkup:
    """details=True — под карточкой: построчный отчёт открывается кнопкой «📋 Подробно».

    sources=True — кнопка «📊 Источники» (кто ответил): только админу в личке.
    """
    b = InlineKeyboardBuilder()
    if symbol:
        if contract:
            b.button(
                text=f"🔔 Следить за {watch_label or 'токеном'}", callback_data=WatchCb(action="new", symbol=symbol)
            )
        else:
            b.button(text=f"🔔 Следить за {symbol}", callback_data=WatchCb(action="new", symbol=symbol))
            b.button(text=f"📰 Новости {symbol}", callback_data=WatchCb(action="news", symbol=symbol))
            b.button(text="📈 График", callback_data=ChartCb(action="show", symbol=symbol))
    b.button(text="🔄 Обновить", callback_data=ReportCb(action="refresh"))
    if details:
        b.button(text="📋 Подробно", callback_data=ReportCb(action="details"))
    if sources:
        b.button(text="📊 Источники", callback_data=ReportCb(action="sources"))
    b.button(text="✱ Меню", callback_data=Nav(to="menu"))
    b.adjust(2)
    return b.as_markup()


def candles_chart(symbol: str, tf: str, *, show_setup: bool = False) -> InlineKeyboardMarkup:
    """Клавиатура под свечным графиком: переключение 1ч/4ч/1д, сетап и обновление."""
    sym = symbol.upper()
    setup_flag = 1 if show_setup else 0
    b = InlineKeyboardBuilder()
    for code, label in (("1h", "1ч"), ("4h", "4ч"), ("1d", "1д")):
        kw = {"style": PRIMARY} if code == tf else {}
        b.button(text=label, callback_data=ChartCb(action="tf", symbol=sym, tf=code, setup=setup_flag), **kw)
    b.button(
        text="🎯 Сетап: вкл" if show_setup else "🎯 Сетап: выкл",
        callback_data=ChartCb(action="tf", symbol=sym, tf=tf, setup=0 if show_setup else 1),
    )
    b.button(text="🔄 Обновить", callback_data=ChartCb(action="tf", symbol=sym, tf=tf, setup=setup_flag))
    b.button(text=f"✱ Разбор {sym}", callback_data=Ask(symbol=sym))
    b.button(text="✱ Меню", callback_data=Nav(to="menu"))
    b.adjust(3, 2, 2)
    return b.as_markup()


def glossary(terms: list, *, ai: bool) -> InlineKeyboardMarkup:
    """Под ответом из словаря: глубже с ИИ (если есть ключ) и «посмотреть вживую» на данных."""
    b = InlineKeyboardBuilder()
    if ai and terms:
        b.button(text="🧠 Подробнее с ИИ", callback_data=Ask(symbol=f"?{terms[0].key}"), style=PRIMARY)
    for live in dict.fromkeys(t.live for t in terms if t.live):
        b.button(text=f"▶️ {live}", callback_data=Ask(symbol=live))
    b.button(text="✱ Меню", callback_data=Nav(to="menu"))
    b.adjust(1)
    return b.as_markup()


def back(to: str = "menu") -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text=BACK, callback_data=Nav(to=to))
    return b.as_markup()


def help_kb(bot_username: str | None = None, support_url: str = "", *, admin: bool = False) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    top = 0
    if bot_username:
        b.button(text="➕ Добавить в чат", url=f"https://t.me/{bot_username}?startgroup=true")
        top += 1
    if support_url:
        b.button(text="💬 Поддержка", url=support_url)
        top += 1
    if admin:  # каталог источников — служебный экран, только админу
        b.button(text="🔌 Источники данных", callback_data=Nav(to="sources"))
    b.button(text=BACK, callback_data=Nav(to="menu"))
    b.adjust(*([top] if top else []), *([1] if admin else []), 1)
    return b.as_markup()
