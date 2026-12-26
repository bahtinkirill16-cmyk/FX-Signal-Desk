import json

import pandas as pd
import pytest

from fxbot import scanner
from fxbot.alerts import analysis_timing, from_analysis, signal_window


def fixture_analysis(entry_type="market", **kwargs):
    signal = dict(time="2026-12-11T14:00:00Z", grade="B", strategy="Fixture",
                  side="BUY", score=3, of=4, status="", entry_type=entry_type,
                  entry=1.1, sl=1.09, tp1=1.11, tp2=1.12, expiry=2)
    signal.update(kwargs)
    return dict(symbol="EURUSD", mode="swing", interval="4h", price_dec=5,
                price=1.1, session="Off-hours", time="2026-12-11T18:00:00Z",
                signal=signal)


@pytest.mark.parametrize("now,entry_type,expected", [
    ("2026-12-11T17:59:59Z", "market", False),
    ("2026-12-11T18:00:00Z", "market", True),
    ("2026-12-11T18:14:59Z", "market", True),
    ("2026-12-11T18:15:00Z", "market", False),
    ("2026-12-11T21:26:00Z", "market", False),
    ("2026-12-11T21:26:00Z", "limit", True),
    ("2026-12-12T02:00:00Z", "limit", False),
])
def test_swing_window_prevents_send_and_dedup(monkeypatch, tmp_path, now, entry_type, expected):
    ticks = pd.DataFrame({"close": [1.1, 1.101]}, index=pd.to_datetime(
        ["2026-12-11T10:00:00Z", "2026-12-11T14:00:00Z"]))
    monkeypatch.setattr(scanner, "load_frames", lambda *a: {"EURUSD": {"4h": ticks}})
    monkeypatch.setattr(scanner, "fetch_news", lambda: {"ok": True, "events": []})
    monkeypatch.setattr(scanner, "load_config", lambda: {"workflow": {}})
    monkeypatch.setattr(scanner, "analyze", lambda *a: fixture_analysis(entry_type))
    sent = []
    monkeypatch.setattr(scanner, "send", sent.append)
    state = tmp_path / "seen.json"
    assert bool(scanner.scan(["EURUSD"], ["swing"], clock=lambda: pd.Timestamp(now),
                             state_path=str(state))) is expected
    assert bool(sent) is expected
    assert bool(json.loads(state.read_text())) is expected


