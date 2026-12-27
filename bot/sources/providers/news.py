"""Новости: RSS крупных крипто-СМИ (EN/RU), Google News, агрегаторы новостей.

Каждая RSS-лента — отдельный источник. Лента кешируется на 1 минуту и
фильтруется по упоминанию монеты (имя или тикер) в заголовке.
"""

from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import quote_plus, urlsplit

from bot.sources.base import Asset, Category, Ctx, Metric, NewsItem, NoData, Scope, num
from bot.sources.http import Http, HttpError
from bot.sources.registry import planned, source

ATOM = "{http://www.w3.org/2005/Atom}"
DC_DATE = "{http://purl.org/dc/elements/1.1/}date"
MAX_AGE = timedelta(days=7)  # сколько максимум держим заголовки из лент (для запросов «за 3 дня» / «за неделю»)
DEFAULT_NEWS_AGE = timedelta(hours=3)  # в обычном разборе — только свежие новости, без старых хвостов
_WORD_NUM = {"пару": 2, "два": 2, "две": 2, "три": 3, "четыре": 4, "пять": 5, "шесть": 6, "семь": 7}
_WIN_MIN = re.compile(r"(?i)(?:за\s+(?:последн\w+\s+)?)(\d{1,4})\s*мин\w*")
_WIN_HOUR = re.compile(r"(?i)(?:за\s+(?:последн\w+\s+)?)(\d{1,3})\s*(?:ч|час\w*|h)\b")
_WIN_DAY = re.compile(
    r"(?i)(?:за\s+(?:последн\w+\s+)?)(\d{1,2}|пару|два|две|три|четыре|пять|шесть|семь)\s*(?:д|дн\w*|day\w*)\b"
)
_WIN_WEEK = re.compile(r"(?i)\b(?:за\s+(?:последн\w+\s+)?недел\w*|last\s+week|7d)\b")
_WIN_DAY1 = re.compile(r"(?i)\b(?:за\s+(?:последн\w+\s+)?(?:сутки|день)|сегодня|today|24h)\b")
_WIN_HOUR1 = re.compile(r"(?i)\b(?:за\s+(?:последн\w+\s+)?час|last\s+hour|1h)\b")


def news_window(text: str) -> timedelta:
    """Какой горизонт новостей просил пользователь (по умолчанию — только последние 3 часа)."""
    if m := _WIN_MIN.search(text):
        return timedelta(minutes=max(5, min(int(m.group(1)), 1440)))
    if m := _WIN_HOUR.search(text):
        return timedelta(hours=max(1, min(int(m.group(1)), 168)))
    if m := _WIN_DAY.search(text):
        raw = m.group(1).lower()
        days = int(raw) if raw.isdigit() else _WORD_NUM.get(raw, 3)
        return timedelta(days=max(1, min(days, 7)))
    if _WIN_WEEK.search(text):
        return timedelta(days=7)
    if _WIN_DAY1.search(text):
        return timedelta(hours=24)
    if _WIN_HOUR1.search(text):
        return timedelta(hours=1)
    return DEFAULT_NEWS_AGE


_DOCTYPE = re.compile(r"<!DOCTYPE[^\[>]*(\[.*?\])?\s*>", re.I | re.S)
_TAGS = re.compile(r"<[^>]+>")


def parse_date(raw: str | None) -> datetime | None:
    if not raw:
        return None
    raw = raw.strip()
    dt: datetime | None = None
    try:
        dt = parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError):
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt is not None and dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def clean(text: str | None) -> str:
    return " ".join(html.unescape(_TAGS.sub(" ", text or "")).split())


