#!/usr/bin/env python3
"""Read-only MOEX daily research starter. Python 3.11+, standard library only."""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import re
import sqlite3
import ssl
import statistics as st
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from zoneinfo import ZoneInfo
import market_policy as mp

MOEX = "https://iss.moex.com/iss"
MSK = ZoneInfo("Europe/Moscow")


def number(v):
    if v is None or v == "":
        return None
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def request_json(url, *, data=None, headers=None, attempts=1):
    # Never include URLs or exception messages in logs: Telegram URLs contain secrets.
    for i in range(attempts):
        try:
            req = urllib.request.Request(url, data=data, headers=headers or {"User-Agent": "PersonalMarketResearch/0.1"})
            ca = Path('/etc/market-agent/tls/ca-bundle.pem')
            context = ssl.create_default_context(cafile=str(ca)) if urllib.parse.urlparse(url).hostname == 'iss.moex.com' and ca.is_file() else None
            with urllib.request.urlopen(req, timeout=15, context=context) as response:
                raw = response.read(8 * 1024 * 1024 + 1)
            if len(raw) > 8 * 1024 * 1024:
                raise RuntimeError("response too large")
            result = json.loads(raw)
            if not isinstance(result, dict):
                raise ValueError("unexpected JSON structure")
            return result
        except urllib.error.HTTPError as e:
            reason = f"HTTP {e.code}"
            if e.code not in (429, 500, 502, 503, 504):
                raise RuntimeError(reason) from None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError, RuntimeError) as e:
            reason = type(e).__name__
        if i + 1 < attempts:
            time.sleep(2 ** i)
    raise RuntimeError(f"request failed: {reason}")


def table(payload, name):
    block = payload.get(name)
    if not isinstance(block, dict) or not isinstance(block.get("columns"), list) or not isinstance(block.get("data"), list):
        raise ValueError(f"missing/invalid ISS block: {name}")
    cols = block["columns"]
    return [dict(zip(cols, r)) for r in block["data"] if isinstance(r, list) and len(r) == len(cols)]


def safe_code(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,40}", value) or value in (".", ".."):
        raise ValueError("invalid instrument code")
    return value


def history(ticker, market, board, start, end, pause=.25, fetch=request_json):
    ticker, market, board = map(safe_code, (ticker, market, board))
    url = f"{MOEX}/history/engines/stock/markets/{market}/boards/{board}/securities/{ticker}.json"
    offset = 0
    rows = {}
    rejected = 0
    previous_dates = None
    for _ in range(100):
        query = urllib.parse.urlencode({"from": str(start), "till": str(end), "start": offset, "iss.meta": "off"})
        data = fetch(url + "?" + query, attempts=2)
        batch = table(data, "history")
        if not batch:
            break
        dates = tuple(str(r.get("TRADEDATE")) for r in batch)
        if dates == previous_dates:
            raise RuntimeError("ISS pagination repeated a page")
        previous_dates = dates
        for r in batch:
            d = str(r.get("TRADEDATE"))
            try:
                parsed = dt.date.fromisoformat(d)
                if not start <= parsed <= end or r.get("BOARDID", board) not in (board, None):
                    raise ValueError("date/board mismatch")
            except ValueError:
                rejected += 1
                continue
            o, h, l, c, volume = (number(r.get(k)) for k in ("OPEN", "HIGH", "LOW", "CLOSE", "VOLUME"))
            if c is None or c <= 0 or (volume is not None and volume < 0):
                rejected += 1
                continue
            if market == "shares" and (any(v is None or v <= 0 for v in (o, h, l)) or h < max(o, c) or l > min(o, c) or h < l):
                rejected += 1
                continue
            rows[d] = (d, o, h, l, c, volume)
        offset += len(batch)
        cursor = data.get("history.cursor")
        if isinstance(cursor, dict):
            cr = table(data, "history.cursor")
            total = number(cr[0].get("TOTAL")) if cr else None
            if total is not None and offset >= total:
                break
        if pause:
            time.sleep(pause)
    else:
        raise RuntimeError("ISS page safety limit reached")
    return sorted(rows.values()), rejected


