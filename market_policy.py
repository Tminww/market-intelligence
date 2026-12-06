"""Conservative research policy, split handling and diversification. No trading."""
from __future__ import annotations
import datetime as dt
import json
import math
from pathlib import Path

POLICY_FILE=Path(__file__).with_name('portfolio_policy.json')
CLASS_LABELS={'equity':'Акции','real_estate':'Коммерческая недвижимость','liquidity':'Резерв'}
SECTOR_LABELS={'oil':'Нефтегаз','metals':'Металлы','gold':'Золото','fertilizer':'Удобрения','finance':'Финансы','consumer':'Потребительский сектор','technology':'IT/сервисы','utilities':'Энергетика','telecom':'Телеком','unknown':'Не классифицировано'}
COMMODITIES={'oil','metals','gold','fertilizer'}


def load_policy(config=None):
    p=json.loads(POLICY_FILE.read_text(encoding='utf-8'))
    # Only numerical policy settings can be overridden locally; catalog is versioned.
    custom=(config or {}).get('research_policy',{})
    for k in ('target_weights','max_equity_weight','max_real_estate_fund_weight','max_real_estate_manager_weight','max_commodity_weight','research_risk_fraction','round_trip_cost_each_side','min_reward_risk','delay_minutes','max_bar_age_minutes','min_hourly_turnover_rub','min_daily_turnover_rub'):
        if k in custom: p[k]=custom[k]
    weights=p['target_weights']
    if set(weights)!=set(CLASS_LABELS) or any(not isinstance(v,(int,float)) or not 0<=v<=1 for v in weights.values()) or not math.isclose(sum(weights.values()),1,abs_tol=1e-8):
        raise ValueError('invalid research_policy.target_weights')
    for k in ('max_equity_weight','max_real_estate_fund_weight','max_real_estate_manager_weight','max_commodity_weight'):
        if not 0 < p[k] <= 1: raise ValueError('invalid '+k)
    if not 0 < p['research_risk_fraction'] <= .005 or not 0 <= p['round_trip_cost_each_side'] <= .03 or p['min_reward_risk'] < 2:
        raise ValueError('invalid research risk or costs')
    if not 15<=p['delay_minutes']<=120 or not p['delay_minutes']+10<=p['max_bar_age_minutes']<=180:
        raise ValueError('invalid freshness policy')
    return p


def kind(t,p):
    if t in p['real_estate']: return 'real_estate'
    if t in p['liquidity']: return 'liquidity'
    if t in p['sectors']: return 'equity'
    return 'unknown'


def universe(config,p):
    # Existing installation config remains unchanged; add the research-only fund catalog.
    existing=[*config['positions'],*config['watchlist']]
    extra=[t for t,m in p['real_estate'].items() if not m['qualified_only']]
    return list(dict.fromkeys(existing+extra))


def adjust_splits(t,rows,p):
    """Adjust price/volume in memory, never mutate raw SQLite or holding quantities.
    Apply only an independently documented split when the discontinuity corroborates it.
    A continuous boundary indicates already-adjusted prices; unknown boundaries are blocked.
    """
    out=list(rows); notes=[]; uncertain=False
    for e in sorted(p['splits'].get(t,[]),key=lambda x:x['day']):
        pre=[r for r in out if r[0]<e['day']]
        post=[r for r in out if r[0]>=e['day']]
        if not pre or not post: continue
        a,b=pre[-1],post[0]
        if (dt.date.fromisoformat(b[0])-dt.date.fromisoformat(e['day'])).days>7 or (dt.date.fromisoformat(e['day'])-dt.date.fromisoformat(a[0])).days>21:
            notes.append(f"{t}: граница сплита {e['day']} отсутствует"); uncertain=True; continue
        ratio=a[4]/b[4]; factor=e['factor']
        if .75<=ratio/factor<=1.25:
            out=[(r[0],*(v/factor if v is not None else None for v in r[1:5]),r[5]*factor if r[5] is not None else None) if r[0]<e['day'] else r for r in out]
            notes.append(f"{t}: история скорректирована 1:{factor} с {e['day']} ({e['source']})")
        elif .75<=ratio<=1.25:
            notes.append(f"{t}: история на границе {e['day']} уже непрерывна, повторная поправка не применена")
        else:
            notes.append(f"{t}: несогласованная граница сплита {e['day']}"); uncertain=True
    return out,notes,uncertain


