"""Сборка и запуск бота."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand, BotCommandScopeChat
from dotenv import load_dotenv

from bot.ai import AIHub, ModelHealth, diagnose
from bot.ai.routing import MODE_KEY, POLICY_KEY, SWARM_KEY, SWARM_MODE_KEY, VISION_KEY, ModelRouter
from bot.config import Settings
from bot.db import Database
from bot.handlers import build_router
from bot.middlewares import UserMiddleware
from bot.services import Services
from bot.services.analyzer import Analyzer
from bot.services.dexscan import DexWatcher
from bot.services.health_report import HealthReporter
from bot.services.llm import LLM
from bot.services.newswatch import NewsWatcher
from bot.services.prices import PriceService
from bot.services.quota import Quota
from bot.services.swarm import Swarm
from bot.services.trending import Trending
from bot.services.watches import Watcher
from bot.sources.health import Health
from bot.sources.http import Http
from bot.sources.providers import announcements
from bot.sources.registry import load_providers

log = logging.getLogger("bot")

COMMANDS = [
    BotCommand(command="start", description="Главное меню"),
    BotCommand(command="ask", description="Спросить: /ask BTC (работает и в группах)"),
    BotCommand(command="screener", description="Скринер: фандинг, рост, падение, объёмы, листинги"),
    BotCommand(command="help", description="Как пользоваться"),
    BotCommand(command="profile", description="Профиль и запас"),
    BotCommand(command="cancel", description="Отменить ввод"),
]
# админу в меню команд — ещё служебные
ADMIN_COMMANDS = [
    *COMMANDS,
    BotCommand(command="sources", description="Источники данных (админ)"),
    BotCommand(command="health", description="Здоровье источников (админ)"),
    BotCommand(command="stats", description="Статистика (админ)"),
    BotCommand(command="emoji", description="Свой эмодзи-логотип для меню (админ)"),
    BotCommand(command="channels", description="Новостные Telegram-каналы (админ)"),
    BotCommand(command="models", description="Выбрать модель ИИ (админ)"),
]


async def build_services(settings: Settings) -> Services:
    registry = load_providers()
    registry.disable(settings.disabled)
    db = Database(settings.database_path)
    await db.connect()
    announcements.set_overrides(await db.tg_channel_overrides())  # каналы, добавленные через /channels
    http = Http(timeout=settings.source_timeout, limit=settings.http_concurrency)
    hub = build_hub(settings)
    ai_health = ModelHealth()
    # настройки ИИ из /models (SQLite) важнее значений по умолчанию в .env
    model = await db.get_kv("llm_model") or settings.llm_model
    vision_model = await db.get_kv(VISION_KEY) or settings.vision_model
    swarm_model_saved = await db.get_kv(SWARM_KEY)
    swarm_model = swarm_model_saved or settings.swarm_agent_model
    ai_mode = await db.get_kv(SWARM_MODE_KEY) or settings.ai_mode
    llm_mode = await db.get_kv(MODE_KEY)
    policy = await db.get_kv(POLICY_KEY) or settings.ai_routing_policy
    routing = ModelRouter(
        http,
        hub,
        health=ai_health,
        active=settings.auto_model_selection if llm_mode is None else llm_mode == "auto",
        policy=policy,
    )
    llm = LLM(hub, model, settings.llm_effort, settings.bot_name, vision_model, routing=routing, health=ai_health)
    swarm = Swarm(
        hub,
        default_model=swarm_model,
        role_models=settings.swarm_role_models,
        fallback_model=settings.swarm_fallback_model,
        effort=settings.swarm_agent_effort,
        timeout=settings.swarm_agent_timeout,
        bot_name=settings.bot_name,
        mode=ai_mode,  # auto — рой на сложные вопросы, always — всегда, single — без роя
        routing=routing,
        health=ai_health,
    )
    swarm.custom_default = bool(swarm_model_saved)
    health = Health(
        fail_limit=settings.source_fail_limit,
        pause=settings.source_pause_minutes * 60,
        max_pause=settings.source_pause_max_hours * 3600,
    )
    analyzer = Analyzer(
        http,
        registry,
        llm,
        swarm=swarm,
        source_timeout=settings.source_timeout,
        deadline=settings.collect_deadline,
        health=health,
        ai_cache_seconds=settings.ai_cache_seconds,
    )
    return Services(
        settings=settings,
        db=db,
        http=http,
        registry=registry,
        llm=llm,
        analyzer=analyzer,
        prices=PriceService(http, registry),
        quota=Quota(db, settings.daily_limit, settings.admins),
        trending=Trending(db, settings.trending_hours),
        swarm=swarm,
        hub=hub,
        health=health,
        ai_health=ai_health,
    )


def build_hub(settings: Settings) -> AIHub:
    """Ключи провайдеров — из окружения (.env подхвачен load_dotenv), ключ Claude — из настроек."""
    env = dict(os.environ)
    if settings.anthropic_api_key:
        env["ANTHROPIC_API_KEY"] = settings.anthropic_api_key
    return AIHub(env, timeout=settings.llm_timeout, app_name=settings.bot_name)


def build_dispatcher(svc: Services) -> Dispatcher:
    dp = Dispatcher(storage=MemoryStorage(), svc=svc)
    users = UserMiddleware()
    dp.message.outer_middleware(users)
    dp.callback_query.outer_middleware(users)
    dp.include_router(build_router())
    return dp


async def main() -> None:
    load_dotenv()  # ключи источников читаются из окружения
    settings = Settings()
    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    svc = await build_services(settings)
    st = svc.registry.stats()
    log.info(
        "sources: %s active, %s need keys, %s planned (catalog %s); AI: %s",
        st["active"],
        st["needs_key"],
        st["planned"],
        st["total"],
        svc.ai_status(),
    )

    bot = Bot(
        settings.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True),
    )
    dp = build_dispatcher(svc)
    if not svc.llm.enabled and svc.hub is not None:
        # без этого «ИИ выключен» в боте приходится угадывать: пишем причину в лог при запуске
        spec = svc.llm.ref.spec
        log.warning("ИИ (главный аналитик) выключен: %s", " ".join(diagnose.explain(svc.hub, spec)))
    watcher = asyncio.create_task(Watcher(bot, svc.db, svc.prices, settings.watch_interval).run())
    news = asyncio.create_task(
        NewsWatcher(bot, svc.db, svc.http, svc.prices, interval=settings.news_watch_interval).run()
    )
    dex = asyncio.create_task(
        DexWatcher(bot, svc.db, svc.http, svc.registry, svc.health, interval=settings.dex_watch_interval).run()
    )
    reporter = None
    if settings.health_report and settings.admins and svc.health is not None:
        # раз в сутки — сводка админам: что ломалось, что вернулось, что не работает дольше суток
        reporter = asyncio.create_task(HealthReporter(bot, svc.health, svc.registry, settings.admins).run())
    try:
        try:
            await bot.set_my_commands(COMMANDS)
        except Exception as e:  # noqa: BLE001 — меню команд не повод падать; polling сам переподключится
            log.warning("не удалось обновить меню команд: %r", e)
        for admin in settings.admins:
            try:
                await bot.set_my_commands(ADMIN_COMMANDS, scope=BotCommandScopeChat(chat_id=admin))
            except Exception as e:  # noqa: BLE001 — админ мог ещё не запускать бота
                log.info("меню команд админа %s не обновлено: %r", admin, e)
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        for task in (watcher, news, dex, reporter):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        await svc.http.close()
        if svc.hub is not None:
            await svc.hub.close()
        await svc.db.close()
        await bot.session.close()


def run() -> None:
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(main())
