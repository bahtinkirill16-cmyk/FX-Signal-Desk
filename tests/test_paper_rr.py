"""Offline prospective paper-ledger tests; no external delivery or broker calls."""
import csv
import json
from pathlib import Path
import tempfile
import unittest
from dataclasses import replace

from storyline.agent import scan
from storyline.model import Bar, HOUR, Plan, swing
from storyline.paper_rr import RRS, advance, new_ledger, register, report, result

T=1798455600 # 2026-12-28 11:00 UTC, on hourly grid
T=T//HOUR*HOUR


def plan(side=1,horizon=3):
    return Plan('XAUUSD','trend',T,side,100,95 if side>0 else 105,107 if side>0 else 93,98,130 if side>0 else 70,HOUR,horizon)


def bar(n,o,h,l,c):
    return Bar(T+n*HOUR,o,h,l,c)


class TestPaperRR(unittest.TestCase):
    def test_registration_is_prospective_and_idempotent(self):
        ledger=new_ledger(T+60)
        self.assertTrue(register(ledger,plan(),T+120))
        self.assertFalse(register(ledger,plan(),T+180))
        self.assertFalse(register(ledger,replace(plan(),symbol='BTCUSD'),T+HOUR-50))
        self.assertEqual(len(ledger['signals']),1)

    def test_actual_fill_and_matched_targets(self):
        p=plan(); rows=[bar(0,100,103,99,102),bar(1,101,110,99,108),bar(2,108,115,100,113),bar(3,113,127,108,125)]
        a=result(p,rows,T+4*HOUR,1.4); b=result(p,rows,T+4*HOUR,4)
        self.assertEqual(a['status'],'TP'); self.assertEqual(b['status'],'TP')
        self.assertAlmostEqual(a['net_r'],1.4-0.5/6); self.assertAlmostEqual(b['net_r'],4-0.5/6)
        self.assertEqual(a['closed_utc'],T+2*HOUR);self.assertEqual(b['closed_utc'],T+4*HOUR)

    def test_same_bar_stop_first_and_adverse_gap(self):
        p=plan(); rows=[bar(0,100,103,98,100),bar(1,100,125,94,105)]
        self.assertEqual(result(p,rows,T+2*HOUR,4)['status'],'SL')
        self.assertAlmostEqual(result(p,rows,T+2*HOUR,4)['net_r'],-1.1)
        rows=[bar(0,100,103,98,100),bar(1,100,104,96,101),bar(2,93,105,90,100)]
        self.assertAlmostEqual(result(p,rows,T+3*HOUR,2)['net_r'],-1.5)

    def test_short(self):
        rows=[bar(0,100,102,98,100),bar(1,99,101,75,80)]
        o=result(plan(-1),rows,T+2*HOUR,4)
        self.assertTrue(o['status']=='TP'); self.assertAlmostEqual(o['net_r'],4-0.5/6)

    def test_cancel_before_entry_same_for_all_rrs(self):
        rows=[bar(0,100,108,99,100),bar(1,100,128,98,100)]
        self.assertTrue(all(result(plan(),rows,T+2*HOUR,rr)['status']=='cancel' for rr in RRS))
        rows=[bar(0,100,103,99,100),bar(1,102,128,98,100)]
        self.assertTrue(all(result(plan(),rows,T+2*HOUR,rr)['status']=='cancel' for rr in RRS))

    def test_gap_is_missing_not_loss(self):
        rows=[bar(0,100,103,99,100),bar(2,100,130,99,100)]
        self.assertEqual(result(plan(),rows,T+3*HOUR,4)['status'],'missing')
        rows=[bar(0,100,103,99,100),bar(1,100,104,97,103),bar(3,103,130,99,120)]
        self.assertEqual(result(plan(),rows,T+4*HOUR,4)['status'],'missing')

    def test_closed_only_and_time_exit(self):
        p=plan(horizon=1); rows=[bar(0,100,103,99,100),bar(1,100,104,97,103)]
        self.assertEqual(result(p,rows,T+HOUR+30,4)['status'],'pending')
        self.assertEqual(result(p,rows,T+2*HOUR,4)['status'],'time')
        self.assertAlmostEqual(result(p,rows,T+2*HOUR,4)['net_r'],.5)

    def test_paired_statistics_excludes_unfinished_and_redacts_open(self):
        p=plan(); ledger=new_ledger(T); register(ledger,p,T+60)
        rows=[bar(0,100,103,99,100),bar(1,100,108,99,105)]
        advance(ledger,{'XAUUSD':(rows,None)},T+2*HOUR)
        with tempfile.TemporaryDirectory() as d:
            s=report(ledger,T+2*HOUR,d)
            self.assertEqual(s['paired_complete'],0)
            self.assertEqual(s['variants']['1.4']['realized']['closed'],1)
            self.assertEqual(s['variants']['4']['open'],1)
            self.assertEqual(s['variants']['4']['realized']['realized_balance_usd'],500)
            with open(Path(d)/'journal.csv') as f: r=list(csv.DictReader(f));self.assertEqual(len(r),1);self.assertNotIn('entry',r[0])
            rows += [bar(2,105,122,100,121)]
            advance(ledger,{'XAUUSD':(rows,None)},T+3*HOUR)
            s=report(ledger,T+3*HOUR,d)
            self.assertEqual(s['paired_complete'],1);self.assertAlmostEqual(s['variants']['4']['paired']['net_r'],3.9)
            self.assertAlmostEqual(s['variants']['4']['realized']['realized_balance_usd'],519.5)

    def test_repeated_scan_state_and_no_extra_telegram(self):
        from test_storyline import fixture, T as old_t
        x, forming=fixture();messages=[];data={'XAUUSD':(x,forming),'calendar':([], 'offline fixture')}
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'s.json'; output=Path(d)/'report'
            def run(ts):return scan(True,False,clock=lambda:ts,collector=lambda *a:(data,[]),sender=messages.append,path=path,paper=True,paper_dir=output)
            self.assertEqual(run(old_t+60),2)
            self.assertEqual(run(old_t+120),0)
            state=json.loads(path.read_text());self.assertEqual(len(state['paper_rr']['signals']),1)
            data['XAUUSD']=(x+[forming,Bar(old_t+HOUR,102,130,90,102)],None)
            run(old_t+2*HOUR+30);run(old_t+2*HOUR+60)
            self.assertEqual(sum("итог сценария" in m for m in messages),1)
            self.assertEqual(sum("ДЕМО · XAUUSD · LONG" in m for m in messages),1)
            self.assertEqual(sum("Обзор рынков" in m for m in messages),2)
            j=json.loads((output/'summary.json').read_text());self.assertEqual(j['paired_complete'],1)
            self.assertEqual(j['variants']['4']['paired']['sl'],1)
            self.assertEqual(json.loads(path.read_text())['paper_rr']['started_utc'],old_t+60)
