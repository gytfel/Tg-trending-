"""«✱ Думаю…» — пока бот работает над запросом.

Как у ИИ-чатов: «Думаю…» с бегущими точками и таймер «⏱ 8 с». В личке это
черновик Telegram (sendMessageDraft): обновления анимируются, а ответ потом
плавно «прорастает» из того же черновика. В группах — обычное сообщение,
правки которого прореживаются из-за лимитов. Шаги работы (Progress)
записываются, но в чате не показываются.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable

from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.types import Message

from bot.handlers.draft import Draft, DraftUnavailable, RichDraftUnavailable
from bot.services.progress import Progress

log = logging.getLogger(__name__)


class ThinkingMessage(Progress):
    def __init__(
        self,
        message: Message | None = None,
        *,
        interval: float = 1.5,
        min_gap: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
        draft: Draft | None = None,
    ) -> None:
        super().__init__()
        self.message = message
        self.draft = draft
        self._use_rich = False
        self.interval = interval
        self.min_gap = min_gap
        self.clock = clock
        self._t0 = clock()
        self._frame = 0
        self._lock = asyncio.Lock()
        self._last_text: str | None = None
        self._last_edit = 0.0
        self._cooldown_until = 0.0
        self._closed = False
        self._ticker: asyncio.Task | None = None

    @classmethod
    async def start(
        cls, chat: Message, *, reply: bool = False, draft: Draft | None = None, **kwargs
    ) -> ThinkingMessage:
        """reply=True — ответом на сообщение пользователя (в группах); draft — черновиком (в личке)."""
        self = cls(**kwargs)
        text = self.render()
        if draft is not None:
            rich = self.render_rich()
            try:
                await draft.show_rich(rich)
                self.draft = draft
                self._use_rich = True
                text = rich
            except RichDraftUnavailable:
                try:
                    await draft.show(text)
                    self.draft = draft
                except (DraftUnavailable, TelegramRetryAfter):
                    self.draft = None
            except TelegramRetryAfter:
                self.draft = None
        if self.draft is None:
            self.message = await (chat.reply(text) if reply else chat.answer(text))
        self._last_text, self._last_edit = text, self.clock()
        self._ticker = asyncio.create_task(self._tick())
        return self

    # -- отрисовка ---------------------------------------------------------------------

    def render(self) -> str:
        """Как у ИИ-чатов: «Думаю…» с бегущими точками и приглушённый таймер."""
        dots = "." * (self._frame % 3 + 1)
        seconds = int(max(0.0, self.clock() - self._t0) + 0.05)
        return f"✱ <b>Думаю{dots}</b>\n<i>⏱ {seconds} с</i>"

    def render_rich(self) -> str:
        """Rich-черновик Telegram: нативный приглушённый <tg-thinking> и мелкий <footer>."""
        dots = "." * (self._frame % 3 + 1)
        seconds = int(max(0.0, self.clock() - self._t0) + 0.05)
        return f"<tg-thinking>Думаю{dots}</tg-thinking><footer>⏱ {seconds} с</footer>"

    # -- отправка -------------------------------------------------------------------------

    async def changed(self) -> None:
        await self._flush()

    async def _flush(self, force: bool = False) -> None:
        if self._closed or (self.message is None and self.draft is None):
            return
        async with self._lock:
            if self._closed:
                return
            now = self.clock()
            if now < self._cooldown_until or (not force and now - self._last_edit < self.min_gap):
                return  # покажем на следующем тике
            text = self.render_rich() if (self.draft is not None and self._use_rich) else self.render()
            if text == self._last_text:
                return
            try:
                if self.draft is not None and self._use_rich:
                    try:
                        await self.draft.show_rich(text)
                    except RichDraftUnavailable:
                        self._use_rich = False
                        text = self.render()
                        await self.draft.show(text)
                elif self.draft is not None:
                    await self.draft.show(text)
                else:
                    await self.message.edit_text(text)
            except DraftUnavailable:
                return
            except TelegramRetryAfter as e:
                self._cooldown_until = now + e.retry_after
                log.debug("thinking: flood control, пауза %s с", e.retry_after)
                return
            except TelegramBadRequest as e:
                log.debug("thinking: edit failed: %s", e)
            self._last_text, self._last_edit = text, self.clock()

    async def _tick(self) -> None:
        step = 1
        while not self._closed:
            wait = self._t0 + step * self.interval - self.clock()
            if wait > 0:
                await asyncio.sleep(wait)
            if self._closed:
                break
            self._frame += 1
            try:
                await self._flush(force=True)
            except Exception:  # noqa: BLE001 — анимация не должна ронять разбор
                log.debug("thinking tick failed", exc_info=True)
            step = max(step + 1, int(max(0.0, self.clock() - self._t0) / self.interval) + 1)

    async def close(self) -> None:
        """Останавливает анимацию и дожидается последней правки — после этого сообщение можно заменить отчётом."""
        self._closed = True
        if self._ticker is not None:
            self._ticker.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._ticker
        async with self._lock:
            pass
