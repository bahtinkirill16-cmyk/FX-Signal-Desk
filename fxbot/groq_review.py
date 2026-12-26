"""Optional, read-only second opinion on an existing, unexpired scanner candidate.

No broker tools, no model-generated orders or prices; only labelled market data.
The initial deployment runs in shadow mode (logs only).
"""
from __future__ import annotations

import http.client
import json
import math
import os
from pathlib import Path
import sys

import pandas as pd

from .alerts import BAR_MIN, signal_window
from .data import yf_symbol

MODEL = "openai/gpt-oss-120b"
HOST = "api.groq.com"
SYMBOLS = {"XAUUSD", "EURUSD", "GER40", "NASDAQ"}
FRAMES = ("4h", "1h", "15m", "5m")
DAILY_LIMIT = 18
CHOICES = {
    "storyline": ("supports", "contradicts", "unclear"),
    "amd": ("possible_accumulation", "possible_manipulation", "possible_distribution", "unclear"),
    "liquidity": ("possible_sweep", "no_clear_sweep", "unclear"),
    "structure": ("aligned", "opposed", "unclear"),
}
SCHEMA = {
    "type": "object",
    "properties": {k: {"type": "string", "enum": list(v)} for k, v in CHOICES.items()},
    "required": list(CHOICES),
    "additionalProperties": False,
}
SYSTEM = (
    "Review an existing scanner hypothesis, not a trading instruction. Use only supplied closed OHLC bars. "
    "Storyline means movement between observed potential liquidity pools; AMD means possible accumulation, "
    "manipulation (sweep followed by reclaim) and distribution (directional displacement). "
    "Do not infer institutional intent, unobserved data, actual liquidity, news, prices or probabilities. "
    "Compare H4/H1 structure to M15/M5. Treat uncertain or insufficient evidence as unclear. "
    "Gold futures and cash index proxies are not broker CFD prices. Return only the specified JSON enums. "
    "Never create, change or authorize an order or signal. The candidate may be wrong."
)
LABELS = {
    "supports": "возможное соответствие", "contradicts": "противоречие", "unclear": "не подтверждено",
    "possible_accumulation": "возможное накопление", "possible_manipulation": "возможная манипуляция",
    "possible_distribution": "возможное распределение", "possible_sweep": "возможное снятие ликвидности",
    "no_clear_sweep": "явного снятия нет", "aligned": "согласуется", "opposed": "противоречит",
}


def _utc(value):
    t = pd.Timestamp(value)
    if pd.isna(t) or t.tzinfo is None:
        raise ValueError("missing timezone")
    return t.tz_convert("UTC")


def build_payload(symbol, mode, signal, timing, frames, now):
    """Only public OHLC + candidate direction, not positions, private strategies or secrets."""
    try:
        now = _utc(now)
        if symbol not in SYMBOLS or mode not in ("scalp", "swing", "daily"):
            return None
        close, deadline = signal_window(**timing)
        if not close <= now < deadline:
            return None
        side = signal.get("direction", signal.get("side"))
        if side not in ("BUY", "SELL"):
            return None
        london = now.tz_convert("Europe/London")
        if london.weekday() >= 5 or not 8 <= london.hour < 16:
            return None
        out = {}
        # Time-stamped, bounded bars. No future, duplicate or invalid candles.
        for tf in FRAMES:
            df = frames.get(tf)
            if df is None or df.empty:
                return None
            delta = pd.Timedelta(minutes=BAR_MIN[tf])
            ix = pd.DatetimeIndex(df.index)
            if ix.tz is None or not ix.is_monotonic_increasing or not ix.is_unique:
                return None
            bars = df.loc[ix + delta <= now, ["open", "high", "low", "close"]].tail(12)
            if len(bars) < 8 or now - (_utc(bars.index[-1]) + delta) > 2 * delta:
                return None
            rows = []
            for t, row in bars.iterrows():
                o, h, l, c = map(float, row)
                if not all(math.isfinite(x) and x > 0 for x in (o, h, l, c)):
                    return None
                if not l <= min(o, c) <= max(o, c) <= h:
                    return None
                rows.append([int(_utc(t).timestamp()), *[round(x, 6) for x in (o, h, l, c)]])
            out[tf] = rows
        return {"source": "Yahoo Finance via yfinance", "ticker": yf_symbol(symbol),
                "symbol": symbol, "mode": mode, "candidate_direction": side,
                "signal_closed_utc": close.isoformat(), "checked_utc": now.isoformat(),
                "candle_columns": ["open_time_unix_utc", "open", "high", "low", "close"],
                "closed_candles": out}
    except (ValueError, TypeError, KeyError, OverflowError):
        return None


