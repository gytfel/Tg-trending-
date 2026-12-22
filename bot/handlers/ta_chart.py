"""📈 Свечной график: /chart BTC [1ч|4ч|1д], запросы словами и кнопки переключения таймфрейма."""

from __future__ import annotations

import asyncio
import logging
import re

from aiogram import Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.types import BufferedInputFile, CallbackQuery, InputMediaPhoto, Message
from aiogram.utils.chat_action import ChatActionSender

from bot import keyboards
from bot.callbacks import ChartCb
from bot.formatting import esc
from bot.handlers.common import now_in
from bot.render import Brand, render
from bot.services import Services, cards, ta

log = logging.getLogger(__name__)
router = Router(name="ta_chart")

_SYM_RE = re.compile(r"^[A-Z0-9]{1,16}$")
_CHART_RE = re.compile(r"(?i)(?<![\w])(?:график\w*|свеч\w*|chart|candles?)(?![\w])")
_OTHER_TA_RE = re.compile(r"(?i)(?:тейк\w*|сетап\w*|дивер\w*|волатил\w*|теханализ\w*|скрин\w*)")
_SETUP_WORD_RE = re.compile(r"(?i)(?:setup|сетап\w*|тейк\w*)")


def clean_symbol(raw: str) -> str | None:
    sym = raw.strip().lstrip("$").upper()
    if sym.endswith("USDT") and len(sym) > 4:
        sym = sym[:-4]
    return sym if _SYM_RE.match(sym) else None


def detect_request(text: str, parsed) -> tuple[str, str] | None:
    """«график BTC», «свечи SOL 1ч», «chart ETH 1d» → (тикер, таймфрейм)."""
    if parsed.contracts or parsed.skills or len(parsed.symbols) != 1:
        return None
    if not _CHART_RE.search(text) or _OTHER_TA_RE.search(text):
        return None
    sym = clean_symbol(parsed.symbols[0])
    if sym is None:
        return None
    return sym, ta.timeframe_from(text)


async def _build_chart(
    chat_msg: Message, symbol: str, tf: str, svc: Services, *, show_setup: bool
) -> tuple[bytes, str, str] | None:
    tf = tf if tf in ta.TIMEFRAMES else ta.DEFAULT_TF
    data = await ta.analyze_symbol(svc.http, symbol, tf)
    if data is None:
        return None
    card = cards.candles_card(data, symbol, show_setup=show_setup)
    if card is None:
        return None
    me = await chat_msg.bot.me()
    brand = Brand(svc.settings.bot_name, me.username, now_in(svc.settings.timezone))
    png = await asyncio.to_thread(render, card, brand)
    caption = ta.chart_caption(data, symbol, show_setup=show_setup)
    return png, caption, tf


async def send_candles(
    chat_msg: Message,
    symbol: str,
    tf: str,
    svc: Services,
    *,
    show_setup: bool = False,
    reply: bool = False,
) -> None:
    sym = clean_symbol(symbol)
    send = chat_msg.reply if reply else chat_msg.answer
    if sym is None:
        await send("📈 Напиши тикер, например: <code>/chart BTC</code> или <code>график SOL 1ч</code>.")
        return
    try:
        async with ChatActionSender.typing(bot=chat_msg.bot, chat_id=chat_msg.chat.id):
            built = await _build_chart(chat_msg, sym, tf, svc, show_setup=show_setup)
    except Exception:  # noqa: BLE001 — график не должен ронять бота
        log.exception("candles chart failed for %s %s", sym, tf)
        await send(f"⚠️ Не удалось построить график {esc(sym)}. Попробуй позже.")
        return
    if built is None:
        await send(f"📉 Свечей пары <b>{esc(sym)}/USDT</b> на Binance и Bybit не нашлось.")
        return
    png, caption, norm_tf = built
    send_photo = chat_msg.reply_photo if reply else chat_msg.answer_photo
    await send_photo(
        BufferedInputFile(png, filename=f"{sym}_{norm_tf}.png"),
        caption=caption,
        reply_markup=keyboards.candles_chart(sym, norm_tf, show_setup=show_setup),
    )


@router.message(Command("chart"))
async def cmd_chart(message: Message, command: CommandObject, svc: Services) -> None:
    args = (command.args or "").strip()
    in_group = message.chat.type != ChatType.PRIVATE
    if not args:
        send = message.reply if in_group else message.answer
        await send("📈 Укажи монету: <code>/chart BTC</code> или <code>/chart SOL 1ч</code> (доступны 1ч, 4ч, 1д).")
        return
    tokens = args.split()
    sym = clean_symbol(tokens[0])
    if sym is None:
        send = message.reply if in_group else message.answer
        await send("📈 Не понял тикер. Пример: <code>/chart BTC 4ч</code>.")
        return
    rest = " ".join(tokens[1:])
    await send_candles(
        message,
        sym,
        ta.timeframe_from(rest),
        svc,
        show_setup=bool(_SETUP_WORD_RE.search(rest)),
        reply=in_group,
    )


@router.callback_query(ChartCb.filter())
async def chart_cb(cb: CallbackQuery, callback_data: ChartCb, svc: Services) -> None:
    if not isinstance(cb.message, Message):
        await cb.answer()
        return
    sym = clean_symbol(callback_data.symbol)
    if sym is None:
        await cb.answer("Некорректный тикер", show_alert=True)
        return
    tf = callback_data.tf if callback_data.tf in ta.TIMEFRAMES else ta.DEFAULT_TF
    show_setup = bool(callback_data.setup)
    in_group = cb.message.chat.type != ChatType.PRIVATE

    if callback_data.action == "show":
        await cb.answer("📈 Строю график…")
        await send_candles(cb.message, sym, tf, svc, show_setup=show_setup, reply=in_group)
        return

    # переключение таймфрейма / сетапа / обновление прямо в том же сообщении
    await cb.answer("Обновляю график…")
    try:
        built = await _build_chart(cb.message, sym, tf, svc, show_setup=show_setup)
    except Exception:  # noqa: BLE001
        log.exception("candles chart update failed for %s %s", sym, tf)
        await cb.answer("Не удалось обновить график", show_alert=True)
        return
    if built is None:
        await cb.answer(f"Свечей {sym}/USDT не нашлось", show_alert=True)
        return
    png, caption, norm_tf = built
    kb = keyboards.candles_chart(sym, norm_tf, show_setup=show_setup)
    try:
        await cb.message.edit_media(
            InputMediaPhoto(media=BufferedInputFile(png, filename=f"{sym}_{norm_tf}.png"), caption=caption),
            reply_markup=kb,
        )
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e):
            log.debug("edit_media failed (%s), sending new photo", e)
            await cb.message.answer_photo(
                BufferedInputFile(png, filename=f"{sym}_{norm_tf}.png"),
                caption=caption,
                reply_markup=kb,
            )
