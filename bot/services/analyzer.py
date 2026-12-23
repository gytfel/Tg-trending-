"""Конвейер разбора: запрос → активы → параллельный опрос источников → отчёт → ИИ-вывод."""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import logging
import time
from collections import Counter, OrderedDict
from dataclasses import dataclass, field
from typing import Protocol

from bot.ai import ModelRef
from bot.cache import Cache
from bot.db import Skill
from bot.formatting import esc, short_addr
from bot.query_parser import ParsedQuery
from bot.render import Card
from bot.services import cards, glossary, prose, report, skills_builtin, stocks, swarm, ta
from bot.services.llm import LLM, to_html
from bot.services.progress import Progress
from bot.services.swarm import Swarm
from bot.sources.base import Asset, Category
from bot.sources.collector import Snapshot, collect
from bot.sources.health import Health
from bot.sources.http import Http, fresh_requests
from bot.sources.providers.news import news_window
from bot.sources.registry import Registry
from bot.sources.resolver import resolve_contract, resolve_symbol

log = logging.getLogger(__name__)

EXPLAIN_NOTE = (
    "Это вопрос о понятии или механике рынка, а не о конкретной монете. Объясни своими знаниями простыми "
    "словами: что это, почему возникает, короткий пример с цифрами, как трейдеру это использовать и чем "
    "опасно. Цифры о текущем рынке бери только из данных — одной-двумя фразами свяжи объяснение с рынком "
    "сейчас, если в данных есть что-то по теме. Объём — как просит пользователь; если не просит — 2–4 абзаца."
)


class LiveSink(Protocol):
    """Куда показывать ответ ИИ по мере генерации (реализация для Telegram — handlers/live.py)."""

    started: bool

    async def begin(self, card: Card | None, caption_head: str, text_prefix: str) -> None: ...

    async def update(self, body_html: str) -> None: ...


# короткие названия категорий для строки «Собрал данные: …»
CAT_SHORT = {
    Category.CEX: "биржи",
    Category.DERIVATIVES: "деривативы",
    Category.AGGREGATOR: "агрегаторы",
    Category.DEX: "DEX",
    Category.DEFI: "DeFi",
    Category.ONCHAIN: "ончейн",
    Category.SECURITY: "проверки",
    Category.SENTIMENT: "настроения",
    Category.NEWS: "новости",
    Category.SOCIAL: "соцсети",
    Category.MACRO: "макро",
}


# что бот «читает» прямо сейчас — по категории последнего ответившего источника
READING = {
    Category.CEX: ("💱", "Сверяю цены на биржах"),
    Category.DERIVATIVES: ("📈", "Смотрю фандинг и открытый интерес"),
    Category.AGGREGATOR: ("📊", "Сверяю капитализацию и объёмы"),
    Category.DEX: ("🦄", "Смотрю пулы на DEX"),
    Category.DEFI: ("🧱", "Смотрю TVL и выручку протоколов"),
    Category.ONCHAIN: ("⛓", "Считаю ончейн-метрики"),
    Category.SECURITY: ("🛡", "Проверяю контракт"),
    Category.SENTIMENT: ("🌡", "Смотрю настроение рынка"),
    Category.NEWS: ("📰", "Читаю новости"),
    Category.SOCIAL: ("💬", "Читаю соцсети"),
    Category.MACRO: ("🌍", "Смотрю макро-фон"),
}


def describe_task(q: ParsedQuery, skills: list[Skill]) -> str:
    """«Понял задачу: …» — первая строка размышлений."""
    targets = q.targets
    if not targets:
        what = "обзор рынка" + (" и ответ на вопрос" if not q.market else "")
    elif len(targets) > 1:
        what = "сравнение " + " и ".join(v if k == "symbol" else short_addr(v) for k, v in targets)
    elif targets[0][0] == "contract":
        what = f"проверка контракта {short_addr(targets[0][1])}"
    else:
        what = f"разбор {targets[0][1]}"
    if skills:
        what += " · навык «" + "», «".join(s.name for s in skills) + "»"
    return f"Понял задачу: {what}"


