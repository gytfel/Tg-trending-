"""🤖 /models — управление ИИ из бота без правки .env.

Поддерживает три роли (вкладки):
- Главный аналитик (`lead`): автовыбор под задачу (баланс / эконом / качество) или ручная модель;
- Рой агентов (`swarm`): автоподбор для 5 ролей или ручная модель + режим работы (auto / always / single);
- Графики (`vision`): только модели с поддержкой изображений для разбора скриншотов.

По нажатию на конкретную модель бот проверяет её пробным запросом и сохраняет выбор в SQLite.
"""

from __future__ import annotations

import asyncio
import logging
import time

from aiogram import Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot import keyboards, texts
from bot.ai import diagnose, models
from bot.ai.providers import AIError, ModelRef
from bot.ai.routing import (
    MODE_KEY,
    POLICIES,
    POLICY_KEY,
    POLICY_LABELS,
    SWARM_KEY,
    SWARM_MODE_KEY,
    VISION_KEY,
)
from bot.callbacks import ModelCb, Nav
from bot.formatting import esc
from bot.handlers.common import show
from bot.handlers.menu import is_admin_here
from bot.services import Services

log = logging.getLogger(__name__)
router = Router(name="models")
KV_KEY = "llm_model"
TEST_TIMEOUT = 45

_TABS = (("lead", "🧠 Главный"), ("swarm", "🐝 Рой"), ("vision", "📷 Графики"))
_POLICY_BTN = {"balanced": "⚖️ Баланс", "economy": "💸 Эконом", "quality": "🏆 Качество"}
_POLICY_HINT = {
    "balanced": "сильные модели на анализ и графики, быстрые не-мелкие на простые вопросы",
    "economy": "приоритет бесплатным моделям (:free, Ollama, Groq)",
    "quality": "сильные модели даже на простые вопросы, максимум на анализ и графики",
}
_SWARM_MODE_LABEL = {"auto": "auto (сложные)", "always": "always (всегда)", "single": "single (выкл.)"}


def current(svc: Services) -> str:
    return svc.llm.ref.spec


def _swarm_current(svc: Services) -> str:
    if svc.swarm is None:
        return "—"
    return svc.swarm.default.spec if svc.swarm.default else "авто"


def _vision_current(svc: Services) -> str:
    if svc.llm.auto and not svc.llm._own_vision:
        return "автоподбор (vision)"
    return svc.llm.vision_ref.spec


