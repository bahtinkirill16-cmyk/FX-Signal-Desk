import json

import pandas as pd
import pytest

from fxbot import groq_review as g

NOW = pd.Timestamp("2026-12-15T10:05:00Z")
TIMING = dict(ts="2026-12-15T09:55:00Z", bar_min=5, entry_type="market")
SIGNAL = {"direction": "BUY", "position": {"account": "private"}, "api_key": "do-not-export"}
UNCLEAR = {k: "unclear" for k in g.CHOICES}


def candles(now=NOW):
    out = {}
    for tf in g.FRAMES:
        delta = pd.Timedelta(minutes=g.BAR_MIN[tf])
        idx = pd.date_range(end=now, periods=14, freq=delta)
        out[tf] = pd.DataFrame({"open": 1.0, "high": 1.2, "low": .9, "close": 1.1}, index=idx)
    return out


def test_payload_only_closed_market_data():
    p = g.build_payload("EURUSD", "scalp", SIGNAL, TIMING, candles(), NOW)
    assert p["ticker"] == "EURUSD=X"
    assert len(p["closed_candles"]) == 4
    for tf, bars in p["closed_candles"].items():
        assert len(bars) == 12
        assert all(t + g.BAR_MIN[tf] * 60 <= NOW.timestamp() for t, *_ in bars)
    assert "private" not in json.dumps(p)
    assert "do-not-export" not in json.dumps(p)


@pytest.mark.parametrize("symbol,ts", [
    ("GBPUSD", "2026-12-15T10:05:00Z"),
    ("EURUSD", "2026-12-15T10:15:00Z"), # expired, exclusive deadline
    ("EURUSD", "2026-12-15T09:58:00Z"), # unclosed
    ("EURUSD", "2026-12-15T17:05:00Z"), # outside London hours
])
def test_bad_candidate_skipped(symbol, ts):
    now = pd.Timestamp(ts)
    assert g.build_payload(symbol, "scalp", SIGNAL, TIMING, candles(now), now) is None


def test_missing_stale_and_bad_bars():
    c = candles()
    del c["4h"]
    assert g.build_payload("EURUSD", "scalp", SIGNAL, TIMING, c, NOW) is None
    c = candles()
    c["5m"].index -= pd.Timedelta(hours=2)
    assert g.build_payload("EURUSD", "scalp", SIGNAL, TIMING, c, NOW) is None
    c = candles()
    c["1h"].iloc[-2, 1] = float("nan")
    assert g.build_payload("EURUSD", "scalp", SIGNAL, TIMING, c, NOW) is None


class Response:
    def __init__(self, status=200, data=UNCLEAR, finish="stop"):
        self.status = status
        self.data = data
        self.finish = finish

    def read(self, n):
        return json.dumps({"choices": [{"finish_reason": self.finish,
                          "message": {"content": json.dumps(self.data)}}]}).encode()


def fake_connection(response):
    class Conn:
        def __init__(self, host, timeout):
            assert host == "api.groq.com"
        def request(self, method, path, body, headers):
            assert method == "POST" and path == "/openai/v1/chat/completions"
            assert headers["Authorization"] == "Bearer test-key"
            payload = json.loads(body)
            assert payload["model"] == g.MODEL
            assert payload["response_format"]["json_schema"]["strict"]
            assert "tools" not in payload
        def getresponse(self):
            return response
        def close(self):
            pass
    return Conn


def test_valid_review():
    p = g.build_payload("EURUSD", "scalp", SIGNAL, TIMING, candles(), NOW)
    assert g.request_review(p, "test-key", fake_connection(Response())) == (UNCLEAR, "ok")


@pytest.mark.parametrize("response", [
    Response(status=401), Response(status=429), Response(status=500),
    Response(data={**UNCLEAR, "entry": 1.0}),
    Response(data={**UNCLEAR, "storyline": "BUY NOW"}),
    Response(finish="length"),
])
def test_failure_never_yields_review(response):
    assert g.request_review({"fixture": True}, "test-key", fake_connection(response))[0] is None


def test_reserve_before_request_one_per_run_and_daily_cap(tmp_path, monkeypatch):
    state = tmp_path / "quota.json"
    calls = []
    def request(payload, key):
        assert json.loads(state.read_text())["count"] == len(calls) + 1
        calls.append(payload)
        return UNCLEAR, "ok"
    monkeypatch.setattr(g, "request_review", request)
    args = ("EURUSD", "scalp", SIGNAL, TIMING, candles(), NOW)
    for _ in range(g.DAILY_LIMIT):
        r = g.Reviewer(state, "test-key")
        assert r.review(*args) == UNCLEAR
        assert r.review(*args) is None
    assert g.Reviewer(state, "test-key").review(*args) is None
    assert len(calls) == g.DAILY_LIMIT


def test_smoke_missing_key_and_invalid_evidence(monkeypatch, capsys):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    assert g.smoke() == 2
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    monkeypatch.setattr(g, "request_review", lambda p,k: (dict(UNCLEAR, storyline="supports"), "ok"))
    assert g.smoke() == 1
    monkeypatch.setattr(g, "request_review", lambda p,k: (UNCLEAR, "ok"))
    assert g.smoke() == 0
    assert "test-key" not in capsys.readouterr().out


def test_scanner_opt_in_shadow_review_after_signal(monkeypatch, tmp_path):
    import fxbot.scanner as sc
    from test_alert_expiry import fixture_analysis
    now = NOW
    signal = fixture_analysis(time="2026-12-15T06:00:00Z")
    signal.update(symbol="EURUSD", mode="swing", interval="4h", time="2026-12-15T06:00:00Z")
    monkeypatch.setattr(sc, "load_frames", lambda *a: {"EURUSD": candles(now)})
    monkeypatch.setattr(sc, "fetch_news", lambda: {"ok": True, "events": []})
    monkeypatch.setattr(sc, "load_config", lambda: {"workflow": {}})
    monkeypatch.setattr(sc, "analyze", lambda *a: signal)
    monkeypatch.setattr(sc, "send", lambda _: pytest.fail("--no-notify sent externally"))
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    calls = []
    monkeypatch.setattr(g, "request_review", lambda p,k: (calls.append(p) or UNCLEAR, "ok"))
    monkeypatch.delenv("GROQ_REVIEW_ENABLED", raising=False)
    sc.scan(["EURUSD"], ["swing"], notify=False, state_path=str(tmp_path / "off.json"), clock=lambda: now)
    assert not calls
    monkeypatch.setenv("GROQ_REVIEW_ENABLED", "1")
    sc.scan(["EURUSD"], ["swing"], notify=False, state_path=str(tmp_path / "on.json"), clock=lambda: now)
    assert len(calls) == 1
    # dedupe before review
    sc.scan(["EURUSD"], ["swing"], notify=False, state_path=str(tmp_path / "on.json"), clock=lambda: now)
    assert len(calls) == 1