def describe_asset(a: Asset) -> str:
    if a.contract:
        name = a.name or a.symbol or short_addr(a.contract)
        return f"{name} · {a.chain}" if a.chain else f"{name} · сеть не определена"
    label = f"{a.name} ({a.symbol})" if a.name and a.symbol else (a.symbol or "?")
    return f"{label} #{a.rank}" if a.rank else label


def describe_collected(snaps: list[Snapshot]) -> str:
    ok = sum(s.ok_count() for s in snaps)
    asked = sum(s.asked for s in snaps)
    by_cat = Counter(r.category for s in snaps for r in s.results)
    top = ", ".join(f"{CAT_SHORT[c]} {n}" for c, n in by_cat.most_common(4))
    return f"Собрал данные: {ok} из {asked}" + (f" · {top}" if top else "")


@dataclass(slots=True)
class AnalysisResult:
    kind: str  # asset | compare | contract | overview | question | nothing
    text: str
    symbols: list[str] = field(default_factory=list)  # для статистики «чаще спрашивают»
    snapshots: list[Snapshot] = field(default_factory=list)
    background: Snapshot | None = None
    asked: int = 0
    ok: int = 0
    elapsed: float = 0.0
    used_llm: bool = False
    agents: list[swarm.AgentResult] = field(default_factory=list)
    card: Card | None = None  # данные для картинки-карточки (рисует handler)
    caption: str = ""  # живой текст под карточкой (ИИ или по шаблону)

    @property
    def found(self) -> bool:
        return self.kind != "nothing"