async def render(svc: Services, user_id: int, tab: str = "lead") -> tuple[str, InlineKeyboardMarkup]:
    tab = tab if tab in ("lead", "swarm", "vision") else "lead"
    svc.model_tabs[user_id] = tab
    choices, errors = await models.choices(svc.http, svc.hub, vision=(tab == "vision"))
    svc.model_choices[user_id] = choices

    saved_lead = await svc.db.get_kv(KV_KEY)
    saved_swarm = await svc.db.get_kv(SWARM_KEY)
    saved_vision = await svc.db.get_kv(VISION_KEY)
    auto = svc.llm.auto
    routing = svc.llm.routing

    if tab == "lead":
        state = "✅ работает" if svc.llm.enabled else "⚪ выключен"
        lines = ["🤖 <b>Модель ИИ · Главный аналитик</b>"]
        if auto and routing is not None:
            policy = POLICY_LABELS.get(routing.policy, routing.policy)
            lines.append(f"Режим: <b>⚡ автовыбор ({esc(policy)})</b> — {state}")
            if hint := _POLICY_HINT.get(routing.policy):
                lines.append(f"<i>{esc(hint)}</i>")
            lines.append(
                f"Запасная модель: <code>{esc(current(svc))}</code>"
                + (" · выбрана здесь" if saved_lead else " · из .env (LLM_MODEL)")
            )
        else:
            lines.append(
                f"Сейчас: <code>{esc(current(svc))}</code> — {state}"
                + (" · выбрана здесь" if saved_lead else " · из .env (LLM_MODEL)")
            )
        if svc.llm.last_ref is not None:
            task_note = f" ({esc(svc.llm.last_task)})" if svc.llm.last_task else ""
            lines.append(f"Последний ответ: <code>{esc(svc.llm.last_ref.spec)}</code>{task_note}")
        if svc.swarm is not None:
            swarm_model = "автоподбор" if (auto and not svc.swarm.custom_default) else _swarm_current(svc)
            lines.append(
                f"Рой: {esc(svc.swarm.mode)} · <code>{esc(swarm_model)}</code> · "
                f"Графики: <code>{esc(_vision_current(svc))}</code>"
            )
        else:
            lines.append(f"Графики: <code>{esc(_vision_current(svc))}</code>")
        if not svc.llm.enabled and svc.hub is not None:
            reason = diagnose.why_off(svc.hub, current(svc))
            if reason:
                lines.append(f"<i>{esc(reason)}</i>")
    elif tab == "swarm":
        lines = ["🐝 <b>Модель ИИ · Рой агентов</b>"]
        if svc.swarm is None:
            lines.append("Рой агентов отключён.")
        else:
            mode_label = _SWARM_MODE_LABEL.get(svc.swarm.mode, svc.swarm.mode)
            lines.append(f"Режим роя: <b>{esc(mode_label)}</b>")
            if auto and not svc.swarm.custom_default:
                lines.append(
                    f"Модель агентов: <b>⚡ автоподбор под роль</b> (запасная <code>{esc(_swarm_current(svc))}</code>)"
                )
            else:
                lines.append(
                    f"Модель агентов: <code>{esc(_swarm_current(svc))}</code>"
                    + (" · выбрана здесь" if saved_swarm else " · из .env (SWARM_AGENT_MODEL)")
                )
            if svc.swarm.last_models:
                used = ", ".join(f"{k}: {v.short}" for k, v in sorted(svc.swarm.last_models.items())[:3])
                lines.append(f"Последние сработавшие: <code>{esc(used)}</code>")
    else:
        lines = ["📷 <b>Модель ИИ · Графики (Vision)</b>"]
        v_state = "✅ работает" if svc.llm.vision_enabled else "⚪ выключен"
        if auto and not saved_vision and not svc.llm._own_vision:
            lines.append(f"Режим: <b>⚡ автоподбор среди vision-моделей</b> — {v_state}")
        else:
            lines.append(
                f"Сейчас: <code>{esc(svc.llm.vision_ref.spec)}</code> — {v_state}"
                + (" · выбрана здесь" if saved_vision else " · как главный / .env")
            )

    paused = svc.ai_health.paused() if svc.ai_health is not None else {}
    if paused:
        pause_str = "; ".join(f"{k.removeprefix('provider:')} ({v})" for k, v in list(paused.items())[:3])
        lines.append(f"⏸ <b>На паузе:</b> {esc(pause_str)}")

    if choices:
        hint = "поддерживающих картинки " if tab == "vision" else ""
        lines.append(f"\nДоступно {hint}по твоим ключам — нажми, бот проверит и применит:")
    elif not errors:
        lines.append("\nПодходящих моделей не найдено — проверь ключи ИИ в .env (tg-trending config).")
    for provider, err in errors.items():
        lines.append(f"⚠️ {esc(diagnose.TITLES.get(provider, provider))}: список не получен — {esc(err)}")

    b = InlineKeyboardBuilder()
    rows: list[int] = []

    selected_spec = (
        current(svc) if tab == "lead" else (_swarm_current(svc) if tab == "swarm" else svc.llm.vision_ref.spec)
    )
    for i, c in enumerate(choices):
        is_selected = (
            (not auto and c.spec == selected_spec)
            if tab == "lead"
            else (
                (bool(saved_swarm) or not auto) and c.spec == selected_spec
                if tab == "swarm"
                else (bool(saved_vision) or not auto) and c.spec == selected_spec
            )
        )
        mark = "✅ " if is_selected else ""
        b.button(text=f"{mark}{c.label}"[:60], callback_data=ModelCb(action="use", role=tab, i=i))
        rows.append(1)

    if tab == "swarm" and svc.swarm is not None:
        for mode_val in ("auto", "always", "single"):
            mark = "✅ " if svc.swarm.mode == mode_val else ""
            b.button(text=f"{mark}{mode_val}", callback_data=ModelCb(action="swarm_mode", role=tab, val=mode_val))
        rows.append(3)

    if routing is not None:
        if not auto:
            b.button(text="⚡ Автовыбор", callback_data=ModelCb(action="auto", role=tab))
            rows.append(1)
        else:
            for p in POLICIES:
                mark = "✅ " if routing.policy == p else ""
                b.button(text=f"{mark}{_POLICY_BTN[p]}", callback_data=ModelCb(action="policy", role=tab, val=p))
            rows.append(len(POLICIES))

    if svc.swarm is not None or tab != "lead":
        for key, label in _TABS:
            mark = "• " if key == tab else ""
            b.button(text=f"{mark}{label}", callback_data=ModelCb(action="tab", role=key))
        rows.append(len(_TABS))

    if paused:
        b.button(text="🩺 Сбросить паузы", callback_data=ModelCb(action="clear_health", role=tab))
        rows.append(1)

    has_reset = (
        bool(saved_lead) or auto if tab == "lead" else (bool(saved_swarm) if tab == "swarm" else bool(saved_vision))
    )
    bottom = 2
    if has_reset:
        reset_label = "↩️ Как в .env" if tab == "lead" else "↩️ Сбросить (авто/.env)"
        b.button(text=reset_label, callback_data=ModelCb(action="env", role=tab))
        bottom += 1
    b.button(text="🔄 Обновить", callback_data=ModelCb(action="list", role=tab))
    b.button(text=keyboards.BACK, callback_data=Nav(to="help"))
    rows.append(bottom)

    b.adjust(*rows)
    return "\n".join(lines), b.as_markup()


