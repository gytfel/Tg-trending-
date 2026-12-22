"""Умный автовыбор моделей ИИ из каталогов провайдеров под конкретную задачу и политику стоимости.

Задачи:
- quick       — простой короткий запрос (быстрая и недорогая модель);
- analysis    — сравнение, контракт, теханализ, навыки, синтез роя, глубокий разбор;
- news        — новостные и событийные запросы;
- swarm       — узкие JSON-агенты роя (быстрые, структурные, без дорогих/думающих моделей);
- swarm_news  — агент-новостник в рое;
- vision      — разбор скриншотов графиков (только модели с поддержкой картинок).

Политики стоимости (`POLICY_KEY`):
- balanced (по умолчанию) — быстрые на quick/swarm, сильные рабочие на analysis/vision, без лишнего расхода флагманов;
- economy  — приоритет бесплатным (:free, Ollama, Groq, Gemini) и самым дешёвым;
- quality  — максимум качества на сложный анализ и картинки (включая flagship), но быстрые на quick/swarm.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Literal

from bot.ai import diagnose, models
from bot.ai.health import ModelHealth
from bot.ai.providers import AIHub, ModelRef
from bot.sources.http import Http

Task = Literal["quick", "analysis", "news", "swarm", "swarm_news", "vision"]
Policy = Literal["balanced", "economy", "quality"]
Tier = Literal["free", "budget", "smart", "flagship"]

MODE_KEY = "llm_mode"
POLICY_KEY = "ai_policy"
VISION_KEY = "vision_model"
SWARM_KEY = "swarm_model"
SWARM_MODE_KEY = "ai_mode"

POLICIES: tuple[Policy, ...] = ("balanced", "economy", "quality")
POLICY_LABELS: dict[str, str] = {"balanced": "баланс", "economy": "эконом", "quality": "качество"}

log = logging.getLogger(__name__)

_FLAGSHIP = re.compile(
    r"opus|gpt-5(?!(?:-mini|-nano))|gpt-4\.5|\bo[134](?:-|$)|grok-[34](?!(?:-mini|-fast))|"
    r"gemini.*ultra|qwen.*(?:max|plus)|deep-research"
)
_SMART = re.compile(
    r"sonnet|gpt-4\.1(?!(?:-mini|-nano))|gpt-4o(?!(?:-mini|-nano))|gpt-5-mini|"
    r"deepseek.*(?:reason|r1)|gemini.*pro|mistral.*(?:large|medium)|qwen.*(?:235b|72b)|grok"
)
_LIGHT = re.compile(r"haiku|flash|mini|nano|lite|small|instant|gemma|llama|deepseek-chat|\b[78]b\b")
_TINY = re.compile(r"(?:^|[-_/])[1-9]b(?=$|[-_:])|(?:^|[-_/])(?:nano|lite)(?=$|[-_:])")
_STRONG_QUICK = re.compile(r"(?:^|[-_/])(?:70|72|120|235)b(?=$|[-_:])")
_REASONER = re.compile(r"reason|reasoner|-r1(?:-|$)|thinking|\bo[134](?:-|$)")
_NEWS_FAMILY = re.compile(r"sonnet|gemini|gpt-[45]|mistral|deepseek|qwen")
_SWARM_JSON_GOOD = re.compile(r"haiku|flash|deepseek-chat|gpt-4o-mini|gpt-4\.1-mini|gpt-5-mini|llama.*70b")
_COMPLEX = re.compile(
    r"сравни|подробн|детальн|глубок|полн\w* разбор|прогноз|риск|сценари|почему|дериватив|"
    r"корреляц|причин|теханализ|стоит ли|перспектив|compare|forecast|in-depth"
)
_NEWS_QUERY = re.compile(r"новост|заголовк|листинг|хак|взлом|etf|sec|разлок|news")


def normalize_policy(policy: str | None) -> Policy:
    low = (policy or "").strip().lower()
    return low if low in POLICIES else "balanced"  # type: ignore[return-value]


def text_task(question: str, context: dict, *, synthesis: bool = False, skills: bool = False) -> Task:
    """Классифицирует текстовый запрос пользователя."""
    assets = context.get("assets", [])
    q = question.lower().split("\n\n(", 1)[0]
    if (
        synthesis
        or len(assets) > 1
        or any(asset.get("contract") for asset in assets)
        or "stock_market" in context
        or _COMPLEX.search(q)
        or len(q.split()) >= 12
    ):
        return "analysis"
    if _NEWS_QUERY.search(q):
        return "news"
    return "analysis" if skills else "quick"


def model_tier(provider: str, model: str) -> Tier:
    low = model.lower()
    if low.endswith(":free") or provider in ("ollama", "groq"):
        return "free"
    if _FLAGSHIP.search(low):
        return "flagship"
    if _SMART.search(low):
        return "smart"
    if _LIGHT.search(low) or provider in ("deepseek", "custom"):
        return "budget"
    return "smart"


def _tier_bonus(task: Task, policy: Policy, tier: Tier) -> int:
    if task in ("quick", "swarm", "swarm_news"):
        if tier == "flagship":
            return -1000
        if policy == "economy":
            return {"free": 90, "budget": 45, "smart": 10}[tier]
        if policy == "quality" and task == "quick":
            return {"smart": 75, "budget": 45, "free": 15}[tier]
        return {"free": 45, "budget": 45, "smart": 10}[tier]
    # analysis | news | vision
    if policy == "economy":
        return {"free": 95, "budget": 45, "smart": 10, "flagship": -1000}[tier]
    if policy == "quality":
        return {"flagship": 95, "smart": 65, "budget": 25, "free": 15}[tier]
    # balanced: сильный средний класс и качественные бесплатные, без случайного сжигания флагманов
    return {"smart": 60, "free": 38, "budget": 35, "flagship": -50}[tier]


def _score(task: Task, policy: Policy, ref: ModelRef) -> tuple:
    name = ref.model.lower()
    tier = model_tier(ref.provider, name)
    score = _tier_bonus(task, policy, tier)
    tiny = bool(_TINY.search(name))

    if task in ("quick", "swarm", "swarm_news"):
        if _LIGHT.search(name) and (policy == "economy" or not tiny):
            score += 25
        if task == "quick" and policy != "economy" and _STRONG_QUICK.search(name):
            score += 15
        if _REASONER.search(name):
            score -= 250 if task.startswith("swarm") else 220
        if task.startswith("swarm") and _SWARM_JSON_GOOD.search(name):
            score += 20
        if task == "swarm_news" and _NEWS_FAMILY.search(name):
            score += 15
    else:
        if any(w in name for w in ("sonnet", "gpt-4o", "gpt-4.1", "gpt-5", "pro", "235b", "72b", "70b", "deepseek")):
            score += 20
        if task == "news" and _NEWS_FAMILY.search(name):
            score += 20
        if task == "vision" and any(w in name for w in ("sonnet", "gpt-4o", "gpt-4.1", "gemini-2", "gemini-3")):
            score += 15

    if any(tag in name for tag in ("preview", "experimental", "-exp", "coder", "codex", "deep-research")):
        score -= 15 if task in ("quick", "swarm", "swarm_news") else 6
    if tiny:
        if policy == "economy" and task in ("quick", "swarm"):
            score += 4
        else:
            score -= 25 if task in ("quick", "swarm", "swarm_news") else 30
    return -score, *models.version_order(name)


class ModelRouter:
    def __init__(
        self,
        http: Http,
        hub: AIHub,
        *,
        health: ModelHealth | None = None,
        active: bool = True,
        policy: str = "balanced",
    ) -> None:
        self.http = http
        self.hub = hub
        self.health = health if health is not None else ModelHealth()
        self.active = active
        self.policy: Policy = normalize_policy(policy)

    @property
    def providers(self) -> list[str]:
        return [p for p in diagnose.configured_providers(self.hub) if self.hub.available(ModelRef(p, "catalog"))]

    @property
    def enabled(self) -> bool:
        return self.active and bool(self.providers)

    @property
    def vision_enabled(self) -> bool:
        return self.active and any(p in models._NATIVE_VISION or p == "custom" for p in self.providers)

    def set_policy(self, policy: str) -> Policy:
        self.policy = normalize_policy(policy)
        return self.policy

    async def _catalog(self, vision: bool) -> list[ModelRef]:
        async def get(provider: str) -> list[ModelRef]:
            if vision and provider not in models._NATIVE_VISION and provider != "custom":
                return []
            try:
                ids = await models.list_models(self.http, self.hub, provider, vision=vision)
            except Exception as error:  # noqa: BLE001 — сбой одного каталога оставляет другие варианты
                log.info("каталог моделей %s: %s", provider, type(error).__name__)
                return []
            return [ModelRef(provider, model) for model in models.text_models(ids)]

        async def load() -> list[ModelRef]:
            batches = await asyncio.gather(*(get(provider) for provider in self.providers))
            return [ref for batch in batches for ref in batch]

        key = f"ai-routing:catalog:{vision}:{'-'.join(sorted(self.providers))}"
        return await self.http.memo(key, models.TTL, load)

    def _matches_vision(self, ref: ModelRef, catalog: list[ModelRef], *, explicit: bool) -> bool:
        if ref in catalog:
            return True
        if ref.provider in ("ollama", "custom"):
            return explicit or models.is_vision_model(ref.provider, ref.model)
        return models.is_vision_model(ref.provider, ref.model)

    async def candidates(
        self,
        task: Task,
        fallback: ModelRef | None = None,
        *,
        preferred: ModelRef | None = None,
        extra_fallback: ModelRef | None = None,
        limit: int = 4,
    ) -> list[ModelRef]:
        vision = task == "vision"
        catalog = await self._catalog(vision) if self.enabled else []
        healthy = [ref for ref in catalog if not self.health.is_paused(ref, task=task)]
        ranked = sorted(healthy, key=lambda ref: _score(task, self.policy, ref))

        out: list[ModelRef] = []
        for custom_ref in (preferred,):
            if (
                custom_ref is not None
                and self.hub.available(custom_ref)
                and not self.health.is_paused(custom_ref, task=task)
                and (not vision or self._matches_vision(custom_ref, catalog, explicit=True))
            ):
                out.append(custom_ref)

        if ranked:
            first = ranked[0]
            out.append(first)
            other_provider = next((ref for ref in ranked[1:] if ref.provider != first.provider), None)
            if other_provider is not None:
                out.append(other_provider)
            out.extend(ranked[1:limit])

        for fb in (fallback, extra_fallback):
            if fb is None or fb in out or not self.hub.available(fb):
                continue
            if self.health.is_paused(fb, task=task):
                continue
            if vision and not self._matches_vision(fb, catalog, explicit=False):
                continue
            # В balanced/economy не подставляем дорогой flagship fallback, если уже есть здоровые кандидаты
            if out and self.policy != "quality" and model_tier(fb.provider, fb.model) == "flagship":
                continue
            out.append(fb)

        if not out:
            # Аварийный резерв: если все модели/провайдеры на паузе, пробуем не-auth/geo варианты или fallback
            non_provider_paused = sorted(
                (r for r in catalog if not self.health.provider_paused(r.provider)),
                key=lambda ref: _score(task, self.policy, ref),
            )
            out.extend(non_provider_paused[:2])
            if not out and fallback is not None and self.hub.available(fallback):
                if not vision or self._matches_vision(fallback, catalog, explicit=False):
                    out.append(fallback)

        return list(dict.fromkeys(out))[:limit]