def parse_feed(xml_text: str, source_name: str) -> list[NewsItem]:
    """RSS 2.0 и Atom. DOCTYPE/ENTITY вырезаем; если после очистки они остались (обход regex) — отклоняем."""
    cleaned = _DOCTYPE.sub("", xml_text)
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", cleaned, re.I):
        raise ValueError("unsafe XML DTD/ENTITY")
    root = ET.fromstring(cleaned.strip())
    out: list[NewsItem] = []
    for item in root.iter("item"):
        title = clean(item.findtext("title"))
        link = (item.findtext("link") or "").strip()
        if title and link:
            pub = parse_date(item.findtext("pubDate") or item.findtext(DC_DATE))
            out.append(NewsItem(title=title, url=link, published=pub, source=source_name))
    for entry in root.iter(f"{ATOM}entry"):
        title = clean(entry.findtext(f"{ATOM}title"))
        link_el = entry.find(f"{ATOM}link[@rel='alternate']")
        if link_el is None:
            link_el = entry.find(f"{ATOM}link")
        link = link_el.get("href", "") if link_el is not None else ""
        if title and link:
            pub = parse_date(entry.findtext(f"{ATOM}published") or entry.findtext(f"{ATOM}updated"))
            out.append(NewsItem(title=title, url=link, published=pub, source=source_name))
    return out


def mention_re(asset: Asset) -> re.Pattern[str] | None:
    parts: list[str] = []
    if asset.name and len(asset.name) >= 3:
        parts.append(rf"(?i:\b{re.escape(asset.name)}\b)")
    if asset.symbol and len(asset.symbol) >= 2:
        parts.append(rf"(?<![A-Za-z0-9])\$?{re.escape(asset.symbol.upper())}(?![A-Za-z0-9])")
    return re.compile("|".join(parts)) if parts else None


def relevant(items: list[NewsItem], asset: Asset | None, limit: int = 5) -> list[NewsItem]:
    now = datetime.now(UTC)
    fresh = [n for n in items if n.published is None or now - n.published <= MAX_AGE]
    if asset is not None:
        pat = mention_re(asset)
        if pat is None:
            return []
        fresh = [n for n in fresh if pat.search(n.title)]
    epoch = datetime.min.replace(tzinfo=UTC)
    fresh.sort(key=lambda n: n.published or epoch, reverse=True)
    return fresh[:limit]