def test_workflow_expiry_crossed_during_formatting(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(scanner, "load_frames", lambda *a: {})
    monkeypatch.setattr(scanner, "fetch_news", lambda: {"ok": True, "events": []})
    monkeypatch.setattr(scanner, "load_config", lambda: {"workflow": dict(
        plan="1h", setup="15m", execute="5m", use_precision=False)})
    t = "2026-12-11T08:00:00Z"
    result = {"signal": dict(timestamp=t, exec_min=5, strategy_key="fixture",
                             direction="BUY", entry_zone=[1.0, 1.1])}
    monkeypatch.setattr(scanner, "evaluate", lambda *a: result)
    monkeypatch.setattr(scanner, "format_workflow", lambda r: "payload")
    sent = []
    monkeypatch.setattr(scanner, "send", sent.append)
    times = iter(map(pd.Timestamp, ["2026-12-11T08:19:00Z",
                                    "2026-12-11T08:19:59Z", "2026-12-11T08:20:00Z"]))
    assert not scanner.scan(["EURUSD"], ["scalp"], clock=lambda: next(times),
                            state_path=str(tmp_path / "seen.json"))
    assert not sent
    assert "skipped expired" in capsys.readouterr().out


def test_card_uses_setup_bar_not_latest_bar():
    analysis = fixture_analysis()
    close, deadline = signal_window(**analysis_timing(analysis))
    assert close == pd.Timestamp("2026-12-11T18:00:00Z")
    assert deadline == pd.Timestamp("2026-12-11T18:15:00Z")
    assert "11:45 PM IST" in from_analysis(analysis)


def test_invalid_signal_timestamp_fails_closed(capsys):
    bad = dict(ts="NaT", bar_min=5, entry_type="market")
    assert not scanner._ready("EURUSD", "scalp", bad, pd.Timestamp("2026-12-11T08:00:00Z"))
    assert "skipped invalid signal time" in capsys.readouterr().out


@pytest.mark.parametrize("sym,now", [
    ("XAUUSD", "2026-12-12T11:22:08Z"),
    ("EURUSD", "2026-12-12T11:22:09Z"),
    ("EURUSD", "2026-12-15T10:10:24Z"),
])
def test_observed_daily_expiry_does_not_send_or_mark_seen(monkeypatch, tmp_path, capsys, sym, now):
    old = "2026-12-13T22:00:00Z" if now.startswith("2026-12-15") else "2026-12-10T22:00:00Z"
    ticks = pd.DataFrame({"close": [1.1]}, index=pd.to_datetime([old]))
    candidate = fixture_analysis(time=old)
    candidate.update(symbol=sym, mode="daily", interval="1d", time=old)
    monkeypatch.setattr(scanner, "load_frames", lambda *a: {sym: {"1d": ticks}})
    monkeypatch.setattr(scanner, "fetch_news", lambda: {"ok": True, "events": []})
    monkeypatch.setattr(scanner, "load_config", lambda: {"workflow": {}})
    monkeypatch.setattr(scanner, "analyze", lambda *a: candidate)
    monkeypatch.setattr(scanner, "send", lambda _: pytest.fail("expired signal reached notifier"))
    state = tmp_path / "seen.json"
    assert scanner.scan([sym], ["daily"], state_path=str(state), clock=lambda: pd.Timestamp(now)) == []
    assert json.loads(state.read_text()) == []
    assert "skipped expired signal" in capsys.readouterr().out


@pytest.mark.parametrize("symbol,entry,sl,tp1,tp2,unit", [
    ("GER40", 25305.07031, 25490.64642, 25119.49420, 24933.91809, "185.58 index points"),
    ("NASDAQ", 26300.0, 26485.58, 26114.42, 25928.84, "185.58 index points"),
    ("EURUSD", 1.07469, 1.08631, 1.06307, 1.05145, "116.2 pips"),
])
def test_alert_distance_units(symbol, entry, sl, tp1, tp2, unit):
    a = fixture_analysis(entry=entry, sl=sl, tp1=tp1, tp2=tp2, side="SELL")
    a["symbol"] = symbol
    assert unit in from_analysis(a)


def test_scan_cli_without_notifications(monkeypatch, tmp_path, capsys):
    import sys
    from fxbot.__main__ import main

    now = pd.Timestamp("2026-12-15T10:10:24Z")
    times = dict(EURUSD="2026-12-13T22:00:00Z", GER40="2026-12-15T06:00:00Z")
    fixtures = {
        "EURUSD": dict(fixture_analysis(time=times["EURUSD"]), symbol="EURUSD",
                       time=times["EURUSD"], mode="daily", interval="1d"),
        "GER40": dict(fixture_analysis(time=times["GER40"], entry=25305.07031,
                                       sl=25490.64642, tp1=25119.49420, tp2=24933.91809,
                                       side="SELL"), symbol="GER40", time=times["GER40"]),
    }
    frames = {sym: {a["interval"]: pd.DataFrame({"close": [a["signal"]["entry"]]},
                             index=pd.to_datetime([times[sym]]))}
              for sym, a in fixtures.items()}
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["fxbot", "scan", "--symbols", "EURUSD", "GER40", "--no-notify"])
    monkeypatch.setattr(scanner, "load_frames", lambda *a: frames)
    monkeypatch.setattr(scanner, "fetch_news", lambda: {"ok": True, "events": []})
    monkeypatch.setattr(scanner, "load_config", lambda: {"workflow": dict(
        plan="1h", setup="15m", execute="5m", use_precision=False)})
    monkeypatch.setattr(scanner, "evaluate", lambda *a: {"signal": None})
    monkeypatch.setattr(scanner, "analyze", lambda sym, *a: fixtures[sym])
    monkeypatch.setattr(scanner, "send", lambda _: pytest.fail("--no-notify attempted external send"))
    scan = scanner.scan
    monkeypatch.setattr(scanner, "scan", lambda *a, **k: scan(*a, **k, clock=lambda: now))
    main()
    out = capsys.readouterr().out
    assert "EURUSD daily: skipped expired signal" in out
    assert "SELL  EURUSD" not in out
    assert "SELL  GER40" in out and "185.58 index points" in out
