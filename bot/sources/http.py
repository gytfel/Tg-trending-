"""Общий HTTP-клиент для всех источников: одна сессия, TTL-кеш, склейка
одинаковых параллельных запросов (если 5 пользователей одновременно спросили
BTC, к Binance уйдёт один запрос)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import aiohttp

from bot.cache import Cache

log = logging.getLogger(__name__)

DEFAULT_UA = "Mozilla/5.0 (compatible; TgTrendingBot/0.1; +https://github.com/gytfel/Tg-trending-)"
MAX_HEADER = 64 * 1024
MAX_RESPONSE_BYTES = 8 * 1024 * 1024  # защита от OOM на гигантских/бесконечных ответах
_FRESH: ContextVar[bool] = ContextVar("http_fresh", default=False)


async def _read_limited(resp: aiohttp.ClientResponse, url: str, max_bytes: int) -> bytes:
    """Читает тело ответа чанками с жёстким лимитом размера."""
    if resp.content_length is not None and resp.content_length > max_bytes:
        raise HttpError(413, url, f"response too large (>{max_bytes} bytes)")
    buf = bytearray()
    async for chunk in resp.content.iter_chunked(65536):
        buf.extend(chunk)
        if len(buf) > max_bytes:
            raise HttpError(413, url, f"response too large (>{max_bytes} bytes)")
    return bytes(buf)


@contextmanager
def fresh_requests(enabled: bool = True):
    """Внутри блока запросы обходят чтение HTTP-кеша (память и Redis), но обновляют его."""
    if not enabled:
        yield
        return
    token = _FRESH.set(True)
    try:
        yield
    finally:
        _FRESH.reset(token)


def parse_retry_after(value: str | None) -> float | None:
    """Разбирает заголовок Retry-After (секунды или HTTP-дата) и ограничивает диапазон 1 с … 1 ч."""
    if not value:
        return None
    raw = value.strip()
    if not raw:
        return None
    seconds: float | None = None
    try:
        seconds = float(raw)
    except ValueError:
        try:
            dt = parsedate_to_datetime(raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            seconds = (dt - datetime.now(UTC)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return None
    return max(1.0, min(seconds, 3600.0))


class HttpError(Exception):
    def __init__(self, status: int, url: str, body: str = "", *, retry_after: float | None = None) -> None:
        super().__init__(f"HTTP {status} {url} {body[:120]}")
        self.status = status
        self.url = url
        self.body = body
        self.retry_after = retry_after


def _clean_params(params: dict[str, Any] | None) -> dict[str, str] | None:
    if not params:
        return None
    return {k: str(v).lower() if isinstance(v, bool) else str(v) for k, v in params.items() if v is not None}


class Http:
    def __init__(
        self,
        *,
        timeout: float = 8.0,
        limit: int = 64,
        user_agent: str = DEFAULT_UA,
        max_cache_items: int = 4000,
        max_bytes: int = MAX_RESPONSE_BYTES,
        cache: Cache | None = None,
    ) -> None:
        self._timeout = timeout
        self._limit = limit
        self._ua = user_agent
        self._session: aiohttp.ClientSession | None = None
        self._cache: OrderedDict[str, tuple[float, Any]] = OrderedDict()
        self._inflight: dict[str, asyncio.Task[Any]] = {}
        self._max_items = max_cache_items
        self._max_bytes = max_bytes
        self._shared = cache

    # -- сессия ---------------------------------------------------------------

    async def session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(limit=self._limit, ttl_dns_cache=300),
                timeout=aiohttp.ClientTimeout(total=self._timeout),
                headers={"User-Agent": self._ua, "Accept": "application/json, text/plain, */*"},
                trust_env=True,  # уважаем HTTP(S)_PROXY из окружения
                # по умолчанию aiohttp обрывает ответ, если заголовок длиннее 8 КБ (ClientResponseError),
                # а у части WordPress-сайтов длинные Link/CSP — например, у Coinpedia
                max_line_size=MAX_HEADER,
                max_field_size=MAX_HEADER,
            )
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    # -- кеш ------------------------------------------------------------------

    def _cache_get(self, key: str) -> tuple[bool, Any]:
        hit = self._cache.get(key)
        if hit is None:
            return False, None
        expires, value = hit
        if expires < time.monotonic():
            self._cache.pop(key, None)
            return False, None
        self._cache.move_to_end(key)
        return True, value

    def _cache_put(self, key: str, ttl: float, value: Any) -> None:
        if ttl <= 0:
            return
        self._cache[key] = (time.monotonic() + ttl, value)
        self._cache.move_to_end(key)
        while len(self._cache) > self._max_items:
            self._cache.popitem(last=False)

    async def memo(self, key: str, ttl: float, factory: Callable[[], Awaitable[Any]]) -> Any:
        """Кеширует результат factory() на ttl секунд и склеивает параллельные вызовы.

        Запрос выполняется в отдельной задаче: если вызывающий отменён по
        дедлайну, ответ всё равно долетит и попадёт в кеш для следующих.
        """
        fresh = _FRESH.get()
        if not fresh:
            found, value = self._cache_get(key)
            if found:
                return value
        task = self._inflight.get(key) if not fresh else None
        if task is None:
            shared_key = f"tg:http:{hashlib.sha256(key.encode()).hexdigest()}"

            async def runner() -> Any:
                try:
                    if not fresh and ttl > 0 and self._shared is not None and self._shared.enabled:
                        hit, cached = await self._shared.get_json(shared_key)
                        if hit:
                            self._cache_put(key, ttl, cached)
                            return cached
                    result = await factory()
                    self._cache_put(key, ttl, result)
                    if ttl > 0 and self._shared is not None and self._shared.enabled:
                        await self._shared.set_json(shared_key, result, ttl)
                    return result
                finally:
                    self._inflight.pop(key, None)

            task = asyncio.create_task(runner())
            # чтобы не было "Task exception was never retrieved", если все ждущие отменены
            task.add_done_callback(lambda t: t.cancelled() or t.exception())
            self._inflight[key] = task
        return await asyncio.shield(task)

    # -- запросы --------------------------------------------------------------

    async def request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        json_body: Any = None,
        ttl: float = 5,
        as_text: bool = False,
    ) -> Any:
        clean = _clean_params(params)
        key = "|".join(
            [
                method,
                url,
                json.dumps(clean, sort_keys=True) if clean else "",
                json.dumps(json_body, sort_keys=True) if json_body is not None else "",
                "t" if as_text else "j",
            ]
        )

        async def factory() -> Any:
            session = await self.session()
            async with session.request(method, url, params=clean, headers=headers, json=json_body) as resp:
                if resp.status >= 400:
                    raw_err = await resp.content.read(min(self._max_bytes, 65536))
                    body = raw_err.decode(resp.charset or "utf-8", errors="replace")
                    retry_after = parse_retry_after(resp.headers.get("Retry-After")) if resp.status == 429 else None
                    raise HttpError(resp.status, url, body, retry_after=retry_after)
                raw = await _read_limited(resp, url, self._max_bytes)
                text = raw.decode(resp.charset or "utf-8", errors="replace")
                if as_text:
                    return text
                return json.loads(text)

        return await self.memo(key, ttl, factory)

    async def get_json(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        *,
        headers: dict[str, str] | None = None,
        ttl: float = 5,
    ) -> Any:
        return await self.request("GET", url, params=params, headers=headers, ttl=ttl)

    async def post_json(
        self,
        url: str,
        body: Any,
        *,
        headers: dict[str, str] | None = None,
        ttl: float = 30,
    ) -> Any:
        return await self.request("POST", url, json_body=body, headers=headers, ttl=ttl)

    async def get_text(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        *,
        headers: dict[str, str] | None = None,
        ttl: float = 300,
    ) -> str:
        return await self.request("GET", url, params=params, headers=headers, ttl=ttl, as_text=True)
