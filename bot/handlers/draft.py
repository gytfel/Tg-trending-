"""Нативная «печать» Telegram для ИИ-ботов — sendRichMessageDraft и sendMessageDraft.

Черновик — временный пузырь сообщения, который бот обновляет, пока ответ
генерируется. Изменения черновика с тем же draft_id Telegram сам плавно
анимирует, поэтому текст «пишется», как в ИИ-чатах, а не скачет правками.
Когда ответ готов, бот отправляет обычное сообщение — черновик исчезает.

Для единого протокола на одном draft_id «Думаю…» (с нативным серым блоком
<tg-thinking> и мелким <footer>) и последующая печать ответа идут через
sendRichMessageDraft (Bot API 10.1+/10.2+, aiogram 3.30+). Если сервер или
версия aiogram не принимает метод, бот запоминает это и откатывается на
обычный sendMessageDraft, а затем — на правки сообщений.
"""

from __future__ import annotations

import logging
import re
import secrets

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from aiogram.types import InputRichMessage, Message

log = logging.getLogger(__name__)

_support = {"ok": True}  # выключается при первом отказе sendMessageDraft
_rich = {"ok": True}  # выключается при первом отказе sendRichMessageDraft
_PRE_BLOCK = re.compile(r"(<pre\b[^>]*>.*?</pre>)", re.DOTALL | re.IGNORECASE)


def to_rich_html(html: str) -> str:
    """Готовит обычный HTML бота для InputRichMessage(html=...): заменяет \\n на <br> вне <pre>."""
    parts = _PRE_BLOCK.split(html)
    for i in range(0, len(parts), 2):
        parts[i] = parts[i].replace("\n", "<br>")
    return "".join(parts)


def drafts_available() -> bool:
    return _support["ok"]


def rich_drafts_available() -> bool:
    return _rich["ok"]


def reset_support() -> None:  # для тестов
    _support["ok"] = True
    _rich["ok"] = True


class DraftUnavailable(Exception):
    """Черновики не поддерживаются — нужно показывать ответ обычными сообщениями."""


class RichDraftUnavailable(Exception):
    """Rich-черновики не поддерживаются — откатываемся на обычный sendMessageDraft."""


def draft_for(bot: Bot, message: Message) -> Draft:
    """Создаёт черновик для сообщения с учётом темы (message_thread_id), если включены топики."""
    thread_id = message.message_thread_id if message.is_topic_message else None
    return Draft(bot, message.chat.id, thread_id)


class Draft:
    def __init__(self, bot: Bot, chat_id: int, message_thread_id: int | None = None) -> None:
        self.bot = bot
        self.chat_id = chat_id
        self.thread_id = message_thread_id
        self.draft_id = secrets.randbelow(2**31 - 2) + 1  # не ноль; один id — анимированные переходы
        self._rich_mode = False  # True — весь поток на этом draft_id идёт через sendRichMessageDraft

    async def show(self, text: str) -> None:
        """Обновить черновик тем же протоколом, что был запущен для этого draft_id."""
        if self._rich_mode:
            try:
                await self.show_rich(to_rich_html(text))
                return
            except RichDraftUnavailable:
                pass
        if not _support["ok"]:
            raise DraftUnavailable
        try:
            await self.bot.send_message_draft(
                chat_id=self.chat_id, draft_id=self.draft_id, text=text, message_thread_id=self.thread_id
            )
        except TelegramRetryAfter:
            raise
        except TelegramAPIError as e:
            if _support["ok"]:
                log.warning("sendMessageDraft недоступен (%s) — показываю ответ правками сообщений", e)
            _support["ok"] = False
            raise DraftUnavailable from e

    async def show_rich(self, html: str) -> None:
        """Обновить rich-черновик (например, с <tg-thinking> и <footer>).

        При отказе сервера или старой версии aiogram выключаем только rich-черновики,
        чтобы вызывающий откатился на обычный sendMessageDraft.
        """
        if not _rich["ok"]:
            self._rich_mode = False
            raise RichDraftUnavailable
        if not hasattr(self.bot, "send_rich_message_draft"):
            _rich["ok"] = False
            self._rich_mode = False
            raise RichDraftUnavailable
        try:
            await self.bot.send_rich_message_draft(
                chat_id=self.chat_id,
                draft_id=self.draft_id,
                rich_message=InputRichMessage(html=html),
                message_thread_id=self.thread_id,
            )
            self._rich_mode = True
        except TelegramRetryAfter:
            raise
        except TelegramAPIError as e:
            if _rich["ok"]:
                log.warning("sendRichMessageDraft недоступен (%s) — использую обычный sendMessageDraft", e)
            _rich["ok"] = False
            self._rich_mode = False
            raise RichDraftUnavailable from e
