import datetime as dt
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import agent
import intraday as intr
import market_policy as mp
import backtest as bt

class PolicyTests(unittest.TestCase):
    def setUp(self): self.p=mp.load_policy()
    def test_split_adjust_and_no_double_adjust(self):
        rows=[('2025-03-21',19000,19200,18800,19000,100),('2025-03-27',1900,1920,1880,1910,1000)]
        a,notes,u=mp.adjust_splits('PLZL',rows,self.p)
        self.assertFalse(u); self.assertEqual(a[0][4],1900); self.assertEqual(a[0][5],1000)
        self.assertEqual(rows[0][4],19000)
        b,_,u=mp.adjust_splits('PLZL',a,self.p)
        self.assertEqual(a,b); self.assertFalse(u)
    def test_unverified_boundary(self):
        rows=[('2025-03-21',100,102,98,100,100),('2025-03-27',50,52,48,50,100)]
        a,_,u=mp.adjust_splits('PLZL',rows,self.p)
        self.assertTrue(u); self.assertEqual(a,rows)
    def test_allocation_no_fund_equity_concentration(self):
        c={'positions':{'SBER':10,'SBERP':10,'SBMM':100,'XACCSK':1},'cash_rub':10,'portfolio_snapshot_date':'2026-12-05'}
        a=mp.allocation(c,self.p,{'SBER':10,'SBERP':10,'SBMM':10,'XACCSK':200},lambda t:True,{},'2026-12-04')
        self.assertTrue(a['complete'])
        self.assertEqual(a['equity_count'],1)
        self.assertEqual(a['groups']['liquidity'],1010)
        self.assertEqual(a['groups']['real_estate'],200)
        self.assertNotIn('SBMM',a['issuer_overweights'])
        self.assertNotIn('SBERP',a['issuer_overweights'])
        self.assertAlmostEqual(sum(g['delta_rub'] for g in a['gaps'].values()),0)
    def test_no_fake_nav_unknown_or_unconfirmed_qty(self):
        c={'positions':{'T':10,'UNKNOWN':1},'cash_rub':10,'portfolio_snapshot_date':'2026-01-01'}
        a=mp.allocation(c,self.p,{'T':100,'UNKNOWN':100},lambda t:True,{},'2026-12-04')
        self.assertFalse(a['complete']); self.assertEqual(set(a['missing']),{'T','UNKNOWN'})
        self.assertFalse(a['gaps'])
    def test_fund_catalog(self):
        self.assertTrue(all(not v['qualified_only'] for v in self.p['real_estate'].values()))
        self.assertNotIn('RU000A104YX8',mp.universe({'positions':{},'watchlist':[]},self.p))