def db_open(path):
    db = sqlite3.connect(path, timeout=15)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA busy_timeout=15000")
    db.executescript("""
    CREATE TABLE IF NOT EXISTS candles (
      ticker TEXT, market TEXT, board TEXT, day TEXT,
      open REAL, high REAL, low REAL, close REAL NOT NULL, volume REAL,
      fetched_at TEXT NOT NULL, PRIMARY KEY(ticker,market,board,day)
    );
    CREATE TABLE IF NOT EXISTS watch_events (
      ticker TEXT, day TEXT, rule TEXT, observed_close REAL, created_at TEXT,
      PRIMARY KEY(ticker,day,rule)
    );
    CREATE TABLE IF NOT EXISTS runs (
      run_id TEXT PRIMARY KEY, created_at TEXT, report_path TEXT, status TEXT
    );
    """)
    return db


def save_rows(db, ticker, market, board, rows):
    stamp = dt.datetime.now(dt.timezone.utc).isoformat()
    with db:
        db.executemany("INSERT INTO candles VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(ticker,market,board,day) DO UPDATE SET open=excluded.open,high=excluded.high,low=excluded.low,close=excluded.close,volume=excluded.volume,fetched_at=excluded.fetched_at", [(ticker, market, board, *r, stamp) for r in rows])


def load_rows(db, ticker, market, board, end, limit=650):
    return list(reversed(db.execute("SELECT day,open,high,low,close,volume FROM candles WHERE ticker=? AND market=? AND board=? AND day<=? ORDER BY day DESC LIMIT ?", (ticker, market, board, str(end), limit)).fetchall()))


def ema(values, period):
    if len(values) < period:
        return None
    x = st.mean(values[:period])
    a = 2 / (period + 1)
    for y in values[period:]:
        x += a * (y - x)
    return x


def ema_series(values, period):
    if len(values) < period:
        return []
    x = st.mean(values[:period]); out = [x]; a = 2 / (period + 1)
    for y in values[period:]:
        x += a * (y - x); out.append(x)
    return out


def wilder(values, n):
    if len(values) < n:
        return None
    x = st.mean(values[:n])
    for v in values[n:]:
        x = ((n-1)*x + v)/n
    return x


def rsi(prices, n=14):
    changes = [b-a for a,b in zip(prices, prices[1:])]
    gain = wilder([max(0, d) for d in changes], n)
    loss = wilder([max(0, -d) for d in changes], n)
    if gain is None or loss is None:
        return None
    if loss == 0:
        return 50.0 if gain == 0 else 100.0
    return 100 - 100/(1+gain/loss)


def atr(rows, n=14):
    ranges = []
    for prev, cur in zip(rows, rows[1:]):
        h,l,p = cur[2],cur[3],prev[4]
        if h is None or l is None:
            return None
        ranges.append(max(h-l, abs(h-p), abs(l-p)))
    return wilder(ranges, n)


def pct(a,b):
    return 100*(b/a-1) if a and a > 0 else None


def trailing_return(prices,n):
    return pct(prices[-n-1], prices[-1]) if len(prices) >= n+1 else None


