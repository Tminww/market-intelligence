"""Replay the intraday research rule on collected bars. Not live performance or proof of edge."""
from __future__ import annotations
import argparse
import bisect
import datetime as dt
import json
import math
import sqlite3
import statistics as st
from pathlib import Path
import agent
import intraday as intr
import market_policy as mp

def poll_time(end,delay):
    # first scheduled quarter-hour at/after the allowed delayed close
    ready=intr.candle_time(end)+dt.timedelta(minutes=delay)
    base=ready.replace(second=0,microsecond=0)
    if base<ready: base+=dt.timedelta(minutes=1)
    return base+dt.timedelta(minutes=(-base.minute)%15)

def simulate(plan,bars,observed_at,cost):
    """Fill at first observed next bar open, not historical signal close.
    If no fill in the allowed range or gap/wait is too large, discard.
    Stop has priority if target and stop occur in same candle.
    """
    eligible=[r for r in bars if intr.candle_time(r[0])>=observed_at]
    if not eligible: return None
    first=eligible[0]; start=intr.candle_time(first[0])
    if start-observed_at>dt.timedelta(minutes=60): return {'state':'NO_FILL','end':first[0]}
    entry=first[1]
    if not plan['level']<=entry<=plan['max_entry'] or not plan['stop']<entry<plan['target']:
        return {'state':'NO_FILL','end':first[0]}
    _,risk=intr.rr(entry,plan['stop'],plan['target'],cost)
    if risk<=0: return {'state':'NO_FILL','end':first[0]}
    for b in eligible:
        o,h,l=b[1:4]; bt=intr.candle_time(b[0])
        if bt>start+dt.timedelta(days=3):
            exit_price=o; state='TIME_EXIT'
        elif l<=plan['stop']:
            exit_price=min(o,plan['stop']); state='STOP'
        elif h>=plan['target']:
            exit_price=plan['target']; state='TARGET'
        else: continue
        pnl=exit_price-entry-(exit_price+entry)*cost
        return {'state':state,'entry':entry,'exit':exit_price,'return_pct':100*pnl/entry,'r':pnl/risk,'end':b[6]}
    return {'state':'OPEN','end':eligible[-1][6]}

def day_metrics(rows,t,p,day):
    cut=[r for r in rows if r[0]<str(day)]
    adjusted,_,uncertain=mp.adjust_splits(t,cut,p)
    m=agent.indicators(adjusted)
    turns=[r[4]*r[5] for r in adjusted[-20:] if r[5] is not None and r[5]>0]
    if m: m['median_turnover20']=st.median(turns) if len(turns)==20 else 0
    return {'valid':bool(adjusted and 0<(day-dt.date.fromisoformat(adjusted[-1][0])).days<=4),'date':adjusted[-1][0] if adjusted else None,'metrics':m,'split_uncertain':uncertain}

def replay(t,bars,hours,daily,benchmark,p,since):
    """Technical-only replay; no survivorship-free historical universe, historical broker access
    or complete dividend calendar. Only completed input bars available at decision time.
    """
    polls={}
    for i,b in enumerate(bars):
        when=poll_time(b[6],p['delay_minutes'])
        if when.date()>=since and 10<=when.hour<20:
            polls[when]=i
        elif when.date()>=since and when.hour==20 and when.minute==0: polls[when]=i
    hours_end=[intr.candle_time(h[6]) for h in hours]
    trades=[]; skip_until=None; cache={}
    for when,i in sorted(polls.items()):
        if skip_until and when<skip_until: continue
        rows=bars[max(0,i-100):i+1]
        if not intr.fresh(rows,when,p): continue
        if when.date() not in cache:
            cache[when.date()]=(day_metrics(daily,t,p,when.date()),day_metrics(benchmark,'IMOEX',p,when.date()))
        day,bm=cache[when.date()]
        b=bm['metrics']
        if not bm['valid'] or not day['valid'] or day['date']!=bm['date'] or b.get('ema20') is None or b['close']<b['ema20']*.98: continue
        end=bisect.bisect_right(hours_end,intr.candle_time(rows[-1][6]))
        plan=intr.research_plan(t,rows,hours[max(0,end-200):end],day,p)
        if not plan: continue
        # simulate only after the actual delayed scan, not at signal close.
        result=simulate(plan,bars[i+1:],when,p['round_trip_cost_each_side'])
        if result is None: continue
        result.update(ticker=t,observed=when.isoformat(),bar=plan['bar'])
        trades.append(result)
        skip_until=intr.candle_time(result['end'])
    return trades