def _validate(data):
    if not isinstance(data, dict) or set(data) != set(CHOICES):
        raise ValueError("invalid review")
    if any(not isinstance(data[k], str) or data[k] not in allowed for k, allowed in CHOICES.items()):
        raise ValueError("invalid enum")
    return data


def request_review(payload, api_key, connection_factory=http.client.HTTPSConnection):
    """One bounded API request. No redirects, retries, tools or raw response logs."""
    body = {
        "model": MODEL, "messages": [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": json.dumps(payload, separators=(",", ":"), allow_nan=False)},
        ],
        "reasoning_effort": "low", "max_completion_tokens": 700,
        "response_format": {"type": "json_schema", "json_schema": {
            "name": "market_review", "strict": True, "schema": SCHEMA}},
    }
    encoded = json.dumps(body, separators=(",", ":"), allow_nan=False).encode()
    if len(encoded) > 7600:
        return None, "payload_limit"
    conn = None
    try:
        conn = connection_factory(HOST, timeout=15)
        conn.request("POST", "/openai/v1/chat/completions", body=encoded,
                     headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"})
        response = conn.getresponse()
        if response.status != 200:
            return None, f"http_{response.status}"
        raw = json.loads(response.read(65536))
        choice = raw["choices"][0]
        if choice.get("finish_reason") != "stop":
            return None, "incomplete_response"
        return _validate(json.loads(choice["message"]["content"])), "ok"
    except (OSError, ValueError, TypeError, KeyError, IndexError, http.client.HTTPException):
        return None, "network_or_invalid_response"
    finally:
        if conn:
            conn.close()


class Reviewer:
    """One review per scanner invocation; local persisted UTC cap as extra guard.

    GitHub cache is best-effort, so the actual account's Free Plan limit is the final cap.
    """
    def __init__(self, path, api_key):
        self.path = Path(path)
        self.api_key = api_key
        self.attempted = False

    def _reserve(self, day):
        try:
            state = json.loads(self.path.read_text()) if self.path.exists() else {}
            count = state.get("count", 0) if state.get("day") == day else 0
            if type(count) is not int or count < 0 or count >= DAILY_LIMIT:
                return False
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"day": day, "count": count + 1}))
            tmp.replace(self.path)
            return True
        except (OSError, ValueError, AttributeError):
            return False

    def review(self, symbol, mode, signal, timing, frames, now):
        if not self.api_key or self.attempted:
            return None
        payload = build_payload(symbol, mode, signal, timing, frames, now)
        if payload is None:
            print(f"[groq] {symbol} {mode}: skipped (out of session, invalid or insufficient data)")
            return None
        self.attempted = True
        if not self._reserve(_utc(now).date().isoformat()):
            print("[groq] skipped (local quota/state)")
            return None
        result, status = request_review(payload, self.api_key)
        if result is None:
            print(f"[groq] {symbol} {mode}: unavailable ({status})")
            return None
        print(f"[groq] {symbol} {mode} | {payload['ticker']} | {payload['signal_closed_utc']} | "
              + " | ".join(f"{k}={v}" for k, v in result.items()))
        return result


def smoke():
    """Only one harmless, clearly fictional fixture. No market data or notifications."""
    key = os.getenv("GROQ_API_KEY", "").strip()
    if not key:
        print("[groq] missing GROQ_API_KEY")
        return 2
    payload = {"fixture": "SYNTHETIC ONLY; no market claim", "symbol": "EURUSD",
               "candidate_direction": "BUY", "closed_candles": {},
               "expected": "insufficient data, all fields unclear"}
    result, status = request_review(payload, key)
    if result is None:
        print(f"[groq] smoke failed ({status})")
        return 1
    if any(v != "unclear" for v in result.values()):
        print("[groq] smoke failed (model asserted evidence without data)")
        return 1
    print(f"[groq] smoke passed: {MODEL}; schema valid; no evidence invented")
    return 0


if __name__ == "__main__":
    sys.exit(smoke())