FEEDS: list[tuple[str, str, str, str]] = [
    # (id, название, URL ленты, сайт)
    ("coindesk", "CoinDesk", "https://www.coindesk.com/arc/outboundfeeds/rss/", "https://www.coindesk.com"),
    ("cointelegraph", "Cointelegraph", "https://cointelegraph.com/rss", "https://cointelegraph.com"),
    ("decrypt", "Decrypt", "https://decrypt.co/feed", "https://decrypt.co"),
    ("theblock", "The Block", "https://www.theblock.co/rss.xml", "https://www.theblock.co"),
    ("bitcoinmagazine", "Bitcoin Magazine", "https://bitcoinmagazine.com/.rss/full/", "https://bitcoinmagazine.com"),
    ("cryptoslate", "CryptoSlate", "https://cryptoslate.com/feed/", "https://cryptoslate.com"),
    ("cryptopotato", "CryptoPotato", "https://cryptopotato.com/feed/", "https://cryptopotato.com"),
    ("utoday", "U.Today", "https://u.today/rss", "https://u.today"),
    ("newsbtc", "NewsBTC", "https://www.newsbtc.com/feed/", "https://www.newsbtc.com"),
    ("bitcoinist", "Bitcoinist", "https://bitcoinist.com/feed/", "https://bitcoinist.com"),
    ("blockworks", "Blockworks", "https://blockworks.co/feed", "https://blockworks.co"),
    ("thedefiant", "The Defiant", "https://thedefiant.io/api/feed", "https://thedefiant.io"),
    ("beincrypto", "BeInCrypto", "https://beincrypto.com/feed/", "https://beincrypto.com"),
    ("cryptobriefing", "Crypto Briefing", "https://cryptobriefing.com/feed/", "https://cryptobriefing.com"),
    ("ambcrypto", "AMBCrypto", "https://ambcrypto.com/feed/", "https://ambcrypto.com"),
    ("dailyhodl", "The Daily Hodl", "https://dailyhodl.com/feed/", "https://dailyhodl.com"),
    ("coingape", "CoinGape", "https://coingape.com/feed/", "https://coingape.com"),
    ("cryptonews", "Cryptonews", "https://cryptonews.com/news/feed/", "https://cryptonews.com"),
    ("bitcoincom", "Bitcoin.com News", "https://news.bitcoin.com/feed/", "https://news.bitcoin.com"),
    ("coinjournal", "CoinJournal", "https://coinjournal.net/feed/", "https://coinjournal.net"),
    ("zycrypto", "ZyCrypto", "https://zycrypto.com/feed/", "https://zycrypto.com"),
    ("cryptonewsnet", "crypto.news", "https://crypto.news/feed/", "https://crypto.news"),
    ("coinpedia", "Coinpedia", "https://coinpedia.org/feed/", "https://coinpedia.org"),
    ("cryptodaily", "Crypto Daily", "https://cryptodaily.co.uk/feed", "https://cryptodaily.co.uk"),
    ("watcherguru", "Watcher.Guru", "https://watcher.guru/news/feed", "https://watcher.guru"),
    ("thecryptobasic", "The Crypto Basic", "https://thecryptobasic.com/feed/", "https://thecryptobasic.com"),
    ("finbold", "Finbold", "https://finbold.com/feed/", "https://finbold.com"),
    ("forklog", "ForkLog (RU)", "https://forklog.com/feed", "https://forklog.com"),
    ("incrypted", "Incrypted (RU)", "https://incrypted.com/feed/", "https://incrypted.com"),
    ("bitsmedia", "Bits.media (RU)", "https://bits.media/rss2/", "https://bits.media"),
    # --- добавлены позже: расследования, Азия, официальные блоги, ещё русские издания
    ("dlnews", "DL News", "https://www.dlnews.com/arc/outboundfeeds/rss/", "https://www.dlnews.com"),
    ("protos", "Protos", "https://protos.com/feed/", "https://protos.com"),
    ("unchained", "Unchained", "https://unchainedcrypto.com/feed/", "https://unchainedcrypto.com"),
    ("wublockchain", "Wu Blockchain", "https://wublock.substack.com/feed", "https://wublock.substack.com"),
    ("ccn", "CCN", "https://www.ccn.com/feed/", "https://www.ccn.com"),
    ("cryptopolitan", "Cryptopolitan", "https://www.cryptopolitan.com/feed/", "https://www.cryptopolitan.com"),
    ("coinspeaker", "Coinspeaker", "https://www.coinspeaker.com/feed/", "https://www.coinspeaker.com"),
    ("coincentral", "CoinCentral", "https://coincentral.com/feed/", "https://coincentral.com"),
    ("cryptotimes", "The Crypto Times", "https://www.cryptotimes.io/feed/", "https://www.cryptotimes.io"),
    (
        "thecoinrepublic",
        "The Coin Republic",
        "https://www.thecoinrepublic.com/feed/",
        "https://www.thecoinrepublic.com",
    ),
    ("blockonomi", "Blockonomi", "https://blockonomi.com/feed/", "https://blockonomi.com"),
    ("cryptoninjas", "CryptoNinjas", "https://www.cryptoninjas.net/feed/", "https://www.cryptoninjas.net"),
    ("cryptoeconomy", "Crypto Economy", "https://crypto-economy.com/feed/", "https://crypto-economy.com"),
    ("ethereum_blog", "Ethereum Foundation Blog", "https://blog.ethereum.org/feed.xml", "https://blog.ethereum.org"),
    ("kraken_blog", "Kraken Blog", "https://blog.kraken.com/feed", "https://blog.kraken.com"),
    ("chainalysis", "Chainalysis Blog", "https://www.chainalysis.com/feed/", "https://www.chainalysis.com"),
    ("beincrypto_ru", "BeInCrypto (RU)", "https://ru.beincrypto.com/feed/", "https://ru.beincrypto.com"),
    ("bitnovosti", "Bitnovosti (RU)", "https://bitnovosti.io/feed/", "https://bitnovosti.io"),
    ("coinspot", "Coinspot (RU)", "https://coinspot.io/feed/", "https://coinspot.io"),
    ("hashtelegraph", "Hash Telegraph (RU)", "https://hashtelegraph.com/feed/", "https://hashtelegraph.com"),
]