class Analyzer:
    def __init__(
        self,
        http: Http,
        registry: Registry,
        llm: LLM,
        *,
        swarm: Swarm | None = None,
        source_timeout: float = 8.0,
        deadline: float = 15.0,
        health: Health | None = None,
        ai_cache_seconds: float = 0,
        cache: Cache | None = None,
    ) -> None:
        self.health = health  # «медкарта» источников: сломанные на паузе не ждём
        # тот же вопрос за последние минуты — ответ ИИ берём готовым (AI_CACHE_SECONDS, 0 — выкл.)
        self.ai_ttl = ai_cache_seconds
        self._ai_cache: OrderedDict[str, tuple[float, list[swarm.AgentResult], str | None]] = OrderedDict()
        self.cache = cache
        self.http = http
        self.registry = registry
        self.llm = llm
        self.swarm = swarm
        self.source_timeout = source_timeout
        self.deadline = deadline

    async def _collect(self, sources, asset: Asset | None, on_done=None) -> Snapshot:
        return await collect(
            self.http,
            sources,
            asset,
            per_source_timeout=self.source_timeout,
            deadline=self.deadline,
            on_done=on_done,
            health=self.health,
        )

    async def _resolve(self, kind: str, value: str) -> Asset:
        if kind == "contract":
            return await resolve_contract(self.http, value)
        return await resolve_symbol(self.http, value)

    async def _collect_all(self, jobs: list[tuple[list, Asset | None]], progress: Progress) -> list[Snapshot]:
        """Опрашивает источники. В «Думаю…» — что сейчас читаем (по последнему ответившему) и счётчик."""
        total = sum(len(srcs) for srcs, _ in jobs)
        state = {"done": 0, "cat": None}

        def tick(src) -> None:
            state["done"] += 1
            state["cat"] = src.category

        def icon() -> str:
            return READING.get(state["cat"], ("🔧", ""))[0]

        def text() -> str:
            what = READING.get(state["cat"], ("", "Собираю данные"))[1]
            return f"{what} · {state['done']} из {total}"

        await progress.step(icon, text)
        snaps = list(await asyncio.gather(*(self._collect(srcs, a, tick) for srcs, a in jobs)))
        await progress.update(describe_collected(snaps), icon="📡")
        await progress.step("🧮", "Считаю: средняя цена, спред, фандинг, риски")
        return snaps

    async def analyze(
        self,
        q: ParsedQuery,
        skills: list[Skill],
        progress: Progress | None = None,
        live: LiveSink | None = None,
        *,
        fresh: bool = False,
    ) -> AnalysisResult:
        """live — куда показывать ответ ИИ прямо по мере генерации (см. handlers/live.py).

        fresh=True — принудительно обойти HTTP- и ИИ-кеш (кнопка «🔄 Обновить»).
        """
        t0 = time.monotonic()
        progress = progress if progress is not None else Progress()
        win = news_window(q.raw)

        targets = q.targets
        # «почему упали акции Nvidia», «что с Nasdaq», «ставка ФРС» — вопрос про фондовый рынок:
        # тикер акции («NVDA») — не монета
        topic = stocks.detect(q.raw)
        if topic is not None:
            targets = [(k, v) for k, v in targets if not (k == "symbol" and v.upper() in topic.tickers)]
        # встроенные навыки (новости, перегрев, риск…) бот считает сам — они работают и без ИИ
        builtins = skills_builtin.find(q.skills, q.raw)
        ai_on = self.llm.enabled or (self.swarm is not None and self.swarm.enabled)
        # «что такое сквиз лонгов», «объясни фандинг» — вопрос о понятии, а не о монете: отвечает ИИ
        explain = not targets and not q.market and not q.skills and topic is None and glossary.is_explain(q.raw)
        if explain and self.llm.enabled:
            return await self._explain(q, skills, progress, live, t0)
        # «навык новости» без монеты — про рынок в целом
        overview = not targets and (q.market or bool(builtins) or topic is not None or (ai_on and q.words >= 3))
        if not targets and not overview:
            return AnalysisResult(kind="nothing", text="")
        skill_text = "\n".join([q.raw, *(s.content for s in skills)])  # депозит, риск, стоп для «риска»
        await progress.step("🧩", describe_task(q, skills_builtin.for_ai(skills, builtins, {})))

        if overview:
            stock_task = None
            if topic is not None:  # котировки и новости по теме — параллельно со сбором фона рынка
                await progress.step("📈", f"Фондовый рынок: котировки и новости — {topic.title}")
                stock_task = asyncio.create_task(stocks.gather(self.http, topic))
            with fresh_requests(fresh):
                (g,) = await self._collect_all([(self.registry.for_overview(), None)], progress)
            g.news_max_age = win
            td = None
            if stock_task is not None:
                try:
                    td = await stock_task
                except Exception:  # noqa: BLE001 — без котировок ответим обзором
                    log.exception("stocks failed")
            if td is not None:
                # вопрос про акции: сначала они, крипта — одной строкой фона; картинка крипторынка не к месту
                stock_block, body, news, card = stocks.render(td), report.market_line(g), "", None
            else:
                stock_block, body = "", report.overview_section(g)
                news, card = report.news_block(g, limit=5), cards.build_card("overview", [], g)
            blocks = skills_builtin.run(builtins, skills_builtin.SkillInput("overview", [], g, skill_text))
            ai_skills = skills_builtin.for_ai(skills, builtins, blocks)
            verdict, used, agents, ai_html = await self._verdict(
                q,
                [],
                g,
                ai_skills,
                progress,
                live=live,
                card=card,
                prefix=[stock_block, body, news, *blocks.values()],
                use_swarm=td is None and self._use_swarm(q, "overview", skills),
                extra={"stock_market": stocks.context(td)} if td is not None else None,
                fresh=fresh,
            )
            hint = (
                "<i>Почему именно — объяснит ИИ: с ключом ИИ он сведёт котировки и заголовки в ответ.</i>"
                if td is not None and not ai_on
                else ""
            )
            text = "\n\n".join(
                p
                for p in (
                    stock_block,
                    body,
                    news,
                    *blocks.values(),
                    verdict,
                    hint,
                    report.footer(g.ok_count(), g.asked, time.monotonic() - t0),
                )
                if p
            )
            return AnalysisResult(
                kind="overview",
                text=text,
                background=g,
                asked=g.asked,
                ok=g.ok_count(),
                elapsed=time.monotonic() - t0,
                used_llm=used,
                agents=agents,
                card=card,
                caption=self._caption("overview", [], g, ai_html, agents, ai_skills, list(blocks.values())),
            )

        labels = ", ".join(v if k == "symbol" else short_addr(v) for k, v in targets)
        await progress.step("🔎", f"Ищу {labels} в справочниках монет")
        assets = list(await asyncio.gather(*(self._resolve(k, v) for k, v in targets)))
        await progress.update("Нашёл: " + "; ".join(describe_asset(a) for a in assets))

        jobs = [(self.registry.for_asset(a), a) for a in assets] + [(self.registry.for_global(), None)]
        with fresh_requests(fresh):
            *snaps, g = await self._collect_all(jobs, progress)
        for s in (*snaps, g):
            s.news_max_age = win

        found = [s for s in snaps if s.price() is not None or s.dex_pairs()]
        if not found:
            await progress.step("🤷", "Котировок и пулов по запросу не нашлось")
            return AnalysisResult(kind="nothing", text="", snapshots=snaps, background=g)

        sections = []
        compare = len(snaps) > 1
        if compare:
            sections.append(report.compare_table(found))
        for s in snaps:
            sections.append(report.contract_section(s) if s.asset and s.asset.contract else report.asset_section(s))
            if not compare:
                nb = report.news_block(s)
                if nb:
                    sections.append(nb)
        ml = report.market_line(g)
        if ml:
            sections.append(ml)

        kind = "compare" if compare else ("contract" if assets[0].contract else "asset")
        card = cards.build_card(kind, found, g)
        # «тейки 1ч», «теханализ дневка» — рабочий таймфрейм из вопроса, по умолчанию 4ч
        if any(b.needs_ta for b in builtins):
            with fresh_requests(fresh):
                tas = await self._ta(found, ta.timeframe_from(q.raw))
        else:
            tas = {}
        if kind == "asset" and len(found) == 1 and tas:
            sym = (found[0].asset.symbol or "").upper() if found[0].asset else ""
            builtin_keys = {b.key for b in builtins}
            if sym in tas and (builtin_keys & {"тейки", "теханализ", "дивергенции", "волатильность"}):
                if candle_card := cards.candles_card(tas[sym], sym, show_setup=("тейки" in builtin_keys)):
                    card = candle_card
        inp = skills_builtin.SkillInput(kind, found, g, skill_text, tas)
        blocks = skills_builtin.run(builtins, inp)
        ai_skills = skills_builtin.for_ai(skills, builtins, blocks)
        # несколько навыков сразу — свод «за и против»: в подписи он первый, а ИИ пишет по нему общий вывод
        if syn := skills_builtin.synthesis(builtins, inp):
            blocks = {"свод": syn, **blocks}
            ai_skills.append(
                Skill(0, 0, "свод", f"{skills_builtin.SYNTH_PROMPT}\n\nСвод бота:\n{skills_builtin.plain(syn)}", "")
            )
        sections.extend(blocks.values())
        verdict, used, agents, ai_html = await self._verdict(
            q,
            found,
            g,
            ai_skills,
            progress,
            live=live,
            card=card,
            prefix=list(sections),
            use_swarm=self._use_swarm(q, kind, skills),
            fresh=fresh,
        )
        if verdict:
            sections.append(verdict)

        asked = sum(s.asked for s in snaps) + g.asked
        ok = sum(s.ok_count() for s in snaps) + g.ok_count()
        elapsed = time.monotonic() - t0
        sections.append(report.footer(ok, asked, elapsed))

        symbols = [s.asset.symbol for s in found if s.asset and s.asset.symbol and not s.asset.contract]
        return AnalysisResult(
            kind=kind,
            text="\n\n".join(sections),
            symbols=symbols,
            snapshots=snaps,
            background=g,
            asked=asked,
            ok=ok,
            elapsed=elapsed,
            used_llm=used,
            agents=agents,
            card=card,
            caption=self._caption(kind, found, g, ai_html, agents, ai_skills, list(blocks.values())),
        )

    async def _explain(
        self, q: ParsedQuery, skills: list[Skill], progress: Progress, live: LiveSink | None, t0: float
    ) -> AnalysisResult:
        """Вопрос без монеты: ИИ объясняет понятие и одной-двумя фразами связывает с рынком сейчас.

        Данные — только общий фон (страх и жадность, капитализация, доминация, фандинг BTC): полный
        обзор с новостями здесь не нужен. Справка из словаря уходит модели как опора.
        """
        await progress.step("📖", "Вопрос без монеты — объясню и сверю с рынком")
        (g,) = await self._collect_all([(self.registry.for_global(), None)], progress)
        terms = glossary.find(q.raw)
        note = EXPLAIN_NOTE
        if terms:
            note += "\n\nСправка бота (опора, не противоречь ей):\n" + "\n".join(f"{t.title}: {t.text}" for t in terms)
        asked = dataclasses.replace(q, raw=f"{q.raw}\n\n({note})")
        verdict, used, agents, ai_html = await self._verdict(
            asked, [], g, skills, progress, live=live, card=None, prefix=[], use_swarm=False
        )
        if not used:  # ИИ не ответил — хотя бы справка из словаря
            verdict = glossary.render(terms) if terms else "🤖 ИИ сейчас не ответил — попробуй ещё раз через минуту."
        elapsed = time.monotonic() - t0
        return AnalysisResult(
            kind="question",
            text="\n\n".join(p for p in (verdict, report.footer(g.ok_count(), g.asked, elapsed)) if p),
            background=g,
            asked=g.asked,
            ok=g.ok_count(),
            elapsed=elapsed,
            used_llm=used,
            agents=agents,
            caption=ai_html or "",
        )

    async def _ta(self, found: list[Snapshot], tf: str = ta.DEFAULT_TF) -> dict[str, ta.TA]:
        """Свечи 4ч и 1д и теханализ — только для навыков, которым это нужно (теханализ, тейки)."""
        syms = [s.asset.symbol.upper() for s in found if s.asset and s.asset.symbol and not s.asset.contract]

        async def one(sym: str) -> ta.TA | None:
            try:
                return await ta.analyze_symbol(self.http, sym, tf)
            except Exception:  # noqa: BLE001 — без теханализа разбор всё равно нужен
                log.exception("ta failed for %s", sym)
                return None

        results = await asyncio.gather(*(one(sym) for sym in syms))
        return {sym: t for sym, t in zip(syms, results, strict=True) if t is not None}

    def _use_swarm(self, q: ParsedQuery, kind: str, skills: list[Skill]) -> bool:
        """Рой — только на сложные вопросы (AI_MODE=auto): простой «разбери BTC» делает один аналитик."""
        if self.swarm is None:
            return False
        custom = any(skills_builtin.get(s.name) is None for s in skills)
        reason = self.swarm.reason(q, kind, custom)
        log.info("swarm for %r (%s): %s", q.raw[:60], kind, reason or "нет — хватит одного аналитика")
        return reason is not None

    @staticmethod
    def _caption_head(agents: list[swarm.AgentResult], skills: list[Skill], ai: bool) -> str:
        """Первые строки подписи: итог роя и подключённый навык."""
        head = []
        ok = [a for a in agents if a.ok]
        if ok:
            counts = " · ".join(
                f"{icon} {n}" for sig, icon in swarm.SIGNAL_ICON.items() if (n := sum(1 for a in ok if a.signal == sig))
            )
            head.append(f"🐝 Рой из {len(ok)} {'агента' if len(ok) == 1 else 'агентов'}: {counts}")
        if skills and ai:
            head.append("🧠 Навык: " + esc(", ".join(s.name for s in skills)))
        return "\n".join(head)

    @classmethod
    def _caption(
        cls,
        kind: str,
        found: list[Snapshot],
        g: Snapshot | None,
        ai_html: str | None,
        agents: list[swarm.AgentResult],
        skills: list[Skill],
        skill_blocks: list[str] | None = None,
    ) -> str:
        """Живой текст под карточкой: ответ ИИ, а без него — связный текст по шаблону.

        Без ИИ, но со встроенными навыками: строка с ценой + то, что посчитали навыки.
        """
        head = cls._caption_head(agents, skills, ai=bool(ai_html))
        if ai_html:
            body = ai_html
        elif kind == "overview" and g is not None:
            body = prose.overview(g)
        elif kind == "compare":
            body = prose.compare(found)
        elif kind == "contract" and found:
            body = prose.contract(found[0])
        elif found:
            body = prose.asset(found[0], g)
        else:
            body = ""
        if skill_blocks and not ai_html:
            limit = skills_builtin.CAPTION_ROOM - (prose.visible_len(head) + 2 if head else 0)
            body = skills_builtin.caption(body.split("\n\n", 1)[0], skill_blocks, limit)
        return head + ("\n\n" if head and body else "") + body

    # -- кэш ответа ИИ ------------------------------------------------------------------------------

    def _ai_key(self, q: ParsedQuery, snaps: list[Snapshot], skills: list[Skill], use_swarm: bool) -> str | None:
        """Один и тот же вопрос по тем же монетам, с теми же навыками и цифрами навыков → тот же ответ."""
        if self.ai_ttl <= 0:
            return None
        raw = [
            " ".join(q.raw.lower().split()),
            [(s.asset.symbol, s.asset.contract) for s in snaps if s.asset],
            [(s.name, s.content) for s in skills],
            use_swarm,
            getattr(self.llm, "mode_signature", str(getattr(self.llm, "ref", ""))),
            getattr(self.swarm, "mode", ""),
        ]
        return hashlib.sha256(json.dumps(raw, ensure_ascii=False, default=str).encode()).hexdigest()

    @staticmethod
    def _pack_agent(a: swarm.AgentResult) -> dict:
        return {
            "role": a.role.key,
            "model": a.model.spec if a.model else None,
            "ok": a.ok,
            "signal": a.signal,
            "confidence": a.confidence,
            "headline": a.headline,
            "points": a.points,
            "watch": a.watch,
            "error": a.error,
            "elapsed": a.elapsed,
        }

    @staticmethod
    def _unpack_agents(rows: list[dict]) -> list[swarm.AgentResult]:
        by_key = {r.key: r for r in swarm.ROLES}
        out: list[swarm.AgentResult] = []
        for row in rows:
            role = by_key.get(str(row.get("role", "")))
            if role is None:
                continue
            model_spec = row.get("model")
            out.append(
                swarm.AgentResult(
                    role=role,
                    model=ModelRef.parse(model_spec) if model_spec else None,
                    ok=bool(row.get("ok")),
                    signal=str(row.get("signal", "neutral")),
                    confidence=int(row.get("confidence", 0)),
                    headline=str(row.get("headline", "")),
                    points=list(row.get("points") or []),
                    watch=str(row.get("watch", "")),
                    error=str(row.get("error", "")),
                    elapsed=float(row.get("elapsed", 0.0)),
                )
            )
        return out

    async def _ai_get(self, key: str | None) -> tuple[list[swarm.AgentResult], str | None] | None:
        if key is None:
            return None
        if (hit := self._ai_cache.get(key)) is not None:
            expires, agents, text = hit
            if expires >= time.monotonic():
                return agents, text
            self._ai_cache.pop(key, None)
        if self.cache is not None and self.cache.enabled:
            found, payload = await self.cache.get_json(f"tg:ai:{key}")
            if found and isinstance(payload, dict):
                agents = self._unpack_agents(payload.get("agents") or [])
                text = payload.get("text")
                self._ai_cache[key] = (time.monotonic() + self.ai_ttl, agents, text)
                self._ai_cache.move_to_end(key)
                return agents, text
        return None

    async def _ai_put(
        self, key: str | None, agents: list[swarm.AgentResult], text: str | None, keep: int = 300
    ) -> None:
        if key is None:
            return
        self._ai_cache[key] = (time.monotonic() + self.ai_ttl, agents, text)
        self._ai_cache.move_to_end(key)
        while len(self._ai_cache) > keep:
            self._ai_cache.popitem(last=False)
        if self.cache is not None and self.cache.enabled:
            payload = {"agents": [self._pack_agent(a) for a in agents], "text": text}
            await self.cache.set_json(f"tg:ai:{key}", payload, self.ai_ttl)

    @staticmethod
    async def _replay(text: str, on_text, steps: int = 12, delay: float = 0.08) -> None:
        """Готовый ответ показываем так же, как генерацию, — быстрым «допечатыванием»."""
        words = text.split(" ")
        for i in range(1, steps + 1):
            await on_text(" ".join(words[: max(1, len(words) * i // steps)]))
            await asyncio.sleep(delay)

    async def _verdict(
        self,
        q: ParsedQuery,
        snaps: list[Snapshot],
        g: Snapshot | None,
        skills: list[Skill],
        progress: Progress,
        *,
        live: LiveSink | None = None,
        card: Card | None = None,
        prefix: list[str] | None = None,
        use_swarm: bool = True,
        extra: dict | None = None,
        fresh: bool = False,
    ) -> tuple[str, bool, list[swarm.AgentResult], str | None]:
        """Рой агентов (если включён) → итог главного аналитика → или вывод по правилам.

        Возвращает: блок для подробного отчёта, был ли ИИ, агентов и HTML ответа ИИ (для подписи).
        """
        blocks: list[str] = []
        agents: list[swarm.AgentResult] = []
        key = (
            None if fresh else (self._ai_key(q, snaps, skills, use_swarm) if (self.llm.enabled or use_swarm) else None)
        )
        hit = await self._ai_get(key)
        if hit is not None:
            agents = hit[0]
            log.info("ai cache hit for %r", q.raw[:60])
            await progress.step("⚡", "Такой же вопрос задавали только что — беру свежий ответ ИИ")
        elif use_swarm and self.swarm is not None and self.swarm.enabled:

            async def started(roles: list[swarm.Role]) -> None:
                await progress.step("🐝", "Подключаю агентов: " + ", ".join(r.title.lower() for r in roles))

            async def finished(res: swarm.AgentResult) -> None:
                if res.ok:
                    await progress.step(res.role.icon, f"{res.role.title}: {res.headline}")
                else:
                    await progress.step(res.role.icon, f"{res.role.title}: не ответил ({res.error})")

            try:
                agents = await self.swarm.run(q.raw, snaps, g, on_start=started, on_done=finished)
            except Exception:  # noqa: BLE001
                log.exception("swarm failed")
                agents = []
        if agents:
            blocks.append(swarm.render(agents))
        answered = [a.as_dict() for a in agents if a.ok]

        if self.llm.enabled:
            if answered:
                await progress.step("✍️", f"Свожу выводы {len(answered)} агентов и пишу ответ")
            else:
                await progress.step("✍️", "Анализирую данные и пишу ответ")
            title = "🤖 <b>Итог</b>" if answered else "🤖 <b>Вывод</b>"
            if skills:
                title += f" · навык: {esc(', '.join(s.name for s in skills))}"
            on_text = None
            if live is not None:
                head = self._caption_head(agents, skills, ai=True)
                caption_head = head + "\n\n" if head else ""
                text_prefix = "\n\n".join(p for p in [*(prefix or []), *blocks, title] if p) + "\n"

                async def on_text(acc: str) -> None:
                    # первый кусок от модели: «Думаю…» уступает место ответу
                    if not live.started:
                        await live.begin(card, caption_head, text_prefix)
                    await live.update(to_html(acc))

            if hit is not None and hit[1]:
                text = hit[1]
                if on_text is not None:
                    await self._replay(text, on_text)
            else:
                try:
                    text = await self.llm.verdict(
                        q.raw,
                        {**report.llm_context(snaps, g), **(extra or {})},
                        skills,
                        agents=answered or None,
                        on_text=on_text,
                    )
                except Exception:  # noqa: BLE001
                    log.exception("LLM verdict failed")
                    text = None
                if text:  # неудачный ответ не кэшируем — следующий вопрос попробует снова
                    await self._ai_put(key, agents, text)
            if text:
                ai_html = to_html(text)
                blocks.append(f"{title}\n{ai_html}")
                return "\n\n".join(blocks), True, agents, ai_html
        elif hit is None and agents:  # ИИ-итога нет, но агенты ответили — их тоже не зовём повторно
            await self._ai_put(key, agents, None)
        if snaps:
            await progress.step("✍️", "Пишу ответ")
            bullets = "\n".join(f"• {esc(b)}" for b in report.rule_verdict(snaps, g))
            custom = [s for s in skills if skills_builtin.get(s.name) is None]
            note = "\n<i>Твои навыки применяются в ИИ-выводе — подключи ключ ИИ.</i>" if custom else ""
            blocks.append(f"🧭 <b>Коротко</b>\n{bullets}{note}")
        return "\n\n".join(blocks), bool(answered), agents, None
