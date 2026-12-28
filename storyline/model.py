"""Price-only paper scenarios. All time fields are UTC Unix seconds at open."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from math import isfinite
from zoneinfo import ZoneInfo

STEP = 900
RR = 1.4
HOLD = 8
LONDON = ZoneInfo("Europe/London")
BERLIN = ZoneInfo("Europe/Berlin")
MSK = ZoneInfo("Europe/Moscow")
DIGITS = {"XAUUSD": 2, "GER40": 2, "BTCUSD": 2, "EURUSD": 5}
SYMBOLS = tuple(DIGITS)


@dataclass(frozen=True)
class Bar:
    t: int
    o: float
    h: float
    l: float
    c: float

    def __post_init__(self):
        if (
            self.t % STEP
            or not all(isfinite(x) and x > 0 for x in (self.o, self.h, self.l, self.c))
            or not self.l <= min(self.o, self.c) <= max(self.o, self.c) <= self.h
        ):
            raise ValueError("invalid M15 candle")


@dataclass(frozen=True)
class Plan:
    symbol: str
    setup: str
    signal: int
    side: int
    entry: float
    stop: float
    target: float
    a: float
    b: float
    interval: int = STEP
    horizon: int = HOLD

    @property
    def risk(self):
        return abs(self.entry - self.stop)

    @property
    def start(self):
        return self.signal + self.interval

    @property
    def end(self):
        return self.start + self.horizon * self.interval


def cost(symbol, price):
    """Illustrative total spread + commissions + slippage in price units."""
    return {"XAUUSD": 0.50, "GER40": 2.0, "BTCUSD": 0.0012 * price, "EURUSD": 0.00010}[symbol]


def session(symbol, t):
    if symbol == "BTCUSD":
        return True
    when = datetime.fromtimestamp(t, LONDON)
    if when.weekday() > 4:
        return False
    if symbol == "GER40":
        local = when.astimezone(BERLIN)
        return 9 * 60 <= local.hour * 60 + local.minute <= 15 * 60 + 15
    return 8 <= when.hour < 17


def proposal(symbol, bars, i, setup="sweep"):
    """Use only the 12-bar reference and two trigger bars ending at i."""
    if i < 13:
        return None
    v, x = bars[i - 1], bars[i]
    signal = x.t + STEP
    if x.t - bars[i - 13].t != 13 * STEP or not session(symbol, signal):
        return None
    ref = bars[i - 13 : i - 1]
    lo, hi = min(b.l for b in ref), max(b.h for b in ref)
    width = hi - lo
    avg = sum(b.h - b.l for b in ref) / len(ref)
    if avg <= 0 or width <= 0 or abs(x.c - x.o) < 0.50 * avg:
        return None
    if setup == "sweep":
        if v.l < lo < v.c < hi and v.h < hi and v.h < x.c and x.o < x.c and x.h < hi:
            side, a, b = 1, lo, hi
        elif v.h > hi > v.c > lo and v.l > lo and v.l > x.c and x.o > x.c and x.l > lo:
            side, a, b = -1, hi, lo
        else:
            return None
    elif setup == "retest":
        # Displacement through the prior boundary, retest and rejection.
        if v.c > hi and v.o <= hi and x.l <= hi < x.c and x.c > x.o:
            side, a, b = 1, hi, hi + width
        elif v.c < lo and v.o >= lo and x.h >= lo > x.c and x.c < x.o:
            side, a, b = -1, lo, lo - width
        else:
            return None
    else:
        raise ValueError("unknown setup")
    stop = min(v.l, x.l) - 0.1 * avg if side > 0 else max(v.h, x.h) + 0.1 * avg
    # A limit on a partial retracement, valid only during the specified M15 bar.
    digits = DIGITS[symbol]
    entry = round((x.o + x.c) / 2, digits)
    stop = round(stop, digits)
    risk = (entry - stop) * side
    target = round(entry + side * RR * risk, digits)
    if (
        risk <= 0
        or risk < 4 * cost(symbol, entry)
        or (b - target) * side < 0
        or (x.h >= target if side > 0 else x.l <= target)
        or min(stop, target) <= 0
    ):
        return None
    return Plan(symbol, setup, signal, side, entry, stop, target, a, b)


def invalid(plan, bar):
    return bar.h >= max(plan.target, plan.stop) or bar.l <= min(plan.target, plan.stop)


def ready(plan, now, forming):
    return (
        plan.signal <= now < plan.start - 60
        and forming is not None
        and forming.t == plan.signal
        and not invalid(plan, forming)
    )


# Selected using the first 70% only. GER40 follows the same rule as FX and gold.
CHOICE = {s: ("sweep" if s == "BTCUSD" else "retest") for s in SYMBOLS}

HOUR = 3600
DURATION = 3


def hourly(symbol, bars, i, setup):
    """H1 alternatives. Range of eight preceding completed trading hours."""
    if i < 16:
        return None
    x = bars[i]
    signal = x.t + HOUR
    if symbol != "BTCUSD":
        when = datetime.fromtimestamp(signal, BERLIN if symbol == "GER40" else LONDON)
        if when.weekday() > 4 or not (
            10 <= when.hour <= 13 if symbol == "GER40" else 8 <= when.hour <= 16
        ):
            return None
    ref = bars[i - 8 : i]
    if (symbol != "GER40" and x.t - bars[i - 2].t != 2 * HOUR) or x.t - bars[i - 16].t > 7 * 86400:
        return None
    lo, hi = min(b.l for b in ref), max(b.h for b in ref)
    avg = sum(b.h - b.l for b in bars[i - 16 : i]) / 16
    if avg <= 0 or hi <= lo:
        return None
    if setup == "break":
        if x.c > hi and x.o <= hi and x.c - x.o >= 0.5 * avg:
            side, a, b = 1, hi, hi + (hi - lo)
        elif x.c < lo and x.o >= lo and x.o - x.c >= 0.5 * avg:
            side, a, b = -1, lo, lo - (hi - lo)
        else:
            return None
    elif setup == "reclaim":
        if x.l < lo < x.c and x.h < hi and x.c > x.o:
            side, a, b = 1, lo, hi
        elif x.h > hi > x.c and x.l > lo and x.c < x.o:
            side, a, b = -1, hi, lo
        else:
            return None
    else:
        raise ValueError("unknown H1 setup")
    digits = DIGITS[symbol]
    entry = round(x.c, digits)
    stop = round(entry - side * avg, digits)
    risk = abs(entry - stop)
    target = round(entry + side * RR * risk, digits)
    if risk < 4 * cost(symbol, entry) or (b - target) * side < 0 or min(stop, target) <= 0:
        return None
    return Plan(symbol, setup, signal, side, entry, stop, target, a, b, HOUR, DURATION)


def swing(symbol, bars, i, setup="trend"):
    """Trade the rejection of a short pullback only in the prior 24-bar direction."""
    if i < 24:
        return None
    x = bars[i]
    signal = x.t + HOUR
    if symbol != "BTCUSD":
        dt = datetime.fromtimestamp(signal, BERLIN if symbol == "GER40" else LONDON)
        if dt.weekday() > 4 or not (10 <= dt.hour <= 13 if symbol == "GER40" else 8 <= dt.hour <= 16):
            return None
    if x.t - bars[i - 24].t > 7 * 86400 or (symbol != "GER40" and x.t - bars[i - 2].t != 2 * HOUR):
        return None
    ref = bars[i - 24 : i]
    low = min(r.l for r in ref[-4:])
    high = max(r.h for r in ref[-4:])
    avg = sum(r.h - r.l for r in ref) / 24
    if avg <= 0:
        return None
    if ref[-1].c > ref[0].o and x.l < low < x.c and x.c > x.o and x.h < high:
        side, a, b = 1, low, max(r.h for r in ref)
    elif ref[-1].c < ref[0].o and x.h > high > x.c and x.c < x.o and x.l > low:
        side, a, b = -1, high, min(r.l for r in ref)
    else:
        return None
    digits = DIGITS[symbol]
    entry = round(x.c, digits)
    stop = round(
        min(x.l - 0.15 * avg, entry - avg) if side == 1 else max(x.h + 0.15 * avg, entry + avg), digits
    )
    risk = abs(entry - stop)
    target = round(entry + side * RR * risk, digits)
    if risk < 4 * cost(symbol, entry) or (b - target) * side < 0 or min(stop, target) <= 0:
        return None
    return Plan(
        symbol, setup, signal, side, entry, stop, target, a, b, HOUR, 3 if symbol == "GER40" else 12
    )


def outcome(p, future):
    """Observe a paper forecast on closed H1 bars, without placing an order."""
    if not future:
        return None
    if future[0].t != p.signal or invalid(p, future[0]):
        return ("cancel", None, None, None)
    if len(future) < 2:
        return None
    first = future[1]
    if first.t != p.start or abs(first.o - p.entry) > 0.25 * p.risk:
        return ("cancel", None, None, None)
    for j, bar in enumerate(future[1 : 1 + p.horizon]):
        if bar.l <= p.stop if p.side == 1 else bar.h >= p.stop:
            price = min(bar.o, p.stop) if p.side == 1 else max(bar.o, p.stop)
            return ("SL", j, first.o, price)
        if bar.h >= p.target if p.side == 1 else bar.l <= p.target:
            return ("TP", j, first.o, p.target)
        if j + 1 == p.horizon:
            return ("time", j, first.o, bar.c)
    return None
