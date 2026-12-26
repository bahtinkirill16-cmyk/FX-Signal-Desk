import pandas as pd
import numpy as np
import pytest
from fxbot import backtest_expert as e

def bars(n=120):
    idx=pd.date_range("2025-01-01",periods=n,freq="15min",tz="UTC")
    return pd.DataFrame(dict(open=100.,high=100.2,low=99.8,close=100.,volume=100.),index=idx)

def setup(i=60,side=1):
    return e.Setup(i,"London",side,99. if side==1 else 101.,98. if side==1 else 102.,2.,"BULLISH" if side==1 else "BEARISH","RANGE",99,101)

def setrow(x,i,op,hi,lo,cl,vol=100):
    x.iloc[i]=[op,hi,lo,cl,vol]

def run(x,s=None,**kw):
    return e.replay_one(x,s or setup(),len(x),16,e.LADDERS["requested_4R"],**kw)

def test_reject_broken_data_and_nonfinite():
    x=bars()
    with pytest.raises(ValueError):e.validate_bars(x.drop(x.index[40]))
    with pytest.raises(ValueError):e.validate_bars(pd.concat([x.iloc[:3],x]))
    x.iloc[4,0]=float("nan")
    with pytest.raises(ValueError):e.validate_bars(x)

def test_gap_stop_and_same_bar_stop_first():
    x=bars()
    setrow(x,61,100,104.2,98.8,102)
    a=run(x,fee_bps=0,slip_bps=0)
    assert a["outcome"]=="SL" and a["tp_hits"]==0 and a["net_R"]==-1
    setrow(x,61,100,100.5,99.5,100)
    setrow(x,62,97,103,96,98)
    a=run(x,fee_bps=0,slip_bps=0)
    assert a["outcome"]=="SL" and a["net_R"]==-3

def test_full_target_and_cost_stress():
    x=bars()
    setrow(x,61,100,104.5,99.5,104)
    a=run(x,fee_bps=0,slip_bps=0)
    assert a["outcome"]=="TP4" and a["tp_hits"]==4 and a["gross_R"]==2.5
    b=run(x,fee_bps=10,slip_bps=2)
    c=run(x,fee_bps=20,slip_bps=4)
    assert c["cost_R"]==pytest.approx(2*b["cost_R"]) and c["net_R"]<b["net_R"]<a["net_R"]

def test_short_targets_are_symmetric():
    x=bars()
    setrow(x,61,100,100.5,95.5,96)
    a=run(x,setup(side=-1),fee_bps=0,slip_bps=0)
    assert a["outcome"]=="TP4" and a["gross_R"]==2.5
    assert a["tp4"]==96

def test_partials_then_stop_and_timeout():
    x=bars()
    setrow(x,61,100,102.2,99.5,102)
    setrow(x,62,100.2,100.5,98.8,99)
    a=run(x,fee_bps=0,slip_bps=0)
    assert a["tp_hits"]==2 and a["gross_R"]==pytest.approx(.25)
    x=bars()
    a=run(x,fee_bps=0,slip_bps=0)
    assert a["outcome"]=="TIMEOUT" and a["exit_index"]==76

def test_partition_and_no_overlap():
    x=bars()
    a,b=setup(60),setup(65)
    t,k=e.simulate(x,[a,b],60,76,"sweep_vc_only","intraday_4h",e.LADDERS["requested_4R"])
    assert not t and k["boundary_or_invalid_fill"]==2
    t,k=e.simulate(x,[a,b],60,100,"sweep_vc_only","intraday_4h",e.LADDERS["requested_4R"])
    assert len(t)==1 and k["overlap"]==1

def test_narrative_filter():
    s=setup()
    assert e.eligible(s,"strict_narrative","intraday_4h")
    assert not e.eligible(s,"strict_narrative","medium_72h")
    assert e.eligible(s,"sweep_vc_only","medium_72h")

def test_prefix_no_lookahead():
    x=bars(180)
    # Construct London first-hour boundary, a low sweep and later displacement.
    # First day 08:00 open index 32; already sufficient H1/H4 the second day.
    k=96+32
    setrow(x,k+8,100,100.2,99.5,100,100)
    setrow(x,k+9,100,101,99.9,100.8,220)
    # Setup extraction only examines closed candles up to the confirmation.
    prefix=x.iloc[:k+10]
    a=e.setups(prefix)
    b=[r for r in e.setups(x) if r.i<len(prefix)]
    assert a==b
    assert any(r.i==k+9 and r.direction==1 for r in a)

def test_disposition_and_json_finite():
    x=bars(180)
    d,rows=e.audit(x,"fixture")
    assert d["variant_count"]==8 and len(d["results"])==8
    assert all(r["disposition"]=="INSUFFICIENT_SAMPLE" for r in d["results"])
    assert rows==[]
    import json
    json.dumps(d,allow_nan=False)