# RSS просим как RSS: часть сайтов отвечает 403 на «Accept: application/json»
FEED_HEADERS = {"Accept": "application/rss+xml, application/atom+xml, application/xml;q=0.9, text/xml;q=0.8, */*;q=0.5"}
# сайт закрыт для ботов (Cloudflare и т. п.), временно недоступен или лента переехала
BLOCKED = {401, 403, 404, 410, 429, 503}
_FEED_ROOT = re.compile(r"<(?:rss|feed|rdf:RDF)\b", re.I)
_PUBLISHER = re.compile(r"\s+[-–—|]\s+[^-–—|]{2,40}$")


async def site_news(ctx: Ctx, homepage: str, name: str) -> list[NewsItem]:
    """Свежие заголовки сайта через Google News (site:…) — если сам сайт не пускает ботов."""
    host = (urlsplit(homepage).hostname or "").removeprefix("www.")
    url = f"https://news.google.com/rss/search?q={quote_plus(f'site:{host}')}+when:3d&hl=en-US&gl=US&ceid=US:en"
    items = parse_feed(await ctx.http.get_text(url, headers=FEED_HEADERS, ttl=120), name)
    for n in items:  # «Заголовок - Bitcoin Magazine» → «Заголовок»
        n.title = _PUBLISHER.sub("", n.title)
    return items


async def feed_items(http: Http, name: str, url: str, homepage: str, ttl: float = 60) -> list[NewsItem]:
    """Вся лента издания (для разбора берём 5 релевантных, для слежки за новостями — всё)."""
    try:
        text = await http.get_text(url, headers=FEED_HEADERS, ttl=ttl)
        if _FEED_ROOT.search(text[:2000]):
            return parse_feed(text, name)
        # вместо ленты отдали HTML-страницу (заглушка, капча) — тоже идём в Google News
    except HttpError as e:
        if e.status not in BLOCKED:
            raise
    except ET.ParseError:
        pass
    return await site_news(Ctx(http=http, asset=None), homepage, name)


GOOGLE_LANG = {"en": "hl=en-US&gl=US&ceid=US:en", "ru": "hl=ru&gl=RU&ceid=RU:ru"}


async def google_coin_news(http: Http, query: str, ttl: float = 60, *, lang: str = "en") -> list[NewsItem]:
    """Google News по запросу за сутки; издание берём из хвоста заголовка «… - CoinDesk»."""
    url = f"https://news.google.com/rss/search?q={quote_plus(query)}+when:1d&{GOOGLE_LANG[lang]}"
    items = parse_feed(await http.get_text(url, headers=FEED_HEADERS, ttl=ttl), "Google News")
    for n in items:
        head, sep, publisher = n.title.rpartition(" - ")
        if sep and 2 <= len(publisher) <= 40:
            n.title, n.source = head.strip(), publisher.strip()
    return items


def _make_rss_source(sid: str, name: str, url: str, homepage: str) -> None:
    @source(
        sid,
        name,
        category=Category.NEWS,
        scope=Scope.ANY,
        homepage=homepage,
        note="если лента закрыта или переехала — заголовки через Google News",
    )
    async def _rss(ctx: Ctx):
        return relevant(await feed_items(ctx.http, name, url, homepage), ctx.asset)


for _feed in FEEDS:
    _make_rss_source(*_feed)


