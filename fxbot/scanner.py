"""Live scanner: analyse each pair in each view, alert only on graded setups, never twice for the same one."""
from __future__ import annotations

import json
import os

import pandas as pd

from . import DEFAULT_SYMBOLS
from .alerts import BAR_MIN, analysis_timing, signal_window, workflow_timing
from .analysis import analyze, format_text
from .config import load as load_config
from .data import load_frames
from .modes import MODES
from .news import fetch_news, upcoming_high
from .notify import send
from .workflow import evaluate
from .groq_review import Reviewer, FRAMES

GRADE_RANK = {"A": 3, "B": 2, "C": 1, "D": 0}


def closed_only(df: pd.DataFrame, iv: str, now: pd.Timestamp) -> pd.DataFrame:
    """Drop the still-forming candle."""
    if df.index[-1] + pd.Timedelta(minutes=BAR_MIN[iv]) > now:
        return df.iloc[:-1]
    return df


def _ready(sym, mode, timing, now):
    if not timing:
        print(f"[scan] {sym} {mode}: skipped invalid signal time")
        return False
    try:
        close, deadline = signal_window(**timing)
    except (TypeError, ValueError, OverflowError):
        print(f"[scan] {sym} {mode}: skipped invalid signal time")
        return False
    if not close <= now < deadline:
        why = "unclosed" if now < close else "expired"
        print(f"[scan] {sym} {mode}: skipped {why} signal "
              f"(close={close.isoformat()}, deadline={deadline.isoformat()}, checked={now.isoformat()})")
        return False
    return True


def _timing(fn, signal):
    try:
        return fn(signal)
    except (KeyError, TypeError):
        return None


def scan(symbols=None, modes=None, notify=True, min_grade="B", state_path=".state/seen.json", *, clock=None) -> list[dict]:
    symbols = symbols or DEFAULT_SYMBOLS
    modes = modes or list(MODES)
    seen = set(json.load(open(state_path))) if os.path.exists(state_path) else set()
    clock = clock or (lambda: pd.Timestamp.now(tz="UTC"))
    fresh = []
    api_key = os.getenv("GROQ_API_KEY", "").strip()
    reviewer = Reviewer(os.path.join(os.path.dirname(state_path), "groq_quota.json"), api_key) if (
        os.getenv("GROQ_REVIEW_ENABLED") == "1" and api_key
    ) else None

    cfg = load_config()
    wf = cfg["workflow"]
    # one Yahoo download per timeframe for ALL pairs (much faster than pair by pair)
    need = {MODES[m]["interval"] for m in modes} | {MODES[m]["htf"] for m in modes if MODES[m]["htf"]}
    if "scalp" in modes:  # scalp runs through the 1h plan -> 15m setup -> 5m execution workflow
        need |= {wf["plan"], wf["setup"], wf["execute"]} | ({wf["precision"]} if wf["use_precision"] else set())
    if reviewer is not None:
        need |= set(FRAMES)
    frames = load_frames(symbols, sorted(need))
    news = fetch_news()
    events = news["events"] if news.get("ok") else []
    now = clock()

    for sym in symbols:
        for mode in modes:
            m = MODES[mode]
            if mode == "scalp":
                try:
                    fr = {tf: closed_only(d, tf, now) for tf, d in frames.get(sym, {}).items() if d is not None and not d.empty}
                    r = evaluate(sym, fr, cfg, events, now)
                except Exception as e:
                    print(f"[scan] {sym} workflow: {e}")
                    continue
                sg = r["signal"]
                if not sg:
                    continue
                key = f"{sym}|workflow|{sg['strategy_key']}|{sg['direction']}|{sg['entry_zone']}"
                if key in seen:
                    continue
                timing = _timing(workflow_timing, sg)
                if not _ready(sym, mode, timing, clock()):
                    continue
                text = format_workflow(r)
                if not _ready(sym, mode, timing, clock()):
                    continue
                seen.add(key)
                fresh.append(r)
                (send if notify else print)(text)
                if reviewer is not None:
                    reviewer.review(sym, mode, sg, timing, frames.get(sym, {}), clock())
                continue
            try:
                df = frames.get(sym, {}).get(m["interval"])
                if df is None or df.empty:
                    continue
                df = closed_only(df, m["interval"], now)
                htf = None
                if m["htf"]:
                    htf = frames.get(sym, {}).get(m["htf"])
                    htf = closed_only(htf, m["htf"], now) if htf is not None and not htf.empty else None
                an = analyze(sym, mode, df, htf, m["htf_name"])
            except Exception as e:
                print(f"[scan] {sym} {mode}: {e}")
                continue
            s = an["signal"]
            if not s or GRADE_RANK[s["grade"]] < GRADE_RANK[min_grade]:
                continue
            key = f"{sym}|{mode}|{s['strategy']}|{s['side']}|{s['time']}"
            if key in seen:
                continue
            timing = _timing(analysis_timing, an)
            if not _ready(sym, mode, timing, clock()):
                continue
            text = format_text(an)
            warn = upcoming_high(events, sym, now)
            if warn:
                text += "\n" + warn
            if not _ready(sym, mode, timing, clock()):
                continue
            seen.add(key)
            fresh.append(an)
            (send if notify else print)(text)
            if reviewer is not None:
                reviewer.review(sym, mode, s, timing, frames.get(sym, {}), clock())

    os.makedirs(os.path.dirname(state_path) or ".", exist_ok=True)
    json.dump(sorted(seen)[-500:], open(state_path, "w"))
    if not fresh:
        print(f"[scan] {now:%Y-%m-%d %H:%M} UTC - checked {len(symbols)} pairs, no new graded setups")
    return fresh


def format_workflow(r: dict) -> str:
    """Telegram card for a final BUY / SELL from the multi-timeframe workflow (see alerts.py)."""
    from .alerts import from_workflow
    return from_workflow(r)
