"""Свечной график с EMA, объёмами, уровнями поддержки/сопротивления, сетапом и RSI."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime

from PIL import Image, ImageDraw

from bot.formatting import fmt_price
from bot.render.cards import (
    BORDER,
    FAINT,
    GREEN,
    GRID,
    MUTED,
    RED,
    Brand,
    Canvas,
    S,
    pct,
    tone_of,
)

EMA_COLORS = {
    "20": (96, 165, 250),
    "50": (251, 146, 60),
    "200": (192, 132, 252),
}
SUP_COLOR = (52, 211, 153)
RES_COLOR = (248, 113, 113)
ENTRY_COLOR = (96, 165, 250)
RSI_COLOR = (167, 139, 250)
RSI_BAND = (167, 139, 250, 22)
VOL_UP = (74, 222, 128, 110)
VOL_DN = (248, 113, 113, 110)


@dataclass(slots=True)
class LevelLine:
    price: float
    label: str
    kind: str  # sup | res | entry | stop | tp


@dataclass(slots=True)
class CandlesCard:
    symbol: str
    timeframe: str  # 1ч | 4ч | 1д
    times: list[int]  # мс (UTC)
    opens: list[float]
    highs: list[float]
    lows: list[float]
    closes: list[float]
    volumes: list[float]
    price: str = "—"
    change_pct: float | None = None
    ema20: list[float | None] = field(default_factory=list)
    ema50: list[float | None] = field(default_factory=list)
    ema200: list[float | None] = field(default_factory=list)
    rsi: list[float | None] = field(default_factory=list)
    levels: list[LevelLine] = field(default_factory=list)
    setup_label: str = ""  # например, «лонг» / «шорт» при наложении сетапа


def _dashed(
    c: Canvas, x0: float, y0: float, x1: float, y1: float, color, dash: float = 7, gap: float = 5, w: float = 1.2
) -> None:
    """Горизонтальная (или произвольная) пунктирная линия."""
    dx, dy = x1 - x0, y1 - y0
    dist = (dx * dx + dy * dy) ** 0.5
    if dist <= 0:
        return
    ux, uy = dx / dist, dy / dist
    pos = 0.0
    while pos < dist:
        end = min(pos + dash, dist)
        c.d.line(
            c._xy(x0 + ux * pos, y0 + uy * pos, x0 + ux * end, y0 + uy * end), fill=color, width=max(1, int(w * S))
        )
        pos += dash + gap


def _level_color(kind: str) -> tuple[int, int, int]:
    if kind in ("sup", "tp"):
        return SUP_COLOR if kind == "sup" else GREEN
    if kind in ("res", "stop"):
        return RES_COLOR if kind == "res" else RED
    return ENTRY_COLOR


def _axis_tag(c: Canvas, x_left: float, y: float, text: str, fg, bg, max_w: float = 112, size: float = 11.5) -> None:
    h = 18
    tw = min(max_w, c.width(text, size, "SemiBold") + 10)
    c.d.rounded_rectangle(c._xy(x_left, y - h / 2, x_left + tw, y + h / 2), 4 * S, fill=bg)
    c.text(x_left + 5, y, text, c.fit(text, tw - 8, size, "SemiBold", 9), "SemiBold", fg, anchor="lm")


def _fmt_time(ts_ms: int, timeframe: str) -> str:
    if not ts_ms:
        return ""
    dt = datetime.fromtimestamp(ts_ms / 1000, tz=UTC)
    return dt.strftime("%d.%m") if timeframe in ("1д", "1н") else dt.strftime("%d.%m %H:%M")


def _draw_line(
    c: Canvas,
    vals: list[float | None],
    x_at,
    y_at,
    color,
    width: float = 1.8,
) -> None:
    seg: list[tuple[float, float]] = []
    for i, v in enumerate(vals):
        if v is None:
            if len(seg) >= 2:
                c.d.line(seg, fill=color, width=max(1, int(width * S)), joint="curve")
            seg = []
            continue
        seg.append((x_at(i) * S, y_at(v) * S))
    if len(seg) >= 2:
        c.d.line(seg, fill=color, width=max(1, int(width * S)), joint="curve")


def render_candles(card: CandlesCard, brand: Brand) -> bytes:
    c = Canvas()

    # -- шапка ---------------------------------------------------------------------------------
    c.asterisk(52, 46, r=10)
    title = f"{card.symbol} · {card.timeframe}"
    c.text(72, 46, title, 26, "SemiBold", anchor="lm")
    tx = 72 + c.width(title, 26, "SemiBold") + 18
    c.text(tx, 46, card.price, 26, "Bold", anchor="lm")
    tx += c.width(card.price, 26, "Bold") + 14
    if card.change_pct is not None:
        ch = pct(card.change_pct, 1)
        tx += c.pill(tx + c.width(ch, 14, "SemiBold") + 20, 46, ch, tone_of(card.change_pct), 14) + 14
    if card.setup_label:
        tone = "positive" if "лонг" in card.setup_label.lower() else "negative"
        c.pill(tx + c.width(card.setup_label, 13, "SemiBold") + 20, 46, card.setup_label, tone, 13)

    # Легенда EMA справа (над основным графиком)
    lx = 1240
    if brand.now:
        stamp = brand.now.strftime("%d.%m.%Y · %H:%M")
        c.text(lx, 46, stamp, 16, "Regular", MUTED, anchor="rm")
        lx -= c.width(stamp, 16) + 22
    for label, col, arr in (
        ("EMA 200", EMA_COLORS["200"], card.ema200),
        ("EMA 50", EMA_COLORS["50"], card.ema50),
        ("EMA 20", EMA_COLORS["20"], card.ema20),
    ):
        if any(v is not None for v in arr):
            tw = c.width(label, 13, "SemiBold")
            c.text(lx, 46, label, 13, "SemiBold", MUTED, anchor="rm")
            c.d.line(c._xy(lx - tw - 18, 46, lx - tw - 6, 46), fill=col, width=int(2.4 * S))
            lx -= tw + 30

    # -- главная панель ------------------------------------------------------------------------
    c.panel(40, 86, 1200, 594)
    n = min(len(card.opens), len(card.highs), len(card.lows), len(card.closes))
    if n < 2:
        c.text(640, 380, "Недостаточно свечей для графика", 20, "Regular", FAINT, anchor="mm")
        return c.png()

    opens = card.opens[-n:]
    highs = card.highs[-n:]
    lows = card.lows[-n:]
    closes = card.closes[-n:]
    volumes = card.volumes[-n:] if len(card.volumes) >= n else [0.0] * n
    times = card.times[-n:] if len(card.times) >= n else [0] * n
    e20 = card.ema20[-n:] if len(card.ema20) >= n else [None] * n
    e50 = card.ema50[-n:] if len(card.ema50) >= n else [None] * n
    e200 = card.ema200[-n:] if len(card.ema200) >= n else [None] * n
    rsi_vals = card.rsi[-n:] if len(card.rsi) >= n else [None] * n

    px, pw = 64.0, 1036.0
    axis_x = px + pw + 8
    y_price, h_price = 108.0, 320.0
    y_vol, h_vol = 460.0, 68.0
    y_rsi, h_rsi = 560.0, 84.0

    slot = pw / n
    body_w = max(2.0, min(10.0, slot * 0.62))

    def x_at(i: int) -> float:
        return px + (i + 0.5) * slot

    # Диапазон цены: свечи + нарисованные уровни + близкие значения EMA
    c_lo, c_hi = min(lows), max(highs)
    c_span = (c_hi - c_lo) or abs(c_hi) * 0.01 or 1.0
    p_lo, p_hi = c_lo, c_hi
    for lv in card.levels:
        p_lo, p_hi = min(p_lo, lv.price), max(p_hi, lv.price)
    for arr in (e20, e50, e200):
        for v in arr:
            if v is not None and c_lo - c_span * 0.35 <= v <= c_hi + c_span * 0.35:
                p_lo, p_hi = min(p_lo, v), max(p_hi, v)
    pad = ((p_hi - p_lo) or abs(p_hi) * 0.01 or 1.0) * 0.07
    p_lo -= pad
    p_hi += pad
    p_span = p_hi - p_lo

    def y_price_at(v: float) -> float:
        return y_price + h_price - (v - p_lo) / p_span * h_price

    # Сетка цены и разделители секций
    grid_ys = [y_price + h_price * k / 4 for k in range(5)]
    for gy in grid_ys:
        c.d.line(c._xy(px, gy, px + pw, gy), fill=GRID, width=S)
    c.d.line(c._xy(px, y_vol - 22, px + pw, y_vol - 22), fill=BORDER, width=S)
    c.d.line(c._xy(px, y_rsi - 22, px + pw, y_rsi - 22), fill=BORDER, width=S)

    # Вертикальные линии сетки времени
    step = max(1, n // 5)
    time_idx = list(range(0, n, step))
    if time_idx[-1] != n - 1 and n - 1 - time_idx[-1] >= step // 2:
        time_idx.append(n - 1)
    for i in time_idx:
        gx = x_at(i)
        c.d.line(c._xy(gx, y_price, gx, y_rsi + h_rsi), fill=(24, 30, 42), width=S)
        lbl = _fmt_time(times[i], card.timeframe)
        if lbl:
            anchor = "lm" if i == 0 else "rm" if i == n - 1 else "mm"
            c.text(gx, 661, lbl, 12, "Regular", FAINT, anchor=anchor)

    # Горизонтальные линии уровней (поддержки, сопротивления, сетап)
    drawn_tags: list[float] = []
    for lv in card.levels:
        ly = y_price_at(lv.price)
        if not (y_price <= ly <= y_price + h_price):
            continue
        col = _level_color(lv.kind)
        solid = lv.kind in ("entry", "stop", "tp")
        if solid:
            _dashed(c, px, ly, px + pw, ly, col, dash=9, gap=4, w=1.4)
        else:
            _dashed(c, px, ly, px + pw, ly, col, dash=5, gap=5, w=1.1)

    # EMA под/рядом со свечами
    _draw_line(c, e200, x_at, y_price_at, EMA_COLORS["200"], 1.5)
    _draw_line(c, e50, x_at, y_price_at, EMA_COLORS["50"], 1.6)
    _draw_line(c, e20, x_at, y_price_at, EMA_COLORS["20"], 1.8)

    # Японские свечи и объёмы
    max_vol = max(volumes) if volumes else 0.0
    vol_layer = Image.new("RGBA", c.img.size, (0, 0, 0, 0))
    vd = ImageDraw.Draw(vol_layer)
    for i in range(n):
        up = closes[i] >= opens[i]
        col = GREEN if up else RED
        cx = x_at(i)
        y_hi, y_lo = y_price_at(highs[i]), y_price_at(lows[i])
        y_op, y_cl = y_price_at(opens[i]), y_price_at(closes[i])
        c.d.line(c._xy(cx, y_hi, cx, y_lo), fill=col, width=max(1, int(1.4 * S)))
        top, bot = min(y_op, y_cl), max(y_op, y_cl)
        if bot - top < 1.5:
            top -= 0.75
            bot += 0.75
        c.d.rectangle(c._xy(cx - body_w / 2, top, cx + body_w / 2, bot), fill=col)

        if max_vol > 0 and volumes[i] > 0:
            vh = max(1.5, volumes[i] / max_vol * (h_vol - 4))
            vd.rectangle(
                c._xy(cx - body_w / 2, y_vol + h_vol - vh, cx + body_w / 2, y_vol + h_vol),
                fill=VOL_UP if up else VOL_DN,
            )
    c.img.alpha_composite(vol_layer)
    c.text(px, y_vol - 11, "ОБЪЁМ", 11.5, "SemiBold", MUTED, anchor="lm")

    # Линия текущей цены
    last_close = closes[-1]
    last_col = GREEN if last_close >= opens[-1] else RED
    last_y = y_price_at(last_close)
    _dashed(c, px, last_y, px + pw, last_y, last_col, dash=3, gap=3, w=1.0)

    # Правая шкала цены: сначала текущая цена, затем сетап и S/R, потом сетка (без наложений)
    def slot_free(y: float, gap: float = 19.0) -> bool:
        return all(abs(y - used) >= gap for used in drawn_tags)

    _axis_tag(c, axis_x, last_y, fmt_price(last_close), (11, 14, 20), last_col, max_w=122)
    drawn_tags.append(last_y)

    # Приоритет подписей: сетап раньше обычных S/R
    ordered = sorted(card.levels, key=lambda lv: 0 if lv.kind in ("entry", "stop", "tp") else 1)
    for lv in ordered:
        ly = y_price_at(lv.price)
        if not (y_price <= ly <= y_price + h_price) or not slot_free(ly, 19.5):
            continue
        col = _level_color(lv.kind)
        bg = (16, 46, 31) if lv.kind in ("sup", "tp") else (52, 21, 24) if lv.kind in ("res", "stop") else (22, 39, 64)
        txt = f"{lv.label} {fmt_price(lv.price)}" if lv.label else fmt_price(lv.price)
        _axis_tag(c, axis_x, ly, txt, col, bg, max_w=122, size=10.5)
        drawn_tags.append(ly)

    for k, gy in enumerate(grid_ys):
        if not slot_free(gy, 18.0):
            continue
        val = p_hi - p_span * k / 4
        c.text(axis_x + 4, gy, fmt_price(val), 11.5, "Regular", FAINT, anchor="lm")

    # -- панель RSI (14) -----------------------------------------------------------------------
    def y_rsi_at(v: float) -> float:
        vv = max(0.0, min(100.0, v))
        return y_rsi + h_rsi - vv / 100.0 * h_rsi

    rsi_layer = Image.new("RGBA", c.img.size, (0, 0, 0, 0))
    rd = ImageDraw.Draw(rsi_layer)
    rd.rectangle(c._xy(px, y_rsi_at(70), px + pw, y_rsi_at(30)), fill=RSI_BAND)
    c.img.alpha_composite(rsi_layer)
    _dashed(c, px, y_rsi_at(70), px + pw, y_rsi_at(70), (148, 163, 184), dash=4, gap=4, w=1.0)
    _dashed(c, px, y_rsi_at(50), px + pw, y_rsi_at(50), GRID, dash=3, gap=4, w=1.0)
    _dashed(c, px, y_rsi_at(30), px + pw, y_rsi_at(30), (148, 163, 184), dash=4, gap=4, w=1.0)
    c.text(axis_x + 4, y_rsi_at(70), "70", 11, "Regular", FAINT, anchor="lm")
    c.text(axis_x + 4, y_rsi_at(30), "30", 11, "Regular", FAINT, anchor="lm")

    last_rsi = next((v for v in reversed(rsi_vals) if v is not None), None)
    rsi_title = "RSI 14"
    c.text(px, y_rsi - 10, rsi_title, 11.5, "SemiBold", MUTED, anchor="lm")
    if last_rsi is not None:
        r_col = RED if last_rsi >= 70 else GREEN if last_rsi <= 30 else RSI_COLOR
        c.text(px + 54, y_rsi - 10, f"{last_rsi:.1f}", 11.5, "Bold", r_col, anchor="lm")
        _draw_line(c, rsi_vals, x_at, y_rsi_at, RSI_COLOR, 1.9)
        last_i = max(i for i, v in enumerate(rsi_vals) if v is not None)
        lx_r, ly_r = x_at(last_i), y_rsi_at(last_rsi)
        c.d.ellipse(c._xy(lx_r - 3.5, ly_r - 3.5, lx_r + 3.5, ly_r + 3.5), fill=r_col)
    else:
        c.text(px + pw / 2, y_rsi + h_rsi / 2, "Мало истории для RSI", 12, "Regular", FAINT, anchor="mm")

    if brand.username:
        c.text(1224, 661, f"@{brand.username}", 11.5, "Regular", FAINT, anchor="rm")
    elif brand.name:
        c.text(1224, 661, brand.name, 11.5, "Regular", FAINT, anchor="rm")
    return c.png()