def _google_query(asset: Asset | None, suffix: str) -> str:
    if asset is None:
        return f"crypto market {suffix}".strip()
    base = asset.name or asset.symbol or ""
    return f"{base} {suffix}".strip()


@source("google_news", "Google News (EN)", category=Category.NEWS, scope=Scope.ANY, homepage="https://news.google.com")
async def google_news(ctx: Ctx):
    q = _google_query(ctx.asset, "crypto")
    url = f"https://news.google.com/rss/search?q={quote_plus(q)}+when:3d&hl=en-US&gl=US&ceid=US:en"
    items = parse_feed(await ctx.http.get_text(url, ttl=60), "Google News")
    return relevant(items, None)


@source(
    "google_news_ru",
    "Google Новости (RU)",
    category=Category.NEWS,
    scope=Scope.ANY,
    homepage="https://news.google.com/?hl=ru",
)
async def google_news_ru(ctx: Ctx):
    q = _google_query(ctx.asset, "криптовалюта")
    url = f"https://news.google.com/rss/search?q={quote_plus(q)}+when:3d&hl=ru&gl=RU&ceid=RU:ru"
    items = parse_feed(await ctx.http.get_text(url, ttl=60), "Google Новости")
    return relevant(items, None)


@source(
    "cryptocompare_news",
    "CryptoCompare News",
    category=Category.NEWS,
    scope=Scope.ANY,
    homepage="https://www.cryptocompare.com/news/",
    key="CRYPTOCOMPARE_API_KEY",  # бесплатный API закрыт 21.05.2026 — без подписки отвечает 401
    note="платная подписка CoinDesk Data",
)
async def cryptocompare_news(ctx: Ctx):
    params = {"lang": "EN"}
    if ctx.asset and ctx.asset.symbol:
        params["categories"] = ctx.asset.symbol.upper()
    d = await ctx.http.get_json(
        "https://min-api.cryptocompare.com/data/v2/news/",
        params,
        headers={"authorization": f"Apikey {ctx.key}"},
        ttl=600,
    )
    rows = d.get("Data")
    if not isinstance(rows, list):
        raise NoData("нет новостей")
    items = [
        NewsItem(
            title=clean(r.get("title")),
            url=r.get("url", ""),
            published=datetime.fromtimestamp(r["published_on"], UTC) if r.get("published_on") else None,
            source=(r.get("source_info") or {}).get("name") or r.get("source", ""),
        )
        for r in rows
    ]
    return relevant(items, ctx.asset)


@source(
    "newsapi", "NewsAPI", category=Category.NEWS, scope=Scope.ANY, homepage="https://newsapi.org", key="NEWSAPI_KEY"
)
async def newsapi(ctx: Ctx):
    q = _google_query(ctx.asset, "crypto")
    d = await ctx.http.get_json(
        "https://newsapi.org/v2/everything",
        {"q": q, "sortBy": "publishedAt", "pageSize": 10, "language": "en"},
        headers={"X-Api-Key": ctx.key or ""},
        ttl=900,
    )
    items = [
        NewsItem(
            title=clean(a.get("title")),
            url=a.get("url", ""),
            published=parse_date(a.get("publishedAt")),
            source=(a.get("source") or {}).get("name", ""),
        )
        for a in d.get("articles") or []
    ]
    return relevant(items, None)


@source(
    "cryptopanic",
    "CryptoPanic",
    category=Category.NEWS,
    scope=Scope.ANY,
    homepage="https://cryptopanic.com",
    key="CRYPTOPANIC_API_KEY",
)
async def cryptopanic(ctx: Ctx):
    params = {"auth_token": ctx.key, "public": True}
    if ctx.asset and ctx.asset.symbol:
        params["currencies"] = ctx.asset.symbol.upper()
    d = await ctx.http.get_json("https://cryptopanic.com/api/developer/v2/posts/", params, ttl=600)
    items = [
        NewsItem(
            title=clean(r.get("title")),
            url=r.get("url") or r.get("original_url") or f"https://cryptopanic.com/news/{r.get('id')}/",
            published=parse_date(r.get("published_at")),
            source=(r.get("source") or {}).get("title", "CryptoPanic"),
        )
        for r in d.get("results") or []
    ]
    return relevant(items, None)


