"""Public read-only data. All timestamps are UTC. No credentials in feed calls."""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote, urlparse
from urllib.request import Request, urlopen

from .model import BERLIN, HOUR, SYMBOLS, Bar

BASE = "https://biquote.io/api/"
SOURCE = {
    "XAUUSD": "biquote · XAU/USD",
    "EURUSD": "biquote · EUR/USD",
    "BTCUSD": "Bitstamp · BTC/USD",
    "GER40": "DAX · Xetra, ориентир для CFD",
}
RSS = {
    "ФРС": ("https://www.federalreserve.gov/feeds/press_all.xml", "federalreserve.gov"),
    "ЕЦБ": ("https://www.ecb.europa.eu/rss/press.html", "ecb.europa.eu"),
    "FXStreet": ("https://www.fxstreet.com/rss/news", "fxstreet.com"),
    "Cointelegraph": ("https://cointelegraph.com/rss", "cointelegraph.com"),
    "Рынки": (
        "https://news.google.com/rss/search?q="
        + quote(
            '("цена золота" OR "биткоин" OR "индекс DAX" OR "EUR/USD" OR "курс евро к доллару") when:1d'
        )
        + "&hl=ru&gl=RU&ceid=RU:ru",
        "news.google.com",
    ),
}
# Separate searches prevent an outage or a busy crypto news day from
# suppressing the entire currency, gold or German index section.
MARKET_SEARCH = {
    "Золото": ('"XAU/USD" gold', r"gold|xau"),
    "Индекс DAX": ('"DAX" Aktien', r"\bdax\b"),
    "EUR/USD": ('"EUR/USD" forex', r"eur/?usd|euro"),
    "Биткоин": ('"bitcoin" price', r"bitcoin|btc"),
}
for label, (query, _) in MARKET_SEARCH.items():
    region = "de&gl=DE&ceid=DE:de" if label == "Индекс DAX" else "en-US&gl=US&ceid=US:en"
    RSS[label] = (
        "https://news.google.com/rss/search?q=" + quote(query + " when:1d") + "&hl=" + region,
        "news.google.com",
    )

TOPIC = re.compile(
    r"\b(gold|XAU|XAUUSD|DAX|Germany|German|euro|EUR|USD|bitcoin|BTC|ECB|Fed|FOMC|CPI|payrolls?|inflation|dollar|interest rates?|евро|золот\w*|DAX|биткоин\w*|ФРС|ЕЦБ)\b",
    re.I,
)


def fetch(url):
    req = Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; MarketResearch/1.0)"})
    with urlopen(req, timeout=12) as res:
        data = res.read(2_000_001)
    if len(data) > 2_000_000:
        raise ValueError("oversized feed")
    return data


def stamp(value):
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("missing timezone")
    return int(dt.timestamp())


def bar(t, row):
    return Bar(t, *(float(row[key]) for key in ("open", "high", "low", "close")))


def quotes(sym, now):
    current = now // HOUR * HOUR
    bars = []
    if sym in ("XAUUSD", "EURUSD"):
        obj = json.loads(fetch(f"{BASE}{sym}/ohlc?interval=1h&limit=168"))
        if obj["symbol"] != sym or obj["interval"] != "1h":
            raise ValueError("instrument mismatch")
        for r in obj["bars"]:
            t = stamp(r["openTime"])
            if r.get("isOpen") is True and t != current:
                continue
            bars.append(bar(t, r))
    elif sym == "BTCUSD":
        obj = json.loads(fetch("https://www.bitstamp.net/api/v2/ohlc/btcusd/?step=3600&limit=170"))[
            "data"
        ]
        if obj["pair"] != "BTC/USD":
            raise ValueError("instrument mismatch")
        bars = [bar(int(r["timestamp"]), r) for r in obj["ohlc"]]
    elif sym == "GER40":
        raw = json.loads(
            fetch("https://query1.finance.yahoo.com/v8/finance/chart/%5EGDAXI?range=1mo&interval=1h")
        )
        obj = raw["chart"]["result"][0]
        if obj["meta"]["symbol"] != "^GDAXI" or obj["meta"]["currency"] != "EUR":
            raise ValueError("instrument mismatch")
        price = obj["indicators"]["quote"][0]
        for j, t in enumerate(obj["timestamp"]):
            if t % HOUR or not 9 <= datetime.fromtimestamp(t, BERLIN).hour < 17:
                continue
            v = [price[k][j] for k in ("open", "high", "low", "close")]
            if None not in v:
                bars.append(Bar(t, *v))
    else:
        raise ValueError("unknown symbol")
    return separate(bars, current)


def separate(bars, current):
    bars = sorted(bars, key=lambda x: x.t)
    if (
        not bars
        or len({x.t for x in bars}) != len(bars)
        or any(x.t % HOUR or x.t > current for x in bars)
    ):
        raise ValueError("missing, duplicate, future or off-grid H1 bars")
    forming = bars.pop() if bars[-1].t == current else None
    if len(bars) < 25:
        raise ValueError("short history")
    return bars, forming


