"""Сервисы бота, собранные в один контейнер для хендлеров."""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from bot.ai import AIHub, ModelHealth
    from bot.cache import Cache
    from bot.config import Settings
    from bot.db import Database
    from bot.services.analyzer import AnalysisResult, Analyzer
    from bot.services.llm import LLM
    from bot.services.prices import PriceService
    from bot.services.quota import Quota
    from bot.services.swarm import Swarm
    from bot.services.trending import Trending
    from bot.sources.health import Health
    from bot.sources.http import Http
    from bot.sources.registry import Registry

REPORT_CACHE_TTL = 7 * 86400  # 7 дней: кнопки «Подробно» / «Обновить» переживают перезапуск


@dataclass
class LastQuery:
    text: str
    result: AnalysisResult
    sources_text: str = ""

    def sources_report(self) -> str:
        if self.sources_text:
            return self.sources_text
        from bot.services import report

        return report.sources_breakdown(self.result.snapshots, self.result.background)


@dataclass
class Services:
    settings: Settings
    db: Database
    http: Http
    registry: Registry
    llm: LLM
    analyzer: Analyzer
    prices: PriceService
    quota: Quota
    trending: Trending
    swarm: Swarm | None = None
    hub: AIHub | None = None
    health: Health | None = None  # «медкарта» источников
    ai_health: ModelHealth | None = None  # «медкарта» моделей ИИ
    cache: Cache | None = None
    busy: set[int] = field(default_factory=set)  # пользователи, у которых идёт разбор
    model_choices: dict[int, list] = field(default_factory=dict)  # админ → последний список /models
    model_tabs: dict[int, str] = field(default_factory=dict)  # админ → активная вкладка /models (lead|swarm|vision)
    last: OrderedDict[int, LastQuery] = field(default_factory=OrderedDict)
    # отчёт -> запрос: кнопки «Обновить» и «Источники» относятся к своему отчёту, а не к нажавшему
    reports: OrderedDict[tuple[int, int], LastQuery] = field(default_factory=OrderedDict)

    def ai_status(self) -> str:
        from bot.ai.routing import POLICY_LABELS

        if self.llm.auto and self.llm.routing is not None and self.llm.routing.enabled:
            policy = POLICY_LABELS.get(self.llm.routing.policy, self.llm.routing.policy)
            lead = f"автоподбор ({policy})"
            if self.llm.last_ref is not None:
                lead += f", посл. {self.llm.last_ref.short}"
        else:
            lead = self.llm.ref.short if self.llm.enabled else None
        if self.swarm is not None and self.swarm.enabled:
            when = "на сложные вопросы" if self.swarm.mode == "auto" else "на каждый вопрос"
            head = f"рой агентов {when}: {self.swarm.describe()}"
            return head + (f" + главный аналитик ({lead})" if lead else "")
        return f"один аналитик ({lead})" if lead else "выключен"

    async def acquire_busy(self, user_id: int, ttl: float = 180.0) -> str | None:
        if user_id in self.busy:
            return None
        token = await self.cache.acquire_lock(f"tg:busy:{user_id}", ttl) if self.cache is not None else "local"
        if token is None:
            return None
        self.busy.add(user_id)
        return token

    async def release_busy(self, user_id: int, token: str | None) -> None:
        self.busy.discard(user_id)
        if token and token != "local" and self.cache is not None:
            await self.cache.release_lock(f"tg:busy:{user_id}", token)

    @staticmethod
    def _pack_query(text: str, result: AnalysisResult) -> dict[str, str]:
        from bot.services import report

        return {
            "text": text,
            "result_text": result.text,
            "sources_text": report.sources_breakdown(result.snapshots, result.background),
        }

    @staticmethod
    def _unpack_query(payload: dict) -> LastQuery:
        from bot.services.analyzer import AnalysisResult

        return LastQuery(
            text=str(payload.get("text", "")),
            result=AnalysisResult(kind="cached", text=str(payload.get("result_text", ""))),
            sources_text=str(payload.get("sources_text", "")),
        )

    def remember_report(
        self, chat_id: int, message_id: int, text: str, result: AnalysisResult, keep: int = 5000
    ) -> None:
        key = (chat_id, message_id)
        self.reports[key] = LastQuery(text, result)
        self.reports.move_to_end(key)
        while len(self.reports) > keep:
            self.reports.popitem(last=False)

    async def save_report(self, chat_id: int, message_id: int, text: str, result: AnalysisResult) -> None:
        self.remember_report(chat_id, message_id, text, result)
        if self.cache is not None and self.cache.enabled:
            await self.cache.set_json(
                f"tg:report:{chat_id}:{message_id}", self._pack_query(text, result), REPORT_CACHE_TTL
            )

    def report_for(self, chat_id: int, message_id: int) -> LastQuery | None:
        return self.reports.get((chat_id, message_id))

    async def load_report(
        self, chat_id: int, message_id: int, user_id: int, *, allow_user_fallback: bool
    ) -> LastQuery | None:
        if (hit := self.reports.get((chat_id, message_id))) is not None:
            return hit
        if self.cache is not None and self.cache.enabled:
            found, payload = await self.cache.get_json(f"tg:report:{chat_id}:{message_id}")
            if found and isinstance(payload, dict):
                return self._unpack_query(payload)
        if not allow_user_fallback:
            return None
        if (hit := self.last.get(user_id)) is not None:
            return hit
        if self.cache is not None and self.cache.enabled:
            found, payload = await self.cache.get_json(f"tg:last:{user_id}")
            if found and isinstance(payload, dict):
                return self._unpack_query(payload)
        return None

    def remember(self, user_id: int, text: str, result: AnalysisResult, keep: int = 2000) -> None:
        self.last[user_id] = LastQuery(text, result)
        self.last.move_to_end(user_id)
        while len(self.last) > keep:
            self.last.popitem(last=False)

    async def save_last(self, user_id: int, text: str, result: AnalysisResult) -> None:
        self.remember(user_id, text, result)
        if self.cache is not None and self.cache.enabled:
            await self.cache.set_json(f"tg:last:{user_id}", self._pack_query(text, result), REPORT_CACHE_TTL)
