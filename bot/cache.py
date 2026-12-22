"""Опциональный Redis-кеш и распределённые блокировки (при пустом REDIS_URL не используется)."""

from __future__ import annotations

import json
import logging
import secrets
from typing import Any

log = logging.getLogger(__name__)

_UNLOCK_LUA = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
end
return 0
"""


class Cache:
    """Асинхронная обёртка над Redis с безопасной деградацией при сбое сети/Redis."""

    def __init__(self, client: Any = None) -> None:
        self._redis = client

    @classmethod
    def from_url(cls, url: str) -> Cache:
        clean = (url or "").strip()
        if not clean:
            return cls(None)
        from redis.asyncio import Redis

        return cls(Redis.from_url(clean, decode_responses=True))

    @property
    def enabled(self) -> bool:
        return self._redis is not None

    async def ping(self) -> bool:
        if self._redis is None:
            return False
        try:
            return bool(await self._redis.ping())
        except Exception as e:  # noqa: BLE001
            log.warning("Redis ping failed: %r", e)
            return False

    async def close(self) -> None:
        if self._redis is not None:
            with_close = getattr(self._redis, "aclose", None)
            if callable(with_close):
                await with_close()
            else:
                await self._redis.close()
            self._redis = None

    async def get_json(self, key: str) -> tuple[bool, Any]:
        if self._redis is None:
            return False, None
        try:
            raw = await self._redis.get(key)
        except Exception as e:  # noqa: BLE001
            log.debug("redis get %s failed: %r", key, e)
            return False, None
        if raw is None:
            return False, None
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="replace")
        try:
            return True, json.loads(raw)
        except (ValueError, TypeError):
            return False, None

    async def set_json(self, key: str, value: Any, ttl: float) -> bool:
        if self._redis is None or ttl <= 0:
            return False
        try:
            raw = json.dumps(value, ensure_ascii=False)
        except (TypeError, ValueError):
            return False
        try:
            px = max(1, int(ttl * 1000))
            await self._redis.set(key, raw, px=px)
            return True
        except Exception as e:  # noqa: BLE001
            log.debug("redis set %s failed: %r", key, e)
            return False

    async def acquire_lock(self, key: str, ttl: float = 120.0) -> str | None:
        """Пытается взять блокировку с TTL; None — уже занято."""
        if self._redis is None:
            return "local"
        token = secrets.token_hex(8)
        try:
            ok = await self._redis.set(key, token, nx=True, px=max(1, int(ttl * 1000)))
            return token if ok else None
        except Exception as e:  # noqa: BLE001
            log.debug("redis lock %s failed: %r", key, e)
            return "local"  # при падении Redis не блокируем ответы бота

    async def release_lock(self, key: str, token: str) -> None:
        if self._redis is None or not token or token == "local":
            return
        try:
            await self._redis.eval(_UNLOCK_LUA, 1, key, token)
        except Exception as e:  # noqa: BLE001
            log.debug("redis unlock %s failed: %r", key, e)