def allocation(config,policy,prices,valid,uncertain,snapshot_day=None):
    p=policy; positions=config['positions']; cash=float(config['cash_rub'])
    configured=bool(config.get('portfolio_snapshot_date') or positions or config.get('unresolved_fund'))
    # Current market value is not a return series; an OLD price gap alone does not invalidate today's price.
    # A split after the last confirmed quantity snapshot, however, requires manual quantity confirmation.
    snap=config.get('portfolio_snapshot_date')
    unconfirmed=[t for t in positions if any(not snap or e['day']>snap for e in p['splits'].get(t,[]) if snapshot_day is None or e['day']<=snapshot_day)]
    missing=[t for t in positions if not valid(t) or prices.get(t) is None or kind(t,p)=='unknown' or t in unconfirmed or float(positions[t])<0]
    values={t:float(q)*prices[t] for t,q in positions.items() if t not in missing}
    complete=bool(configured and not missing and not config.get('unresolved_fund') and cash>=0)
    nav=sum(values.values())+cash
    groups=dict.fromkeys(CLASS_LABELS,0.0); groups['liquidity']=cash
    sectors={}; issuers={}; managers={}
    for t,v in values.items():
        k=kind(t,p); groups[k]+=v
        if k=='equity':
            sector=p['sectors'].get(t,'unknown'); sectors[sector]=sectors.get(sector,0)+v
            issuer=p['issuer_aliases'].get(t,t); issuers[issuer]=issuers.get(issuer,0)+v
        elif k=='real_estate':
            manager=p['real_estate'][t]['manager']; managers[manager]=managers.get(manager,0)+v
    result={'configured':configured,'complete':complete,'nav':nav,'values':values,'groups':groups,'missing':missing,'unconfirmed_quantity':unconfirmed,'targets':p['target_weights'],'equity_count':len(issuers),'desired_equity_count':p['desired_equity_count'],'warnings':[],'gaps':{},'issuer_overweights':{},'fund_overweights':{},'manager_overweights':{},'sector_gaps':[],'candidate_funds':[],'commodity_excess':None}
    if not complete or nav<=0:
        result['warnings'].append('Нельзя рассчитать точные доли/суммы: неполный или неподтверждённый портфель.')
        return result
    for k,v in groups.items():
        target=nav*p['target_weights'][k]
        result['gaps'][k]={'current_rub':v,'current_pct':100*v/nav,'target_pct':100*p['target_weights'][k],'delta_rub':target-v}
    for t,v in issuers.items():
        excess=v-nav*p['max_equity_weight']
        if excess>nav*.01: result['issuer_overweights'][t]=excess
    for t,v in values.items():
        if kind(t,p)=='real_estate' and v-nav*p['max_real_estate_fund_weight']>nav*.01:
            result['fund_overweights'][t]=v-nav*p['max_real_estate_fund_weight']
    for manager,v in managers.items():
        if v-nav*p['max_real_estate_manager_weight']>nav*.01: result['manager_overweights'][manager]=v-nav*p['max_real_estate_manager_weight']
    commodity=sum(sectors.get(k,0) for k in COMMODITIES)
    result['commodity_excess']=max(0,commodity-nav*p['max_commodity_weight'])
    # Diversification candidates, not a buy list. Common shares and prefs count as one issuer.
    for sector in ('finance','consumer','technology','utilities','telecom'):
        if sectors.get(sector,0)<nav*.04:
            candidates=[t for t,s in p['sectors'].items() if s==sector and t not in positions and p['issuer_aliases'].get(t,t) not in issuers]
            result['sector_gaps'].append({'sector':sector,'tickers':candidates})
    result['candidate_funds']=[t for t,m in p['real_estate'].items() if not m['qualified_only'] and t not in positions]
    return result


def describe_allocation(a,p):
    lines=['','СТРУКТУРА И РЕБАЛАНС — исследовательская цель, не распоряжение']
    if not a['complete'] or a['nav']<=0:
        lines.append('Точные доли заблокированы; проверить количества, классификацию и цены: '+(', '.join(a['missing']) or 'неполный снимок'))
    else:
        lines.append(f"Модельная стоимость {a['nav']:,.0f} ₽; акции разных эмитентов: {a['equity_count']} (ориентир {a['desired_equity_count'][0]}–{a['desired_equity_count'][1]}).")
        for k,g in a['gaps'].items():
            lines.append(f"{CLASS_LABELS[k]}: {g['current_pct']:.1f}% → {g['target_pct']:.0f}%; разница {g['delta_rub']:+,.0f} ₽")
        for t,x in a['issuer_overweights'].items(): lines.append(f"{t}: превышение рабочего лимита эмитента ~{x:,.0f} ₽; пересмотреть, не автоматическая продажа.")
        for t,x in a['fund_overweights'].items(): lines.append(f"{t}: превышение лимита отдельного фонда ~{x:,.0f} ₽.")
        for t,x in a['manager_overweights'].items(): lines.append(f"{t}: превышение лимита УК ~{x:,.0f} ₽.")
        if a['commodity_excess']>0: lines.append(f"Сырьевые отрасли: превышение общего ориентира ~{a['commodity_excess']:,.0f} ₽.")
        for gap in a['sector_gaps']: lines.append(f"Недостающий сектор {SECTOR_LABELS[gap['sector']]}: исследовать {', '.join(gap['tickers'])}.")
        lines.append('Разницы классов, эмитентов и сырьевой группы пересекаются; НЕ суммировать. Сначала пополнения/дивиденды, затем постепенные сокращения; сохранить резерв. Не считать SBMM свободными рублями.')
    lines += ['','КОММЕРЧЕСКАЯ НЕДВИЖИМОСТЬ — отдельный список исследования, не внутридневная торговля',
              f"Каталог проверен {p['checked']}; карточка MOEX не гарантирует доступность у Сбера/на ИИС. Для ЗПИФ необходима проверка тестирования и доступа. Перед покупкой проверить свежую СЧА на пай, дисконт/премию, арендные выплаты после расходов, долговую нагрузку, арендаторов, вакантность, срок фонда, комиссию УК, оборот и спред. Не сравнивать исторические выплаты с гарантированной доходностью."]
    for t,m in p['real_estate'].items():
        if not m['qualified_only']:
            lines.append(f"{t} — {m['name']} ({m['focus']}); MOEX: неквал на дату проверки. {m['source']} | {m['disclosure']}")
    return lines
