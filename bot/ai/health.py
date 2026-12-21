"""🩺 «Медкарта» моделей и ИИ-провайдеров: сломанные уходят на паузу, здоровые работают дальше.

Разделяем уровни сбоев:
- ошибки уровня провайдера (401/403 ключ, 402 баланс, геоблок) ставят на паузу весь провайдер;
- 429 (rate limit) даёт короткую паузу конкретной модели (3 мин без удвоения), чтобы другие модели
  и провайдеры сразу подхватили следующий запрос;
- 400 на картинке (vision) отключает модель только для vision, не трогая текстовые задачи;
- 404 / неподдерживаемый запрос / повторяющиеся таймауты и 5xx уводят модель на паузу с ростом до 6 ч.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field

from bot.ai.providers import ModelRef

AUTH, GEO, BILLING, RATE, VISION_ERR, BAD_MODEL, TRANSIENT = (
    "auth",
    "geo",
    "billing",
    "rate",
    "vision_err",
    "bad_model",
    "transient",
)

REASON = {
    AUTH: "ключ не подошёл",
    GEO: "провайдер недоступен из страны сервера",
    BILLING: "закончился баланс или квота",
    RATE: "лимит запросов",
    VISION_ERR: "не принимает картинки",
    BAD_MODEL: "модель недоступна или снята",
    TRANSIENT: "ошибка или таймаут",
}


def classify_error(error: BaseException, *, task: str = "") -> str:
    status = getattr(error, "status", None)
    body = str(getattr(error, "body", "") or "")
    msg = str(error or "")
    low = f"{msg} {body}".lower()
    if "location is not supported" in low or "not available in your country" in low or "unsupported_country" in low:
        return GEO
    if (
        status in (401, 403)
        or "неверный ключ" in low
        or "invalid api key" in low
        or "api_key_invalid" in low
        or "incorrect api key" in low
    ):
        return AUTH
    if status == 402 or "insufficient balance" in low or "credit balance" in low or "payment required" in low:
        return BILLING
    if status == 429 or "rate limit" in low or "лимит запросов" in low or "too many requests" in low:
        return RATE
    if task == "vision" and (
        status == 400
        or any(w in low for w in ("image", "vision", "multimodal", "does not support", "некорректный запрос"))
    ):
        return VISION_ERR
    if status in (400, 404) or any(
        w in low for w in ("model not found", "no endpoints found", "does not exist", "некорректный запрос")
    ):
        return BAD_MODEL
    return TRANSIENT


@dataclass(slots=True)
class ModelState:
    fails: int = 0
    error: str = ""
    kind: str = ""
    paused_until: float = 0.0
    pauses: int = 0
    last_ok: float | None = None


@dataclass(slots=True)
class ModelHealth:
    fail_limit: int = 2
    pause: float = 30 * 60
    transient_pause: float = 5 * 60
    rate_pause: float = 3 * 60
    max_pause: float = 6 * 3600
    clock: Callable[[], float] = time.time
    states: dict[str, ModelState] = field(default_factory=dict)

    @staticmethod
    def _provider_key(provider: str) -> str:
        return f"provider:{provider}"

    @staticmethod
    def _vision_key(ref: ModelRef) -> str:
        return f"vision:{ref.spec}"

    def _active_state(self, key: str, now: float) -> ModelState | None:
        st = self.states.get(key)
        return st if st is not None and st.paused_until > now else None

    def provider_paused(self, provider: str) -> bool:
        return self._active_state(self._provider_key(provider), self.clock()) is not None

    def is_paused(self, ref: ModelRef, *, task: str = "") -> bool:
        now = self.clock()
        if self._active_state(self._provider_key(ref.provider), now) is not None:
            return True
        if self._active_state(ref.spec, now) is not None:
            return True
        if task == "vision" and self._active_state(self._vision_key(ref), now) is not None:
            return True
        return False

    def record_ok(self, ref: ModelRef, *, task: str = "") -> None:
        now = self.clock()
        keys = [self._provider_key(ref.provider), ref.spec]
        if task == "vision":
            keys.append(self._vision_key(ref))
        for key in keys:
            self.states[key] = ModelState(last_ok=now)

    def record_fail(self, ref: ModelRef, error: BaseException, *, task: str = "") -> str:
        kind = classify_error(error, task=task)
        if kind in (AUTH, GEO, BILLING):
            key = self._provider_key(ref.provider)
            limit, base_pause = 1, self.pause
        elif kind == VISION_ERR:
            key = self._vision_key(ref)
            limit, base_pause = 1, self.pause
        elif kind == RATE:
            now = self.clock()
            st = self.states.setdefault(ref.spec, ModelState())
            st.error, st.kind = REASON[RATE], RATE
            st.paused_until = now + self.rate_pause
            return kind
        elif kind == BAD_MODEL:
            key = ref.spec
            limit, base_pause = 1, self.pause
        else:
            key = ref.spec
            limit, base_pause = self.fail_limit, self.transient_pause

        now = self.clock()
        st = self.states.setdefault(key, ModelState())
        st.fails += 1
        st.error = REASON.get(kind, str(error)[:80])
        st.kind = kind
        if st.fails >= limit:
            length = min(base_pause * 2**st.pauses, self.max_pause)
            st.paused_until = now + length
            st.pauses += 1
            st.fails = 0
        return kind

    def paused(self) -> dict[str, str]:
        """Активные паузы: ключ → человекочитаемая причина и остаток минут."""
        now = self.clock()
        out: dict[str, str] = {}
        for key, st in self.states.items():
            if st.paused_until > now:
                mins = max(1, int((st.paused_until - now + 59) // 60))
                out[key] = f"{st.error}, ещё {mins} мин"
        return out

    def clear(self) -> None:
        self.states.clear()
