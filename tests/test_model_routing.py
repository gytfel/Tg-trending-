"""Автовыбор моделей ИИ под задачу, политики стоимости и «медкарта» ModelHealth."""

from __future__ import annotations

import json

from bot.ai import AIError, AIHub, Image, ModelHealth, ModelRef
from bot.ai.routing import MODE_KEY, POLICY_KEY, SWARM_KEY, SWARM_MODE_KEY, VISION_KEY, ModelRouter, text_task
from bot.app import build_services
from bot.config import Settings
from bot.services.llm import LLM
from bot.services.swarm import Swarm
from tests.conftest import FakeHttp
from tests.test_swarm import btc_snap


class RoutingHub(AIHub):
    def __init__(self, env=None):
        super().__init__(
            env
            or {
                "ANTHROPIC_API_KEY": "fake",
                "DEEPSEEK_API_KEY": "fake",
                "GEMINI_API_KEY": "fake",
                "OPENROUTER_API_KEY": "fake",
            }
        )
        self.calls: list[ModelRef] = []
        self.failures: dict[str, AIError] = {}

    async def complete(self, ref, system, prompt, **kw):
        self.calls.append(ref)
        if ref.spec in self.failures:
            raise self.failures[ref.spec]
        if "строго JSON-объектом" in system:
            return json.dumps(
                {
                    "signal": "positive",
                    "confidence": 80,
                    "headline": f"OK via {ref.short}",
                    "points": ["p1", "p2"],
                    "watch": "lvl",
                },
                ensure_ascii=False,
            )
        return ref.spec

    async def stream(self, ref, system, prompt, **kw):
        yield await self.complete(ref, system, prompt, **kw)


def catalog_http() -> FakeHttp:
    return (
        FakeHttp()
        .add(
            "api.anthropic.com/v1/models",
            {"data": [{"id": "claude-opus-5-5"}, {"id": "claude-sonnet-5-5"}, {"id": "claude-haiku-5-5"}]},
        )
        .add(
            "api.deepseek.com/v1/models",
            {"data": [{"id": "deepseek-chat"}, {"id": "deepseek-reasoner"}]},
        )
        .add(
            "generativelanguage.googleapis.com/v1beta/models",
            {
                "models": [
                    {"name": "models/gemini-2.5-pro", "supportedGenerationMethods": ["generateContent"]},
                    {"name": "models/gemini-2.5-flash", "supportedGenerationMethods": ["generateContent"]},
                ]
            },
        )
        .add(
            "openrouter.ai/api/v1/models",
            {
                "data": [
                    {
                        "id": "qwen/qwen-235b:free",
                        "architecture": {"input_modalities": ["text", "image"], "output_modalities": ["text"]},
                    },
                    {
                        "id": "deepseek/deepseek-chat:free",
                        "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]},
                    },
                    {
                        "id": "openai/gpt-paid",
                        "pricing": {"prompt": "0.002", "completion": "0.008"},
                        "architecture": {"input_modalities": ["text", "image"], "output_modalities": ["text"]},
                    },
                ]
            },
        )
    )


def test_task_classification():
    assert text_task("BTC", {}) == "quick"
    assert text_task("разбери SOL", {}) == "quick"
    assert text_task("новости ETH и листинги", {}) == "news"
    assert text_task("сравни BTC и ETH", {}) == "analysis"
    assert text_task("цена", {"assets": [{"contract": "0x1"}]}) == "analysis"
    assert text_task("ETH", {}, synthesis=True) == "analysis"
    assert text_task("BTC", {}, skills=True) == "analysis"
    assert (
        text_task("почему сегодня рынок так сильно двигается на новостях о ставке и инфляции в США", {}) == "analysis"
    )


async def test_policies_pick_task_appropriate_models():
    hub = RoutingHub({"ANTHROPIC_API_KEY": "fake", "OPENROUTER_API_KEY": "fake", "DEEPSEEK_API_KEY": "fake"})
    http = catalog_http()

    balanced = ModelRouter(http, hub, policy="balanced")
    quick = await balanced.candidates("quick", ModelRef.parse("claude-opus-5-5"))
    assert quick[0].model in ("claude-haiku-5-5", "deepseek-chat", "deepseek/deepseek-chat:free")
    assert all(r.model != "claude-opus-5-5" for r in quick)

    swarm = await balanced.candidates("swarm", ModelRef.parse("claude-opus-5-5"))
    assert all(r.model not in ("claude-opus-5-5", "deepseek-reasoner") for r in swarm)

    analysis = await balanced.candidates("analysis", ModelRef.parse("claude-opus-5-5"))
    assert analysis[0].model in ("claude-sonnet-5-5", "qwen/qwen-235b:free", "deepseek-reasoner")
    assert all(r.model != "claude-opus-5-5" for r in analysis)

    economy = ModelRouter(http, hub, policy="economy")
    eco_analysis = await economy.candidates("analysis", ModelRef.parse("claude-opus-5-5"))
    assert eco_analysis[0].provider == "openrouter" and eco_analysis[0].model.endswith(":free")
    assert all(r.model != "claude-opus-5-5" for r in eco_analysis)

    quality = ModelRouter(http, hub, policy="quality")
    qual_analysis = await quality.candidates("analysis", ModelRef.parse("claude-opus-5-5"))
    assert qual_analysis[0].model == "claude-opus-5-5"
    qual_swarm = await quality.candidates("swarm", ModelRef.parse("claude-opus-5-5"))
    assert qual_swarm[0].model != "claude-opus-5-5"


