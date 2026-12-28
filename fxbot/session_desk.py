"""Read-only, session-by-session market desk. Run with python -m fxbot.session_desk.

Outputs a JSON report, self-contained chart HTML and optional Groq review.
There is no trade execution or messaging code in this module.
"""
from __future__ import annotations

import argparse
from datetime import datetime, time, timedelta
from html import escape
import json
import math
import os
from pathlib import Path
import urllib.request
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots

from .data import load_frames, yf_symbol
from .groq_review import request_review

SYMBOLS = ("XAUUSD", "EURUSD", "GER40", "NASDAQ", "BTCUSDT")
SESSIONS = (
    ("Sydney", "Australia/Sydney", 8, 17),
    ("Tokyo", "Asia/Tokyo", 9, 18),
    ("London", "Europe/London", 8, 17),
    ("New York", "America/New_York", 8, 17),
)
STEP = pd.Timedelta(minutes=5)
COLS = ["open", "high", "low", "close", "volume"]
RR = (1, 1.5, 2, 3)
PRECISION = {"EURUSD": 5, "XAUUSD": 2, "GER40": 2, "NASDAQ": 2, "BTCUSDT": 2}
SOURCE = {
    "BTCUSDT": "Binance spot BTCUSDT (BTC base volume)",
    "XAUUSD": "Yahoo Finance GC=F gold futures proxy (contract volume, not XAUUSD spot)",
    "EURUSD": "Yahoo Finance EURUSD=X (indicative FX; no centralized traded volume)",
    "GER40": "Yahoo Finance ^GDAXI cash index (not a broker CFD; no traded volume profile)",
    "NASDAQ": "Yahoo Finance ^NDX cash index (not a broker CFD; no traded volume profile)",
}


def windows(now):
    """Last completed local session, plus active session when it exists; DST-aware."""
    now = pd.Timestamp(now).tz_convert("UTC")
    for name, zone, start, end in SESSIONS:
        local = now.tz_convert(zone)
        date = local.date()
        def boundary(day, hour):
            return pd.Timestamp(datetime.combine(day, time(hour), ZoneInfo(zone))).tz_convert("UTC")
        s, e = boundary(date, start), boundary(date, end)
        if now < e:
            d = date - timedelta(days=1)
            yield name, "completed", boundary(d, start), boundary(d, end)
            if s <= now:
                yield name, "active", s, e
        else:
            yield name, "completed", s, e


def fetch_btc():
    """Unauthenticated public market-data endpoint, never broker/order endpoints."""
    url = "https://data-api.binance.vision/api/v3/klines?" + urlencode(
        {"symbol": "BTCUSDT", "interval": "5m", "limit": 1000})
    with urllib.request.urlopen(url, timeout=15) as res:
        raw = json.loads(res.read(2_000_000))
    if not isinstance(raw, list):
        raise ValueError("unexpected Binance response")
    return pd.DataFrame([[float(r[i]) for i in range(1, 6)] for r in raw],
                        columns=COLS, index=pd.to_datetime([r[0] for r in raw], unit="ms", utc=True))


def clean_bars(df):
    if df is None or df.empty:
        return pd.DataFrame(columns=COLS, index=pd.DatetimeIndex([], tz="UTC"))
    x = df.reindex(columns=COLS).copy()
    ix = pd.DatetimeIndex(x.index)
    if ix.tz is None:
        raise ValueError("missing timestamp timezone")
    x.index = ix.tz_convert("UTC")
    x = x.sort_index()
    if not x.index.is_unique:
        raise ValueError("duplicate bars")
    for c in COLS:
        x[c] = pd.to_numeric(x[c], errors="coerce")
    valid = np.isfinite(x[COLS[:4]]).all(axis=1) & (x[COLS[:4]] > 0).all(axis=1)
    valid &= (x["low"] <= x[["open", "close"]].min(axis=1)) & (x["high"] >= x[["open", "close"]].max(axis=1))
    return x.loc[valid]