def report(data_dir,config,days=60):
    p=mp.load_policy(config); now=dt.datetime.now(agent.MSK); since=now.date()-dt.timedelta(days=days)
    if not (data_dir/'signals.sqlite3').exists(): return 'Нет внутридневной истории. Сначала включите сбор.'
    market=sqlite3.connect(f"file:{data_dir/'market.sqlite3'}?mode=ro",uri=True)
    signals=sqlite3.connect(f"file:{data_dir/'signals.sqlite3'}?mode=ro",uri=True)
    results=[]; coverage=[]
    try:
        bm=config['benchmark']; daily_bm=agent.load_rows(market,bm['ticker'],bm['market'],bm['board'],now.date())
        for t in config['watchlist']:
            if mp.kind(t,p)!='equity': continue
            bars=intr.cached_bars(signals,t,10); hours=intr.cached_bars(signals,t,60)
            spec=config.get('instrument_overrides',{}).get(t,{'market':'shares','board':'TQBR'})
            daily=agent.load_rows(market,t,spec['market'],spec['board'],now.date())
            if bars: coverage.append(f"{t}: {bars[0][0][:10]}–{bars[-1][6][:10]}, 10m={len(bars)}, 60m={len(hours)}")
            if len(bars)<22 or len(hours)<40: continue
            results.extend(replay(t,bars,hours,daily,daily_bm,p,since))
    finally: market.close();signals.close()
    closed=[r for r in results if r['state'] in ('STOP','TARGET','TIME_EXIT')]
    gains=sum(max(0,r['r']) for r in closed); losses=-sum(min(0,r['r']) for r in closed)
    lines=[f'Исторический исследовательский replay {intr.RULE}; с {since}, модельные расходы {p["round_trip_cost_each_side"]:.3%} на сторону.',
           'Использованы только накопленные 10m/60m бары; задержка и следующая доступная цена учтены. Не портфельный бэктест и не реальные сделки. Текущий список тикеров создаёт survivorship bias; дивиденды, неполные сессии, спред и историческая доступность у брокера не полностью учтены.',
           f'Закрытых модельных сделок: {len(closed)}; без исполнения: {sum(r["state"]=="NO_FILL" for r in results)}; открытые/неопределённые: {sum(r["state"]=="OPEN" for r in results)}.']
    if closed:
        lines.append(f'Доля положительных: {sum(r["r"]>0 for r in closed)/len(closed):.1%}; средний результат {st.mean(r["r"] for r in closed):+.2f}R; profit factor '+(f'{gains/losses:.2f}' if losses>0 else 'н/д (нет отрицательных наблюдений)'))
        for t in sorted({r['ticker'] for r in closed}):
            trades=[r for r in closed if r['ticker']==t]
            lines.append(f'{t}: n={len(trades)}, среднее {st.mean(r["r"] for r in trades):+.2f}R')
    if len(closed)<30: lines.append('Малая выборка: статистическое преимущество НЕ подтверждено.')
    lines.extend(['','Покрытие данных:']+coverage)
    return '\n'.join(lines)

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',default='/etc/market-agent/config.json')
    parser.add_argument('--data-dir',default='/var/lib/market-agent')
    parser.add_argument('--days',type=int,default=60)
    args=parser.parse_args()
    if not 1<=args.days<=180: parser.error('days must be 1..180')
    cfg=json.loads(Path(args.config).read_text()); print(report(Path(args.data_dir),cfg,args.days))

if __name__=='__main__': main()