class IntradayTests(unittest.TestCase):
    def setUp(self):
        self.now=dt.datetime(2026,12,7,13,0,tzinfo=agent.MSK); self.p=mp.load_policy()
    def bar(self,minutes,low=98,high=102,close=100):
        end=self.now-dt.timedelta(minutes=minutes); begin=end-dt.timedelta(minutes=10)
        return (begin.isoformat(),100,high,low,close,100,end.isoformat(),10000)
    def test_delay_and_incomplete(self):
        cols=['begin','end','open','high','low','close','volume','value']
        good=['2026-12-07 12:20:00','2026-12-07 12:29:59',100,102,98,101,100,10000]
        bad=['2026-12-07 12:40:00','2026-12-07 12:49:59',100,102,98,101,100,10000]
        pages=[{'candles':{'columns':cols,'data':[good,bad]}},{'candles':{'columns':cols,'data':[]}}]
        r=intr.intraday_candles('SBER','shares','TQBR',10,self.now,15,lambda *a,**kw:pages.pop(0))
        self.assertEqual(len(r),1); self.assertTrue(intr.fresh(r,self.now,self.p))
        self.assertFalse(intr.fresh(r,self.now+dt.timedelta(hours=2),self.p))
    def test_cost_adjusted_rr(self):
        ratio,risk=intr.rr(100,96,110,.0035)
        self.assertGreater(risk,4); self.assertLess(ratio,2.5)
    def test_dedupe_and_conservative_exit(self):
        plan={'ticker':'SBER','rule':intr.RULE,'bar':self.bar(30)[6],'reference':100,'level':99,'max_entry':101,'stop':95,'target':110,'rr':2,'risk_budget_amount':None}
        with tempfile.TemporaryDirectory() as d:
            db=intr.init_db(Path(d)/'s.db')
            intr.persist_observations(db,'SBER',[self.bar(30)],plan,self.now)
            intr.persist_observations(db,'SBER',[self.bar(30)],plan,self.now)
            self.assertEqual(db.execute('SELECT count(*) FROM events').fetchone()[0],1)
            both=self.bar(20,low=94,high=111)
            intr.persist_observations(db,'SBER',[self.bar(30),both],None,self.now)
            self.assertEqual(db.execute('SELECT state FROM ideas').fetchone()[0],'INVALIDATED')
            self.assertEqual(db.execute('SELECT count(*) FROM events').fetchone()[0],2)
            db.close()
    def test_stale_data(self):
        self.assertFalse(intr.fresh([self.bar(60)],self.now,self.p))
        self.assertFalse(intr.fresh([self.bar(5)],self.now,self.p))
        self.assertIsNone(intr.research_plan('SBER',[],[],{},self.p))
    def test_unknown_eligibility(self):
        r={'securities':{'columns':['SECID','BOARDID','LOTSIZE'],'data':[['SBER','TQBR',10]]}}
        self.assertIsNone(intr.quote_spec('SBER','shares','TQBR',lambda *a,**k:r)['qualified'])
        r['securities']['columns'].append('QINVESTOR'); r['securities']['data'][0].append('N')
        self.assertEqual(intr.quote_spec('SBER','shares','TQBR',lambda *a,**k:r),{'lot':10,'qualified':False})

class ReplayTests(unittest.TestCase):
    def test_fill_next_open_and_stop_priority(self):
        now=dt.datetime(2026,12,7,13,0,tzinfo=agent.MSK)
        def row(minutes,o,h,l,c):
            b=now+dt.timedelta(minutes=minutes)
            return (b.isoformat(),o,h,l,c,100,(b+dt.timedelta(minutes=10)).isoformat(),10000)
        plan={'level':99,'max_entry':101,'stop':95,'target':110}
        # A pre-observation bar must never be treated as an executable entry.
        bars=[row(-10,100,110,94,100),row(10,100,111,94,100)]
        r=bt.simulate(plan,bars,now,.0035)
        self.assertEqual(r['state'],'STOP'); self.assertEqual(r['exit'],95)
        self.assertLess(r['return_pct'],-5)
        self.assertEqual(bt.simulate(plan,[row(10,103,112,101,110)],now,.0035)['state'],'NO_FILL')
    def test_qualification_description_fallback(self):
        answers=[{'securities':{'columns':['SECID','BOARDID','LOTSIZE'],'data':[['SBER','TQBR',10]]}},
                 {'description':{'columns':['name','value'],'data':[['SECID','SBER'],['ISQUALIFIEDINVESTORS',0]]}}]
        self.assertEqual(intr.quote_spec('SBER','shares','TQBR',lambda *a,**k:answers.pop(0)),{'lot':10,'qualified':False})
    def test_fund_nav_requires_fresh_source(self):
        p=mp.load_policy()
        cfg={'fund_disclosures':{'XACCSK':{'as_of':'2026-11-30','nav_per_unit':100,'source':'https://accent.ru/fonds/'}}}
        rows=mp.fund_review(cfg,p,{'XACCSK':{'close':90}},{'XACCSK':'2026-12-04'},lambda t:t=='XACCSK','2026-12-04')
        x=next(r for r in rows if r['ticker']=='XACCSK')
        self.assertAlmostEqual(x['discount_pct'],10)
        self.assertIsNone(x['cash_distribution_yield_pct'])
        rows=mp.fund_review(cfg,p,{'XACCSK':{'close':90}},{'XACCSK':'2027-04-04'},lambda t:t=='XACCSK','2027-04-04')
        self.assertIsNone(next(r for r in rows if r['ticker']=='XACCSK')['discount_pct'])

if __name__=='__main__': unittest.main()