async def test_model_health_pauses_and_isolates_failures():
    now = [1000.0]
    health = ModelHealth(clock=lambda: now[0])
    gem_flash = ModelRef("gemini", "gemini-2.5-flash")
    gem_pro = ModelRef("gemini", "gemini-2.5-pro")
    sonnet = ModelRef("anthropic", "claude-sonnet-5-5")

    # 429 на конкретной модели — вторая модель того же провайдера не блокируется
    health.record_fail(gem_flash, AIError("HTTP 429", status=429), task="quick")
    assert health.is_paused(gem_flash) and not health.is_paused(gem_pro)
    now[0] += health.rate_pause + 1
    assert not health.is_paused(gem_flash)

    # Геоблок Gemini — пауза на всего провайдера сразу
    health.record_fail(
        gem_flash, AIError("HTTP 400", status=400, body="User location is not supported for the API use."), task="quick"
    )
    assert health.provider_paused("gemini") and health.is_paused(gem_pro) and not health.is_paused(sonnet)

    # Ошибка картинки отключает модель только для vision, не для текста
    health.record_fail(sonnet, AIError("image unsupported", status=400), task="vision")
    assert health.is_paused(sonnet, task="vision")
    assert not health.is_paused(sonnet, task="analysis")
    health.record_ok(sonnet, task="vision")
    assert not health.is_paused(sonnet, task="vision")


async def test_llm_switches_healthy_candidate_and_remembers_pause():
    now = [1000.0]
    health = ModelHealth(clock=lambda: now[0])
    hub = RoutingHub({"ANTHROPIC_API_KEY": "fake", "GEMINI_API_KEY": "fake"})
    routing = ModelRouter(catalog_http(), hub, health=health, policy="balanced")
    llm = LLM(hub, "claude-opus-5-5", None, "Trending", routing=routing, health=health)

    cands = await routing.candidates("quick", llm.ref)
    hub.failures[cands[0].spec] = AIError("HTTP 429", status=429)

    answer = await llm.verdict("BTC", {}, [])
    assert answer == cands[1].spec
    assert hub.calls == [cands[0], cands[1]]
    assert llm.last_ref == cands[1] and llm.last_task == "quick"

    # Повторный запрос сразу пропускает модель на паузе
    hub.calls.clear()
    answer2 = await llm.verdict("ETH", {}, [])
    assert answer2 == cands[1].spec
    assert hub.calls == [cands[1]]


async def test_vision_filters_non_vision_and_respects_explicit_vision_model():
    hub = RoutingHub({"DEEPSEEK_API_KEY": "fake", "OPENROUTER_API_KEY": "fake"})
    routing = ModelRouter(catalog_http(), hub, policy="balanced")
    explicit = "openrouter:qwen/qwen-235b:free"
    llm = LLM(hub, "deepseek:deepseek-chat", None, "Trending", explicit, routing=routing)

    cands = await routing.candidates("vision", llm.vision_ref, preferred=ModelRef.parse(explicit))
    assert cands[0].spec == explicit
    assert all(r.provider != "deepseek" for r in cands)
    assert all("deepseek-chat:free" not in r.model for r in cands)
    assert await llm.chart(Image(b"png"), "BTC") == explicit


async def test_stream_does_not_switch_after_partial_output():
    class PartialHub(RoutingHub):
        async def stream(self, ref, system, prompt, **kw):
            self.calls.append(ref)
            yield "Начало "
            raise AIError("нет соединения")

    hub = PartialHub()
    routing = ModelRouter(catalog_http(), hub, policy="balanced")
    llm = LLM(hub, "claude-opus-5-5", None, "Trending", routing=routing)
    chunks: list[str] = []

    async def on_text(acc: str) -> None:
        chunks.append(acc)

    assert await llm.verdict("BTC", {}, [], on_text=on_text) is None
    assert len(hub.calls) == 1 and chunks == ["Начало "]


