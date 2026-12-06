import datetime as dt
import math
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import agent


def rows(prices):
    start=dt.date(2024,1,1)
    return [((start+dt.timedelta(days=i)).isoformat(),p,p+1,p-1,p,100) for i,p in enumerate(prices)]

class IndicatorsTest(unittest.TestCase):
    def test_constant(self):
        data=rows([100]*450)
        m=agent.indicators(data)
        self.assertAlmostEqual(m['ema200'],100)
        self.assertAlmostEqual(m['rsi'],50)
        self.assertAlmostEqual(m['macd_hist'],0)
        self.assertAlmostEqual(m['atr_pct'],2)
        self.assertAlmostEqual(m['rvol'],1)
        self.assertAlmostEqual(m['d21'],0)
    def test_wilder(self):
        self.assertAlmostEqual(agent.rsi([44.34,44.09,44.15,43.61,44.33,44.83,45.10,45.42,45.84,46.08,45.89,46.03,45.61,46.28,46.28]),70.464135,places=5)
        self.assertEqual(agent.rsi(list(range(1,21))),100)
        self.assertEqual(agent.rsi(list(range(21,1,-1))),0)
        self.assertIsNone(agent.rsi([100,101]))
    def test_ema_seed(self):
        self.assertAlmostEqual(agent.ema([1,2,3,4],3),3)
    def test_ema_warmup_and_jump(self):
        self.assertIsNone(agent.indicators(rows([100]*200))['ema200'])
        self.assertTrue(agent.indicators(rows([100]*400+[50]))['jump_flag'])
    def test_breakout_filter(self):
        m=dict(close=115,ema20=110,ema50=105,rsi=64,rvol=1.6,previous_high20=114,jump_flag=False)
        self.assertTrue(agent.candidate(m))
        m['jump_flag']=True
        self.assertFalse(agent.candidate(m))
    def test_correlation_sync(self):
        a=rows([100,102,105,104,108,109,113])
        b=rows([p*2 for p in [100,102,105,104,108,109,113]])
        r,n=agent.correlation(a,b,a,5)
        self.assertAlmostEqual(r,1)
        self.assertEqual(n,5)
        r,n=agent.correlation(a,b[:3]+b[4:],a,5)
        self.assertIsNone(r)
        self.assertLess(n,5)
    def test_correlation_constant(self):
        a=rows([100]*10)
        self.assertIsNone(agent.correlation(a,a,a,5)[0])

class StorageAndHistoryTest(unittest.TestCase):
    def test_upsert(self):
        with tempfile.TemporaryDirectory() as d:
            db=agent.db_open(Path(d)/'data.sqlite3')
            agent.save_rows(db,'SBER','shares','TQBR',rows([100,101]))
            agent.save_rows(db,'SBER','shares','TQBR',rows([100,102]))
            r=agent.load_rows(db,'SBER','shares','TQBR',dt.date(2024,1,3))
            self.assertEqual(len(r),2)
            self.assertEqual(r[-1][4],102)
            db.close()
    def test_pagination_and_reject(self):
        cols=['TRADEDATE','OPEN','HIGH','LOW','CLOSE','VOLUME']
        pages=[{'history':{'columns':cols,'data':[['2024-01-01',100,102,99,101,100]]},'history.cursor':{'columns':['TOTAL'],'data':[[2]]}},
               {'history':{'columns':cols,'data':[['2024-01-02',100,98,99,101,100]]},'history.cursor':{'columns':['TOTAL'],'data':[[2]]}}]
        urls=[]
        def fetch(url,**kwargs):
            urls.append(url)
            return pages.pop(0)
        r,n=agent.history('SBER','shares','TQBR',dt.date(2024,1,1),dt.date(2024,1,2),0,fetch)
        self.assertEqual(len(r),1)
        self.assertEqual(n,1)
        self.assertIn('start=1',urls[1])
    def test_repeated_page(self):
        def fetch(*args,**kwargs):
            return {'history':{'columns':['TRADEDATE','OPEN','HIGH','LOW','CLOSE','VOLUME'],'data':[['2024-01-01',100,102,99,101,100]]}}
        with self.assertRaises(RuntimeError):
            agent.history('SBER','shares','TQBR',dt.date(2024,1,1),dt.date(2024,1,2),0,fetch)
    def test_full_report_offline(self):
        cfg={'positions':{'SBER':10},'watchlist':['SBER'],'benchmark':{'ticker':'IMOEX','market':'index','board':'SNDX'},'history_days':800,'cash_rub':100,'unresolved_fund':{'name':'Fund','quantity':3,'snapshot_value_rub':100},'portfolio_snapshot_date':'2026-12-05'}
        def mock_history(ticker,market,board,start,end,pause):
            rr=[]
            for i in range(450):
                d=(end-dt.timedelta(days=449-i)).isoformat(); p=100+i*.01
                rr.append((d,p,p+1,p-1,p,1000))
            return rr,0
        with tempfile.TemporaryDirectory() as d,patch('agent.history',side_effect=mock_history):
            self.assertEqual(agent.run(cfg,Path(d),True),0)
            report=next((Path(d)/'reports').glob('*.txt')).read_text()
            self.assertIn('Полный NAV недоступен',report)
            self.assertIn('SBER/IMOEX' if False else 'IMOEX/SBER',report)
            self.assertIn('Ребалансировка в точных лотах заблокирована',report)

if __name__=='__main__': unittest.main()
