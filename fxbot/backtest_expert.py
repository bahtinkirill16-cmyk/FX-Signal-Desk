"""Read-only BTCUSDT M15 research audit, adapted from the Backtest Expert methodology.

Source: https://github.com/tradermonty/claude-trading-skills/tree/main/skills/backtest-expert
This is an independently implemented audit, not a model or the upstream evaluator.
No orders, notifications, or position sizing for real accounts. The tested session
rules are experimental (an interpretation of AMD, not the complete Storyline).
Both variants and horizons were examined retrospectively; the chronological split
is not an untouched holdout. New data/paper observations are needed for validation.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, asdict
import hashlib
import json
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen
import math

import numpy as np
import pandas as pd

STEP = pd.Timedelta(minutes=15)
COLS = ["open", "high", "low", "close", "volume"]
SESSIONS = (
    ("Sydney", "Australia/Sydney", 8, 17),
    ("Tokyo", "Asia/Tokyo", 9, 18),
    ("London", "Europe/London", 8, 17),
    ("New York", "America/New_York", 8, 17),
)
LADDERS = {"desk_3R": (1., 1.5, 2., 3.), "requested_4R": (1., 2., 3., 4.)}
HORIZONS = {"intraday_4h": 16, "medium_72h": 288}
FEE_BPS = 10.0
SLIP_BPS = 2.0
STRESS = 2.0
SOURCE = "Binance Spot BTCUSDT M15 (base-asset volume); SHORT is a hypothetical price path, not executable spot short"


@dataclass(frozen=True)
class Setup:
    i: int
    session: str
    direction: int
    stop: float
    wide_stop: float
    vc: float
    h1: str
    h4: str
    poi_low: float
    poi_high: float


def validate_bars(df: pd.DataFrame) -> pd.DataFrame:
    if not isinstance(df.index, pd.DatetimeIndex) or df.index.tz is None:
        raise ValueError("timezone-aware candle-open timestamps required")
    if len(df) < 60 or not df.index.is_unique or not df.index.is_monotonic_increasing:
        raise ValueError("insufficient, duplicate or unordered bars")
    x = df[COLS].astype(float).copy()
    x.index = x.index.tz_convert("UTC")
    if (x.index[1:] - x.index[:-1] != STEP).any() or (x.index != x.index.floor("15min")).any():
        raise ValueError("missing or misaligned M15 candles")
    if (x.index[-1] + STEP) > pd.Timestamp.now(tz="UTC"):
        raise ValueError("input includes an unfinished/future candle")
    if not np.isfinite(x.to_numpy()).all() or (x[COLS[:4]] <= 0).any().any() or (x.volume < 0).any():
        raise ValueError("nonfinite or invalid OHLCV")
    if (x.low > x[["open", "close"]].min(axis=1)).any() or (x.high < x[["open", "close"]].max(axis=1)).any():
        raise ValueError("invalid candle range")
    return x


def fetch_bars(days: int, end: pd.Timestamp) -> pd.DataFrame:
    if not 30 <= days <= 730:
        raise ValueError("days must be between 30 and 730")
    start = end - pd.Timedelta(days=days)
    lo, hi = int(start.timestamp()*1000), int(end.timestamp()*1000)-1
    ms = 900000
    windows = [(a, min(a+1000*ms-1, hi)) for a in range(lo, hi+1, 1000*ms)]

    def fetch(window):
        a,b = window
        url = "https://data-api.binance.vision/api/v3/klines?" + urlencode({
            "symbol":"BTCUSDT", "interval":"15m", "startTime":a, "endTime":b, "limit":1000,
        })
        with urlopen(url, timeout=20) as r:
            values = json.loads(r.read(2_000_000))
        if not isinstance(values, list) or not values:
            raise ValueError("incomplete Binance history")
        return values

    with ThreadPoolExecutor(max_workers=4) as pool:
        raw = [r for part in pool.map(fetch, windows) for r in part]
    df = validate_bars(pd.DataFrame([[float(r[j]) for j in range(1,6)] for r in raw],
              columns=COLS, index=pd.to_datetime([r[0] for r in raw], unit="ms", utc=True)))
    if len(df) != days*96 or df.index[0] != start or df.index[-1]+STEP != end:
        raise ValueError("requested history not fully returned")
    return df


def aggregate(x, minutes):
    g = x.resample(f"{minutes}min", origin="epoch")
    y = g.agg(dict(open="first", high="max", low="min", close="last", volume="sum"))
    return y[g.close.count() == minutes//15]


def structure(x):
    if len(x) < 3:
        return "NO_DATA"
    h, l = x.tail(3).high.to_numpy(), x.tail(3).low.to_numpy()
    if (np.diff(h)>0).all() and (np.diff(l)>0).all():
        return "BULLISH"
    if (np.diff(h)<0).all() and (np.diff(l)<0).all():
        return "BEARISH"
    return "RANGE"


def setups(x):
    """The candidate at i sees only M15 bars through i and completed H1/H4."""
    h1, h4 = aggregate(x,60), aggregate(x,240)
    out,seen = [],set()
    for name,zone,sh,eh in SESSIONS:
        for day in pd.date_range((x.index[0]-pd.Timedelta(days=1)).date(),
                                 (x.index[-1]+pd.Timedelta(days=1)).date(),freq="D"):
            s = pd.Timestamp(f"{day.date()} {sh:02}:00",tz=zone).tz_convert("UTC")
            e = pd.Timestamp(f"{day.date()} {eh:02}:00",tz=zone).tz_convert("UTC")
            sess = x.loc[(x.index>=s)&(x.index+STEP<=e)]
            if len(sess)<6 or sess.index[0]!=s:
                continue
            hi,lo = float(sess.iloc[:4].high.max()),float(sess.iloc[:4].low.min())
            for t in sess.index[5:]:
                i = x.index.get_loc(t)
                if i < 48:
                    continue
                prev,bar = x.iloc[i-1], x.iloc[i]
                if prev.low<lo<prev.close and bar.close>prev.high:
                    side,stop = 1,round(float(prev.low)-.01,2)
                elif prev.high>hi>prev.close and bar.close<prev.low:
                    side,stop = -1,round(float(prev.high)+.01,2)
                else:
                    continue
                vols = x.volume.iloc[i-12:i]
                if (vols<=0).any() or bar.volume<=0:
                    continue
                vc = float(bar.volume/vols.median())
                if vc<1.5:
                    continue
                c=t+STEP
                q1 = h1.loc[h1.index+pd.Timedelta(hours=1)<=c].tail(3)
                q4 = h4.loc[h4.index+pd.Timedelta(hours=4)<=c].tail(3)
                n1,n4 = structure(q1),structure(q4)
                if "NO_DATA" in (n1,n4):
                    continue
                wide = min(stop,round(float(q1.low.iloc[-1])-.01,2)) if side==1 else max(stop,round(float(q1.high.iloc[-1])+.01,2))
                key=(i,side,stop)
                if key in seen:
                    continue
                seen.add(key)
                out.append(Setup(i,name,side,stop,wide,vc,n1,n4,lo,hi))
    return sorted(out,key=lambda a:(a.i,a.session,a.direction,a.stop))


def eligible(s: Setup, variant: str, horizon: str) -> bool:
    if variant == "sweep_vc_only":
        return True
    want="BULLISH" if s.direction==1 else "BEARISH"
    return s.h1==want and (s.h4==want if horizon=="medium_72h" else s.h4 in (want,"RANGE"))


def replay_one(x, s, end, bars, ladder, *, wide=False, fee_bps=FEE_BPS, slip_bps=SLIP_BPS):
    """One position, next candle open, equal partials, fixed initial SL; stop-first on ambiguity.
    SL gaps fill at worse open. Timeout closes remainder on final observable close.
    Assumed fees/slippage on entry & each fraction's exit converted to initial risk units.
    """
    if any(not math.isfinite(v) or v<0 for v in (fee_bps,slip_bps)):
        raise ValueError("nonnegative finite costs required")
    first = s.i+1
    if first+bars>end or first+bars>len(x):
        return None
    entry = float(x.open.iloc[first])
    stop = s.wide_stop if wide else s.stop
    side=s.direction
    risk = round(side*(entry-stop), 8)
    if risk <= .02:
        return None
    levels=[round(entry+side*risk*r,2) for r in ladder]
    if min([entry,stop,*levels])<=0:
        return None
    reached=0
    exits=[]
    cost_frac=(fee_bps+slip_bps)/10000
    reason="TIMEOUT"
    for j in range(first,first+bars):
        b=x.iloc[j]
        stop_hit=b.low<=stop if side==1 else b.high>=stop
        if stop_hit:
            price=min(stop,float(b.open)) if side==1 else max(stop,float(b.open))
            exits += [(price,0.25)]*(4-reached)
            reason="SL"
            break
        while reached<4 and (b.high>=levels[reached] if side==1 else b.low<=levels[reached]):
            exits.append((levels[reached],0.25))
            reached+=1
        if reached==4:
            reason="TP4"
            break
    else:
        exits += [(float(x.close.iloc[j]),0.25)]*(4-reached)
    gross=sum(side*(p-entry)*f/risk for p,f in exits)
    costs=sum((entry+p)*f*cost_frac/risk for p,f in exits)
    return dict(signal=iiso(x.index[s.i]+STEP),fill=iiso(x.index[first]),exit_close=iiso(x.index[j]+STEP),
                entry=entry,sl=stop,tp1=levels[0],tp2=levels[1],tp3=levels[2],tp4=levels[3],
                tp_hits=reached,outcome=reason,gross_R=gross,cost_R=costs,net_R=gross-costs,exit_index=j)


def iiso(t):
    return t.isoformat()


def simulate(x, candidates, start, end, variant, horizon, ladder):
    busy=-1
    trades=[]
    skipped={"overlap":0,"boundary_or_invalid_fill":0}
    bars=HORIZONS[horizon]
    for s in candidates:
        if s.i<start or s.i>=end or not eligible(s,variant,horizon):
            continue
        if s.i<=busy:
            skipped["overlap"]+=1
            continue
        a=replay_one(x,s,end,bars,ladder,wide=horizon=="medium_72h")
        if a is None:
            skipped["boundary_or_invalid_fill"]+=1
            continue
        b=replay_one(x,s,end,bars,ladder,wide=horizon=="medium_72h",fee_bps=FEE_BPS*STRESS,slip_bps=SLIP_BPS*STRESS)
        assert b is not None and b["exit_index"]==a["exit_index"]
        busy=a.pop("exit_index")
        a.update(stress_net_R=b["net_R"],session=s.session,side="LONG" if s.direction==1 else "SHORT",
                 vc=s.vc,h1=s.h1,h4=s.h4,poi_low=s.poi_low,poi_high=s.poi_high)
        trades.append(a)
    return trades, skipped


def stats(trades, col):
    vals=np.array([t[col] for t in trades],dtype=float)
    if not len(vals):
        return dict(n=0,avg_R=None,total_R=None,max_drawdown_R=None,profit_factor=None,win_rate_pct=None,tp4=0)
    eq=np.r_[0,np.cumsum(vals)]
    wins=vals[vals>0].sum()
    losses=-vals[vals<0].sum()
    return dict(n=len(vals),avg_R=float(vals.mean()),total_R=float(vals.sum()),
                max_drawdown_R=float((np.maximum.accumulate(eq)-eq).max()),
                profit_factor=float(wins/losses) if losses>0 else None,win_rate_pct=float(100*(vals>0).mean()),
                tp4=sum(t["outcome"]=="TP4" for t in trades))


def audit(x, source):
    x=validate_bars(x)
    cand=setups(x)
    cut=int(len(x)*.7)
    result={"methodology":"Backtest Expert adapted; historical research only, no trading authorization",
            "source":source,"history_start":iiso(x.index[0]),"history_end":iiso(x.index[-1]+STEP),
            "bars":len(x),"data_sha256":hashlib.sha256(x.to_csv(float_format="%.10g").encode()).hexdigest(),
            "split":iiso(x.index[cut]),"split_note":"chronological 70/30; both variants previously examined; not an untouched holdout",
            "fee_bps_each_side":FEE_BPS,"slippage_bps_each_side":SLIP_BPS,"stress_multiplier":STRESS,
            "execution_note":"one simulated position per variant; fixed original SL, 25% each target; adverse stop gap; no real funding/borrow/spread data",
            "variant_count":len(LADDERS)*len(HORIZONS)*2,"candidate_count":len(cand),"results":[]}
    alltrades=[]
    for variant in ("strict_narrative","sweep_vc_only"):
        for horizon in HORIZONS:
            for name,ladder in LADDERS.items():
                group={"variant":variant,"horizon":horizon,"ladder":name}
                for phase,start,end in (("development",0,cut),("evaluation",cut,len(x))):
                    trades,skipped=simulate(x,cand,start,end,variant,horizon,ladder)
                    group[phase]={"normal":stats(trades,"net_R"),"stress":stats(trades,"stress_net_R"),"skipped":skipped}
                    alltrades.extend([dict(variant=variant,horizon=horizon,ladder=name,phase=phase,**t) for t in trades])
                a,b=group["development"]["normal"],group["evaluation"]["normal"]
                stress=group["evaluation"]["stress"]
                if min(a["n"],b["n"])<30:
                    disposition="INSUFFICIENT_SAMPLE"
                elif min(a["avg_R"],b["avg_R"],stress["avg_R"])<=0:
                    disposition="REJECT_OR_REFINE"
                else:
                    disposition="PROSPECTIVE_PAPER_REVIEW_ONLY"
                group["disposition"]=disposition
                result["results"].append(group)
    return result,alltrades


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--days",type=int,default=180)
    p.add_argument("--csv",type=Path,help="local complete BTCUSDT M15 CSV with date/time as first column")
    p.add_argument("--end",help="UTC candle close cutoff (defaults to latest closed M15)")
    p.add_argument("--out",type=Path,default=Path("quality-audit"))
    a=p.parse_args()
    if a.csv:
        x=pd.read_csv(a.csv,index_col=0)
        x.index=pd.to_datetime(x.index,utc=True)
        source="Local CSV; provider identity not independently established"
        if a.end:
            p.error("--end cannot be combined with --csv")
    else:
        if a.end:
            end=pd.Timestamp(a.end)
            if end.tzinfo is None or end!=end.floor("15min") or end>pd.Timestamp.now(tz="UTC"):
                p.error("--end must be a nonfuture timezone-aware exact M15 close")
            end=end.tz_convert("UTC")
        else:
            end=pd.Timestamp.now(tz="UTC").floor("15min")
        x=fetch_bars(a.days,end)
        source=SOURCE
    report,trade_rows=audit(x,source)
    a.out.mkdir(parents=True,exist_ok=True)
    (a.out/"audit.json").write_text(json.dumps(report,indent=2,ensure_ascii=False,allow_nan=False),encoding="utf-8")
    pd.DataFrame(trade_rows).to_csv(a.out/"trades.csv",index=False)
    print(f"BTCUSDT audit: {report['bars']} M15, {report['candidate_count']} candidates. Historical research only.")
    for g in report["results"]:
        ev=g["evaluation"]
        print(f"{g['variant']:18} {g['horizon']:13} {g['ladder']:13} n={ev['normal']['n']:3} avgR={ev['normal']['avg_R']} stress={ev['stress']['avg_R']} {g['disposition']}")


if __name__=="__main__":
    main()