async def try_model(svc: Services, spec: str) -> tuple[bool, str]:
    """Пробный запрос: (ответила ли, время или ошибка)."""
    ref = ModelRef.parse(spec)
    t0 = time.monotonic()
    try:
        await asyncio.wait_for(
            svc.hub.complete(ref, "Ты — проверка связи.", "Ответь одним словом: ок", max_tokens=1000),
            TEST_TIMEOUT,
        )
    except TimeoutError:
        return False, f"не ответила за {TEST_TIMEOUT} с"
    except AIError as e:
        if str(e) == "пустой ответ":  # связь есть, просто думающая модель потратила лимит пробы на рассуждения
            if svc.ai_health is not None:
                svc.ai_health.record_ok(ref)
            return True, f"{time.monotonic() - t0:.1f} с (пустой ответ на пробу — проверь обычным вопросом)"
        if e.status:
            return False, models._short(e, svc.hub)
        return False, models.hide_keys(str(e), svc.hub)[:200]
    except Exception as e:  # noqa: BLE001
        if getattr(e, "status", None):
            return False, models._short(e, svc.hub)
        return False, models.hide_keys(str(e), svc.hub)[:200]
    if svc.ai_health is not None:
        svc.ai_health.record_ok(ref)
    return True, f"{time.monotonic() - t0:.1f} с"


@router.message(Command("models"))
async def cmd_models(message: Message, svc: Services) -> None:
    if not is_admin_here(message, svc) or svc.hub is None:
        return
    text, kb = await render(svc, message.from_user.id, "lead")
    await message.answer(text, reply_markup=kb)


