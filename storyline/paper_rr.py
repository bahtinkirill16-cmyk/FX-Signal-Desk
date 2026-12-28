"""Prospective virtual ledger; no orders, credentials, or broker calls.

All four alternatives share the same accepted H1 signal, entry, stop, expiry
and costs. Only the target differs. Persist state in the existing scan cache.
"""
from __future__ import annotations

import csv
import json
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from .model import DIGITS, HOUR, SYMBOLS, Plan, cost, invalid

RRS = (1.4, 2.0, 3.0, 4.0)
START_BALANCE = 500.0
RISK_USD = 5.0
VERSION = 1
TERMINAL = {'TP', 'SL', 'time', 'cancel', 'missing'}
MAX_AGE = 7 * 86400


def new_ledger(now):
    return {'version': VERSION, 'started_utc': int(now), 'signals': {}}


def rr_key(rr):
    return f'{rr:g}'


def signal_key(p):
    return f'{p.symbol}:{p.signal}'


def register(ledger, plan, now):
    """Record prospectively exactly once, only while the original entry is pending."""
    if not (plan.signal <= now < plan.start - 60) or plan.signal < ledger['started_utc'] // HOUR * HOUR:
        return False
    ident = signal_key(plan)
    if ident in ledger['signals']:
        return False
    ledger['signals'][ident] = {'registered_at': int(now), 'plan': asdict(plan), 'outcomes': {}}
    return True


def stop_out(p, bar):
    return bar.l <= p.stop if p.side == 1 else bar.h >= p.stop


def result(p, bars, now, rr):
    """Use only completed, contiguous H1. Unknown bars are not wins or losses."""
    rows = sorted([b for b in bars if b.t >= p.signal and b.t + HOUR <= now], key=lambda b: b.t)
    if not rows:
        return {'status': 'missing' if now > p.signal + MAX_AGE else 'pending'}
    if rows[0].t != p.signal:
        return {'status': 'missing'}
    if invalid(p, rows[0]):
        return {'status': 'cancel', 'reason': 'pre_entry_sl_or_original_tp'}
    if len(rows) < 2:
        return {'status': 'missing' if now > p.signal + MAX_AGE else 'pending'}
    first = rows[1]
    if first.t != p.start:
        return {'status': 'missing', 'reason': 'missing_entry_hour'}
    if abs(first.o - p.entry) > 0.25 * p.risk or (first.o - p.stop) * p.side <= 0:
        return {'status': 'cancel', 'reason': 'opening_outside_tolerance'}
    fill = first.o
    risk = abs(fill - p.stop)
    target = round(fill + p.side * rr * risk, DIGITS[p.symbol])
    if target <= 0:
        return {'status': 'missing', 'reason': 'invalid_target'}
    within_b = (p.b - target) * p.side >= 0
    fee_r = cost(p.symbol, fill) / risk
    mfe, mae = 0.0, 0.0
    for j, bar in enumerate(rows[1:1+p.horizon]):
        if bar.t != p.start + j * HOUR:
            return {'status': 'missing', 'reason': 'gap_in_holding_period', 'filled': True}
        # Whole exit-hour extremes are bounds, not a reconstruction of tick ordering.
        mfe = max(mfe, (bar.h-fill)/risk if p.side > 0 else (fill-bar.l)/risk)
        mae = max(mae, (fill-bar.l)/risk if p.side > 0 else (bar.h-fill)/risk)
        if stop_out(p, bar):
            why = 'SL'
            price = min(bar.o,p.stop) if p.side > 0 else max(bar.o,p.stop)
        elif (bar.h >= target if p.side > 0 else bar.l <= target):
            why, price = 'TP', target
        elif j + 1 == p.horizon:
            why, price = 'time', bar.c
        else:
            continue
        gross = p.side * (price-fill)/risk
        return {'status': why, 'filled': True, 'closed_utc': bar.t+HOUR,
                'gross_r': gross, 'fee_r': fee_r, 'net_r': gross-fee_r,
                'net_r_double_cost': gross-2*fee_r, 'within_b': within_b,
                'max_favourable_r_bound': mfe, 'max_adverse_r_bound': mae}
    if now > p.signal + MAX_AGE:
        return {'status': 'missing', 'filled': True, 'reason': 'history_timeout'}
    return {'status':'open','filled':True,'within_b':within_b}


def advance(ledger, data, now):
    for entry in ledger['signals'].values():
        p = Plan(**entry['plan'])
        bars = data.get(p.symbol, ([], None))[0]
        for rr in RRS:
            k = rr_key(rr)
            if entry['outcomes'].get(k, {}).get('status') in TERMINAL:
                continue
            if not bars and now <= p.signal + MAX_AGE:
                # Preserve open status during transient provider outages.
                continue
            entry['outcomes'][k] = result(p, bars, now, rr)


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat() if t else ''


def paired_ids(ledger):
    return {ident for ident, rec in ledger['signals'].items()
            if all('net_r' in rec['outcomes'].get(rr_key(rr),{}) for rr in RRS)}