def volume_profile(df, bins=40):
    """Approximate distribution: spread each candle's reported volume uniformly over its range.

    Does not reconstruct exchange volume-at-price from ticks. The value area expands
    contiguously from the maximum bin until it contains at least 70% of volume.
    """
    if df.empty or df["volume"].isna().any() or (df["volume"] < 0).any() or not np.isfinite(df["volume"]).all():
        return None
    low, high = float(df.low.min()), float(df.high.max())
    total = float(df.volume.sum())
    if not total > 0 or not high > low:
        return None
    edges = np.linspace(low, high, bins + 1)
    amounts = np.zeros(bins)
    for row in df.itertuples():
        if row.high == row.low:
            i = min(bins - 1, max(0, int(np.searchsorted(edges, row.low, side="right") - 1)))
            amounts[i] += row.volume
        else:
            overlap = np.maximum(0, np.minimum(edges[1:], row.high) - np.maximum(edges[:-1], row.low))
            amounts += row.volume * overlap / (row.high - row.low)
    poc = int(np.argmax(amounts))
    left = right = poc
    while amounts[left:right+1].sum() < .7 * total and (left > 0 or right < bins - 1):
        a = amounts[left-1] if left > 0 else -1
        b = amounts[right+1] if right < bins-1 else -1
        if a >= b:
            left -= 1
        else:
            right += 1
    return {"method": "OHLCV_APPROX_UNIFORM", "poc": float((edges[poc] + edges[poc+1])/2),
            "val": float(edges[left]), "vah": float(edges[right+1]),
            "total_volume": total, "value_area_share": float(amounts[left:right+1].sum()/total),
            "bins": [float(x) for x in (edges[:-1]+edges[1:])/2],
            "weights": [float(x) for x in amounts]}


