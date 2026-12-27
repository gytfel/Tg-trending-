"""Сборка и запуск бота (polling / webhook / worker)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
from urllib.parse import urlsplit

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.base import BaseStorage
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand, BotCommandScopeChat
from aiogram.webhook.aiohttp_server import SimpleRequestHandler
from aiohttp import web
from dotenv import load_dotenv

from bot.ai import AIHub, ModelHealth, diagnose
from bot.ai.routing import MODE_KEY, POLICY_KEY, SWARM_KEY, SWARM_MODE_KEY, VISION_KEY, ModelRouter
from bot.cache import Cache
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
from bot.services.ws_prices import BinancePriceStream, BybitPriceStream
from bot.sources.health import Health
from bot.sources.http import Http
from bot.sources.providers import announcements
from bot.sources.registry import load_providers

log = logging.getLogger("bot")

COMMANDS = [
    BotCommand(command="start", description="Главное меню"),
    BotCommand(command="ask", description="Спросить: /ask BTC (работает и в группах)"),
    BotCommand(command="screener", description="Скринер: фандинг, рост, падение, объёмы, листинги"),
    BotCommand(command="chart", description="График свечей: /chart BTC 4ч"),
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
    db = Database(settings.db_target)
    await db.connect()
    cache = Cache.from_url(settings.redis_url)
    announcements.set_overrides(await db.tg_channel_overrides())  # каналы, добавленные через /channels
    http = Http(timeout=settings.source_timeout, limit=settings.http_concurrency, cache=cache)
    hub = build_hub(settings)
    ai_health = ModelHealth()
    # настройки ИИ из /models (БД) важнее значений по умолчанию в .env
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
        cache=cache,
    )
    return Services(
        settings=settings,
        db=db,
        http=http,
        registry=registry,
        llm=llm,
        analyzer=analyzer,
        prices=PriceService(http, registry, health=health),
        quota=Quota(db, settings.daily_limit, settings.admins),
        trending=Trending(db, settings.trending_hours),
        swarm=swarm,
        hub=hub,
        health=health,
        ai_health=ai_health,
        cache=cache,
    )


def build_hub(settings: Settings) -> AIHub:
    """Ключи провайдеров — из окружения (.env подхвачен load_dotenv), ключ Claude — из настроек."""
    env = dict(os.environ)
    if settings.anthropic_api_key:
        env["ANTHROPIC_API_KEY"] = settings.anthropic_api_key
    return AIHub(env, timeout=settings.llm_timeout, app_name=settings.bot_name)


def build_storage(settings: Settings) -> BaseStorage:
    if settings.redis_url.strip():
        from aiogram.fsm.storage.base import DefaultKeyBuilder
        from aiogram.fsm.storage.redis import RedisStorage

        return RedisStorage.from_url(
            settings.redis_url.strip(),
            key_builder=DefaultKeyBuilder(with_destiny=True),
            state_ttl=86400,
            data_ttl=86400,
        )
    return MemoryStorage()


def build_dispatcher(svc: Services | None, storage: BaseStorage | None = None) -> Dispatcher:
    dp = Dispatcher(storage=storage or MemoryStorage(), svc=svc)
    users = UserMiddleware()
    dp.message.outer_middleware(users)
    dp.callback_query.outer_middleware(users)
    dp.include_router(build_router())
    return dp


def webhook_endpoint(webhook_url: str, webhook_path: str = "/webhook") -> tuple[str, str]:
    """Разбирает WEBHOOK_URL + WEBHOOK_PATH в (публичный URL, маршрут aiohttp)."""
    raw = webhook_url.strip()
    parts = urlsplit(raw)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError(f"Некорректный WEBHOOK_URL={webhook_url!r}: нужен полный URL вида https://bot.example.com")
    norm_path = "/" + (webhook_path.strip() or "webhook").lstrip("/")
    if parts.path in ("", "/"):
        route_path = norm_path
        public_url = f"{parts.scheme}://{parts.netloc}{route_path}"
    else:
        route_path = "/" + parts.path.strip("/")
        public_url = raw.rstrip("/")
    return public_url, route_path


def build_webhook_app(dp: Dispatcher, bot: Bot, settings: Settings, **data) -> tuple[web.Application, str, str]:
    public_url, route_path = webhook_endpoint(settings.webhook_url, settings.webhook_path)
    health_path = "/" + (settings.health_path.strip() or "healthz").lstrip("/")
    app = web.Application()

    async def healthz(_: web.Request) -> web.Response:
        return web.json_response({"ok": True, "mode": "webhook"})

    app.router.add_get(health_path, healthz)
    SimpleRequestHandler(
        dispatcher=dp,
        bot=bot,
        handle_in_background=True,
        secret_token=settings.webhook_secret.strip() or None,
        **data,
    ).register(app, path=route_path)
    return app, public_url, route_path


async def _sync_commands(bot: Bot, settings: Settings) -> None:
    try:
        await bot.set_my_commands(COMMANDS)
    except Exception as e:  # noqa: BLE001 — меню команд не повод падать; polling/webhook продолжит работу
        log.warning("не удалось обновить меню команд: %r", e)
    for admin in settings.admins:
        try:
            await bot.set_my_commands(ADMIN_COMMANDS, scope=BotCommandScopeChat(chat_id=admin))
        except Exception as e:  # noqa: BLE001 — админ мог ещё не запускать бота
            log.info("меню команд админа %s не обновлено: %r", admin, e)


async def _wait_stop() -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    installed: list[signal.Signals] = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)
            installed.append(sig)
    try:
        await stop.wait()
    finally:
        for sig in installed:
            with contextlib.suppress(NotImplementedError):
                loop.remove_signal_handler(sig)


async def _run_webhook(dp: Dispatcher, bot: Bot, settings: Settings) -> None:
    app, public_url, route_path = build_webhook_app(dp, bot, settings)
    secret = settings.webhook_secret.strip() or None
    if not secret and not settings.webhook_allow_insecure:
        raise ValueError(
            "WEBHOOK_SECRET обязателен при включённом WEBHOOK_URL (или задай WEBHOOK_ALLOW_INSECURE=true для тестов)"
        )
    if not secret:
        log.warning("WEBHOOK_SECRET пуст — входящие запросы на webhook принимаются без проверки секретного заголовка")
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    try:
        site = web.TCPSite(runner, settings.web_host, settings.web_port)
        await site.start()
        await _sync_commands(bot, settings)
        await bot.set_webhook(
            public_url,
            secret_token=secret,
            allowed_updates=dp.resolve_used_update_types(),
            drop_pending_updates=settings.webhook_drop_pending,
        )
        log.info("webhook listening on %s:%s%s (%s)", settings.web_host, settings.web_port, route_path, public_url)
        await _wait_stop()
    finally:
        await runner.cleanup()


async def main(*, mode_override: str | None = None) -> None:
    load_dotenv()  # ключи источников читаются из окружения
    settings = Settings()
    if mode_override:
        settings.run_mode = mode_override
    mode = settings.effective_run_mode
    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    svc = await build_services(settings)
    if svc.cache is not None and svc.cache.enabled:
        if await svc.cache.ping():
            log.info("Redis cache & FSM connected")
        else:
            log.warning("REDIS_URL задан, но Redis не отвечает — запросы продолжат работать с локальным fallback")

    st = svc.registry.stats()
    log.info(
        "mode=%s · db=%s · cache=%s · updates=%s · sources=%s/%s · AI=%s",
        mode,
        "PostgreSQL" if svc.db.is_postgres else "SQLite",
        "Redis" if svc.cache and svc.cache.enabled else "Memory",
        "none" if mode == "worker" else ("webhook" if settings.webhook_url.strip() else "polling"),
        st["active"],
        st["total"],
        svc.ai_status(),
    )

    bot = Bot(
        settings.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True),
    )
    dp: Dispatcher | None = None
    storage: BaseStorage | None = None
    if mode in ("all", "updates"):
        storage = build_storage(settings)
        dp = build_dispatcher(svc, storage=storage)
        if not svc.llm.enabled and svc.hub is not None:
            # без этого «ИИ выключен» в боте приходится угадывать: пишем причину в лог при запуске
            spec = svc.llm.ref.spec
            log.warning("ИИ (главный аналитик) выключен: %s", " ".join(diagnose.explain(svc.hub, spec)))

    tasks: list[asyncio.Task] = []
    if mode in ("all", "worker"):
        watcher = Watcher(bot, svc.db, svc.prices, settings.watch_interval)
        tasks.extend(
            [
                asyncio.create_task(watcher.run()),
                asyncio.create_task(
                    NewsWatcher(
                        bot,
                        svc.db,
                        svc.http,
                        svc.prices,
                        llm=svc.llm,
                        interval=settings.news_watch_interval,
                        health=svc.health,
                    ).run()
                ),
                asyncio.create_task(
                    DexWatcher(
                        bot, svc.db, svc.http, svc.registry, svc.health, interval=settings.dex_watch_interval
                    ).run()
                ),
                asyncio.create_task(_prune_loop(svc.db)),
            ]
        )
        if settings.watch_ws:
            tasks.append(asyncio.create_task(BinancePriceStream(watcher, svc.db).run()))
            tasks.append(asyncio.create_task(BybitPriceStream(watcher, svc.db).run()))
    if mode in ("all", "updates") and settings.health_report and settings.admins and svc.health is not None:
        # раз в сутки — сводка админам: что ломалось, что вернулось, что не работает дольше суток
        tasks.append(asyncio.create_task(HealthReporter(bot, svc.health, svc.registry, settings.admins).run()))

    try:
        if mode == "worker":
            log.info("worker started (watchers only)")
            await asyncio.gather(*tasks)
        elif settings.webhook_url.strip():
            assert dp is not None
            await _run_webhook(dp, bot, settings)
        else:
            assert dp is not None
            await _sync_commands(bot, settings)
            await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        for task in tasks:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        if storage is not None:
            with contextlib.suppress(Exception):
                await storage.close()
        if svc.cache is not None:
            await svc.cache.close()
        await svc.http.close()
        if svc.hub is not None:
            await svc.hub.close()
        await svc.db.close()
        await bot.session.close()


async def _prune_loop(db: Database, interval: float = 24 * 3600) -> None:
    """Раз в сутки чистит старые записи queries (30 дн) и alerts (14 дн)."""
    while True:
        try:
            dq, da = await db.prune()
            if dq or da:
                log.info("db prune: removed %d queries, %d alerts", dq, da)
        except Exception:  # noqa: BLE001 — фоновая чистка не должна ронять бота
            log.exception("db prune failed")
        await asyncio.sleep(interval)


def run(mode: str | None = None) -> None:
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(main(mode_override=mode))
