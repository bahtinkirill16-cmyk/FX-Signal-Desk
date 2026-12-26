import json
import numpy as np
import pandas as pd
import pytest
from fxbot import session_desk as d


def bars(start, periods, price=100):
    ix=pd.date_range(start,periods=periods,freq="5min",tz="UTC")
    return pd.DataFrame({"open":price,"high":price+1,"low":price-1,"close":price,"volume":10.},index=ix)


def test_dst_and_completed_or_active():
    winter=dict((n,(s,e)) for n,k,s,e in d.windows(pd.Timestamp("2026-12-15T20:00Z")) if k=="completed")
    summer=dict((n,(s,e)) for n,k,s,e in d.windows(pd.Timestamp("2026-07-15T20:00Z")) if k=="completed")
    assert winter["London"][0].hour==8 and summer["London"][0].hour==7
    assert winter["New York"][0].hour==13 and summer["New York"][0].hour==12
    assert len(winter)==4


def test_volume_profile_conserves_volume_and_value_area():
    df=bars("2026-12-15T08:00",12)
    df.iloc[-1,1]=104
    p=d.volume_profile(df)
    assert sum(p["weights"])==pytest.approx(df.volume.sum())
    assert p["val"]<=p["poc"]<=p["vah"]
    assert .7<=p["value_area_share"]<=1+1e-8
    assert p["method"]=="OHLCV_APPROX_UNIFORM"


def test_invalid_volume_no_profile():
    df=bars("2026-12-15T08:00",12)
    df["volume"]=0
    assert d.volume_profile(df) is None
    df["volume"]=np.nan
    assert d.volume_profile(df) is None


def test_m15_discards_incomplete_and_missing():
    df=bars("2026-12-15T08:00",8)
    cutoff=pd.Timestamp("2026-12-15T08:40Z")
    m=d.resample_closed(df,15,cutoff)
    assert len(m)==2 and m.index[-1]==pd.Timestamp("2026-12-15T08:15Z")
    m=d.resample_closed(df.drop(df.index[1]),15,cutoff)
    assert len(m)==1


def fixture():
    # Build complete pre-session trending history, then a clearly labelled fictional
    # low sweep/reclaim and follow-through. The H1/H4 pattern is checked separately.
    history=bars("2026-12-14T08:00", 24*12+18)
    start=pd.Timestamp("2026-12-15T08:00Z")
    df=history.loc[history.index>=start].copy()
    # Six complete M15 bars: first four range, then sweep, then confirmation.
    df.loc[df.index[12:15],["low","open","close","high"]]=[97,100,100,101]
    df.loc[df.index[15:],["low","open","close","high"]]=[100,101,103,104]
    df.loc[df.index[15:],"volume"]=30.
    history.loc[df.index]=df
    return df,history,start,df.index[-1]+d.STEP


def test_m15_vc_and_four_targets(monkeypatch):
    df,h,s,now=fixture()
    monkeypatch.setattr(d,"structure",lambda _: "BULLISH")
    p=d.candidate(df,h,now,"BTCUSDT",False,d.volume_profile(df))
    assert p["trigger"]=="CLOSED_M15_SWEEP_RECLAIM_DISPLACEMENT"
    assert p["vc"]["status"]=="PASS" and p["vc"]["m15_relative_volume"]==3
    assert p["short_term"]["status"]=="HYPOTHESIS"
    assert p["medium_term"]["status"]=="HYPOTHESIS"
    for plan in (p["short_term"],p["medium_term"]):
        assert plan["sl"]<plan["entry"]<plan["tp1"]<plan["tp2"]<plan["tp3"]<plan["tp4"]
        assert plan["r_multiples"]==[1,1.5,2,3]
    assert d.candidate(df,h,now,"BTCUSDT",True,None)["status"]=="HISTORICAL_ONLY"


