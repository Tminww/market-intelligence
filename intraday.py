"""Delayed intraday research, durable conditional ideas, alerts. Standard library only."""
from __future__ import annotations
import argparse
import datetime as dt
import json
import math
import os
import sqlite3
import time
import urllib.parse
from pathlib import Path
import agent
import market_policy as mp
from llm_review import read_json

MSK=agent.MSK
RULE='breakout10_trend60_v1'
MAX_PAGES=8
EXCHANGE=Path('/var/lib/market-agent-exchange')


def candle_time(v):
    x=dt.datetime.fromisoformat(str(v))
    return x.replace(tzinfo=MSK) if x.tzinfo is None else x.astimezone(MSK)


def intraday_candles(t,market,board,interval,now,delay,fetch=agent.request_json):
    """ISS supports 10m/60m, not native 15m. Never accept unfinished or too-recent bars."""
    if interval not in (10,60): raise ValueError('unsupported interval')
    t,market,board=map(agent.safe_code,(t,market,board))
    url=f'{agent.MOEX}/engines/stock/markets/{market}/boards/{board}/securities/{t}/candles.json'
    start=0; out={}; previous=None
    days=3 if interval==10 else 14
    cutoff=now-dt.timedelta(minutes=delay)
    for _ in range(MAX_PAGES):
        q=urllib.parse.urlencode({'from':str((now-dt.timedelta(days=days)).date()),'till':str(now.date()),'interval':interval,'start':start,'iss.meta':'off','iss.only':'candles'})
        block=agent.table(fetch(url+'?'+q,attempts=1),'candles')
        if not block: break
        keys=tuple(str(r.get('begin')) for r in block)
        if previous==keys: raise RuntimeError('repeated candle page')
        previous=keys; start+=len(block)
        for r in block:
            try: begin=candle_time(r['begin']); end=candle_time(r['end'])
            except (KeyError,ValueError,TypeError): continue
            if end<begin or end>cutoff or end-begin>dt.timedelta(minutes=interval) or begin.date()<(now-dt.timedelta(days=days)).date(): continue
            o,h,l,c,v,value=[agent.number(r.get(k)) for k in ('open','high','low','close','volume','value')]
            if any(x is None or x<=0 for x in (o,h,l,c,v,value)) or h<max(o,c) or l>min(o,c) or h<l: continue
            bar=(begin.isoformat(),o,h,l,c,v,end.isoformat(),value)
            if bar[0] in out and out[bar[0]]!=bar: raise RuntimeError('conflicting duplicate candle')
            out[bar[0]]=bar
    else: raise RuntimeError('intraday page limit')
    return sorted(out.values())


def fresh(rows,now,p):
    return bool(rows and candle_time(rows[-1][6]).date()==now.date() and dt.timedelta(minutes=p['delay_minutes'])<=now-candle_time(rows[-1][6])<=dt.timedelta(minutes=p['max_bar_age_minutes']))


def quote_spec(t,market,board,fetch=agent.request_json):
    url=f'{agent.MOEX}/engines/stock/markets/{agent.safe_code(market)}/boards/{agent.safe_code(board)}/securities/{agent.safe_code(t)}.json?iss.meta=off&iss.only=securities'
    rows=agent.table(fetch(url,attempts=1),'securities')
    row=next((x for x in rows if x.get('SECID')==t and x.get('BOARDID')==board),None)
    if not row: return {'lot':None,'qualified':None}
    lot=agent.number(row.get('LOTSIZE'))
    flag=str(row.get('QINVESTOR',row.get('ISQUALIFIEDINVESTORS',''))).upper()
    if flag not in ('Y','1','TRUE','YES','N','0','FALSE','NO'):
        try:
            desc=agent.table(fetch(f'{agent.MOEX}/securities/{agent.safe_code(t)}.json?iss.meta=off&iss.only=description',attempts=1),'description')
            d={str(x.get('name','')).upper():x.get('value') for x in desc}
            if str(d.get('SECID',t)).upper()==t.upper():
                flag=str(d.get('ISQUALIFIEDINVESTORS','')).upper()
        except (ValueError,RuntimeError,OSError,KeyError,TypeError):
            pass
    qualified=True if flag in ('Y','1','TRUE','YES') else False if flag in ('N','0','FALSE','NO') else None
    return {'lot':int(lot) if lot and lot.is_integer() and lot>0 else None,'qualified':qualified}


def rr(entry,stop,target,cost):
    risk=entry-stop+(entry+stop)*cost
    reward=target-entry-(entry+target)*cost
    return (reward/risk if risk>0 else 0),risk


