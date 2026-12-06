import datetime as dt
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import agent
import llm_review as llm


def sample():
    m=dict(close=115,ema20=110,ema50=105,ema200=100,rsi=64,rvol=1.6,atr_pct=2,d1=1,d5=3,d21=8,d63=10,jump_flag=False)
    row=dict(date='2026-12-04',count=450,valid=True,metrics=m,error=None,rejected=0)
    return dict(schema_version=1,run_id='20261206-080000-abcdef',generated_at='2026-12-06T08:00:00+03:00',as_of='2026-12-04',status='OK_RAW_DATA',benchmark='IMOEX',benchmark_ok=True,instruments={'IMOEX':dict(row),'SBER':dict(row)},portfolio=dict(configured=True,complete=True,positions={'SBER':10},cash_rub=100,value_rub=1250,max_weight_pct=12),breakout_candidates=['SBER'],correlations=[])


def selection(s):
    return dict(run_id=s['run_id'],priority_ids=['SBER:breakout'],risk_ids=['SBER:weight'],focus='WATCH')


class ReviewTests(unittest.TestCase):
    def test_valid_review_and_render(self):
        s=sample(); r=selection(s)
        self.assertEqual(llm.validate_review(r,llm.context(s)),r)
        text=llm.render(s,r)
        self.assertIn('SBER 115.00',text)
        self.assertIn('высокая доля',text)
        self.assertIn('ИИ: приоритеты',text)
        self.assertLessEqual(len(text.encode('utf-16-le'))//2,900)
    def test_invented_and_stale_review_rejected(self):
        s=sample(); c=llm.context(s)
        for changes in ({'priority_ids':['FAKE:trend']},{'run_id':'yesterday'},{'risk_ids':['unknown']},{'priority_ids':[]},{'focus':'BUY'},{'extra':10}):
            with self.subTest(changes=changes),self.assertRaises(ValueError):
                llm.validate_review(dict(selection(s),**changes),c)
    def test_unreliable_benchmark_blocks_candidates(self):
        s=sample(); s['benchmark_ok']=False; s['status']='PARTIAL'
        self.assertFalse(llm.context(s)['observations'])
        self.assertEqual(llm.context(s)['allowed_focus'],['WAIT_DATA'])
        self.assertIn('сигналы заблокированы',llm.render(s))
    def test_bad_rows_and_jumps_excluded(self):
        s=sample(); s['instruments']['SBER']['valid']=False
        self.assertFalse(llm.context(s)['observations'])
        s=sample(); s['instruments']['SBER']['metrics']=dict(s['instruments']['SBER']['metrics'],jump_flag=True)
        c=llm.context(s)
        self.assertFalse(c['observations']); self.assertIn('SBER:jump',c['risks'])
    def test_parse_jsonl_and_reject_tool_or_error(self):
        r=selection(sample()); text=json.dumps(r)
        event=json.dumps({'type':'text','part':{'text':text}})
        self.assertEqual(llm.parse_output('{"type":"step_start"}\n'+event),r)
        self.assertEqual(llm.parse_output(json.dumps({'type':'text','text':'```json\n'+text+'\n```'})),r)
        for bad in ('{"type":"tool_use"}','{"type":"error"}','', '{"type":"step_start"}'):
            with self.assertRaises(ValueError): llm.parse_output(bad+'\n'+event if bad.startswith('{"type":"tool') or bad.startswith('{"type":"error') else bad)
    def test_notify_fallback_stale_and_valid(self):
        s=sample()
        with tempfile.TemporaryDirectory() as d:
            root=Path(d); (root/'input').mkdir(); (root/'output').mkdir(); (root/'reports').mkdir()
            llm.atomic_json(root/'input'/'snapshot.json',s)
            (root/'reports'/f"market-{s['run_id']}.txt").write_text('quantitative report')
            with patch('agent.send_report') as send:
                self.assertEqual(llm.notify_stage(root,root),0)
                self.assertIn('механический обзор',send.call_args.args[1])
                llm.atomic_json(root/'output'/'review.json',dict(selection(s),run_id='stale'))
                llm.notify_stage(root,root)
                self.assertIn('механический обзор',send.call_args.args[1])
                llm.atomic_json(root/'output'/'review.json',selection(s))
                llm.notify_stage(root,root)
                self.assertIn('ИИ: приоритеты',send.call_args.args[1])
                self.assertEqual(send.call_count,3)
    def test_fake_opencode_process_no_telegram_env(self):
        s=sample()
        with tempfile.TemporaryDirectory() as d:
            binary=Path(d)/'opencode'; payload=json.dumps({'type':'text','part':{'text':json.dumps(selection(s))}})
            binary.write_text('#!/usr/bin/env python3\nimport os,sys\nassert "TELEGRAM_BOT_TOKEN" not in os.environ\nassert "--standalone" in sys.argv\nassert "--file" in sys.argv\nassert sys.argv[sys.argv.index("--model")+1] == "openai/gpt-6-luna#high"\nprint('+repr(payload)+')\n')
            binary.chmod(0o755)
            with patch.dict(os.environ,{'TELEGRAM_BOT_TOKEN':'test-secret','MARKET_LLM_MODEL':llm.MODEL}):
                self.assertEqual(llm.run_opencode(llm.context(s),binary,Path(d),timeout=10),selection(s))
    def test_collect_handoff(self):
        cfg={'positions':{'SBER':10},'watchlist':['SBER'],'benchmark':{'ticker':'IMOEX','market':'index','board':'SNDX'},'history_days':800,'cash_rub':100,'portfolio_snapshot_date':'2026-12-05'}
        def history(ticker,market,board,start,end,pause):
            return [((end-dt.timedelta(days=449-i)).isoformat(),100+i*.01,101+i*.01,99+i*.01,100+i*.01,1000) for i in range(450)],0
        with tempfile.TemporaryDirectory() as d,patch('agent.history',side_effect=history):
            root=Path(d); (root/'input').mkdir()
            self.assertEqual(agent.run(cfg,root,True,root/'input'),0)
            s=llm.load_snapshot(root)
            self.assertEqual(s['instruments']['SBER']['count'],450)
            self.assertTrue(s['portfolio']['complete'])
            self.assertEqual(len(s['correlations']),3)

if __name__=='__main__': unittest.main()