def resample_closed(frame, minutes, cutoff):
    """Only complete UTC-aligned candles built from every expected 5m bar."""
    delta = pd.Timedelta(minutes=minutes)
    if frame.empty:
        return clean_bars(None)
    x = frame.loc[frame.index + STEP <= cutoff].copy()
    if x.empty:
        return clean_bars(None)
    grouped = x.resample(f"{minutes}min", origin="epoch")
    counts = grouped["close"].count()
    out = grouped.agg({"open":"first","high":"max","low":"min","close":"last","volume":lambda v: v.sum(min_count=len(v))})
    return out.loc[(counts == minutes//5) & (out.index + delta <= cutoff)]


def structure(frame):
    if len(frame) < 3:
        return "NO_DATA"
    last = frame.tail(3)
    h,l = last.high.to_numpy(),last.low.to_numpy()
    if (np.diff(h)>0).all() and (np.diff(l)>0).all():
        return "BULLISH"
    if (np.diff(h)<0).all() and (np.diff(l)<0).all():
        return "BEARISH"
    return "RANGE"


def outcome_matrix(plan, fractions=(.25,.25,.25,.25)):
    """Enumerate finite exit paths for a hypothetical four-target position.

    Gross R is normalized to the whole initial entry-to-SL risk. Costs and gap
    values are *illustrative assumptions* in R, not broker quotes or probabilities.
    A touched target is treated as filled; real execution may differ.
    """
    if len(fractions)!=4 or any(not math.isfinite(f) or f<=0 for f in fractions) or not math.isclose(sum(fractions),1):
        raise ValueError("four positive fractions summing to one required")
    side=1 if plan["side"]=="LONG" else -1 if plan["side"]=="SHORT" else 0
    entry,stop=float(plan["entry"]),float(plan["sl"])
    risk=side*(entry-stop)
    tp=[float(plan[f"tp{i}"]) for i in range(1,5)]
    if not side or not math.isfinite(risk) or risk<=0:
        raise ValueError("invalid risk")
    rewards=[side*(t-entry)/risk for t in tp]
    if any(not math.isfinite(r) or r<=0 for r in rewards) or any(b<=a for a,b in zip(rewards,rewards[1:])):
        raise ValueError("targets must be strictly ordered on profitable side")
    paths=[]
    def add(name,n,exit_r,policy):
        realized=sum(fractions[i]*rewards[i] for i in range(n))
        remaining=sum(fractions[n:])
        gross=realized+remaining*exit_r
        # Gap stress only affects surviving position at an adverse stop.
        gap=gross-.25*remaining if policy in ("initial_stop","breakeven") else gross
        paths.append({"path":name,"targets_filled":n,"remaining_fraction_before_final_exit":round(remaining,6),
                      "policy":policy,"gross_R":round(gross,4),
                      "net_R_cost_0_05":round(gross-.05,4),
                      "net_R_cost_0_10":round(gross-.10,4),
                      "stress_R_cost_0_10_gap_0_25":round(gap-.10,4)})
    paths.append({"path":"entry_not_filled_or_expired","targets_filled":0,"policy":"no_fill",
                  "gross_R":0,"net_R_cost_0_05":0,"net_R_cost_0_10":0,"stress_R_cost_0_10_gap_0_25":0})
    add("SL_before_TP1",0,-1,"initial_stop")
    for n in (1,2,3):
        add(f"TP1_to_TP{n}_then_SL",n,-1,"initial_stop")
        add(f"TP1_to_TP{n}_then_BE",n,0,"breakeven")
    add("all_four_targets",4,0,"all_targets")
    return {"assumption":"equal fractions by default; alternative initial SL and BE after TP1 policies; filled target prices assumed",
            "risk_unit_price_distance":round(risk,8),"target_R":[round(x,4) for x in rewards],
            "fractions":list(fractions),"paths":paths,
            "other_outcomes":["open_at_timeout: mark remaining volume at actual exit price; no fixed R",
                              "same-bar TP and SL: order unknown from OHLC; conservative stop-first if replaying",
                              "gaps/spread/fees may exceed stress assumptions; no bounded maximum loss guaranteed"],
            "probabilities":"not estimated; requires independent cost-inclusive historical replay of identical entry/exit rules"}


def candidate(df, history, now, symbol, complete, profile):
    """Experimental M15 trigger and VC. Short = H1; medium = H1+H4.

    First-hour POI is a provisional interpretation of AMD, not the user's full
    strategy or a claim that institutional liquidity was observed.
    """
    cutoff=min(now, df.index[-1]+STEP) if len(df) else now
    m15 = resample_closed(df,15,cutoff)
    h1 = resample_closed(history,60,cutoff)
    h4 = resample_closed(history,240,cutoff)
    narrative = {"H1":structure(h1),"H4":structure(h4)}
    out = {"status":"WAIT","narrative":narrative,"entry_timeframe":"M15",
           "poi":None,"trigger":"WAIT","vc":{"status":"WAIT"},
           "short_term":{"status":"WAIT"},"medium_term":{"status":"WAIT"}}
    if len(m15)<6 or m15.index[0]!=df.index[0] or (m15.index[1:]-m15.index[:-1] != pd.Timedelta(minutes=15)).any():
        out["reason"]="not enough contiguous closed M15 bars"
        return out
    first = m15.iloc[:4]
    hi,lo = float(first.high.max()),float(first.low.min())
    out["poi"]={"type":"FIRST_HOUR_RANGE","high":hi,"low":lo}
    sweep,confirm=m15.iloc[-2],m15.iloc[-1]
    if sweep.low < lo < sweep.close and confirm.close > sweep.high:
        side, entry, sl = 1,float(confirm.close),float(sweep.low)
    elif sweep.high > hi > sweep.close and confirm.close < sweep.low:
        side, entry, sl = -1,float(confirm.close),float(sweep.high)
    else:
        out["reason"]="no M15 sweep, reclaim and following closed displacement"
        return out
    out["trigger"]="CLOSED_M15_SWEEP_RECLAIM_DISPLACEMENT"
    out["poi"]["side"]="LOW" if side==1 else "HIGH"
    closed=m15.index[-1]+pd.Timedelta(minutes=15)
    out["confirmation_utc"]=closed.isoformat()
    out["side"]="LONG" if side==1 else "SHORT"
    # VC: compare the triggering M15 candle with the prior 12 fully closed bars.
    # A cash index and indicative spot FX do not supply centralized traded volume.
    if symbol not in ("BTCUSDT","XAUUSD"):
        out["vc"]={"status":"NO_VOLUME_DATA","reason":"no reliable traded volume on this feed"}
        out["reason"]="volume confirmation unavailable"
        return out
    baseline = resample_closed(history,15,closed).tail(13)
    if len(baseline)!=13 or baseline.index[-1]!=m15.index[-1] or (
        baseline.index[1:]-baseline.index[:-1]!=pd.Timedelta(minutes=15)).any():
        out["vc"]={"status":"NO_VOLUME_DATA","reason":"missing contiguous M15 volume baseline"}
        return out
    values=baseline.volume.to_numpy(dtype=float)
    if not np.isfinite(values).all() or (values[:12]<=0).any() or values[-1]<=0:
        out["vc"]={"status":"NO_VOLUME_DATA","reason":"invalid or zero volume"}
        return out
    med=float(np.median(values[:12]))
    ratio=float(values[-1]/med)
    out["vc"]={"status":"PASS" if ratio>=1.5 else "FAIL","m15_relative_volume":round(ratio,3),
               "threshold":1.5,"baseline":"median prior 12 M15 bars","source":SOURCE[symbol]}
    if ratio<1.5:
        out["reason"]="M15 relative volume below experimental threshold"
        return out
    want="BULLISH" if side==1 else "BEARISH"
    status="HISTORICAL_ONLY" if complete or now>=closed+pd.Timedelta(minutes=15) else "HYPOTHESIS"
    if narrative["H1"]!=want or narrative["H4"] not in (want,"RANGE"):
        out["reason"]="H1/H4 narrative does not support candidate"
        return out
    dec=PRECISION[symbol]
    tick=10**-dec
    entry=round(entry,dec)
    def levels(stop):
        stop=round(stop-side*tick,dec)
        risk=side*(entry-stop)
        if risk<=2*tick:
            return {"status":"WAIT","reason":"invalid stop distance"}
        tp=[round(entry+side*risk*r,dec) for r in RR]
        if min([entry,stop,*tp])<=0:
            return {"status":"WAIT","reason":"invalid price"}
        obstacles=[k.upper() for k in ("poc","val","vah") if profile and 0<side*(profile[k]-entry)<side*(tp[-1]-entry)]
        plan = {"status":status,"side":out["side"],"entry":entry,"sl":stop,"tp1":tp[0],"tp2":tp[1],
                "tp3":tp[2],"tp4":tp[3],"tp":tp,"r_multiples":list(RR),"obstacles":obstacles,
                "confirmation_utc":closed.isoformat(),"expires_utc":(closed+pd.Timedelta(minutes=15)).isoformat()}
        plan["outcome_matrix"] = outcome_matrix(plan)
        return plan
    out["short_term"]=levels(sl)
    if narrative["H4"]==want and len(h1):
        wider=min(sl,float(h1.low.iloc[-1])) if side==1 else max(sl,float(h1.high.iloc[-1]))
        out["medium_term"]=levels(wider)
    else:
        out["medium_term"]={"status":"WAIT","reason":"H4 alignment required"}
    out["status"]=out["short_term"]["status"]
    out["reason"]="M15 confirmation and VC passed; experimental reference only; profitability unverified"
    return out


def session_report(symbol, df, session, kind, start, end, now):
    cutoff = min(end, now)
    data = df.loc[(df.index >= start) & (df.index + STEP <= cutoff)]
    slots = max(0, int((cutoff - start) // STEP))
    coverage = len(data)/slots if slots else 0
    last = (data.index[-1] + STEP) if len(data) else None
    report = {"symbol": symbol, "session": session, "kind": kind, "start_utc": start.isoformat(),
              "end_utc": end.isoformat(), "as_of_utc": now.isoformat(), "source": SOURCE[symbol],
              "coverage": round(coverage, 3), "last_bar_closed_utc": last.isoformat() if last is not None else None,
              "profile": None, "profile_note": "not available", "plan": {"status": "NO_DATA"}}
    if not len(data):
        report["status"] = "NO_DATA"
        return report, data
    stale = cutoff - last > 2 * STEP
    partial = coverage < .95 or stale or data.index[0] != start
    report.update(status="PARTIAL" if partial else "OK",
                  open=float(data.open.iloc[0]), high=float(data.high.max()), low=float(data.low.min()),
                  close=float(data.close.iloc[-1]), change_percent=round((data.close.iloc[-1]/data.open.iloc[0]-1)*100,3))
    if symbol in ("BTCUSDT", "XAUUSD") and not partial:
        report["profile"] = volume_profile(data)
        report["profile_note"] = "approximate candle-volume distribution, not trade-by-price" if report["profile"] else "NO_VOLUME_DATA"
    else:
        report["profile_note"] = "partial coverage" if partial else "NO_CENTRALIZED_TRADED_VOLUME"
    report["plan"] = {"status": "WAIT", "reason": "partial or stale session data"} if partial else candidate(
        data, df, now, symbol, kind == "completed", report["profile"])
    return report, data


def chart(report, frame):
    has_profile = bool(report["profile"])
    m15 = resample_closed(frame,15,frame.index[-1]+STEP)
    fig = make_subplots(rows=1, cols=2 if has_profile else 1, shared_yaxes=True,
                        column_widths=[.78,.22] if has_profile else [1], horizontal_spacing=.025)
    fig.add_trace(go.Candlestick(x=m15.index, open=m15.open, high=m15.high, low=m15.low,
                                 close=m15.close, name="M15 closed bars"), row=1,col=1)
    if has_profile:
        p = report["profile"]
        fig.add_trace(go.Bar(x=p["weights"], y=p["bins"], orientation="h", name="Approx volume"),row=1,col=2)
        for key in ("poc", "val", "vah"):
            fig.add_hline(y=p[key], line_dash="dot", annotation_text=key.upper(), row=1,col=1)
    plan = report["plan"].get("short_term",{})
    if "entry" in plan:
        for label, y in zip(("ENTRY","SL","TP1","TP2","TP3","TP4"), [plan["entry"],plan["sl"],*plan["tp"]]):
            fig.add_hline(y=y, line_dash="dash", annotation_text=label, row=1,col=1)
    fig.update_layout(template="plotly_dark",height=470,margin=dict(t=35,b=25,l=55,r=35),
                      showlegend=False,xaxis_rangeslider_visible=False,
                      title=f"{report['symbol']} | {report['session']} | {report['status']}")
    return fig


def demo_data(now):
    ix = pd.date_range(end=now.floor("5min")-STEP,periods=1000,freq=STEP,tz="UTC")
    rng = np.random.default_rng(42)
    out = {}
    for symbol, base in zip(SYMBOLS, (3600,1.08,25000,26000,50000)):
        c = base * np.exp(np.cumsum(rng.normal(0,.0003,len(ix))))
        o = np.r_[c[0],c[:-1]]
        out[symbol] = pd.DataFrame(dict(open=o,high=np.maximum(o,c)*1.0003,
                                        low=np.minimum(o,c)*.9997,close=c,volume=rng.uniform(1,100,len(ix))),index=ix)
    return out


def run(output, demo=False, now=None, groq=False):
    now = pd.Timestamp.now(tz="UTC") if now is None else pd.Timestamp(now).tz_convert("UTC")
    if demo:
        frames = demo_data(now)
    else:
        try:
            frames = {s: f.get("5m") for s,f in load_frames(list(SYMBOLS[:-1]),["5m"]).items()}
        except Exception:
            frames = {}
        try:
            frames["BTCUSDT"] = fetch_btc()
        except Exception:
            print("[session] BTCUSDT NO_DATA: Binance unavailable")
    reports, visuals = [], []
    clean_frames = {}
    for symbol in SYMBOLS:
        try:
            df = clean_bars(frames.get(symbol))
        except (ValueError,TypeError):
            df = clean_bars(None)
        clean_frames[symbol] = df
        for name,kind,start,end in windows(now):
            r, data = session_report(symbol,df,name,kind,start,end,now)
            if demo:
                r["source"] = "SYNTHETIC DEMO, not actual market data"
            reports.append(r)
            if not data.empty:
                visuals.append((r,data))
    # Extra second opinion only when explicitly selected; at most one call per report.
    # No account positions, orders or private data. Never calls on a synthetic test.
    key = os.getenv("GROQ_API_KEY","").strip()
    if groq and key and not demo:
        eligible = [(r,d) for r,d in visuals if r["kind"]=="active" and r["plan"]["status"]=="HYPOTHESIS"]
        if eligible:
            r,d = min(eligible, key=lambda pair: pair[0]['symbol'] != 'BTCUSDT')
            cutoff=pd.Timestamp(r['plan']['confirmation_utc'])
            hist=clean_frames[r['symbol']]
            compact={}
            for label,minutes,count in [('4h',240,6),('1h',60,8),('15m',15,12),('5m',5,10)]:
                bars=resample_closed(hist,minutes,cutoff).tail(count)
                compact[label]=[[int(t.timestamp()),*[round(float(v),6) for v in row]] for t,row in bars[COLS[:4]].iterrows()]
            payload = {"source":r["source"],"symbol":r["symbol"],"session":r["session"],
                       "candidate_direction": "BUY" if r["plan"]["side"]=="LONG" else "SELL",
                       "signal_closed_utc":r["plan"]["confirmation_utc"],
                       "candle_columns":["open_time_unix_utc","open","high","low","close"],
                       "narrative":r["plan"]["narrative"],"poi":r["plan"]["poi"],"vc":r["plan"]["vc"],
                       "closed_candles":compact}
            result,status = request_review(payload,key)
            r["groq_review"] = result if result is not None else {"status":status}
    output = Path(output)
    output.mkdir(parents=True,exist_ok=True)
    (output/"session_report.json").write_text(json.dumps({"demo":demo,"as_of_utc":now.isoformat(),"reports":reports},
                                                        ensure_ascii=False,indent=2,allow_nan=False),encoding="utf-8")
    chunks = ["<!doctype html><meta charset=utf-8><title>FX Session Desk</title>",
              "<style>body{background:#10141d;color:#e5e9f4;font:16px sans-serif;max-width:1280px;margin:auto;padding:20px}section{border-bottom:1px solid #404957;padding:18px}pre{white-space:pre-wrap}</style>",
              f"<h1>FX Session Desk | {'SYNTHETIC DEMO' if demo else 'MARKET DATA'} | {escape(now.isoformat())}</h1>",
              "<p>Experimental, informational, no orders. All profile levels approximate; index/FX proxies are not CFD quotes. No setup = WAIT. Closed-session levels are historical.</p>"]
    include = True
    keyed = {(r["symbol"],r["session"],r["kind"]):d for r,d in visuals}
    for r in reports:
        chunks.append("<section><h2>"+escape(f"{r['symbol']} · {r['session']} · {r['kind']} · {r['status']}")+"</h2>")
        details = {k:v for k,v in r.items() if k != "profile"}
        if r["profile"]:
            details["profile"] = {k:v for k,v in r["profile"].items() if k not in ("bins","weights")}
        chunks.append("<pre>"+escape(json.dumps(details,indent=2,ensure_ascii=False))+"</pre>")
        d=keyed.get((r["symbol"],r["session"],r["kind"]))
        if d is not None:
            chunks.append(chart(r,d).to_html(full_html=False,include_plotlyjs=include))
            include=False
        chunks.append("</section>")
    (output/"session_report.html").write_text("\n".join(chunks),encoding="utf-8")
    for r in reports:
        print(f"[session] {r['symbol']} | {r['session']} {r['kind']} | {r['status']} | {r['plan']['status']}")
    print(f"[session] {len(reports)} summaries -> {output}")
    return reports


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out",default="reports/session")
    parser.add_argument("--demo",action="store_true",help="offline fictional candles, never accesses Groq")
    parser.add_argument("--groq",action="store_true",help="optional one second opinion on a fresh qualified hypothesis")
    args = parser.parse_args()
    run(args.out,demo=args.demo,groq=args.groq)


if __name__=="__main__":
    main()