@source(
    "newsdata",
    "NewsData.io",
    category=Category.NEWS,
    scope=Scope.ANY,
    homepage="https://newsdata.io",
    key="NEWSDATA_API_KEY",
)
async def newsdata(ctx: Ctx):
    params = {"apikey": ctx.key or "", "language": "en"}
    if ctx.asset and ctx.asset.symbol:
        params["coin"] = ctx.asset.symbol.lower()
    d = await ctx.http.get_json("https://newsdata.io/api/1/crypto", params, ttl=900)
    rows = d.get("results") if isinstance(d, dict) else None
    if not isinstance(rows, list):
        raise NoData("нет новостей")
    items = [
        NewsItem(
            title=clean(r.get("title")),
            url=r.get("link") or "",
            published=parse_date(r.get("pubDate")),
            source=r.get("source_name") or r.get("source_id") or "NewsData",
        )
        for r in rows
        if isinstance(r, dict)
    ]
    return relevant([n for n in items if n.title and n.url], ctx.asset if "coin" not in params else None)


@source(
    "finnhub_news",
    "Finnhub",
    category=Category.NEWS,
    scope=Scope.ANY,
    homepage="https://finnhub.io",
    key="FINNHUB_API_KEY",
)
async def finnhub_news(ctx: Ctx):
    rows = await ctx.http.get_json(
        "https://finnhub.io/api/v1/news", {"category": "crypto"}, headers={"X-Finnhub-Token": ctx.key or ""}, ttl=900
    )
    if not isinstance(rows, list):
        raise NoData("нет новостей")
    items = [
        NewsItem(
            title=clean(r.get("headline")),
            url=r.get("url") or "",
            published=datetime.fromtimestamp(r["datetime"], UTC) if isinstance(r.get("datetime"), int) else None,
            source=r.get("source") or "Finnhub",
        )
        for r in rows
        if isinstance(r, dict)
    ]
    return relevant([n for n in items if n.title and n.url], ctx.asset)  # лента общая — фильтруем по монете


@source(
    "gnews",
    "GNews",
    category=Category.NEWS,
    scope=Scope.ANY,
    homepage="https://gnews.io",
    key="GNEWS_API_KEY",
)
async def gnews(ctx: Ctx):
    q = _google_query(ctx.asset, "crypto")
    d = await ctx.http.get_json(
        "https://gnews.io/api/v4/search",
        {"q": q, "lang": "en", "max": 10, "sortby": "publishedAt", "apikey": ctx.key or ""},
        ttl=1800,  # бесплатно 100 запросов в сутки — кешируем дольше
    )
    rows = d.get("articles") if isinstance(d, dict) else None
    if not isinstance(rows, list):
        raise NoData("нет новостей")
    items = [
        NewsItem(
            title=clean(a.get("title")),
            url=a.get("url") or "",
            published=parse_date(a.get("publishedAt")),
            source=(a.get("source") or {}).get("name") or "GNews",
        )
        for a in rows
        if isinstance(a, dict)
    ]
    return relevant([n for n in items if n.title and n.url], None)


def _tree_symbols(row: dict) -> set[str]:
    syms: set[str] = {str(s).upper() for s in row.get("symbols") or [] if s}
    for sg in row.get("suggestions") or []:
        if isinstance(sg, dict) and sg.get("coin"):
            syms.add(str(sg["coin"]).upper())
    return syms


async def _tree_rows(http: Http, *, limit: int = 25, ttl: float = 45) -> list[dict]:
    rows = await http.get_json("https://news.treeofalpha.com/api/news", {"limit": limit}, ttl=ttl)
    if not isinstance(rows, list):
        raise NoData("нет новостей")
    return [r for r in rows if isinstance(r, dict)]