def research_plan(t,rows,hours,day,p,nav=None,lot=None):
    """No entry assertion: the delayed close is merely the reference for a conditional idea."""
    if len(rows)<22 or len(hours)<40 or not day.get('valid'): return None
    m=day.get('metrics',{})
    if m.get('jump_flag') or day.get('split_uncertain'): return None
    if any(m.get(k) is None for k in ('close','ema20','ema50','rsi')): return None
    if not m['close']>m['ema20']>m['ema50'] or not 40<=m['rsi']<=75: return None
    prior=rows[-21:-1]; last=rows[-1]; hclose=[r[4] for r in hours]
    # The latest hourly candle must be known by the observation cutoff.
    hourly_ma=agent.ema(hclose,20)
    if hourly_ma is None or hclose[-1]<=hourly_ma: return None
    if sum(r[7] for r in rows[-6:])<p['min_hourly_turnover_rub']: return None
    if m.get('median_turnover20',0)<p['min_daily_turnover_rub']: return None
    resistance=max(r[2] for r in prior); entry=last[4]
    rv=last[5]/(sum(r[5] for r in prior)/len(prior))
    if not entry>resistance or rv<1.5: return None
    atr=agent.atr(rows[-60:])
    if not atr or entry-resistance>1.0*atr: return None
    stop=min(resistance-0.5*atr,min(r[3] for r in rows[-6:]),entry-1.5*atr)
    if stop<=0 or (entry-stop)/entry>.05: return None
    # Max reference entry: do not chase; increase target to allow for configured costs.
    max_entry=entry+.25*atr
    target=entry+max(2.8*(entry-stop), 3*(entry-stop)+6*entry*p['round_trip_cost_each_side'])
    ratio,risk=rr(max_entry,stop,target,p['round_trip_cost_each_side'])
    if ratio<p['min_reward_risk']: return None
    if (target-entry)/entry>.15: return None
    amount=None
    if nav and lot and lot>0:
        # Conditional research budget only; no actual cash or broker eligibility inferred.
        qty=min(math.floor(nav*p['research_risk_fraction']/risk/lot)*lot,math.floor(nav*p['max_equity_weight']/max_entry/lot)*lot)
        amount=qty*max_entry if qty>0 else 0
    return {'ticker':t,'rule':RULE,'bar':last[6],'reference':entry,'level':resistance,'max_entry':max_entry,'stop':stop,'target':target,'rr':ratio,'rvol':rv,'risk_budget_amount':amount,'lot':lot}


def init_db(path):
    db=sqlite3.connect(path,timeout=10)
    db.execute('PRAGMA journal_mode=WAL')
    db.executescript("""
    CREATE TABLE IF NOT EXISTS ideas(id TEXT PRIMARY KEY,ticker TEXT NOT NULL,rule TEXT NOT NULL,created TEXT NOT NULL,last_bar TEXT NOT NULL,state TEXT NOT NULL,payload TEXT NOT NULL);
    CREATE UNIQUE INDEX IF NOT EXISTS active_idea ON ideas(ticker,rule) WHERE state='WATCH';
    CREATE TABLE IF NOT EXISTS events(id TEXT PRIMARY KEY,created TEXT NOT NULL,message TEXT NOT NULL,sent_at TEXT);
    CREATE TABLE IF NOT EXISTS bars(ticker TEXT,interval INTEGER,begin TEXT,open REAL,high REAL,low REAL,close REAL,volume REAL,end TEXT,turnover REAL,PRIMARY KEY(ticker,interval,begin));
    """)
    return db


def cache_bars(db,t,interval,rows,now):
    with db:
        db.executemany('INSERT OR REPLACE INTO bars VALUES(?,?,?,?,?,?,?,?,?,?)',[(t,interval,*r) for r in rows])
        # Bounded retention; raw 10m/60m data make later replay possible.
        db.execute('DELETE FROM bars WHERE ticker=? AND interval=? AND end<?',(t,interval,(now-dt.timedelta(days=180)).isoformat()))


def cached_bars(db,t,interval):
    return db.execute('SELECT begin,open,high,low,close,volume,end,turnover FROM bars WHERE ticker=? AND interval=? ORDER BY begin',(t,interval)).fetchall()


def journal_summary(path,now):
    lines=['','ЖУРНАЛ УСЛОВНЫХ ИДЕЙ — НЕ реальные сделки']
    if not Path(path).exists(): return lines+['История ещё не накоплена.']
    db=sqlite3.connect(path,timeout=5)
    try:
        for days in (7,30):
            counts=dict(db.execute('SELECT state,count(*) FROM ideas WHERE created>=? GROUP BY state',((now-dt.timedelta(days=days)).isoformat(),)).fetchall())
            lines.append(f'{days} дней: '+(', '.join(f'{k}={v}' for k,v in sorted(counts.items())) if counts else 'нет идей'))
        for t,state,raw in db.execute("SELECT ticker,state,payload FROM ideas WHERE state='WATCH' ORDER BY created DESC LIMIT 6"):
            p=json.loads(raw)
            lines.append(f"{t}: наблюдение {p['level']:.2f}–{p['max_entry']:.2f}, отмена {p['stop']:.2f}, ориентир {p['target']:.2f}.")
        lines.append('Достижение ориентира не является прибылью: факт и цена исполнения неизвестны.')
        return lines
    finally: db.close()


