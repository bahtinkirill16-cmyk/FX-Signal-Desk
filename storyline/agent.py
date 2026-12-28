"""One paper scan. Defaults to a console-only preview without any state writes."""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import time
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from urllib.request import Request, urlopen

from .feeds import MARKET_SEARCH, SOURCE, collect
from . import paper_rr, telegram_commands
from .model import DIGITS, HOUR, MSK, SYMBOLS, Plan, cost, outcome, ready, swing

CACHE = Path(".state/storyline.json")


def local(t, fmt="%H:%M"):
    return datetime.fromtimestamp(t, MSK).strftime(fmt)


def money(sym, x):
    return f"{x:.{DIGITS[sym]}f}"


def key(data):
    return hashlib.sha256(str(data).encode()).hexdigest()[:24]


def window(now):
    hour = int(local(now, "%H"))
    for boundary in (21, 15, 8):
        if hour >= boundary:
            return f"brief-{local(now, '%Y%m%d')}-{boundary}"
    return None


def relevant(sym):
    return ("USD", "EUR") if sym in ("GER40", "EURUSD") else ("USD",)


def news_risk(plan, events):
    if events is None:
        return True
    for e in events:
        if e.currency not in relevant(plan.symbol) or e.impact != "high":
            continue
        if not e.exact and local(e.t, "%F") in (local(plan.signal, "%F"), local(plan.start, "%F")):
            return True
        if plan.signal - 30 * 60 <= e.t <= plan.start + 30 * 60:
            return True
    return False


def event_line(e):
    details = []
    for label, field in (("факт", e.actual), ("прогноз", e.forecast), ("пред.", e.previous)):
        if field:
            details.append(label + " " + field)
    mark = "🔴" if e.impact == "high" else "🟠"
    when = local(e.t, "%d.%m %H:%M") if e.exact else local(e.t, "%d.%m") + " время уточняется"
    line = f"{mark} {when} {e.currency} · {e.title}"
    if details:
        line += " — " + ", ".join(details)
    return html.escape(line)


def price_line(sym, data, now):
    if not data:
        return f"{sym} · данные недоступны"
    bars, forming = data
    x = bars[-1]
    stale = forming is None or x.t + HOUR != now // HOUR * HOUR
    suffix = " · пауза / нет свежей свечи" if stale else ""
    move = (x.c / x.o - 1) * 100
    if not stale:
        base = bars[-24].o
        suffix = f" · за 24 свечи {(x.c / base - 1) * 100:+.2f}%"
    label = "GER40 (индекс DAX)" if sym == "GER40" else sym
    return f"{label}  {money(sym, x.c)}   {move:+.2f}%  · {local(x.t + HOUR, '%d.%m %H:%M')}{suffix}"


def digest(now, data, failed, seen, first=False):
    heading = "Агент запущен" if first else "Обзор рынков"
    lines = [
        f"<b>{heading} · {local(now, '%d.%m %H:%M')} МСК</b>",
        "Учебный режим · прибыльность не подтверждена.",
        "",
        "<b>Закрытие H1 и изменение за свечу</b>",
    ]
    lines.extend(price_line(s, data.get(s), now) for s in SYMBOLS)
    lines += ["", "<b>Календарь USD и EUR · следующие 12 ч</b>"]
    if "calendar" not in data:
        lines.append("Нет календаря. Новые сценарии приостановлены.")
    else:
        events, provider = data["calendar"]
        agenda = [e for e in events if now <= e.t < now + 12 * HOUR and e.impact in ("medium", "high")]
        important = sorted(agenda, key=lambda e: (e.impact != "high", e.t))[:6]
        lines.extend(event_line(e) for e in sorted(important, key=lambda e: e.t))
        if not agenda:
            lines.append("В ленте нет событий высокой и средней важности на этот период.")
        if len(agenda) > 6:
            lines.append(f"Ещё событий · {len(agenda) - 6}")
        lines.append(
            f'<a href="https://www.forexfactory.com/calendar">Полный календарь</a> · данные {provider}'
        )
    fresh = []
    for source in ("ФРС", "ЕЦБ", "Рынки", *MARKET_SEARCH, "FXStreet", "Cointelegraph"):
        for t, name, title, link in data.get(source, []):
            uid = key(title.casefold())
            if uid not in seen and uid not in fresh:
                item = f'{local(t, "%d.%m %H:%M")} · <a href="{html.escape(link, quote=True)}">{html.escape(name)}</a> — {html.escape(title)}'
                # Telegram counts message length after HTML parsing, excluding URLs.
                size = (
                    len(
                        html.unescape(re.sub("<[^>]+>", "", "\n".join([*lines, item]))).encode(
                            "utf-16-le"
                        )
                    )
                    // 2
                )
                if size < 3650:
                    if not fresh:
                        lines += ["", "<b>Новые публикации</b>"]
                    lines.append(item)
                    fresh.append(uid)
                break
    if failed:
        lines += ["", "Недоступны · " + ", ".join(failed)]
    lines += ["", "Сценарии A → B приходят отдельно при подтверждении. Сделки не открываются."]
    return "\n".join(lines), fresh