def _tree_item(r: dict, now: datetime) -> NewsItem | None:
    title = clean(r.get("en") or r.get("title"))
    url = str(r.get("url") or "").strip()
    if not title or not url:
        return None
    ts = num(r.get("time"))
    pub = datetime.fromtimestamp(ts / 1000 if ts and ts > 1e11 else ts, UTC) if ts and ts > 0 else None
    if pub is not None and now - pub > MAX_AGE:
        return None
    src = str(r.get("sourceName") or r.get("source") or "TreeNews").strip()
    return NewsItem(title=title, url=url, published=pub, source=src)


async def tree_news_items(http: Http, *, limit: int = 25, ttl: float = 45) -> list[NewsItem]:
    """Свежие новости и посты Tree of Alpha (для слежки за новостями)."""
    now = datetime.now(UTC)
    return [item for r in await _tree_rows(http, limit=limit, ttl=ttl) if (item := _tree_item(r, now)) is not None]


@source(
    "tree_of_alpha",
    "Tree of Alpha",
    category=Category.NEWS,
    scope=Scope.ANY,
    homepage="https://news.treeofalpha.com",
    note="оперативный агрегатор новостей и постов",
)
async def tree_of_alpha(ctx: Ctx):
    rows = await _tree_rows(ctx.http, limit=25, ttl=45)
    sym = ctx.asset.symbol.upper() if (ctx.asset and ctx.asset.symbol) else None
    pat = mention_re(ctx.asset) if ctx.asset is not None else None
    now = datetime.now(UTC)
    items: list[NewsItem] = []
    for r in rows:
        item = _tree_item(r, now)
        if item is None:
            continue
        if ctx.asset is not None:
            matched = bool(sym and sym in _tree_symbols(r)) or bool(pat and pat.search(item.title))
            if not matched:
                continue
        items.append(item)
    if not items:
        raise NoData("нет свежих новостей")
    return items[:5]


@source(
    "coinmarketcal",
    "CoinMarketCal",
    category=Category.NEWS,
    scope=Scope.SYMBOL,
    homepage="https://coinmarketcal.com",
    key="COINMARKETCAL_API_KEY",
    note="календарь криптособытий (листинги, апгрейды)",
)
async def coinmarketcal(ctx: Ctx):
    coin = ctx.asset.coingecko_id if ctx.asset and ctx.asset.coingecko_id else ctx.sym.lower()
    rows = await ctx.http.get_json(
        "https://api.coinmarketcal.com/v2/events",
        {"coins": coin, "limit": 4},
        headers={"x-api-key": ctx.key or "", "Accept": "application/json"},
        ttl=3600,
    )
    items_raw = rows.get("body") if isinstance(rows, dict) else rows
    if not isinstance(items_raw, list):
        raise NoData("нет событий")
    parts: list[str] = []
    for ev in items_raw:
        if not isinstance(ev, dict):
            continue
        title = clean(ev.get("title") if isinstance(ev.get("title"), str) else (ev.get("title") or {}).get("en"))
        date = str(ev.get("displayedDate") or str(ev.get("date") or "")[:10]).strip()
        if title:
            parts.append(f"{date}: {title}" if date else title)
        if len(parts) >= 3:
            break
    if not parts:
        raise NoData("событий нет")
    return Metric(key="crypto_events", label="События (CoinMarketCal)", value=" · ".join(parts))


# --- в каталоге, ещё не подключены ---------------------------------------------
planned("messari_news", "Messari News", Category.NEWS, "https://messari.io/news", key="MESSARI_API_KEY")
planned(
    "coindesk_data_news",
    "CoinDesk Data News API",
    Category.NEWS,
    "https://developers.coindesk.com",
    key="COINDESK_API_KEY",
)