async def test_swarm_auto_mode_routes_roles_and_handles_429():
    hub = RoutingHub({"ANTHROPIC_API_KEY": "fake", "OPENROUTER_API_KEY": "fake"})
    health = ModelHealth()
    routing = ModelRouter(catalog_http(), hub, health=health, policy="balanced")
    swarm = Swarm(
        hub, default_model="claude-opus-5-5", bot_name="Trending", mode="auto", routing=routing, health=health
    )

    fast_cands = await routing.candidates("swarm", swarm.default)
    broken = fast_cands[0]
    hub.failures[broken.spec] = AIError("HTTP 429", status=429)

    results = await swarm.run("разбери BTC подробно", [btc_snap()], None)
    assert results and all(r.ok for r in results)
    assert all(r.model not in (ModelRef("anthropic", "claude-opus-5-5"), broken) for r in results)
    assert health.is_paused(broken)

    hub.calls.clear()
    results2 = await swarm.run("разбери BTC подробно", [btc_snap()], None)
    assert results2 and all(r.ok for r in results2)
    assert broken not in hub.calls  # на повторном прогоне модель в паузе вообще не дёргается


def test_version_order_ignores_param_count_and_prefers_newer():
    from bot.ai.models import version_order

    assert version_order("gemini-2.5-flash") < version_order("gemini-2-flash")
    assert version_order("claude-sonnet-5-5") < version_order("qwen/qwen-235b:free")
    assert version_order("gemini-2-flash") < version_order("deepseek-chat")


async def test_tiny_models_lose_to_strong_models_in_balanced_and_quality():
    http = (
        FakeHttp()
        .add(
            "openrouter.ai/api/v1/models",
            {
                "data": [
                    {
                        "id": "meta-llama/llama-3.1-8b-instruct:free",
                        "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]},
                    },
                    {
                        "id": "google/gemma-2-9b-it:free",
                        "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]},
                    },
                    {
                        "id": "nvidia/nemotron-nano-9b-v2:free",
                        "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]},
                    },
                    {
                        "id": "qwen/qwen-2.5-72b-instruct:free",
                        "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]},
                    },
                    {
                        "id": "deepseek/deepseek-chat:free",
                        "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]},
                    },
                ]
            },
        )
        .add(
            "api.anthropic.com/v1/models",
            {"data": [{"id": "claude-opus-5-5"}, {"id": "claude-sonnet-5-5"}, {"id": "claude-haiku-5-5"}]},
        )
    )

    hub = RoutingHub({"OPENROUTER_API_KEY": "fake"})
    balanced_free = ModelRouter(http, hub, policy="balanced")
    free_quick = await balanced_free.candidates("quick")
    assert free_quick[0].model in ("deepseek/deepseek-chat:free", "qwen/qwen-2.5-72b-instruct:free")
    assert "8b" not in free_quick[0].model and "9b" not in free_quick[0].model and "nano" not in free_quick[0].model

    hub_all = RoutingHub({"ANTHROPIC_API_KEY": "fake", "OPENROUTER_API_KEY": "fake"})
    quality = ModelRouter(http, hub_all, policy="quality")
    qual_quick = await quality.candidates("quick", ModelRef.parse("claude-opus-5-5"))
    assert qual_quick[0].model == "claude-sonnet-5-5"
    qual_swarm = await quality.candidates("swarm", ModelRef.parse("claude-opus-5-5"))
    assert qual_swarm[0].model != "claude-opus-5-5"
    assert "8b" not in qual_swarm[0].model and "nano" not in qual_swarm[0].model


async def test_build_services_auto_by_default_and_persists_overrides(tmp_path):
    db_file = str(tmp_path / "bot.sqlite3")
    settings = Settings(bot_token="1:TEST", database_path=db_file)
    svc = await build_services(settings)
    try:
        assert svc.llm.auto is True and svc.llm.routing.policy == "balanced"
        await svc.db.set_kv(MODE_KEY, "manual")
        await svc.db.set_kv(POLICY_KEY, "economy")
        await svc.db.set_kv("llm_model", "deepseek:deepseek-chat")
        await svc.db.set_kv(VISION_KEY, "gemini:gemini-2.5-flash")
        await svc.db.set_kv(SWARM_KEY, "groq:llama-9.3-70b-versatile")
        await svc.db.set_kv(SWARM_MODE_KEY, "always")
    finally:
        await svc.http.close()
        await svc.db.close()

    svc2 = await build_services(settings)
    try:
        assert svc2.llm.auto is False
        assert svc2.llm.routing.policy == "economy"
        assert svc2.llm.ref.spec == "deepseek:deepseek-chat"
        assert svc2.llm.vision_ref.spec == "gemini:gemini-2.5-flash"
        assert svc2.swarm.default.spec == "groq:llama-9.3-70b-versatile"
        assert svc2.swarm.custom_default is True
        assert svc2.swarm.mode == "always"
    finally:
        await svc2.http.close()
        await svc2.db.close()