@router.callback_query(ModelCb.filter())
async def model_button(cb: CallbackQuery, callback_data: ModelCb, svc: Services) -> None:
    if not is_admin_here(cb, svc) or svc.hub is None:
        await cb.answer(texts.ADMIN_ONLY, show_alert=True)
        return
    user_id = cb.from_user.id
    tab = (
        callback_data.role if callback_data.role in ("lead", "swarm", "vision") else svc.model_tabs.get(user_id, "lead")
    )
    action = callback_data.action

    if action == "tab":
        tab = callback_data.role if callback_data.role in ("lead", "swarm", "vision") else "lead"
        await cb.answer()
    elif action == "auto" and svc.llm.routing is not None:
        await svc.db.set_kv(MODE_KEY, "auto")
        svc.llm.routing.active = True
        await cb.answer("Автовыбор моделей под задачу включён", show_alert=True)
    elif action == "policy" and svc.llm.routing is not None:
        policy = svc.llm.routing.set_policy(callback_data.val)
        await svc.db.set_kv(POLICY_KEY, policy)
        await cb.answer(f"Политика автовыбора: {POLICY_LABELS.get(policy, policy)}", show_alert=True)
    elif action == "swarm_mode" and svc.swarm is not None:
        mode = svc.swarm.set_mode(callback_data.val)
        await svc.db.set_kv(SWARM_MODE_KEY, mode)
        await cb.answer(f"Режим роя: {_SWARM_MODE_LABEL.get(mode, mode)}", show_alert=True)
    elif action == "clear_health":
        if svc.ai_health is not None:
            svc.ai_health.clear()
        await cb.answer("Паузы ИИ-моделей сброшены", show_alert=True)
    elif action == "env":
        if tab == "lead":
            await svc.db.set_kv(MODE_KEY, "manual")
            await svc.db.set_kv(KV_KEY, None)
            if svc.llm.routing is not None:
                svc.llm.routing.active = False
            svc.llm.set_model(svc.settings.llm_model)
            await cb.answer(f"Вернул модель из .env: {svc.settings.llm_model}", show_alert=True)
        elif tab == "swarm" and svc.swarm is not None:
            await svc.db.set_kv(SWARM_KEY, None)
            svc.swarm.set_default_model(svc.settings.swarm_agent_model, custom=False)
            await cb.answer("Сбросил модель роя к автоподбору / .env", show_alert=True)
        elif tab == "vision":
            await svc.db.set_kv(VISION_KEY, None)
            svc.llm.set_vision_model(svc.settings.vision_model)
            await cb.answer("Сбросил модель графиков к автоподбору / .env", show_alert=True)
    elif action == "use":
        listed = svc.model_choices.get(user_id) or []
        if not 0 <= callback_data.i < len(listed):
            await cb.answer("Список устарел — обновляю", show_alert=True)
        else:
            choice = listed[callback_data.i]
            await cb.answer(f"Проверяю {choice.model}…")
            ok, note = await try_model(svc, choice.spec)
            if ok:
                if tab == "lead":
                    await svc.db.set_kv(KV_KEY, choice.spec)
                    await svc.db.set_kv(MODE_KEY, "manual")
                    if svc.llm.routing is not None:
                        svc.llm.routing.active = False
                    svc.llm.set_model(choice.spec)
                    if isinstance(cb.message, Message):
                        await cb.message.answer(
                            f"✅ ИИ включён: <code>{esc(choice.spec)}</code> — ответила за {esc(note)}.\n"
                            "Выбор сохранён и переживёт перезапуск. Проверь: спроси «почему упали акции Nvidia»."
                        )
                elif tab == "swarm" and svc.swarm is not None:
                    await svc.db.set_kv(SWARM_KEY, choice.spec)
                    svc.swarm.set_default_model(choice.spec, custom=True)
                    if isinstance(cb.message, Message):
                        await cb.message.answer(
                            f"✅ Модель роя: <code>{esc(choice.spec)}</code> — ответила за {esc(note)}."
                        )
                elif tab == "vision":
                    await svc.db.set_kv(VISION_KEY, choice.spec)
                    svc.llm.set_vision_model(choice.spec)
                    if isinstance(cb.message, Message):
                        await cb.message.answer(
                            f"✅ Модель для графиков: <code>{esc(choice.spec)}</code> — ответила за {esc(note)}."
                        )
            elif isinstance(cb.message, Message):
                await cb.message.answer(
                    f"❌ <code>{esc(choice.spec)}</code> не ответила: {esc(note)}. Выбери другую модель."
                )

    text, kb = await render(svc, user_id, tab)
    if action == "list":
        await show(cb, text, kb)  # show сам отвечает на нажатие
        return
    if isinstance(cb.message, Message):  # на нажатие уже ответили — только перерисовываем
        try:
            await cb.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest as e:
            if "not modified" not in str(e):
                await cb.message.answer(text, reply_markup=kb)