def metrics(rows):
    rows = sorted(rows, key=lambda x: (x['closed_utc'], x['id']))
    rs = [r['net_r'] for r in rows]
    wins = sum(r > 0 for r in rs)
    losses = sum(-r for r in rs if r < 0)
    positive = sum(r for r in rs if r > 0)
    # Group simultaneous hourly closes so drawdown does not depend on symbol sort order.
    by_hour = {}
    for row in rows:
        by_hour[row['closed_utc']] = by_hour.get(row['closed_utc'],0)+row['net_r']
    equity = top = START_BALANCE
    dd = 0.0
    for _, r in sorted(by_hour.items()):
        equity += RISK_USD * r
        top = max(top,equity)
        dd=max(dd,top-equity)
    return {'closed':len(rs),'wins':wins,'losses':sum(r<0 for r in rs),'flat':sum(r==0 for r in rs),
            'win_rate_pct':100*wins/len(rs) if rs else None,
            'net_r':sum(rs),'mean_r':sum(rs)/len(rs) if rs else None,
            'profit_factor':positive/losses if losses else None,
            'double_cost_net_r':sum(r['net_r_double_cost'] for r in rows),
            'realized_balance_usd':equity,'max_realized_drawdown_usd':dd,
            'tp':sum(r['status']=='TP' for r in rows),'sl':sum(r['status']=='SL' for r in rows),
            'timeout':sum(r['status']=='time' for r in rows),
            'targets_beyond_b':sum(not r['within_b'] for r in rows)}


def report(ledger, now, directory):
    """Aggregate and redacted journal; don't expose exact pending price levels in artifacts."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    pair = paired_ids(ledger)
    rows=[]
    for ident, rec in ledger['signals'].items():
        p=rec['plan']
        for rr in RRS:
            k=rr_key(rr)
            o = rec['outcomes'].get(k, {'status':'pending'})
            rows.append({'id':ident,'symbol':p['symbol'],'side':'LONG' if p['side']>0 else 'SHORT',
                         'signal_utc':iso(p['signal']),'registered_utc':iso(rec['registered_at']),
                         'rr':k,'paired':ident in pair,**o})
    summary={'model':'prospective H1; paper only; no broker','version':VERSION,
             'started_utc':iso(ledger['started_utc']),'as_of_utc':iso(now),
             'start_balance_usd':START_BALANCE,'fixed_risk_usd':RISK_USD,
             'unique_signals':len(ledger['signals']),'paired_complete':len(pair),'variants':{}}
    for rr in RRS:
        k=rr_key(rr)
        items=[r for r in rows if r['rr']==k]
        closed=[r for r in items if 'net_r' in r]
        paired=[r for r in closed if r['paired']]
        summary['variants'][k]={'realized':metrics(closed),'paired':metrics(paired),
            'pending':sum(r['status']=='pending' for r in items),
            'open':sum(r['status']=='open' for r in items),
            'cancelled':sum(r['status']=='cancel' for r in items),
            'missing':sum(r['status']=='missing' for r in items),
            'by_symbol':{s:metrics([r for r in paired if r['symbol']==s]) for s in SYMBOLS}}
    (directory/'summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2,allow_nan=False),encoding='utf-8')
    columns=['id','symbol','side','signal_utc','registered_utc','rr','paired','status','reason','filled',
             'closed_utc','gross_r','fee_r','net_r','net_r_double_cost','within_b',
             'max_favourable_r_bound','max_adverse_r_bound']
    with (directory/'journal.csv').open('w',encoding='utf-8',newline='') as f:
        writer=csv.DictWriter(f,fieldnames=columns)
        writer.writeheader();writer.writerows(r for r in rows if r['status'] in TERMINAL)
    lines=['PAPER ONLY — $500 virtual start / $5 fixed simulated risk per signal',
           f"Started {summary['started_utc']} | as of {summary['as_of_utc']}",
           f"Signals {summary['unique_signals']} | matched closed sample {len(pair)}",
           'RR | matched N | net R | mean R | realized balance USD (all closed) | open | pending | cancelled | missing']
    for k,v in summary['variants'].items():
        p=v['paired']; a=v['realized']; mean='—' if p['mean_r'] is None else f"{p['mean_r']:.3f}"
        lines.append(f"{k} | {p['closed']} | {p['net_r']:+.3f} | {mean} | {a['realized_balance_usd']:.2f} | {v['open']} | {v['pending']} | {v['cancelled']} | {v['missing']}")
    lines+=['Matched results only for like-for-like comparison; high targets beyond B are experimental.',
            'No claim of profitability. Fixed-risk notional comparison; no margin, capital constraint, unrealised P/L or broker execution.',
            'Data gaps excluded and counted; cache loss starts a new visibly dated experiment.']
    (directory/'summary.txt').write_text('\n'.join(lines)+'\n',encoding='utf-8')
    print(f"Paper RR: signals={len(ledger['signals'])} matched_closed={len(pair)} started={summary['started_utc']}",flush=True)
    return summary