def enqueue(db,key,now,msg):
    db.execute('INSERT OR IGNORE INTO events(id,created,message) VALUES(?,?,?)',(key,now.isoformat(),msg))


def advance_idea(plan,bars,now):
    """Tracks levels, not fills. Ambiguous same bar: conservative cancellation."""
    later=[r for r in bars if candle_time(r[6])>candle_time(plan['last_bar'])]
    for b in later:
        if b[3]<=plan['stop']: return 'INVALIDATED',b[6]
        if b[2]>=plan['target']: return 'TARGET_OBSERVED',b[6]
    if now-candle_time(plan['created'])>dt.timedelta(days=3):
        return 'EXPIRED',later[-1][6] if later else plan['last_bar']
    return 'WATCH',later[-1][6] if later else plan['last_bar']


def persist_observations(db,t,rows,plan,now,held_review=False):
    """Persist before delivery; dedupe repeated scans and avoid implied executed positions."""
    with db:
        active=db.execute("SELECT id,payload,last_bar,created FROM ideas WHERE ticker=? AND rule=? AND state='WATCH'",(t,RULE)).fetchone()
        if active:
            key,raw,last,created=active; prev=json.loads(raw)
            prev.update(last_bar=last,created=created)
            # If available history starts after last checked time, the path is unknown.
            if rows and candle_time(rows[0][0])>candle_time(last):
                state,checked='UNKNOWN',rows[-1][6]
            else: state,checked=advance_idea(prev,rows,now)
            db.execute('UPDATE ideas SET state=?,last_bar=? WHERE id=?',(state,checked,key))
            if state!='WATCH':
                label={'INVALIDATED':'условие отмены достигнуто; если покупал — проверить выход','TARGET_OBSERVED':'ценовой ориентир достигнут; если покупал — пересмотреть фиксацию','EXPIRED':'срок наблюдения истёк','UNKNOWN':'история неполная; результат неизвестен'}[state]
                enqueue(db,key+':'+state,now,f"🔔 {t}: {label}.\nСрез {checked} МСК. Модельная идея, факт сделки неизвестен.")
        elif plan:
            key=t+':'+RULE+':'+plan['bar']
            cur=db.execute('INSERT OR IGNORE INTO ideas VALUES(?,?,?,?,?,?,?)',(key,t,RULE,now.isoformat(),plan['bar'],'WATCH',json.dumps(plan,ensure_ascii=False,allow_nan=False)))
            if cur.rowcount:
                msg=(f"🟢 {t}: условная идея пробоя\n"
                    f"Свеча {plan['bar']} МСК (задержка ISS). Цена наблюдения {plan['reference']:.2f} ₽; зона {plan['level']:.2f}–{plan['max_entry']:.2f} ₽.\n"
                    f"Отмена {plan['stop']:.2f}; ориентир {plan['target']:.2f} ₽; R/R после модельных расходов {plan['rr']:.2f}.\n"
                    "Перепроверить текущую котировку, доступность в Сбере и риск; не догонять цену. Не исполненная сделка, стратегия не доказана.")
                if plan.get('risk_budget_amount') is not None: msg+=f"\nУсловный верхний размер по бюджету риска: {plan['risk_budget_amount']:.0f} ₽ (не учитывает фактические свободные деньги)."
                enqueue(db,key+':WATCH',now,msg)
        if held_review and rows:
            key=t+':held_review:'+now.date().isoformat()
            enqueue(db,key,now,f"⚠️ {t}: пересмотр имеющейся позиции — подтверждённое снижение ниже предыдущего внутридневного минимума на фоне слабого дневного тренда. Срез {rows[-1][6]}; не команда на продажу.")


def deliver(db,now,send=True):
    """At-least-once delivery: a crash after Telegram accepts may repeat an alert."""
    if not send: return
    chat=os.environ.get('TELEGRAM_CHAT_ID','').strip()
    if not chat or not chat.lstrip('-').isdigit(): raise RuntimeError('missing Telegram chat ID')
    cutoff=(now-dt.timedelta(hours=6)).isoformat()
    # Do not deliver old entries as live signals after an outage.
    with db: db.execute("UPDATE events SET sent_at='EXPIRED' WHERE sent_at IS NULL AND created<?",(cutoff,))
    events=db.execute('SELECT id,message FROM events WHERE sent_at IS NULL ORDER BY created,id LIMIT 8').fetchall()
    for key,msg in events:
        agent.telegram('sendMessage',{'chat_id':chat,'text':msg+'\nНе финансовый консультант.'})
        with db: db.execute('UPDATE events SET sent_at=? WHERE id=?',(now.isoformat(),key))