def indicators(rows):
    p = [r[4] for r in rows]
    if not p:
        return {}
    e12,e26 = ema_series(p,12),ema_series(p,26)
    macds = [a-b for a,b in zip(e12[-len(e26):],e26)] if e26 else []
    macd = macds[-1] if macds else None
    signal = ema(macds,9)
    hist = macd-signal if macd is not None and signal is not None else None
    a = atr(rows)
    oldvol = [r[5] for r in rows[-21:-1]]
    rv = rows[-1][5]/st.mean(oldvol) if len(oldvol)==20 and all(v is not None and v>0 for v in oldvol) and rows[-1][5] is not None else None
    # Raw ISS quotes; a large price discontinuity may be a corporate action.
    jumps = [abs(b/a-1) for a,b in zip(p[-201:],p[-200:])] if len(p)>=201 else [abs(b/a-1) for a,b in zip(p,p[1:])]
    flag = any(x>=.20 for x in jumps)
    bbmid = st.mean(p[-20:]) if len(p)>=20 else None
    bbdev = st.pstdev(p[-20:]) if len(p)>=20 else None
    return {"close":p[-1],"ema20":ema(p,20) if len(p)>=60 else None,"ema50":ema(p,50) if len(p)>=150 else None,"ema200":ema(p,200) if len(p)>=400 else None,
            "rsi":rsi(p),"macd_hist":hist,"atr_pct":100*a/p[-1] if a is not None else None,"rvol":rv,
            "d1":trailing_return(p,1),"d5":trailing_return(p,5),"d21":trailing_return(p,21),"d63":trailing_return(p,63),
            "jump_flag":flag,"bb_lower":bbmid-2*bbdev if bbmid is not None else None,"bb_upper":bbmid+2*bbdev if bbmid is not None else None,
            "previous_high20":max((r[2] for r in rows[-21:-1]),default=None) if len(rows)>=21 and all(r[2] is not None for r in rows[-21:-1]) else None}


def return_map(rows):
    return {(a[0],b[0]): b[4]/a[4]-1 for a,b in zip(rows,rows[1:])}


def correlation(left,right,benchmark,n):
    """Strict same-start and same-end dates; no forward filling missing sessions."""
    a,b = return_map(left),return_map(right)
    keys = list(return_map(benchmark))[-n:]
    common = [k for k in keys if k in a and k in b]
    if len(common)!=n or n<3:
        return None,len(common)
    try:
        return st.correlation([a[k] for k in common],[b[k] for k in common]),len(common)
    except st.StatisticsError:
        return None,len(common)


def fmt(v, suffix="", decimals=2):
    return "н/д" if v is None else f"{v:,.{decimals}f}".replace(",", " ")+suffix


def candidate(m):
    # Research watch condition only. No validated trading edge or order generation.
    required = ("ema20","ema50","rsi","rvol","previous_high20")
    if m.get("jump_flag") or any(m.get(k) is None for k in required):
        return False
    return m["close"] > m["previous_high20"] and m["close"]>m["ema20"]>m["ema50"] and 50<=m["rsi"]<=75 and m["rvol"]>=1.5


def telegram(method, params=None, *, body=None, headers=None):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+",token):
        raise RuntimeError("TELEGRAM_BOT_TOKEN missing or invalid")
    if body is None:
        body = urllib.parse.urlencode(params or {}).encode()
        headers = {"Content-Type":"application/x-www-form-urlencoded"}
    result = request_json(f"https://api.telegram.org/bot{token}/{method}",data=body,headers=headers)
    if result.get("ok") is not True:
        raise RuntimeError("Telegram rejected request")
    return result.get("result")


def send_report(path, caption):
    chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not re.fullmatch(r"-?\d+",chat):
        raise RuntimeError("TELEGRAM_CHAT_ID missing or invalid")
    boundary = "market-"+uuid.uuid4().hex
    parts = []
    for name,value in (("chat_id",chat),("caption",caption[:900])):
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="{path.name}"\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n'.encode()+path.read_bytes()+b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    telegram("sendDocument",body=b"".join(parts),headers={"Content-Type":f"multipart/form-data; boundary={boundary}"})