def test_vc_gate_and_missing_volume(monkeypatch):
    df,h,s,now=fixture()
    monkeypatch.setattr(d,"structure",lambda _: "BULLISH")
    assert d.candidate(df,h,now,"EURUSD",False,None)["vc"]["status"]=="NO_VOLUME_DATA"
    df["volume"]=10.; h.loc[df.index]=df
    p=d.candidate(df,h,now,"BTCUSDT",False,None)
    assert p["vc"]["status"]=="FAIL" and p["status"]=="WAIT"


def test_partial_does_not_create_plan():
    df,h,s,now=fixture()
    r,_=d.session_report("BTCUSDT",df.drop(df.index[2]),"London","active",s,s+pd.Timedelta(hours=9),now)
    # A missing 5m bar might be within coverage threshold; M15 validation still rejects a gap.
    assert r["plan"]["status"]=="WAIT"
    r,_=d.session_report("BTCUSDT",d.clean_bars(None),"London","active",s,s+pd.Timedelta(hours=9),now)
    assert r["status"]=="NO_DATA"


def test_structure_is_deterministic():
    x=bars("2026-12-15T08:00",3)
    x["high"]=[102,103,104]; x["low"]=[98,99,100]
    assert d.structure(x)=="BULLISH"
    assert d.structure(x.iloc[::-1])=="BEARISH"
    assert d.structure(x.iloc[:2])=="NO_DATA"


def test_demo_no_network(monkeypatch,tmp_path):
    monkeypatch.setattr(d,"load_frames",lambda *a: pytest.fail("live data in demo"))
    monkeypatch.setattr(d,"fetch_btc",lambda: pytest.fail("live Binance in demo"))
    monkeypatch.setattr(d,"request_review",lambda *a: pytest.fail("Groq in demo"))
    now=pd.Timestamp("2026-12-15T10:00Z")
    results=d.run(tmp_path,demo=True,now=now,groq=True)
    assert {r["symbol"] for r in results}==set(d.SYMBOLS)
    assert {r["session"] for r in results}=={s[0] for s in d.SESSIONS}
    assert all(r["source"].startswith("SYNTHETIC") for r in results)
    assert json.loads((tmp_path/"session_report.json").read_text())["demo"]
    assert "SYNTHETIC DEMO" in (tmp_path/"session_report.html").read_text()

@pytest.mark.parametrize("side,entry,stop,tp", [
    ("LONG",100,96,[104,106,108,112]),
    ("SHORT",100,104,[96,94,92,88]),
])
def test_scenario_matrix_long_short(side,entry,stop,tp):
    p=d.outcome_matrix(dict(side=side,entry=entry,sl=stop,**{f"tp{i+1}":x for i,x in enumerate(tp)}))
    paths={(r["targets_filled"],r["policy"]):r for r in p["paths"]}
    assert paths[0,"no_fill"]["gross_R"]==0
    assert paths[0,"initial_stop"]["gross_R"]==-1
    assert paths[1,"initial_stop"]["gross_R"]==-.5
    assert paths[2,"initial_stop"]["gross_R"]==.125
    assert paths[3,"initial_stop"]["gross_R"]==.875
    assert paths[1,"breakeven"]["gross_R"]==.25
    assert paths[2,"breakeven"]["gross_R"]==.625
    assert paths[3,"breakeven"]["gross_R"]==1.125
    assert paths[4,"all_targets"]["gross_R"]==1.875
    assert paths[0,"initial_stop"]["stress_R_cost_0_10_gap_0_25"]==-1.35
    assert "not estimated" in p["probabilities"]


def test_scenario_parameters_and_attachment(monkeypatch):
    df,h,s,now=fixture()
    monkeypatch.setattr(d,"structure",lambda _: "BULLISH")
    p=d.candidate(df,h,now,"BTCUSDT",False,None)
    assert "outcome_matrix" in p["short_term"] and "outcome_matrix" in p["medium_term"]
    bad=dict(side="LONG",entry=100,sl=96,tp1=104,tp2=103,tp3=108,tp4=112)
    with pytest.raises(ValueError):
        d.outcome_matrix(bad)
    with pytest.raises(ValueError):
        d.outcome_matrix(dict(bad,tp2=106),fractions=(.25,.25,.25,.5))