def card(p):
    fmt = lambda x: money(p.symbol, x)
    direction = "LONG" if p.side > 0 else "SHORT"
    level = "минимума" if p.side > 0 else "максимума"
    return (
        f"<b>ДЕМО · {p.symbol} · {direction} · H1</b>\n"
        f"{SOURCE[p.symbol]} · {local(p.signal, '%d.%m %H:%M')} МСК\n"
        f"Движение за 24 свечи, снятие {level} 4 свечей и возврат за уровень A.\n"
        f"A {fmt(p.a)} → B {fmt(p.b)}\n\n"
        f"Ориентир {fmt(p.entry)} · SL {fmt(p.stop)} · TP {fmt(p.target)}\n"
        f"Цель 1,4R от ориентира до расходов.\n"
        f"Проверить открытие H1 в {local(p.start, '%d.%m %H:%M')} МСК. "
        f"Только в диапазоне {fmt(p.entry - 0.25 * p.risk)}–{fmt(p.entry + 0.25 * p.risk)}.\n"
        f"Отмена при касании SL или TP до входа, пропуске открытия или важной новости. "
        f"Выход максимум через {p.horizon} свечей H1.\n"
        "Только для наблюдения. Прибыльность не подтверждена."
    )


def signal_reply(now, data, events, pending):
    """One concise reply using only the ordinary, currently valid paper scenario."""
    checked = local(now, '%d.%m %H:%M')
    if events is None:
        return f"<b>/signal · {checked} МСК · WAIT</b>\nНет календаря, вход не подтверждён."
    valid = []
    fresh = 0
    unavailable = []
    for sym in SYMBOLS:
        if sym not in data:
            unavailable.append(sym)
            continue
        bars, forming = data[sym]
        if not bars or bars[-1].t + HOUR != now // HOUR * HOUR or forming is None:
            unavailable.append(sym)
            continue
        fresh += 1
        if sym not in pending:
            continue
        p = Plan(**pending[sym])
        if p.signal != bars[-1].t + HOUR or news_risk(p, events) or not ready(p, now, forming):
            continue
        valid.append(p)
    lines = [f"<b>/signal · {checked} МСК · ДЕМО H1</b>"]
    if not valid:
        lines += ["WAIT ⏳ Нет подтверждённого входа.", f"Свежие данные: {fresh}/{len(SYMBOLS)}."]
        if unavailable:
            lines.append("Пауза/нет свежей свечи: " + ", ".join(unavailable))
    else:
        for p in valid:
            fmt = lambda x: money(p.symbol, x)
            direction = 'LONG' if p.side > 0 else 'SHORT'
            lines.extend([f"\n<b>#{p.symbol} {direction}</b>",
                          f"Entry (ориентир) {fmt(p.entry)}", f"SL {fmt(p.stop)}", f"TP {fmt(p.target)}",
                          f"Проверить открытие H1 {local(p.start)} МСК; допуск ±0,25R.",
                          f"{SOURCE[p.symbol]} · закрытие H1 {local(p.signal)} МСК"])
        lines.append("Учебные сценарии, не исполненные сделки.")
    return "\n".join(lines)


