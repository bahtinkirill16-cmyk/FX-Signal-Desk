"""Chronological, single-symbol replay. No news calendar, Telegram or orders."""

import argparse
import csv
from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean

from .model import (
    DURATION,
    HOLD,
    HOUR,
    STEP,
    SYMBOLS,
    Bar,
    cost,
    hourly,
    invalid,
    outcome,
    proposal,
    swing,
)


def load(path):
    rows = []
    with path.open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            d = datetime.fromisoformat(row["datetime"])
            t = int((d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp())
            if rows and t <= rows[-1].t:
                raise ValueError("unordered or duplicate candle")
            rows.append(Bar(t, *(float(row[k]) for k in ("open", "high", "low", "close"))))
    if len(rows) < 100:
        raise ValueError("insufficient history")
    return rows


def fill(plan, candles):
    """Wait for one full bar after signal. Then allow a limit for one bar only."""
    delay, first = candles[0:2]
    s = plan.side
    if invalid(plan, delay) or (first.o - plan.entry) * s <= 0 or (first.o - plan.target) * s >= 0:
        return None
    if first.l > plan.entry if s == 1 else first.h < plan.entry:
        return None
    # In a bar touching both boundaries, assume the stop preceded the profit.
    # Do not credit a target on the entry bar where sequencing is unknown.
    for j, bar in enumerate(candles[1:]):
        if bar.l <= plan.stop if s == 1 else bar.h >= plan.stop:
            price = min(plan.stop, bar.o) if s == 1 else max(plan.stop, bar.o)
            return j, price, "SL"
        if j and (bar.h >= plan.target if s == 1 else bar.l <= plan.target):
            return j, plan.target, "TP"
    return len(candles) - 2, candles[-1].c, "time"


def replay(symbol, bars, start, end, setup):
    trades, skipped, next_time = [], 0, 0
    period, n, rule = (
        (HOUR, DURATION, hourly) if setup in ("break", "reclaim", "trend") else (STEP, HOLD, proposal)
    )
    if setup == "trend":
        period, n, rule = HOUR, (3 if symbol == "GER40" else 12), swing
    for i in range(max(start, 13), end - n - 1):
        if bars[i].t + period < next_time:
            continue
        p = rule(symbol, bars, i, setup)
        if p is None:
            continue
        next_time = p.end
        future = bars[i + 1 : i + 2 + n]
        if future[-1].t + period != p.end and setup != "trend":
            skipped += 1
            continue
        if setup == "trend":
            observed = outcome(p, future)
            if not observed or observed[0] == "cancel":
                continue
            reason, j, entry, price = observed
            next_time = future[-1].t + period
            p = replace(p, entry=entry)
            result = j, price, reason
        else:
            result = fill(p, future)
        if result is None:
            continue
        j, price, reason = result
        fee = cost(symbol, p.entry) / p.risk
        gross = p.side * (price - p.entry) / p.risk
        trades.append(
            dict(
                **asdict(p),
                exit_utc=future[j + 1].t + period,
                price=price,
                reason=reason,
                gross=gross,
                fees=fee,
                net=gross - fee,
            )
        )
    return trades, skipped


def summary(trades):
    r = [x["net"] for x in trades]
    if not r:
        return "n=0"
    profit = sum(max(v, 0) for v in r)
    loss = -sum(min(v, 0) for v in r)
    peak = total = dd = 0
    for v in r:
        total += v
        peak = max(peak, total)
        dd = max(dd, peak - total)
    stress = sum(x["net"] - x["fees"] for x in trades)
    pf = profit / loss if loss else float("inf")
    return (
        f"n={len(r)} win={mean(v > 0 for v in r):.1%} net={total:+.2f}R "
        f"mean={mean(r):+.3f}R PF={pf:.2f} DD={dd:.2f}R 2x={stress:+.2f}R"
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--train-only", action="store_true")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--h1", action="store_true")
    args = parser.parse_args()
    all_rows = []
    for sym in SYMBOLS:
        bars = load(args.folder / f"{sym}.csv")
        step = HOUR if args.h1 else STEP
        if any(b.t % step for b in bars) or min(y.t - x.t for x, y in zip(bars, bars[1:])) != step:
            raise ValueError(f"{sym}: wrong interval")
        if bars[-1].t + step > datetime.now(timezone.utc).timestamp():
            raise ValueError(f"{sym}: remove incomplete bars")
        split = int(len(bars) * 0.70)

        def date(i, dataset=bars):
            return datetime.fromtimestamp(dataset[i].t, timezone.utc).isoformat()

        print(sym, len(bars), date(0), date(split), date(-1))
        parts = [("train", 0, split)]
        if not args.train_only:
            parts.append(("test", split, len(bars)))
        for part, start, end in parts:
            for setup in ("break", "reclaim", "trend") if args.h1 else ("sweep", "retest"):
                trades, skipped = replay(sym, bars, start, end, setup)
                print(f"  {part} {setup}: {summary(trades)} gaps={skipped}")
                all_rows.extend(dict(part=part, **t) for t in trades)
    if args.out and all_rows:
        with args.out.open("w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=all_rows[0].keys())
            writer.writeheader()
            writer.writerows(all_rows)


if __name__ == "__main__":
    main()
