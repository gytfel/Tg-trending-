"""Форматирование чисел и текста для Telegram (HTML parse mode)."""

from __future__ import annotations

import html
import math
import re
from datetime import UTC, datetime
from urllib.parse import urlsplit

NBSP = " "  # узкий неразрывный пробел для разрядов


def esc(text: object) -> str:
    return html.escape(str(text), quote=False)


def esc_attr(text: object) -> str:
    return html.escape(str(text), quote=True)


def safe_url(url: str | None) -> str | None:
    """Пропускает только http/https-ссылки (отсекает javascript:, tg:, file: и мусор)."""
    if not url:
        return None
    raw = str(url).strip()
    if not raw or any(ch in raw for ch in ("\r", "\n", "\x00")):
        return None
    try:
        parts = urlsplit(raw)
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        return None
    return raw


def _group(n: float, decimals: int) -> str:
    return f"{n:,.{decimals}f}".replace(",", NBSP)


def fmt_price(x: float | None, prefix: str = "$") -> str:
    """$104 230 · $2.35 · $0.0001234"""
    if x is None:
        return "—"
    ax = abs(x)
    if ax >= 1000:
        body = _group(x, 0)
    elif ax >= 1:
        body = f"{x:.2f}"
    elif ax == 0:
        body = "0"
    else:
        digits = max(2, -int(math.floor(math.log10(ax))) + 3)  # 4 значащих
        body = f"{x:.{min(digits, 12)}f}".rstrip("0").rstrip(".")
    return f"{prefix}{body}"


def fmt_big(x: float | None, prefix: str = "$") -> str:
    """$2.07T · $48.2B · $312.4M · $12.3K"""
    if x is None:
        return "—"
    sign = "-" if x < 0 else ""
    ax = abs(x)
    for div, suf in ((1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "K")):
        if ax >= div:
            return f"{sign}{prefix}{ax / div:.2f}{suf}" if ax / div < 10 else f"{sign}{prefix}{ax / div:.1f}{suf}"
    return f"{sign}{prefix}{ax:.0f}"


def fmt_pct(x: float | None, signed: bool = True, digits: int = 2) -> str:
    if x is None:
        return "—"
    s = f"{x:+.{digits}f}%" if signed else f"{x:.{digits}f}%"
    return s.replace("-", "−")


def arrow(x: float | None) -> str:
    if x is None:
        return ""
    return "▲" if x >= 0 else "▼"


def fmt_change(x: float | None) -> str:
    if x is None:
        return ""
    return f"{arrow(x)} {fmt_pct(x)}"


def fmt_num(x: float | int | str | None) -> str:
    if x is None:
        return "—"
    if isinstance(x, str):  # строка из API — экранируем, иначе «<» или «&» сломают HTML отчёта
        return esc(x)
    if isinstance(x, int) or float(x).is_integer():
        return _group(float(x), 0)
    return f"{x:.2f}"


def progress_bar(pct: int, width: int = 10) -> str:
    pct = max(0, min(100, pct))
    filled = round(pct / 100 * width)
    return "▰" * filled + "▱" * (width - filled)


def plural(n: int, one: str, few: str, many: str) -> str:
    n = abs(n) % 100
    if 11 <= n <= 19:
        return many
    n %= 10
    if n == 1:
        return one
    if 2 <= n <= 4:
        return few
    return many


def ago(dt: datetime | None) -> str:
    if dt is None:
        return ""
    sec = (datetime.now(UTC) - dt).total_seconds()
    if sec < 3600:
        return f"{max(1, int(sec // 60))} мин"
    if sec < 86400:
        return f"{int(sec // 3600)} ч"
    return f"{int(sec // 86400)} д"


def short_addr(addr: str) -> str:
    return f"{addr[:6]}…{addr[-4:]}" if len(addr) > 12 else addr


def split_message(text: str, limit: int = 4000) -> list[str]:
    """Режет длинный текст по пустым строкам (там, где HTML-теги закрыты)."""
    if len(text) <= limit:
        return [text]
    parts: list[str] = []
    buf = ""
    for block in text.split("\n\n"):
        candidate = f"{buf}\n\n{block}" if buf else block
        if len(candidate) <= limit:
            buf = candidate
            continue
        if buf:
            parts.append(buf)
        while len(block) > limit:  # блок сам по себе слишком длинный — режем по строкам
            cut = block.rfind("\n", 0, limit)
            cut = cut if cut > 0 else limit
            parts.append(block[:cut])
            block = block[cut:].lstrip("\n")
        buf = block
    if buf:
        parts.append(buf)
    return parts


_HTML_TOKEN = re.compile(r"<[^>]+>|&#?[A-Za-z0-9]+;|[^<&]+|[<&]")
_TAG_NAME = re.compile(r"</?\s*([a-zA-Z][\w-]*)")


def html_prefix(text: str, visible: int) -> str:
    """Начало Telegram-HTML длиной ~visible видимых символов — с закрытыми тегами.

    Режем по границе слова, сущности (&amp;) не рвём, незакрытые <b>/<i>/<a>/<blockquote>
    закрываем — иначе Telegram отклонит недописанный кусок при «печати» ответа.
    """
    out: list[str] = []
    stack: list[str] = []
    count = 0
    for tok in _HTML_TOKEN.findall(text):
        if tok.startswith("<") and len(tok) > 1:
            m = _TAG_NAME.match(tok)
            name = m.group(1).lower() if m else ""
            if not tok.startswith("</") and count >= visible:
                break  # лимит набран — новый тег не открываем
            if tok.startswith("</"):
                if name in stack:
                    while stack and stack.pop() != name:
                        pass
            elif not tok.endswith("/>"):
                stack.append(name)
            out.append(tok)
            continue
        if tok.startswith("&") and len(tok) > 1:
            if count >= visible:
                break
            out.append(tok)
            count += 1
            continue
        room = visible - count
        if room <= 0:
            break
        if len(tok) <= room:
            out.append(tok)
            count += len(tok)
            continue
        piece = tok[:room]
        cut = piece.rfind(" ")
        out.append(piece[:cut] if cut > room // 2 else piece)  # стараемся не рвать слово
        count = visible
        break
    return "".join(out).rstrip() + "".join(f"</{name}>" for name in reversed(stack))
