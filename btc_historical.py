"""Exploratory historical analogue, not an entry signal or probability forecast."""
import http.client,json,time,math,sys
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen
import numpy as np,pandas as pd

from fxbot import session_desk as d
now=pd.Timestamp.now(tz="UTC")
end=now.floor("15min")
start=end-pd.Timedelta(days=180)
cursor=int(start.timestamp()*1000)
end_ms=int(end.timestamp()*1000)-1
step=900000
from concurrent.futures import ThreadPoolExecutor
def download_window(bounds):
    lo,hi=bounds
    url="https://data-api.binance.vision/api/v3/klines?"+urlencode({"symbol":"BTCUSDT","interval":"15m","startTime":lo,"endTime":hi,"limit":1000})
    with urlopen(url,timeout=20) as res:
        batch=json.loads(res.read(2_000_000))
    if not isinstance(batch,list) or not batch:
        raise ValueError("missing history")
    return batch
windows=[(i,min(i+1000*step-1,end_ms)) for i in range(cursor,end_ms+1,1000*step)]
with ThreadPoolExecutor(max_workers=4) as pool:
    raw=[r for batch in pool.map(download_window,windows) for r in batch]
x=pd.DataFrame([[float(r[i]) for i in range(1,6)] for r in raw],columns=["open","high","low","close","volume"], index=pd.to_datetime([r[0] for r in raw],unit="ms",utc=True))
x=d.clean_bars(x)
x=x.loc[x.index+pd.Timedelta(minutes=15)<=now]
if len(x)<1000 or x.index[-1]+pd.Timedelta(minutes=15)!=end:raise SystemExit("insufficient or stale history")
if (x.index[1:]-x.index[:-1]!=pd.Timedelta(minutes=15)).any():raise SystemExit("gaps in history")
tr=pd.concat([x.high-x.low,(x.high-x.close.shift()).abs(),(x.low-x.close.shift()).abs()],axis=1).max(axis=1)
atr=tr.rolling(14).mean()
def agg(minutes):
    g=x.resample(f"{minutes}min",origin="epoch")
    counts=g.close.count()
    y=g.agg(dict(open="first",high="max",low="min",close="last",volume="sum"))
    return y[counts==minutes//15].copy()
h1=agg(60);h4=agg(240)
def trend(frame,minutes,t):
    return d.structure(frame.loc[frame.index+pd.Timedelta(minutes=minutes)<=t].tail(3))
def state(i):
    idx=x.index[i];close_time=idx+pd.Timedelta(minutes=15)
    local=close_time.tz_convert("America/New_York")
    st=pd.Timestamp(f"{local.date()} 08:00",tz="America/New_York").tz_convert("UTC")
    ref=x.loc[(x.index>=st)&(x.index+pd.Timedelta(minutes=15)<=st+pd.Timedelta(hours=1))]
    if len(ref)!=4 or close_time<st+pd.Timedelta(hours=1):return None
    price=float(x.close.iloc[i]);lo=float(ref.low.min());hi=float(ref.high.max())
    where="below" if price<lo else "above" if price>hi else "inside"
    return dict(where=where,h1=trend(h1,60,close_time),h4=trend(h4,240,close_time),price=price,atr=float(atr.iloc[i]),lo=lo,hi=hi,time=close_time.isoformat(),local=local)
def first_hit(future,price,r):
    for bar in future.itertuples():
        up=bar.high>=price+r;down=bar.low<=price-r
        if up and down:return "ambiguous"
        if up:return "up_first"
        if down:return "down_first"
    return "neither"
def path(future,entry,r,side,be):
    reached=0;realized=0.;scenarios=[1,1.5,2,3]
    for row in future.itertuples():
        # conservative stop first if both touched in same OHLC
        stop=entry if be and reached else entry-side*r
        stopped=(row.low<=stop if side==1 else row.high>=stop)
        if stopped:
            return realized+(4-reached)/4*(0 if be and reached else -1)-.10
        favorable=(row.high-entry)/r if side==1 else (entry-row.low)/r
        while reached<4 and favorable>=scenarios[reached]:
            realized+=scenarios[reached]/4; reached+=1
        if reached==4:return realized-.10
    # expiry: mark unclosed remainder at final observable close
    return realized+(4-reached)/4*side*(future.close.iloc[-1]-entry)/r-.10
current=state(len(x)-1)
if current is None:raise SystemExit("not a completed NY first-hour range")
hour,minute=current["local"].hour,current["local"].minute
cases=[]
for i in range(100,len(x)-16):
    t=(x.index[i]+pd.Timedelta(minutes=15)).tz_convert("America/New_York")
    if (t.hour,t.minute)!=(hour,minute):continue
    s=state(i)
    if not s or not math.isfinite(s["atr"]) or s["atr"]<=0:continue
    s["i"]=i;cases.append(s)
def summarize(group):
    out={"n":len(group)}
    for horizon in (8,16):
        hits={k:0 for k in ("up_first","down_first","ambiguous","neither")}
        outcomes={k:[] for k in ("long_original","long_be","short_original","short_be")}
        for s in group:
            f=x.iloc[s["i"]+1:s["i"]+1+horizon]
            hits[first_hit(f,s["price"],s["atr"])]+=1
            for label,side in (("long",1),("short",-1)):
                for tail,be in (("original",False),("be",True)):
                    outcomes[label+"_"+tail].append(path(f,s["price"],s["atr"],side,be))
        out[str(horizon//4)+"h"]={"barriers":hits,
           "exit_paths":{k:{"net_positive":int(sum(v>0 for v in vv)),"avg_net_R":round(float(np.mean(vv)),3) if vv else None}
                         for k,vv in outcomes.items()}}
    return out
broad=[s for s in cases if s["where"]==current["where"]]
matched=[s for s in broad if s["h1"]==current["h1"] and s["h4"]==current["h4"]]
to_json={k:v for k,v in current.items() if k!="local"}
report={"source":"Binance public Spot BTCUSDT M15", "start":x.index[0].isoformat(),"end":end.isoformat(),
 "bars":len(x),"sample_local_time":f"{hour:02}:{minute:02} America/New_York","current":to_json,
 "definition":"Same time of day; same relation to NY opening hour. Strict group additionally same H1/H4 structure. Symmetric +/-14-bar mean true range first-touch barriers; ambiguous both touches kept separately. Hypothetical entry at historical close, equal 25% TP1/1.5/2/3R with stop-first and illustrative 0.10R cost. Descriptive only, no probability guarantee.",
 "all_same_time":summarize(cases),"same_poi_side":summarize(broad),"matched_structure":summarize(matched)}
Path("BTC_history_review.json").write_text(json.dumps(report,indent=2,ensure_ascii=False,allow_nan=False,default=lambda v: v.item() if isinstance(v,np.generic) else str(v)))
print("[btc-review] historical comparison ready")