def run(config, data_dir, no_telegram=False, handoff_dir=None):
    if handoff_dir is not None:
        (Path(handoff_dir)/"snapshot.json").unlink(missing_ok=True)
    now=dt.datetime.now(MSK)
    end=now.date()-dt.timedelta(days=1)  # intentionally exclude current incomplete calendar day in Moscow
    db=db_open(data_dir/"market.sqlite3")
    policy=mp.load_policy(config)
    watch=mp.universe(config,policy)
    benchmark=config["benchmark"]["ticker"]
    instruments={t:config.get("instrument_overrides",{}).get(t,{"market":"shares","board":"TQBR"}) for t in watch}
    instruments[benchmark]=config["benchmark"]
    errors={}; rejected={}; series={}; split_notes=[]; split_uncertain={}
    for ticker, spec in instruments.items():
        m,b=spec["market"],spec["board"]
        try:
            cached=load_rows(db,ticker,m,b,end)
            days=max(400,min(1800,int(config["history_days"])))
            start=dt.date.fromisoformat(cached[-1][0])-dt.timedelta(days=7) if len(cached)>=400 else end-dt.timedelta(days=days)
            fresh,bad=history(ticker,m,b,start,end,config.get("request_pause_seconds",.25))
            if bad:
                rejected[ticker]=bad
            if fresh:
                save_rows(db,ticker,m,b,fresh)
            else:
                errors[ticker]="ISS: нет записей в запрошенном диапазоне"
        except (ValueError,RuntimeError,sqlite3.Error) as e:
            errors[ticker]=str(e)[:160]
        raw=load_rows(db,ticker,m,b,end)
        series[ticker],notes,split_uncertain[ticker]=mp.adjust_splits(ticker,raw,policy)
        split_notes.extend(notes)
    bench=series[benchmark]
    bench_day=bench[-1][0] if bench else None
    bench_ok=bool(bench_day and benchmark not in errors and benchmark not in rejected and (end-dt.date.fromisoformat(bench_day)).days<=config.get("max_benchmark_age_days",4))
    metrics={t:indicators(rows) for t,rows in series.items()}
    for t,rows in series.items():
        if metrics[t]:
            trades=[r[4]*r[5] for r in rows[-20:] if r[5] is not None and r[5]>0]
            metrics[t]['median_turnover20']=st.median(trades) if len(trades)==20 else 0
            if split_uncertain[t]: metrics[t]['jump_flag']=True
    def valid(t):
        return bool(bench_ok and series[t] and series[t][-1][0]==bench_day and t not in errors and t not in rejected)
    report=["РОССИЙСКИЙ РЫНОК — исследовательский MVP",f"Время отчёта МСК: {now.isoformat(timespec='minutes')}",f"Запрошены дневные данные по {end} включительно; текущий день исключён.",f"Последняя свеча IMOEX: {bench_day or 'н/д'}; состояние источника: {'доступен' if bench_ok else 'не подтверждено'}. Торговый календарь отдельно не проверен.","Доходности ценовые, без дивидендов; только подтверждённые сплиты скорректированы в аналитической истории. Это наблюдения, не готовые сигналы для покупки.",""]
    report += ["РЫНОК",f"IMOEX {fmt(metrics[benchmark].get('close'))}; 1/5/21/63 сессии: "+" / ".join(fmt(metrics[benchmark].get(k),'%') for k in ('d1','d5','d21','d63')),"", "ПОРТФЕЛЬ"]
    cash=float(config["cash_rub"]); vals={}; stale=[]
    for t,q in config["positions"].items():
        m=metrics[t]; price=m.get("close")
        if price is not None and valid(t):
            vals[t]=price*float(q)
        else:
            stale.append(t)
        report.append(f"{t} x{q}: {fmt(vals.get(t),' ₽')} | цена {fmt(price)} | {series[t][-1][0] if series[t] else 'н/д'} | {'срез совпадает' if valid(t) else 'не подтверждён'}")
    fund=config.get("unresolved_fund")
    report.append(f"Рубли по снимку: {fmt(cash,' ₽')}. Количества: {config.get('portfolio_snapshot_date','н/д')}, не живой брокерский счёт.")
    if fund:
        report.append(f"Неопознанный фонд {fund['name']} x{fund['quantity']}: {fmt(fund['snapshot_value_rub'],' ₽')} только по старому снимку, не включён в текущую оценку.")
    known=sum(vals.values())+cash
    allocation=mp.allocation(config,policy,{t:m.get('close') for t,m in metrics.items()},valid,split_uncertain,bench_day)
    report.append(f"Подтверждённая по срезу часть модельного портфеля + исходные рубли: {fmt(allocation['nav'],' ₽')}. {'Полный NAV недоступен.' if not allocation['complete'] else 'Модельный NAV, без сверки всех корпоративных действий/денежных потоков.'}")
    if not allocation['complete']:
        report.append("Ребалансировка в точных лотах заблокирована: нет подтверждённой полной стоимости/спецификаций инструментов.")
    report.extend(mp.describe_allocation(allocation,policy))
    fund_review=mp.fund_review(config,policy,metrics,{t:r[-1][0] if r else None for t,r in series.items()},valid,bench_day)
    report.extend(mp.describe_funds(fund_review))
    report.extend(split_notes)
    try:
        from intraday import journal_summary
        report.extend(journal_summary(data_dir/'signals.sqlite3',now))
    except (OSError,ValueError,sqlite3.Error):
        report.append('Журнал внутридневных идей недоступен.')
    report += ["", "ТЕХНИКА | дата | цена | RSI14 | EMA20/50/200 | MACD hist | ATR% | RVOL | 5/21/63 сессии"]
    candidates=[]
    for t in watch:
        m=metrics[t]
        if not m:
            report.append(f"{t}: нет данных"); continue
        line=f"{t} {series[t][-1][0]} | {fmt(m['close'])} | {fmt(m['rsi'],decimals=1)} | "+"/".join(fmt(m[k]) for k in ('ema20','ema50','ema200'))+f" | {fmt(m['macd_hist'])} | {fmt(m['atr_pct'],'%')} | {fmt(m['rvol'])} | "+"/".join(fmt(m[k],'%') for k in ('d5','d21','d63'))
        if m['jump_flag']: line+=" | скачок ≥20%: проверить корпоративные действия"
        if not valid(t): line+=" | непроверенный срез"
        report.append(line)
        if mp.kind(t,policy)=='equity' and valid(t) and candidate(m):
            candidates.append(t)
            with db:
                db.execute("INSERT OR IGNORE INTO watch_events VALUES(?,?,?,?,?)",(t,series[t][-1][0],"raw_breakout20_v1",m['close'],now.isoformat()))
    report += ["", "КОРРЕЛЯЦИИ PEARSON | 5 / 21 / 63 сессии IMOEX", "Синхронные интервалы доходностей, требуются все N пар. Недельная корреляция шумна; не причинность."]
    cor_tickers=[benchmark,*config["positions"]]
    correlations=[]
    for i,a in enumerate(cor_tickers):
        for b in cor_tickers[i+1:]:
            items=[]
            for n in (5,21,63):
                r,count=correlation(series[a],series[b],bench,n) if bench_ok else (None,0)
                items.append(f"{fmt(r)} (n={count})")
                correlations.append({"left":a,"right":b,"window":n,"r":r,"n":count})
            report.append(f"{a}/{b}: "+" | ".join(items))
    report += ["", "НАБЛЮДЕНИЯ", ("Кандидаты на дополнительное исследование (пробой 20-дневного максимума, EMA20>EMA50, RSI 50–75, RVOL≥1,5): "+", ".join(candidates)) if candidates else "Нет кандидатов по экспериментальному правилу либо данные не подтверждены.", "Правило НЕ прошло бэктест и не учитывает отчётность, санкции, дивиденды, ликвидность и комиссии. Не совершать сделку только по этому условию.","", "КАЧЕСТВО ДАННЫХ"]
    report.extend([f"{t}: {e}" for t,e in errors.items()])
    report.extend([f"{t}: отклонено строк {n}" for t,n in rejected.items()])
    report += ["Источник: https://iss.moex.com/iss/ (history; выбранные board/market в конфиге). Ряды могут быть неполными; подтверждённые сплиты скорректированы в памяти, дивиденды не учтены.","Нет прямого доступа к Сберу, полного календаря корпоративных действий, фундаментального анализа, ОФЗ и новостей. Этот файл содержит только количественный срез. Корреляции только по акциям и индексу. Не финансовый консультант."]
    run_id=now.strftime("%Y%m%d-%H%M%S")+"-"+uuid.uuid4().hex[:6]
    path=data_dir/"reports"/f"market-{run_id}.txt"
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text("\n".join(report)+"\n",encoding="utf-8")
    status="PARTIAL" if any(not valid(t) for t in instruments) else "OK_RAW_DATA"
    with db:
        db.execute("INSERT INTO runs VALUES(?,?,?,?)",(run_id,now.isoformat(),str(path),status))
    db.close()
    if handoff_dir is not None:
        from llm_review import atomic_json
        configured=bool(config.get('portfolio_snapshot_date') or config['positions'] or fund)
        complete=allocation['complete']
        snapshot={"schema_version":1,"run_id":run_id,"generated_at":now.isoformat(),"as_of":bench_day,
                  "status":status,"benchmark":benchmark,"benchmark_ok":bench_ok,
                  "instruments":{t:{"date":series[t][-1][0] if series[t] else None,"count":len(series[t]),"valid":valid(t),"kind":mp.kind(t,policy),"split_uncertain":split_uncertain[t],"metrics":metrics[t],"error":errors.get(t),"rejected":rejected.get(t,0)} for t in instruments},
                  "portfolio":{"configured":configured,"complete":complete,"positions":{t:float(q) for t,q in config['positions'].items()},"snapshot_date":config.get('portfolio_snapshot_date'),"cash_rub":cash,"value_rub":allocation['nav'],"unresolved_fund":bool(fund),"max_weight_pct":policy['max_equity_weight']*100},
                  "allocation":allocation,"fund_research":fund_review,
                  "breakout_candidates":candidates,"correlations":correlations,
                  "limitations":["price returns; selected verified splits adjusted, no dividend adjustment","no fundamental or news data","no verified exchange calendar","experimental rules not backtested","portfolio is a static snapshot, not broker account"]}
        atomic_json(Path(handoff_dir)/"snapshot.json",snapshot)
    print(f"{status}: {path}; instruments={len(instruments)}, fetch_errors={len(errors)}, research_candidates={len(candidates)}")
    if not no_telegram:
        cap=f"📊 Российский рынок | {now.date()}\nСвеча IMOEX: {bench_day or 'н/д'}\nСтатус: {status}\nКандидаты для исследования: {', '.join(candidates) or 'нет'}\nОтчёт во вложении. Не торговая рекомендация."
        send_report(path,cap)
        print("Telegram: документ отправлен")
    return 0 if bench_ok else 2


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config",default="/etc/market-agent/config.json")
    parser.add_argument("--data-dir",default="/var/lib/market-agent")
    parser.add_argument("--no-telegram",action="store_true")
    parser.add_argument("--handoff-dir",type=Path,help="Write structured snapshot for separate reviewer; requires --no-telegram")
    parser.add_argument("--chat-ids",action="store_true",help="Print private chat IDs from pending bot updates; send /start first")
    parser.add_argument("--test-telegram",action="store_true")
    args=parser.parse_args()
    if args.chat_ids:
        updates=telegram("getUpdates",{"limit":100,"timeout":0})
        ids={u["message"]["chat"]["id"] for u in updates if u.get("message",{}).get("chat",{}).get("type")=="private"}
        print("Private chat IDs: "+(", ".join(map(str,sorted(ids))) or "none — send /start to the bot first"))
        return 0
    if args.test_telegram:
        chat=os.environ.get("TELEGRAM_CHAT_ID","").strip()
        if not re.fullmatch(r"-?\d+",chat): raise RuntimeError("TELEGRAM_CHAT_ID missing or invalid")
        telegram("sendMessage",{"chat_id":chat,"text":"✅ Market Agent: тест доставки"})
        print("Telegram: test sent"); return 0
    cfg=json.loads(Path(args.config).read_text(encoding="utf-8"))
    directory=Path(args.data_dir); directory.mkdir(parents=True,exist_ok=True)
    if args.handoff_dir is not None and not args.no_telegram:
        parser.error("--handoff-dir requires --no-telegram")
    return run(cfg,directory,args.no_telegram,args.handoff_dir)


if __name__=="__main__":
    try:
        sys.exit(main())
    except (RuntimeError,ValueError,OSError,sqlite3.Error) as e:
        print(f"Agent failed: {e}",file=sys.stderr)
        sys.exit(1)