def deliver(message):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not re.fullmatch(r"[1-9][0-9]*", chat):
        raise RuntimeError("Need TELEGRAM_BOT_TOKEN and one private TELEGRAM_CHAT_ID")
    payload = {
        "chat_id": chat,
        "text": message,
        "parse_mode": "HTML",
        "link_preview_options": {"is_disabled": True},
    }
    try:
        req = Request(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urlopen(req, timeout=15) as conn:
            reply = json.load(conn)
        result = reply["result"]
        ok = (
            reply.get("ok") is True
            and result.get("message_id")
            and result["chat"]["type"] == "private"
            and str(result["chat"]["id"]) == chat
        )
    except Exception as exc:
        # Never log the exception text, URL, server body, bot token or recipient.
        raise RuntimeError("Telegram delivery failed (" + type(exc).__name__ + ")") from None
    if not ok:
        raise RuntimeError("Telegram did not acknowledge a private message")
    print("Telegram accepted private message", flush=True)


def persist(state, path):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
    temp.replace(path)


def scan(send=False, launch=False, *, clock=time.time, collector=collect, sender=deliver, path=CACHE, paper=False, paper_dir=Path(".paper-report"), commands=False, command_poll=telegram_commands.poll):
    if (paper or commands) and not send:
        raise ValueError("paper ledger and commands require the ordinary paper scan, not preview")
    now = int(clock())
    state = json.loads(path.read_text(encoding="utf-8")) if send and path.exists() else {}
    pending = state.pop("pending", {})
    ledger = state.pop("paper_rr", None)
    cursor = state.pop("telegram_commands", {})
    state = {k: v for k, v in state.items() if isinstance(v, int) and v > now - 7 * 86400}
    state["pending"] = pending
    if commands or cursor:
        state["telegram_commands"] = cursor
    if paper and ledger is None:
        ledger = paper_rr.new_ledger(now)
    if ledger is not None:
        if ledger.get("version") != paper_rr.VERSION:
            raise ValueError("incompatible paper ledger; preserve state")
        state["paper_rr"] = ledger
    slot = window(now)
    first = launch and "launch-v1" not in state
    brief = first or bool(slot and slot not in state) or not send
    data, failed = collector(now, brief or launch)
    now = int(clock())
    events = data["calendar"][0] if "calendar" in data else None
    sent = 0
    if paper:
        paper_rr.advance(ledger, data, now)
        persist(state, path)
        paper_rr.report(ledger, now, paper_dir)

    def publish(text, keys, until=None):
        nonlocal sent
        if send:
            sender(text)
            for k in keys:
                if k:
                    state[k] = until if until else now
            persist(state, path)
            if paper:
                paper_rr.report(ledger, int(clock()), paper_dir)
        else:
            print(text)
        sent += 1

    for sym in SYMBOLS:
        if sym not in data:
            print(sym, "unavailable")
            continue
        bars, forming = data[sym]
        if sym in pending:
            old = Plan(**pending[sym])
            history = [x for x in bars if x.t >= old.signal]
            result = outcome(old, history)
            if bars[0].t > old.signal:
                result = ("missing", None, None, None)
            if result is None:
                print(sym, "pending")
                continue
            reason, _, entry, price = result
            text = f"<b>ДЕМО · {sym} · итог сценария от {local(old.signal, '%d.%m %H:%M')} МСК</b>\n"
            if reason == "cancel":
                text += "Вход отменён. Условия к открытию свечи не выполнены."
            elif reason == "missing":
                text += "Недостаточно истории для проверки. Результат не засчитан."
            else:
                net = (old.side * (price - entry) - cost(sym, entry)) / abs(entry - old.stop)
                reason = "по времени" if reason == "time" else reason
                text += (
                    f"Вход {money(sym, entry)} → выход {money(sym, price)} ({reason}). "
                    f"С модельными расходами {net:+.2f}R. Реальных сделок нет."
                )
            del pending[sym]
            publish(text, [key((sym, old.signal, "result"))])
        if bars[-1].t + HOUR != now // HOUR * HOUR or not forming:
            print(sym, "closed or stale")
            continue
        p = swing(sym, bars, len(bars) - 1)
        if p is None:
            print(sym, "no setup")
            continue
        cooldown = f"until-{sym}"
        if state.get(cooldown, 0) > p.signal or news_risk(p, events):
            print(sym, "cooldown or news filter")
            continue
        checked_at = int(clock())
        if ready(p, checked_at, forming):
            pending[sym] = asdict(p)
            if paper:
                paper_rr.register(ledger, p, checked_at)
            publish(card(p), [cooldown], p.end)
            print(sym, "paper scenario")
        else:
            print(sym, "expired or invalidated")

    if brief:
        text, ids = digest(now, data, failed, state, first=first)
        publish(text, [slot, "launch-v1" if first else None, *ids])

    for mode in ("warning", "result"):
        rows, ids = [], []
        for e in events or []:
            if e.impact != "high" or not e.exact or e.currency not in ("EUR", "USD"):
                continue
            delta = e.t - now
            if (mode == "warning" and not 0 < delta <= HOUR) or (
                mode == "result" and not (-HOUR <= delta <= 0 and e.actual)
            ):
                continue
            uid = key((mode, e.t, e.title, e.currency))
            if uid in state or uid in ids:
                continue
            rows.append(event_line(e))
            ids.append(uid)
        for k in range(0, len(ids), 8):
            title = "Важные события в течение часа" if mode == "warning" else "Вышли данные"
            publish(f"<b>{title} · МСК</b>\n" + "\n".join(rows[k : k + 8]), ids[k : k + 8])
    if commands:
        command_poll(cursor, int(clock()), lambda: signal_reply(int(clock()), data, events, pending),
                     sender, lambda: persist(state, path))
    if paper:
        persist(state, path)
        paper_rr.report(ledger, int(clock()), paper_dir)
    print(
        f"Summary: markets={sum(s in data for s in SYMBOLS)}/4 calendar={events is not None} "
        f"messages={sent} mode={'paper' if send else 'preview'}"
    )
    if send and (not any(s in data for s in SYMBOLS) or events is None):
        raise RuntimeError("No quotes or no economic calendar. Signals paused.")
    return sent


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--send", action="store_true")
    parser.add_argument("--launch", action="store_true")
    parser.add_argument("--paper-account", action="store_true", help="Maintain the virtual RR comparison ledger")
    parser.add_argument("--telegram-commands", action="store_true", help="Handle /signal requests in the configured private chat")
    opts = parser.parse_args()
    scan(send=opts.send, launch=opts.launch, paper=opts.paper_account, commands=opts.telegram_commands)