def run(config,data_dir,exchange=EXCHANGE,no_telegram=False,now=None):
    now=now or dt.datetime.now(MSK)
    p=mp.load_policy(config)
    try: s=read_json(exchange/'input'/'snapshot.json')
    except (OSError,ValueError): print('Intraday skipped: no daily snapshot'); return 0
    try: age=now-dt.datetime.fromisoformat(s['generated_at'])
    except (ValueError,KeyError): return 0
    if not s.get('benchmark_ok') or not dt.timedelta(0)<=age<=dt.timedelta(hours=36):
        print('Intraday skipped: outdated daily snapshot'); return 0
    db=init_db(data_dir/'signals.sqlite3')
    active={r[0] for r in db.execute("SELECT ticker FROM ideas WHERE state='WATCH'")}
    held=set(config['positions'])
    watch=list(dict.fromkeys([*sorted(active),*config['positions'],*config['watchlist']]))
    nav=s.get('allocation',{}).get('nav') if s.get('allocation',{}).get('complete') else None
    checked=errors=unknown_eligibility=0
    for t in watch:
        # Never use equity breakout rules for liquidity funds, RE funds or unknown instruments.
        if mp.kind(t,p)!='equity': continue
        spec=config.get('instrument_overrides',{}).get(t,{'market':'shares','board':'TQBR'})
        day=s['instruments'].get(t,{})
        try:
            rows=intraday_candles(t,spec['market'],spec['board'],10,now,p['delay_minutes'])
            cache_bars(db,t,10,rows,now)
            if not fresh(rows,now,p): continue
            checked+=1
            plan=None
            # Refresh hourly series at most once per 60 minutes per instrument, persist for replay.
            last_hour=db.execute('SELECT max(end) FROM bars WHERE ticker=? AND interval=60',(t,)).fetchone()[0]
            if not last_hour or now-candle_time(last_hour)>dt.timedelta(minutes=75):
                hours=intraday_candles(t,spec['market'],spec['board'],60,now,p['delay_minutes'])
                cache_bars(db,t,60,hours,now)
            hours=cached_bars(db,t,60)
            hours=[r for r in hours if candle_time(r[6])<=candle_time(rows[-1][6])][-200:]
            m=day.get('metrics',{})
            open_count=db.execute("SELECT count(*) FROM ideas WHERE state='WATCH'").fetchone()[0]
            if t not in active and t not in held and day.get('valid') and not m.get('jump_flag') and open_count<p.get('max_open_ideas',6) and mp.diversification_gate(t,config,p,s.get('allocation',{})):
                # Require the daily market not to be in a deep downtrend for new tactical entries.
                bm=s['instruments'][s['benchmark']]['metrics']
                if bm.get('ema20') is not None and bm.get('close',0)>=bm['ema20']*.98:
                    # Only query specifications for otherwise qualifying research ideas.
                    if research_plan(t,rows,hours,day,p):
                        q=quote_spec(t,spec['market'],spec['board'])
                        if q['qualified'] is False and q['lot']: plan=research_plan(t,rows,hours,day,p,nav,q['lot'])
                        elif q['qualified'] is None: unknown_eligibility+=1
                    # Unknown eligibility deliberately blocks entry alerts; can be researched manually.
            weak=bool(t in held and len(rows)>=21 and day.get('valid') and not m.get('jump_flag') and m.get('ema20') and m.get('ema50') and m['close']<m['ema20']<m['ema50'] and rows[-1][4]<min(r[3] for r in rows[-21:-1]))
            persist_observations(db,t,rows,plan,now,weak)
        except (OSError,ValueError,RuntimeError,sqlite3.Error,KeyError,TypeError) as e:
            errors+=1; print(f'{t}: intraday {type(e).__name__}')
        time.sleep(.15)
    deliver(db,now,not no_telegram)
    db.close()
    print(f'Intraday: {checked} fresh instruments; {errors} fetch/validation errors; {unknown_eligibility} otherwise qualifying ideas blocked by unknown eligibility. No fresh bars means no new alerts.')
    return 0


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',default='/etc/market-agent/config.json')
    parser.add_argument('--data-dir',default='/var/lib/market-agent')
    parser.add_argument('--no-telegram',action='store_true')
    args=parser.parse_args()
    return run(json.loads(Path(args.config).read_text()),Path(args.data_dir),no_telegram=args.no_telegram)

if __name__=='__main__': raise SystemExit(main())