def clean(s, length=140):
    return " ".join(str(s or "").split())[:length]


@dataclass(frozen=True)
class Event:
    t: int
    currency: str
    title: str
    impact: str
    forecast: str = ""
    previous: str = ""
    actual: str = ""
    exact: bool = True


def value(r, key):
    v = r.get(key)
    if v is None or v == "":
        return ""
    mult = {"thousands": "K", "millions": "M", "billions": "B", "trillions": "T"}.get(
        r.get("multiplier"), ""
    )
    return clean(str(v), 22) + ("%" if r.get("unit") == "percent" else mult)


def calendar(now):
    today = datetime.fromtimestamp(now, timezone.utc).date()
    # Ask for surrounding dates as well so midnight and MSK boundaries are covered.
    url = f"{BASE}calendar?from={today - timedelta(days=1)}&to={today + timedelta(days=2)}&limit=500"
    try:
        rows = json.loads(fetch(url))
        if not rows or len(rows) >= 500:
            raise ValueError("empty or truncated calendar")
        events = [
            Event(
                stamp(r["time"]),
                r["currency"],
                clean(r["name"], 80),
                r["importance"].lower(),
                value(r, "forecast"),
                value(r, "previous"),
                value(r, "actual"),
                r.get("timeMode") == "exact",
            )
            for r in rows
            if r.get("currency") in ("EUR", "USD")
        ]
        if not any(abs(stamp(r["time"]) - now) < 48 * HOUR for r in rows):
            raise ValueError("calendar out of range")
        return sorted(set(events), key=lambda e: (e.t, e.currency, e.title)), "biquote"
    except Exception:
        rows = json.loads(fetch("https://nfs.faireconomy.media/ff_calendar_thisweek.json"))
        if not rows or not any(abs(stamp(r["date"]) - now) < 48 * HOUR for r in rows):
            raise ValueError("calendar unavailable")
        # Never assume that the following week has been covered by this fallback.
        if (
            datetime.fromtimestamp(now, timezone.utc).weekday() in (5, 6)
            and max(stamp(r["date"]) for r in rows) < now + 2 * HOUR
        ):
            raise ValueError("no calendar coverage")
        events = [
            Event(
                stamp(r["date"]),
                r["country"],
                clean(r["title"], 80),
                r["impact"].lower(),
                value(r, "forecast"),
                value(r, "previous"),
                value(r, "actual"),
            )
            for r in rows
            if r.get("country") in ("EUR", "USD")
        ]
        return sorted(events, key=lambda e: e.t), "Forex Factory"


def headlines(name, now):
    url, domain = RSS[name]
    data = fetch(url)
    if b"<!ENTITY" in data.upper():
        raise ValueError("unsupported XML")
    root = ET.fromstring(data)
    if not root.findall(".//item"):
        raise ValueError("no RSS items")
    news = []
    for item in root.iter("item"):
        title = clean(item.findtext("title"), 145)
        link = clean(item.findtext("link"), 1000)
        parsed = urlparse(link)
        if (
            not title
            or parsed.scheme != "https"
            or not parsed.hostname
            or not (parsed.hostname == domain or parsed.hostname.endswith("." + domain))
        ):
            continue
        try:
            t = int(parsedate_to_datetime(item.findtext("pubDate")).timestamp())
        except (ValueError, TypeError, AttributeError, OverflowError):
            continue
        if re.search(
            r"prediction markets?|prediction & odds|casino|promo code|presale|airdrop|sponsored|ставки на|казино",
            title,
            re.I,
        ):
            continue
        if name == "Рынки" and not re.search(
            r"цен[аыу] золот|биткоин|индекс DAX|EUR/USD|евро к доллару", title, re.I
        ):
            continue
        if name in MARKET_SEARCH and not re.search(MARKET_SEARCH[name][1], title, re.IGNORECASE):
            continue
        if name not in ("ФРС", "ЕЦБ") and not TOPIC.search(title):
            continue
        if now - (72 if name in ("ФРС", "ЕЦБ") else 24) * HOUR <= t <= now:
            news.append((t, name, title, link))
    return sorted(news, reverse=True)


def collect(now, with_news=True):
    tasks = {s: (quotes, (s, now)) for s in SYMBOLS}
    tasks["calendar"] = calendar, (now,)
    if with_news:
        tasks.update({n: (headlines, (n, now)) for n in RSS})
    ok, failed = {}, []
    with ThreadPoolExecutor(7) as pool:
        futures = {k: pool.submit(fn, *args) for k, (fn, args) in tasks.items()}
        for name, f in futures.items():
            try:
                ok[name] = f.result()
            except Exception as exc:
                failed.append(name)
                print(f"Feed {name}: {type(exc).__name__}", flush=True)
    if with_news:
        print(
            f"RSS: reachable={sum(n in ok for n in RSS)}/{len(RSS)} "
            f"with_recent_items={sum(bool(ok.get(n)) for n in RSS)}",
            flush=True,
        )
    return ok, failed
