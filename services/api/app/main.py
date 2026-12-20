import asyncio, hashlib, secrets, json, csv, io, re
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D, localcontext
from urllib.parse import urlsplit
from fastapi import FastAPI, APIRouter, Request, Response, HTTPException, UploadFile, File, Form, Depends, Query
from fastapi.responses import FileResponse
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import OperationalError, TimeoutError as SATimeoutError
from .db import Session, Setting, Account, Batch, Event, Quote, Job, Audit, SavedReport, Instrument, request_owner, ledger_key, now, uid
from .config import DATABASE_URL, PRIVATE, ROOT
from .version import APP_VERSION
from .domain import FIELDS, validate, compute, number
from .local_mode import allowed_hosts, local_request, origin_allowed, require_local_owner, throttle
from .market import router as market_router, quote_status
from .market_data import router as market_chart_router
from .position_events import router as position_events_router
from .trade_import import router as trade_import_router
from .fx import router as fx_router, get_fx_rates
from .pnl_calendar import router as calendar_router
from .portfolio_live import router as portfolio_live_router
from .calendar_scheduler import calendar_lifespan
from .manual_holdings import (
    CashBalanceInput, save_cash_balance,
    AssetCode, LedgerExclusionInput, LinkInput, ManualBatch, ManualDeleteInput, ManualPreview,
    ManualQuoteVerifyInput, ManualReferenceQuoteInput,
    build_holding_view, delete_manual_holding, holding_history, parse_unassigned_currency,
    resolve_link_account, save_batch, save_link, save_manual_reference_quote, set_ledger_exclusion,
    validate_items, verify_manual_quotes,
)
from .portfolio_insights import build_portfolio_insights
from .news_desk import (
    build_news_overview,
    list_research_reports,
    load_legacy_sol_excerpt,
    require_active_owner,
)
from .instrument_resolver import (
    ResolveRequest,
    load_owner_profiles_for_resolve,
    resolve_instruments_with_profiles,
)
from .research_profiles import (
    ProfileBatchUpsertRequest,
    ProfilePatchInput,
    ProfilePreferencesInput,
    ProfileRebindRequest,
    get_profile_detail,
    list_profiles_snapshot,
    patch_profile,
    rebind_profile,
    update_profile_preferences,
    upsert_profiles_batch,
)
from sqlalchemy.dialects.postgresql import insert

app=FastAPI(title='持仓观测站',version=APP_VERSION,lifespan=calendar_lifespan)
app.add_middleware(TrustedHostMiddleware,allowed_hosts=allowed_hosts())
workspace_router=APIRouter()

@app.middleware('http')
async def local_only(request: Request, call_next):
    if not local_request(request):return Response('Localhost access only',status_code=403)
    if not origin_allowed(request):return Response('Origin rejected',status_code=403)
    context=request_owner.set('__no_owner__')
    try: result=await call_next(request)
    finally: request_owner.reset(context)
    result.headers['X-Content-Type-Options']='nosniff';result.headers['Cache-Control']='no-store'
    result.headers['X-Frame-Options']='DENY';result.headers['Referrer-Policy']='same-origin'
    return result

@app.exception_handler(ValueError)
async def validation_error(request, exc):
    from fastapi.responses import JSONResponse
    return JSONResponse({'detail':str(exc)},status_code=422)

def _db_unavailable_detail() -> str:
    port = urlsplit(DATABASE_URL).port
    port_hint = f'（端口 {port}）' if port else ''
    return (
        f'本地数据库{port_hint}未启动或暂时无法连接，请先运行「平台：初始化数据库」'
        '（scripts/setup.ps1）启动本地 PostgreSQL 后刷新页面。'
    )

@app.exception_handler(OperationalError)
@app.exception_handler(SATimeoutError)
async def database_unavailable_error(request, exc):
    from fastapi.responses import JSONResponse
    return JSONResponse({'detail': _db_unavailable_detail()}, status_code=503)

@app.get('/api/health')
def health():
    from .local_mode import resolve_local_owner
    from .portfolio_live import owner_fingerprint
    with Session() as s:s.execute(select(Setting.key).limit(1))
    oid = request_owner.get() or resolve_local_owner()
    return {
        'status':'ok',
        'version':APP_VERSION,
        'database':'postgresql',
        'mode':'local-single-user',
        'authentication':'none',
        'owner_fingerprint': owner_fingerprint(oid),
    }
def ledger(s,lock=False):
    key=ledger_key()
    s.execute(insert(Setting).values(key=key,value={'n':0}).on_conflict_do_nothing(index_elements=['key']))
    query=select(Setting).where(Setting.key==key)
    return s.scalar(query.with_for_update() if lock else query)
def account(s,aid):
    a=s.get(Account,aid)
    if not a:raise HTTPException(404,'账户不存在。')
    return a

def event_dict(e):
    return {k:e.occurred_at.astimezone(timezone.utc).isoformat() if k=='occurred_at' else str(getattr(e,k)) for k in FIELDS}|{'evidence':e.evidence,'batch_id':e.batch_id}

def all_rows(s,aid):return [event_dict(e) for e in s.scalars(select(Event).where(Event.account_id==aid,Event.active==1))]

def batch_dict(b):return {'id':b.id,'account_id':b.account_id,'filename':b.filename,'status':b.status,'version':b.version,'created_at':b.created_at.isoformat(),'payload':b.payload}

def snapshot(s,aid):
    if aid=='all':return portfolio_snapshot(s)
    a=account(s,aid);rows=all_rows(s,aid);quotes={}
    latest_event=max((datetime.fromisoformat(r['occurred_at']) for r in rows),default=None)
    instruments={i.symbol:i for i in s.scalars(select(Instrument).where(Instrument.account_id==aid))}
    for q in s.scalars(select(Quote).where(Quote.currency==a.currency).order_by(Quote.as_of.desc(),Quote.extra['retrieved_at'].as_string().desc().nulls_last())):
        instrument=instruments.get(q.symbol)
        if q.extra.get('retired_mapping') or q.extra.get('manual_reference_only'):continue
        if not q.instrument_id and instrument and instrument.mapping_revision:continue
        if q.instrument_id and (not instrument or q.instrument_id!=instrument.id):continue
        if q.symbol in quotes:continue
        quotes[q.symbol]={'price':str(q.price),'as_of':q.as_of.isoformat(),'source':q.source,'id':q.id,**q.extra,
                          **(quote_status(instrument,q) if instrument else {'delay_label':'已存参考价格','stale':True})}
    result=compute(rows,quotes,a.currency)
    result['ledger_version']=ledger(s).value['n']
    result['account']={'id':a.id,'name':a.name,'platform':a.platform,'currency':a.currency,'confirmed_at':a.confirmed_at}
    result['events']=sorted(rows,key=lambda r:r['occurred_at'],reverse=True)
    result['warnings']+=['统计范围为当前子账户；账户间划转不代表全平台新增投入。','尚无完整净值序列：TWR、最大回撤、夏普、年化波动率暂不计算。']
    if any(q.get('stale') for q in quotes.values()):result['warnings'].append('部分估值行情滞后或未关联自动来源，请关注价格时间与数据状态。')
    with localcontext() as ctx:
        ctx.prec=192
        total=D(result['known_value']);positions=result['positions']
        result['concentration']=str(max((D(p['value'])/total for p in positions if p['value'] is not None),default=D(0))) if total>0 and result['complete_valuation'] else None
        reason={'title':'收益从哪里来','market_appreciation':None,'trade_fee_drag':None,'change_24h':None,'opening_pnl':None,'notes':[]}
        if result['contributions'] and not result['sell_count'] and result['complete_valuation']:
            contribution=sum((D(x['pnl']) for x in result['contributions']),D(0))
            tradefees=sum((D(r['fee'])*D(r['price']) if r['fee_currency']==r['symbol'] else D(r['fee']) for r in rows if r['kind']=='BUY'),D(0))
            reason.update(market_appreciation=str(contribution+tradefees),trade_fee_drag=str(tradefees))
            reason['notes'].append('价格贡献按净持仓数量 ×（估值价－成交价）计算；再减买入手续费的成交时价值，与持仓浮盈勾稽。')
        if len(positions)==1:
            p=positions[0];q=p['quote']
            if q and q.get('open24h') and latest_event and latest_event<=datetime.fromisoformat(q['as_of'])-timedelta(hours=24):
                confirmed=datetime.fromisoformat(a.confirmed_at) if a.confirmed_at else None
                if confirmed and confirmed>=datetime.fromisoformat(q['as_of']):
                    change=D(p['quantity'])*(D(q['price'])-D(q['open24h']))
                    reason.update(change_24h=str(change),opening_pnl=str(D(p['pnl'])-change))
                    reason['notes'].append('24小时变化以该行情时点为终点，并依据已确认的持仓未变；不代表今天的收益。')
        reason['notes'].append('新闻只提供背景与可能解释；时间上的相关性不等于因果，不分配未经验证的“新闻贡献率”。')
        result['attribution']=reason
        asset_value=sum((D(p['value']) for p in positions if p['value'] is not None),D(0))
        result['scenarios']=[{'shock':x,'change':str(asset_value*D(x)/100),'nav':str(total+asset_value*D(x)/100)} for x in [-30,-20,-10,10,20,30]] if result['complete_valuation'] else []
    return result

def portfolio_snapshot(s):
    """One personal portfolio; source ledgers retain independent cash/cost histories."""
    sources=[snapshot(s,a.id) for a in s.scalars(select(Account).order_by(Account.platform,Account.id))]
    active=[d for d in sources if d['event_count']]
    with localcontext() as ctx:
        ctx.prec=192
        def combine(items,currency):
            result={}
            for key in ['cash','known_value','cost','realized','income','fees','net_invested','unrealized','total_pnl']:
                result[key]=str(sum((D(d[key]) for d in items),D(0))) if all(d[key] is not None for d in items) else None
            result['complete_valuation']=all(d['complete_valuation'] for d in items)
            for key in ['event_count','buy_count','sell_count']:result[key]=sum(d[key] for d in items)
            for key in ['positions','events','contributions']:
                result[key]=[{**r,'platform':d['account']['platform'],'source_name':d['account']['name'],'source_account_id':d['account']['id'],'currency':currency} for d in items for r in d[key]]
            result['events'].sort(key=lambda r:r['occurred_at'],reverse=True)
            result['currency']=currency
            result['cost_return']=str(D(result['unrealized'])/D(result['cost'])) if result['unrealized'] is not None and D(result['cost']) else None
            result['concentration']=None  # Different venues may use the same ticker for different instruments.
            result['warnings']=list(dict.fromkeys(n for d in items for n in d['warnings'] if '子账户' not in n))
            reason={k:(str(sum((D(d['attribution'][k]) for d in items),D(0))) if items and all(d['attribution'][k] is not None for d in items) else None) for k in ['market_appreciation','trade_fee_drag','change_24h','opening_pnl']}
            # 24h windows from different price timestamps must not be added together.
            if len(items)!=1:reason['change_24h']=None;reason['opening_pnl']=None
            reason['notes']=list(dict.fromkeys(n for d in items for n in d['attribution']['notes']))
            result['attribution']=reason
            asset_value=sum((D(p['value']) for p in result['positions'] if p['value'] is not None),D(0))
            result['scenarios']=[{'shock':x,'change':str(asset_value*D(x)/100),'nav':str(D(result['known_value'])+asset_value*D(x)/100)} for x in [-30,-20,-10,10,20,30]] if result['complete_valuation'] else []
            return result
        currencies=sorted({d['currency'] for d in active})
        groups=[combine([d for d in active if d['currency']==currency],currency) for currency in currencies]
        if len(groups)==1:result=dict(groups[0])
        else:
            result={'currency':'多币种','complete_valuation':all(g['complete_valuation'] for g in groups),
              **{key:None for key in ['cash','known_value','cost','realized','income','fees','net_invested','unrealized','total_pnl','cost_return','concentration']},
              **{key:sum(d[key] for d in active) for key in ['event_count','buy_count','sell_count']},
              **{key:[r for g in groups for r in g[key]] for key in ['positions','events','contributions']},
              'attribution':{'market_appreciation':None,'trade_fee_drag':None,'change_24h':None,'opening_pnl':None,'notes':['多币种按计价币分别归因，不将 USD、USDT、CNY 相加。']},'scenarios':[],
              'warnings':list(dict.fromkeys(n for g in groups for n in g['warnings']))}
        result['events'].sort(key=lambda r:r['occurred_at'],reverse=True)
        result.update(account={'id':'all','name':'我的投资账户','platform':'ALL','currency':result['currency'],'confirmed_at':None},
          ledger_version=ledger(s).value['n'],groups=groups,sources=sources,multi_currency=len(groups)>1)
        result['warnings']+=['所有平台属于同一个投资账户；保留来源用于凭证、费用与余额核对。','不同币种分栏展示；暂未折算全账户总资产或集中度。平台之间转账不能视为新增投入。']
        for d in active:
            if d['concentration'] is not None and D(d['concentration'])>D('.5'):
                result['warnings'].append(f"{d['account']['platform']} / {d['currency']} 来源的单一资产占比 {D(d['concentration'])*100:.2f}%，存在集中持仓风险；不是全账户占比。")
        return result

def account_response(account):
    return {
        'id': account.id, 'name': account.name, 'platform': account.platform,
        'currency': account.currency, 'confirmed_at': account.confirmed_at,
    }


@workspace_router.get('/api/accounts')
def accounts():
    with Session() as s:
        return [account_response(a) for a in s.scalars(select(Account).order_by(Account.name))]

class NewAccount(BaseModel):
    name:str=Field(min_length=1,max_length=100)
    platform:str=Field(pattern='^(OKX|moomoo|Alipay|Other)$')
    currency:str=Field(pattern='^[A-Z]{2,10}$')

@workspace_router.post('/api/accounts')
def add_account(body:NewAccount):
    with Session.begin() as s:
        a = Account(**body.model_dump())
        s.add(a)
        s.flush()
        return account_response(a)

@workspace_router.put('/api/portfolio/cash')
def portfolio_cash(body: CashBalanceInput):
    with Session.begin() as s:
        return save_cash_balance(s, body)


@workspace_router.get('/api/dashboard/{aid}')
def dashboard(aid:str):
    with Session() as s:
        data = snapshot(s, aid)
        if aid == 'all':
            holding_view = build_holding_view(s, data)
            data['holding_view'] = holding_view
            data['portfolio_insights'] = build_portfolio_insights(holding_view)
            data['fx_rates'] = get_fx_rates(s)
        return data


@workspace_router.post('/api/manual-holdings/preview')
def preview_manual_holdings(body: ManualPreview):
    with Session() as s:
        validate_items(s, body.items, all_rows)
        return {'saved': len(body.items)}


@workspace_router.post('/api/manual-holdings/batch')
def save_manual_holdings(body: ManualBatch):
    with Session.begin() as s:
        # Serialize current-version checks with other manual saves and ledger commits.
        ledger(s, True)
        return save_batch(s, body, all_rows)


@workspace_router.post('/api/manual-holdings/delete')
def remove_manual_holding(body: ManualDeleteInput):
    with Session.begin() as s:
        ledger(s, True)
        return delete_manual_holding(s, body, all_rows)


@workspace_router.post('/api/ledger-holdings/exclude')
def exclude_ledger_holding(body: LedgerExclusionInput):
    with Session.begin() as s:
        ledger(s, True)
        return set_ledger_exclusion(s, body, all_rows)


@workspace_router.post('/api/manual-holdings/quotes/verify')
def verify_manual_holding_quotes(body: ManualQuoteVerifyInput | None = None):
    throttle('manual-quote-verify:' + (request_owner.get() or 'legacy'), 10, 60)
    return verify_manual_quotes(Session, body.keys if body else None)


@workspace_router.post('/api/manual-holdings/reference-quotes')
def add_manual_reference_quote(body: ManualReferenceQuoteInput):
    with Session.begin() as s:
        ledger(s, True)
        return save_manual_reference_quote(s, body)


@workspace_router.get('/api/manual-holdings/{account_id}/{symbol:path}/history')
def get_manual_holding_history(account_id: str, symbol: AssetCode):
    with Session() as s:
        unassigned_currency = parse_unassigned_currency(account_id)
        if unassigned_currency is not None:
            return holding_history(s, None, symbol, account_id=account_id, currency=unassigned_currency)
        return holding_history(s, account(s, account_id), symbol)


@workspace_router.put('/api/holding-links')
def update_holding_link(body: LinkInput):
    with Session.begin() as s:
        target_account_id = resolve_link_account(s, body)
        ledger(s, True)
        return save_link(s, body, resolved_account_id=target_account_id)

@workspace_router.get('/api/batches')
def batches(aid:str='all'):
    with Session() as s:
        query=select(Batch)
        if aid!='all':account(s,aid);query=query.where(Batch.account_id==aid)
        result=[]
        for b in s.scalars(query.order_by(Batch.created_at.desc())):
            a=account(s,b.account_id)
            result.append({**batch_dict(b),'platform':a.platform,'currency':a.currency,'source_name':a.name})
        return result

def _normalize_tz_offset(raw: str | None) -> str | None:
    if raw is None:
        return None
    tz_s = raw.strip()
    if not tz_s:
        return None
    if tz_s == 'Z':
        tz_s = '+00:00'
    if not re.fullmatch(r'[+-](?:0\d|1[0-4]):[0-5]\d', tz_s):
        raise ValueError('时区偏移格式无效，请使用如 +08:00、-04:00 或 -05:00。')
    return tz_s


def _canonical_record_only_asset_key(
    symbol: str,
    currency: str,
    market: str | None,
    platform: str | None,
    *,
    asset_type: str | None = None,
) -> tuple[str, str, str]:
    """Return canonical `(asset_type, market, asset_key)` matching `manual_holdings` / `trade_import`."""
    sym = str(symbol or '').strip().upper()
    cur = str(currency or '').strip().upper()
    plat = str(platform or '').strip().upper()
    mkt = str(market or '').strip().upper()
    atype = str(asset_type or '').strip().lower()
    if atype == 'crypto' or mkt == 'CRYPTO' or plat == 'OKX':
        return 'crypto', 'CRYPTO', f'crypto:CRYPTO:{cur}:{sym}'
    if atype == 'fund' or mkt == 'FUND_CN' or plat == 'ALIPAY':
        return 'fund', 'FUND_CN', f'fund:FUND_CN:{cur}:{sym}'
    if not mkt:
        mkt = {
            'USD': 'US',
            'HKD': 'HK',
            'CNY': 'CN_SH',
            'MYR': 'MY',
            'JPY': 'JP',
            'GBP': 'GB',
        }.get(cur, 'US')
    eff_type = atype if atype in {'stock', 'etf'} else 'stock'
    return eff_type, mkt, f'{eff_type}:{mkt}:{cur}:{sym}'


def _apply_batch_timezone_payload(
    payload: dict,
    *,
    currency: str,
    tz_off: str | None,
    timezone_confirmed: bool | None,
) -> dict:
    """Apply timezone offset & confirmation idempotently from `raw_local_dt` without invalidating `reconciled`."""
    new_payload = dict(payload or {})
    if tz_off:
        updated_rows = []
        for r in new_payload.get('rows') or []:
            ev = dict(r.get('evidence') if isinstance(r.get('evidence'), dict) else {})
            item = {**r, 'evidence': ev}
            raw_local = ev.get('raw_local_dt')
            if isinstance(raw_local, str) and raw_local.strip():
                item['occurred_at'] = raw_local.strip() + tz_off
            elif isinstance(item.get('occurred_at'), str) and item['occurred_at'].strip():
                raw_wall = re.sub(r'(?:Z|[+-]\d{2}:\d{2})$', '', item['occurred_at'].strip())
                ev['raw_local_dt'] = raw_wall
                item['occurred_at'] = raw_wall + tz_off
            vrow = validate(item, currency)
            if ev.get('raw_local_dt'):
                merged_ev = dict(vrow.get('evidence') or {})
                merged_ev['raw_local_dt'] = ev['raw_local_dt']
                vrow['evidence'] = merged_ev
            updated_rows.append(vrow)
        new_payload['rows'] = updated_rows
        new_payload['timezone_offset'] = tz_off
        if isinstance(new_payload.get('closing_at'), str) and new_payload['closing_at'].strip():
            raw_close = new_payload.get('raw_closing_at')
            if not isinstance(raw_close, str) or not raw_close:
                raw_close = re.sub(r'(?:Z|[+-]\d{2}:\d{2})$', '', new_payload['closing_at'].strip())
                new_payload['raw_closing_at'] = raw_close
            new_payload['closing_at'] = raw_close + tz_off
    if timezone_confirmed is not None:
        new_payload['timezone_confirmed'] = bool(timezone_confirmed)
    return new_payload


async def _store_upload_batch(aid: str, file: UploadFile, *, signal_worker: bool = True) -> dict:
    from pathlib import Path
    suffix = Path(file.filename or '').suffix.lower()
    if suffix not in {'.csv', '.xlsx', '.pdf', '.png', '.jpg', '.jpeg', '.webp'}:
        raise HTTPException(422, '请选择CSV/XLSX/PDF/PNG/JPG/WebP文件；ZIP请先解压。')
    blob = await file.read(20 * 1024 * 1024 + 1)
    if not blob or len(blob) > 20 * 1024 * 1024:
        raise HTTPException(422, '文件须为1字节至20MB。')
    digest = hashlib.sha256(blob).hexdigest()
    with Session.begin() as s:
        account(s, aid)
        ledger(s, True)
        existing = s.scalar(select(Batch).where(Batch.account_id == aid, Batch.sha256 == digest))
        if existing:
            return batch_dict(existing)
        key = uid() + suffix
        folder = PRIVATE / 'uploads'
        folder.mkdir(exist_ok=True)
        (folder / key).write_bytes(blob)
        b = Batch(account_id=aid, filename=Path(file.filename).name[:255], sha256=digest, storage_key=key)
        s.add(b)
        s.flush()
        s.add(Job(batch_id=b.id))
        res = batch_dict(b)
    if signal_worker:
        from .import_jobs import signal_import_job_ready
        signal_import_job_ready()
    return res


@workspace_router.post('/api/import-source')
async def upload_source(
    file: UploadFile = File(...),
    platform: str = Form(...),
    currency: str = Form(...),
    sync_parse: bool = Form(default=False),
    auto_commit: bool = Form(default=False),
    commit_mode: str = Form(default='auto'),
    timezone_offset: str | None = Form(default=None),
    timezone_confirmed: bool = Form(default=False),
):
    # UI asks only which platform a statement came from, never asks to create accounts.
    if platform not in {'OKX', 'moomoo', 'Alipay', 'Other'} or not re.fullmatch('[A-Z]{2,10}', currency):
        raise ValueError('请选择有效的平台来源与计价币。')
    eff_commit_mode_pref = (commit_mode or 'auto').strip().lower()
    if eff_commit_mode_pref not in {'auto', 'ledger', 'record_only'}:
        raise ValueError('导入模式仅支持 auto、ledger 或 record_only。')
    tz_off = _normalize_tz_offset(timezone_offset)
    want_sync = bool(sync_parse or auto_commit)

    with Session.begin() as s:
        ledger(s, True)
        matches = list(s.scalars(select(Account).where(Account.platform == platform, Account.currency == currency).order_by(Account.id)))
        canonical = {'OKX': 'okx', 'moomoo': 'moomoo', 'Alipay': 'alipay'}.get(platform)
        a = next((a for a in matches if a.id == canonical), matches[0] if matches else None)
        if a is None:
            a = Account(name=f'{platform} · {currency}', platform=platform, currency=currency)
            s.add(a)
            s.flush()
        aid = a.id

    res = await _store_upload_batch(aid, file, signal_worker=not want_sync)
    if not want_sync:
        return res

    bid = res['id']
    if res.get('status') == 'queued':
        from .import_jobs import run_import_job_for_batch, signal_import_job_ready
        ran = await asyncio.to_thread(run_import_job_for_batch, bid)
        if not ran:
            signal_import_job_ready()

    auto_committed = False
    resolved_mode: str | None = None
    commit_result: dict | None = None
    skipped_reason: str | None = None

    with Session.begin() as s:
        if auto_commit:
            ledger(s, True)
        b = get_batch(s, bid, True)
        acct = account(s, b.account_id)
        if b.status == 'review' and (tz_off is not None or timezone_confirmed):
            b.payload = _apply_batch_timezone_payload(
                b.payload,
                currency=acct.currency,
                tz_off=tz_off,
                timezone_confirmed=True if timezone_confirmed else None,
            )
            b.version += 1
        if auto_commit and b.status == 'review':
            parser_name = (b.payload.get('statement_summary') or {}).get('parser')
            eff_mode = (
                ('record_only' if parser_name == 'moomoo_english_pdf' else 'ledger')
                if eff_commit_mode_pref == 'auto'
                else eff_commit_mode_pref
            )
            resolved_mode = eff_mode
            try:
                with s.begin_nested():
                    commit_result = _commit_batch_in_session(s, b, eff_mode)
                auto_committed = True
            except ValueError as exc:
                skipped_reason = str(exc)
        elif b.status == 'committed':
            resolved_mode = b.payload.get('commit_mode', 'ledger')
        out = {
            **batch_dict(b),
            'platform': acct.platform,
            'currency': acct.currency,
            'source_name': acct.name,
            'auto_committed': auto_committed,
            'commit_mode': resolved_mode,
            'commit_result': commit_result,
            'auto_commit_skipped_reason': skipped_reason,
        }
    return out


@workspace_router.post('/api/import/{aid}')
async def upload(aid: str, file: UploadFile = File(...)):
    return await _store_upload_batch(aid, file, signal_worker=True)

def get_batch(s,bid,lock=False):
    query=select(Batch).where(Batch.id==bid)
    if lock:query=query.with_for_update()
    b=s.scalar(query)
    if not b:raise HTTPException(404,'批次不存在。')
    return b

@workspace_router.get('/api/batches/{bid}/source')
def source(bid:str):
    with Session() as s:
        b=get_batch(s,bid);return FileResponse(PRIVATE/'uploads'/b.storage_key,filename=b.filename,content_disposition_type='inline')

class Review(BaseModel):
    version:int
    rows:list[dict]=Field(max_length=10000)
    timezone_confirmed:bool|None=None
    timezone_offset:str|None=None
    reconciliation_acknowledged:bool|None=None

@workspace_router.put('/api/batches/{bid}')
def review(bid:str,body:Review):
    import re
    tz_off = None
    if body.timezone_offset is not None:
        tz_s = body.timezone_offset.strip()
        if tz_s == 'Z': tz_s = '+00:00'
        if not re.fullmatch(r'[+-](?:0\d|1[0-4]):[0-5]\d', tz_s):
            raise ValueError('时区偏移格式无效，请使用如 +08:00、-04:00 或 -05:00。')
        tz_off = tz_s
    with Session.begin() as s:
        b=get_batch(s,bid,True)
        if b.status not in {'review','failed'} or b.version!=body.version:raise HTTPException(409,'批次状态或版本已变化，请刷新。')
        a=account(s,b.account_id)
        prev_rows = b.payload.get('rows', [])
        original={r.get('source_id'):r.get('evidence',{}) for r in prev_rows}
        prepared=[]
        for r in body.rows:
            ev = dict(original.get(r.get('source_id'),{'manual':True}))
            item={**r,'evidence':ev}
            if tz_off:
                raw_local = ev.get('raw_local_dt')
                if isinstance(raw_local, str) and raw_local.strip():
                    # Always convert from ORIGINAL naive wall-clock timestamp so repeated saves are 100% idempotent!
                    item['occurred_at'] = raw_local.strip() + tz_off
                elif isinstance(item.get('occurred_at'), str) and item['occurred_at'].strip():
                    oa = item['occurred_at'].strip()
                    raw_wall = re.sub(r'(?:Z|[+-]\d{2}:\d{2})$', '', oa)
                    ev['raw_local_dt'] = raw_wall
                    item['occurred_at'] = raw_wall + tz_off
            prepared.append(validate(item, a.currency))
        # Detect substantive edits (excluding pure tz offset rewrites) to invalidate stale `reconciled=True`!
        def _row_sig(lst):
            return [
                (r.get('source_id'), r.get('kind'), r.get('symbol'), r.get('currency'),
                 str(D(str(r.get('quantity') or '0'))), str(D(str(r.get('price') or '0'))), str(D(str(r.get('fee') or '0'))))
                for r in lst
            ]
        rows_modified = _row_sig(prepared) != _row_sig(prev_rows)
        new_payload={**b.payload,'rows':prepared,'issues':[]}
        if rows_modified:
            new_payload['rows_modified'] = True
            new_payload['reconciled'] = False
            new_payload['reconciliation_acknowledged'] = bool(body.reconciliation_acknowledged)
            if not body.reconciliation_acknowledged:
                cur_ri = list(new_payload.get('reconciliation_issues') or [])
                msg = '候选记录已人工修改，原账单自动对账结果已失效，请确认核对无误后勾选人工复核。'
                if msg not in cur_ri:
                    cur_ri.append(msg)
                new_payload['reconciliation_issues'] = cur_ri
        elif body.reconciliation_acknowledged is not None:
            new_payload['reconciliation_acknowledged'] = bool(body.reconciliation_acknowledged)
        if tz_off:
            new_payload['timezone_offset'] = tz_off
            raw_close = new_payload.get('raw_closing_at')
            if isinstance(new_payload.get('closing_at'), str) and new_payload['closing_at'].strip():
                if not isinstance(raw_close, str) or not raw_close:
                    raw_close = re.sub(r'(?:Z|[+-]\d{2}:\d{2})$', '', new_payload['closing_at'].strip())
                    new_payload['raw_closing_at'] = raw_close
                new_payload['closing_at'] = raw_close + tz_off
        if body.timezone_confirmed is not None:
            new_payload['timezone_confirmed'] = bool(body.timezone_confirmed)
        b.payload=new_payload;b.version+=1;b.status='review'
        s.add(Audit(action='review',target=bid,details={'version':b.version,'rows':prepared,'timezone_confirmed':new_payload.get('timezone_confirmed'),'rows_modified':rows_modified}))
        return batch_dict(b)

@workspace_router.post('/api/batches/{bid}/retry')
def retry_batch(bid:str):
    from .import_jobs import retry_failed_batch, signal_import_job_ready
    with Session.begin() as s:
        # Read-only existence/owner check FIRST so helper preserves strict Job -> Batch lock order!
        get_batch(s,bid,False)
        try:
            retry_failed_batch(s,bid)
        except ValueError as exc:
            raise HTTPException(409,str(exc)) from exc
        b=get_batch(s,bid,False)
        res=batch_dict(b)
    signal_import_job_ready()
    return res

@workspace_router.delete('/api/batches/{bid}')
def delete_batch(bid:str):
    from .import_jobs import finalize_deleted_batch_file, safe_delete_uncommitted_batch
    uploads_dir = PRIVATE / 'uploads'
    with Session.begin() as s:
        ledger(s,True)
        # Read-only existence/owner check FIRST so helper preserves strict Job -> Batch lock order!
        get_batch(s,bid,False)
        try:
            res = safe_delete_uncommitted_batch(s,bid,uploads_dir=uploads_dir)
        except ValueError as exc:
            raise HTTPException(409,str(exc)) from exc
    # Strictly unlink physical file ONLY AFTER DB commit succeeds!
    return finalize_deleted_batch_file(res, uploads_dir=uploads_dir)

def _check_batch_review_gates(b):
    if b.payload.get('issues'):
        raise ValueError('请修正解析问题并保存核对结果。')
    if b.payload.get('requires_timezone_confirm') and not b.payload.get('timezone_confirmed'):
        raise ValueError('原文件未标注明确时区，请在核对弹窗中勾选确认原账单时区后再入账。')
    recon_issues = b.payload.get('reconciliation_issues') or []
    if recon_issues and not b.payload.get('reconciliation_acknowledged'):
        raise ValueError('账单存在未平账或核对差异，禁止静默入账：' + '；'.join(str(x) for x in recon_issues[:3]))

def candidate(s,b,*,mode:str='ledger'):
    a=account(s,b.account_id)
    rows=[validate(r,a.currency) for r in b.payload.get('rows',[])]
    if not rows:raise ValueError('请先补充有效流水。')
    _check_batch_review_gates(b)
    if mode == 'record_only':
        # Check idempotency against existing `pos_actions` AND active ledger `Event` rows without touching cash/holdings!
        from .position_events import load_position_actions
        owner = request_owner.get() or 'legacy'
        existing_actions = [x for x in load_position_actions(s, owner) if not x.get('reverted')]
        existing_refs = {str(act.get('external_ref') or '') for act in existing_actions if act.get('external_ref')}
        active_ev_refs = {
            str(e.source_id)
            for e in s.scalars(select(Event).where(Event.account_id == a.id, Event.active == 1))
        }
        seen_batch: set[str] = set()
        new_rows = []
        dup_cnt = 0
        for r in rows:
            sid = r['source_id']
            if sid in seen_batch:
                raise ValueError(f'同一批次记录ID重复（{sid}），禁止重复导入。')
            seen_batch.add(sid)
            if r['kind'] not in {'BUY', 'SELL'}:
                raise ValueError(f'record_only 模式仅支持 BUY/SELL 成交记录，已拒绝非成交类型：{r["kind"]}（{sid}）。')
            if sid in existing_refs or sid in active_ev_refs:
                dup_cnt += 1
            else:
                new_rows.append(r)
        return new_rows, {
            'mode': 'record_only',
            'new_count': len(new_rows),
            'duplicate_count': dup_cnt,
            'cash': None,
            'positions': [],
            'note': '仅记录交易明细（不改持仓与现金，不虚构入金），可随时在交易记录页面查阅。',
        }
    existing={e.source_id:e for e in s.scalars(select(Event).where(Event.account_id==a.id))}
    new=[];seen=set();duplicates=0
    for r in rows:
        key=r['source_id']
        if key in seen:raise ValueError('同一批次记录ID重复，请先核对。')
        seen.add(key)
        if key in existing:
            e=existing[key];old=event_dict(e)
            identical=all(D(old[k])==D(r[k]) if k in {'quantity','price','fee'} else old[k]==r[k] for k in FIELDS)
            if not identical or not e.active:raise ValueError(f'记录 {key} 与既有记录冲突或已被撤销，请人工核对来源ID。')
            duplicates+=1
        else:new.append(r)
    combined=all_rows(s,a.id)+new
    result=compute(combined,{},a.currency)
    if b.payload.get('closing_balances'):
        cutoff=datetime.fromisoformat(b.payload['closing_at'])
        at_cutoff=compute([r for r in combined if datetime.fromisoformat(r['occurred_at'])<=cutoff],{},a.currency)
        quantities={p['symbol']:D(p['quantity']) for p in at_cutoff['positions']}
        quantities[a.currency]=D(at_cutoff['cash'])
        for symbol,expected in b.payload['closing_balances'].items():
            if abs(quantities.get(symbol,D(0))-D(expected))>D('1e-8'):
                raise ValueError(f'{symbol} 重建余额与原 PDF 期末余额不符，请补齐期初或遗漏流水后入账。')
    return new,{'mode':'ledger','new_count':len(new),'duplicate_count':duplicates,'cash':result['cash'],'positions':result['positions']}

class PreviewReq(BaseModel):
    mode:str='ledger'

@workspace_router.post('/api/batches/{bid}/preview')
def preview(bid:str,body:PreviewReq|None=None):
    mode = (body.mode if body else 'ledger') or 'ledger'
    if mode not in {'ledger', 'record_only'}:
        raise ValueError('预览模式仅支持 ledger 或 record_only。')
    with Session() as s:
        b=get_batch(s,bid)
        if b.status!='review':raise HTTPException(409,'请等待解析完成后再核对。')
        return candidate(s,b,mode=mode)[1]

class Version(BaseModel):
    version:int
    mode:str='ledger'

def _commit_batch_in_session(s, b: Batch, mode: str) -> dict:
    """Commit a reviewed batch inside an active transaction (shared by `/commit` and `auto_commit`)."""
    ledger_state = ledger(s, True)
    rows, info = candidate(s, b, mode=mode)
    if mode == 'record_only':
        from .position_events import load_position_actions, save_position_actions
        owner = request_owner.get() or 'legacy'
        actions = load_position_actions(s, owner)
        a = account(s, b.account_id)
        for r in rows:
            ev = r.get('evidence') if isinstance(r.get('evidence'), dict) else {}
            atype, eff_mkt, canonical_key = _canonical_record_only_asset_key(
                r['symbol'],
                r['currency'],
                ev.get('market'),
                a.platform,
                asset_type=ev.get('asset_type'),
            )
            act_type = 'buy_external' if r['kind'] == 'BUY' else 'sell_withdraw'
            qty_d = D(r['quantity'])
            px_d = D(r['price'])
            actions.append({
                'id': uid(),
                'action_type': act_type,
                'record_only': True,
                'source': 'batch_record_only',
                'source_batch_id': b.id,
                'source_filename': b.filename,
                'external_ref': r['source_id'],
                'platform': a.platform,
                'account_id': a.id,
                'symbol': r['symbol'],
                'currency': r['currency'],
                'market': eff_mkt,
                'asset_type': atype,
                'asset_key': canonical_key,
                'quantity': r['quantity'],
                'price': r['price'],
                'amount': str((qty_d * px_d).quantize(D('0.01'))),
                'fee': r['fee'],
                'fee_currency': r['fee_currency'],
                'occurred_at': r['occurred_at'],
                'settlement_status': 'settled',
                'reverted': False,
                'note': f'来自凭证 {b.filename}（仅记录交易明细）',
                'created_at': now().isoformat(),
            })
        save_position_actions(s, owner, actions)
        b.payload = {**b.payload, 'commit_mode': 'record_only'}
        b.status = 'committed'
        b.version += 1
        s.add(Audit(action='commit_record_only', target=bid_or_id(b), details=info))
        return {'ok': True, **info}
    from . import v3_relational as _v3r
    for r in rows:
        ev_row = Event(account_id=b.account_id, batch_id=b.id, **{**r, 'occurred_at': datetime.fromisoformat(r['occurred_at'])})
        s.add(ev_row)
        s.flush()
        _v3r.sync_ledger_event_v3(s, ev_row)
    b.payload = {**b.payload, 'commit_mode': 'ledger'}
    b.status = 'committed'
    b.version += 1
    ledger_state.value = {'n': ledger_state.value['n'] + 1}
    s.add(Audit(action='commit', target=bid_or_id(b), details=info))
    return {'ok': True, **info}


def bid_or_id(b: Batch) -> str:
    return str(b.id)


@workspace_router.post('/api/batches/{bid}/commit')
def commit(bid: str, body: Version):
    mode = (body.mode or 'ledger').strip()
    if mode not in {'ledger', 'record_only'}:
        raise ValueError('入账模式仅支持 ledger 或 record_only。')
    with Session.begin() as s:
        ledger(s, True)
        b = get_batch(s, bid, True)
        if b.status == 'committed':
            return {'ok': True, 'already_committed': True, 'mode': b.payload.get('commit_mode', 'ledger')}
        if b.status != 'review' or b.version != body.version:
            raise HTTPException(409, '状态或版本已变化，请重新预览。')
        return _commit_batch_in_session(s, b, mode)

@workspace_router.post('/api/batches/{bid}/retract')
def retract(bid:str,body:Version):
    with Session.begin() as s:
        ledger_state=ledger(s,True);b=get_batch(s,bid,True)
        if b.status!='committed' or b.version!=body.version:raise HTTPException(409,'请刷新批次后重试。')
        commit_mode = b.payload.get('commit_mode', 'ledger')
        reverted_actions = 0
        if commit_mode == 'record_only':
            # Transactionally revert all `record_only` pos_actions belonging to this batch + owner; NEVER touch ledger!
            from .position_events import load_position_actions, save_position_actions
            owner = request_owner.get() or 'legacy'
            actions = load_position_actions(s, owner)
            stamp = now().isoformat()
            for act in actions:
                if act.get('source_batch_id') == bid and not act.get('reverted'):
                    act['reverted'] = True
                    act['reverted_at'] = stamp
                    act['revert_reason'] = 'batch_retracted'
                    reverted_actions += 1
            if reverted_actions > 0:
                save_position_actions(s, owner, actions)
            b.status='retracted';b.version+=1
            s.add(Audit(action='retract',target=bid,details={'version':b.version,'commit_mode':'record_only','reverted_actions':reverted_actions}))
            return {'ok':True,'commit_mode':'record_only','reverted_actions':reverted_actions}
        rows=[r for r in all_rows(s,b.account_id) if r['batch_id']!=bid]
        compute(rows,{},account(s,b.account_id).currency)
        from . import v3_relational as _v3r
        for e in s.scalars(select(Event).where(Event.batch_id==bid)):
            e.active=0
            _v3r.sync_ledger_event_v3(s, e)
        b.status='retracted';b.version+=1;ledger_state.value={'n':ledger_state.value['n']+1}
        s.add(Audit(action='retract',target=bid,details={'version':b.version,'commit_mode':'ledger'}));return {'ok':True,'commit_mode':'ledger'}

class Price(BaseModel):
    account_id:str|None=None
    symbol:str=Field(pattern='^[A-Z0-9._:/-]{1,40}$')
    currency:str=Field(pattern='^[A-Z]{2,10}$')
    price:str
    as_of:datetime
    source:str=Field(min_length=1,max_length=140)

@workspace_router.post('/api/quotes')
def add_quote(body:Price):
    p=number(body.price)
    if p<=0 or not body.as_of.tzinfo or body.as_of>now()+timedelta(minutes=5):raise ValueError('价格须大于0，时间须带时区且不能在未来。')
    with Session.begin() as s:
        query=select(Instrument).where(Instrument.symbol==body.symbol,Instrument.currency==body.currency)
        if body.account_id:
            target=account(s,body.account_id)
            if target.currency!=body.currency:raise ValueError('价格计价币与所选来源不一致。')
            query=query.where(Instrument.account_id==body.account_id)
        matches=list(s.scalars(query))
        if len(matches)>1:raise ValueError('同一代码关联了多个来源，请选择价格所属的平台来源。')
        if body.account_id and not matches:
            if not any(p['symbol']==body.symbol for p in compute(all_rows(s,body.account_id),{},body.currency)['positions']):
                raise ValueError('所选来源中没有该资产的持仓。')
            instrument=Instrument(account_id=body.account_id,symbol=body.symbol,currency=body.currency,
                                  asset_type='stock',market='',provider_symbol=body.symbol,enabled=0)
            s.add(instrument);s.flush();matches=[instrument]
        q=Quote(**{**body.model_dump(exclude={'account_id'}),'price':p,'source':'手工：'+body.source},
                instrument_id=matches[0].id if matches else None,extra={'delay_label':'手工参考价格','retrieved_at':now().isoformat()});s.add(q)
        s.add(Audit(action='quote',target=body.symbol,details={'source':body.source,'as_of':body.as_of.isoformat()}))
    return {'ok':True}

@workspace_router.post('/api/quotes/okx/{aid}')
def refresh_okx(aid:str):
    with Session() as s:
        if aid=='all':
            positions=[p for d in portfolio_snapshot(s)['sources'] if d['account']['platform']=='OKX' and d['currency']=='USDT' for p in d['positions']]
            positions=list({p['symbol']:p for p in positions}.values())
        else:
            a=account(s,aid)
            if a.platform!='OKX' or a.currency!='USDT':raise ValueError('公共行情接口当前仅支持OKX的USDT现货来源。')
            positions=snapshot(s,aid)['positions']
    if not positions:raise ValueError('请先导入持仓。')
    updated=[]
    try:
        for p in positions[:20]:
            symbol=p['symbol']
            import re
            if not re.fullmatch('[A-Z0-9]{1,20}',symbol):continue
            from .market_data.gateway import fetch_okx_ticker
            data=fetch_okx_ticker(f'{symbol}-USDT', timeout=8.0, cache_ttl=2.0)
            if data.get('code')!='0' or not data.get('data'):raise ValueError('Invalid ticker')
            ticker=data['data'][0];price=number(ticker['last']);opened=number(ticker['open24h']);as_of=datetime.fromtimestamp(int(ticker['ts'])/1000,timezone.utc)
            if price<=0 or opened<=0 or abs((now()-as_of).total_seconds())>3600:raise ValueError('Stale ticker')
            updated.append(Quote(symbol=symbol,currency='USDT',price=price,as_of=as_of,source='OKX 公共现货接口',extra={'open24h':str(opened)}))
    except Exception:raise HTTPException(502,'公共行情暂时不可用；保留原行情。可稍后重试，或手工填写带时间的价格。')
    with Session.begin() as s:s.add_all(updated)
    return {'updated':len(updated)}

@workspace_router.post('/api/accounts/{aid}/confirm')
def confirm_holdings(aid:str):
    with Session.begin() as s:
        targets=list(s.scalars(select(Account))) if aid=='all' else [account(s,aid)]
        for a in targets:a.confirmed_at=now().isoformat()
        s.add(Audit(action='confirm_holdings',target=aid,details={'sources':[a.id for a in targets]}))
    return {'ok':True}

@workspace_router.get('/api/template')
def template(currency:str='USDT'):
    import re
    if not re.fullmatch('[A-Z]{2,10}',currency):raise ValueError('计价币格式不正确。')
    symbol='SOL' if currency=='USDT' else 'AAPL' if currency=='USD' else '1155' if currency=='MYR' else 'FUND_CODE'
    f=io.StringIO();w=csv.writer(f);w.writerow(FIELDS)
    w.writerow(['example-deposit','2026-10-14T09:00:00+08:00','DEPOSIT',currency,currency,'100','1','0',currency])
    w.writerow(['example-buy','2026-10-14T10:00:00+08:00','BUY',symbol,currency,'0.5','100','0',currency])
    return Response('\ufeff'+f.getvalue(),media_type='text/csv',headers={'Content-Disposition':'attachment; filename=portfolio-template.csv'})

@workspace_router.get('/api/trades/unified')
def api_unified_trades(
    q: str = '',
    source_kind: str = 'all',
    currency: str = 'all',
    action: str = 'all',
    status: str = 'all',
    date_from: str = '',
    date_to: str = '',
    page: int = 1,
    page_size: int = 50,
):
    from .trades_unified import collect_unified_trades, filter_and_summarize_unified_trades
    owner = require_active_owner()
    with Session() as s:
        all_rows = collect_unified_trades(s, owner)
        return filter_and_summarize_unified_trades(
            all_rows,
            q=q,
            source_kind=source_kind,
            currency=currency,
            action=action,
            status=status,
            date_from=date_from,
            date_to=date_to,
            page=page,
            page_size=page_size,
        )


@workspace_router.get('/api/trades/unified/export.csv')
def api_unified_trades_csv(
    q: str = '',
    source_kind: str = 'all',
    currency: str = 'all',
    action: str = 'all',
    status: str = 'all',
    date_from: str = '',
    date_to: str = '',
):
    from .trades_unified import collect_unified_trades, filter_and_summarize_unified_trades, render_unified_trades_csv
    owner = require_active_owner()
    with Session() as s:
        all_rows = collect_unified_trades(s, owner)
        filtered = filter_and_summarize_unified_trades(
            all_rows,
            q=q,
            source_kind=source_kind,
            currency=currency,
            action=action,
            status=status,
            date_from=date_from,
            date_to=date_to,
            include_all=True,
        )
        # Re-export ALL matching rows without pagination cap
        csv_rows = filtered['items']
        csv_text = render_unified_trades_csv(csv_rows)
        return Response(
            csv_text,
            media_type='text/csv; charset=utf-8',
            headers={'Content-Disposition': 'attachment; filename=unified-trades.csv'},
        )


@workspace_router.get('/api/holdings/export.csv')
def api_holdings_csv():
    from .trades_unified import render_holdings_and_cash_csv
    require_active_owner()
    with Session() as s:
        hv = build_holding_view(s, portfolio_snapshot(s))
        csv_text = render_holdings_and_cash_csv(hv)
        return Response(
            csv_text,
            media_type='text/csv; charset=utf-8',
            headers={'Content-Disposition': 'attachment; filename=holdings-and-cash.csv'},
        )


@workspace_router.get('/api/system/status')
def api_system_status():
    from .system_status import build_system_status
    owner = require_active_owner()
    with Session() as s:
        hv = build_holding_view(s, portfolio_snapshot(s))
        return build_system_status(s, owner, holding_view=hv)


@workspace_router.get('/api/system/v3-parity')
def api_system_v3_parity():
    from .v3_relational import verify_v3_parity
    owner = require_active_owner()
    with Session() as s:
        return verify_v3_parity(s, owner_filter=owner)


@workspace_router.post('/api/system/v3-sync')
def api_system_v3_sync():
    from .v3_relational import backfill_all_v3_tables, verify_v3_parity
    owner = require_active_owner()
    with Session.begin() as s:
        synced = backfill_all_v3_tables(s, owner_filter=owner, include_backups_dir=PRIVATE / 'backups')
        parity = verify_v3_parity(s, owner_filter=owner)
        s.add(Audit(action='v3_sync', target=owner, details={'ok': parity.get('ok'), 'diffs': len(parity.get('diffs') or [])}))
    return {'ok': bool(parity.get('ok')), 'synced': synced, 'parity': parity}


import threading as _threading  # noqa: E402
_BACKUP_LOCK = _threading.Lock()


@workspace_router.post('/api/system/backup')
async def api_system_backup():
    """Trigger a safe local MVCC backup (pg_dump + uploads/data_sources) with zero secrets included."""
    owner = require_active_owner()
    if not _BACKUP_LOCK.acquire(blocking=False):
        raise HTTPException(409, '已有备份任务正在执行，请稍后再试。')
    try:
        def _exec_backup() -> dict:
            from .backup_service import run_backup
            return run_backup(
                db_url=DATABASE_URL,
                uploads_dir=PRIVATE / 'uploads',
                data_sources_dir=ROOT / 'data' / 'sources',
            )

        res = await asyncio.to_thread(_exec_backup)
        manifest = res.get('manifest') or {}
        metrics = manifest.get('metrics') or {}
        db_info = manifest.get('database') or {}
        from pathlib import Path as _Path
        backup_id = _Path(res['backup_dir']).name
        summary = {
            'id': backup_id,
            'manifest_sha256': res.get('manifest_sha256'),
            'app_version': manifest.get('app_version'),
            'created_at_bj': manifest.get('created_at_bj'),
            'alembic_revision': db_info.get('alembic_revision'),
            'total_bytes': metrics.get('total_bytes'),
            'file_count': metrics.get('file_count'),
        }
        from . import v3_relational as _v3r
        with Session.begin() as s:
            _v3r.sync_backup_record_v3(s, {**summary, 'created_at_utc': manifest.get('created_at_utc')})
            s.add(Audit(action='backup_create', target=backup_id, details={'owner': owner, 'total_bytes': metrics.get('total_bytes'), 'file_count': metrics.get('file_count')}))
        return {'ok': True, **summary}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(500, f'本地备份失败：{exc}') from exc
    finally:
        _BACKUP_LOCK.release()


@workspace_router.get('/api/news/overview')
def news_overview():
    require_active_owner()
    with Session() as s:
        return build_news_overview(s, portfolio_snapshot(s))


def _live_assets_by_key(session) -> dict[str, dict]:
    holding_view = build_holding_view(session, portfolio_snapshot(session))
    return {a['key']: a for a in (holding_view.get('assets') or [])}


@workspace_router.post('/api/instruments/resolve')
def instruments_resolve(body: ResolveRequest):
    owner = require_active_owner()
    if body.allow_network:
        throttle('instrument-resolve-net:' + owner, 20, 60)
    with Session() as s:
        owner_profiles = load_owner_profiles_for_resolve(s)
    # Execute optional network calls strictly outside any DB session or write transaction.
    return resolve_instruments_with_profiles(owner_profiles, body)


@workspace_router.get('/api/instruments/profiles')
def instruments_profiles_list(
    keys: list[str] | None = Query(default=None),
    include_history: bool = Query(default=False),
):
    require_active_owner()
    parsed_keys: list[str] | None = None
    if keys:
        parsed_keys = []
        for entry in keys:
            for part in entry.split(','):
                item = part.strip()
                if item:
                    parsed_keys.append(item)
    with Session() as s:
        return list_profiles_snapshot(
            s,
            _live_assets_by_key(s),
            filter_keys=parsed_keys,
            include_history=include_history,
        )


@workspace_router.get('/api/instruments/profiles/{profile_id}')
def instruments_profile_get(profile_id: str):
    require_active_owner()
    with Session() as s:
        return get_profile_detail(s, profile_id, _live_assets_by_key(s))


@workspace_router.post('/api/instruments/profiles')
def instruments_profiles_upsert(body: ProfileBatchUpsertRequest):
    require_active_owner()
    with Session.begin() as s:
        ledger(s, True)
        return upsert_profiles_batch(s, body, _live_assets_by_key(s))


@workspace_router.patch('/api/instruments/profiles/{profile_id}')
def instruments_profile_patch(profile_id: str, body: ProfilePatchInput):
    require_active_owner()
    with Session.begin() as s:
        return patch_profile(s, profile_id, body, _live_assets_by_key(s))


@workspace_router.post('/api/instruments/profiles/{profile_id}/rebind')
def instruments_profile_rebind(profile_id: str, body: ProfileRebindRequest):
    require_active_owner()
    if body.confirm:
        with Session.begin() as s:
            ledger(s, True)
            return rebind_profile(s, profile_id, body, _live_assets_by_key(s))
    with Session() as s:
        return rebind_profile(s, profile_id, body, _live_assets_by_key(s))


@workspace_router.put('/api/news/profiles/{profile_id}/preferences')
def news_profile_preferences_put(profile_id: str, body: ProfilePreferencesInput):
    require_active_owner()
    with Session.begin() as s:
        return update_profile_preferences(s, profile_id, body, _live_assets_by_key(s))


@workspace_router.get('/api/research/reports')
def research_reports(
    limit: int = Query(default=30, ge=1, le=100),
    cursor: str | None = Query(default=None),
):
    require_active_owner()
    with Session() as s:
        return list_research_reports(s, limit=limit, cursor=cursor, root=ROOT)


def historical_research():
    return load_legacy_sol_excerpt(root=ROOT)


@workspace_router.get('/api/research/sol-history')
def research():
    require_active_owner()
    data=historical_research()
    if not data:raise HTTPException(404,'本机暂无这份历史研究报告。')
    return Response('# 历史研究材料 · 非最新消息\n\n适用行情：'+data['as_of']+'\n\n'+data['text'],media_type='text/markdown; charset=utf-8',headers={'Content-Disposition':'attachment; filename=SOL-research-20261021.md'})

@workspace_router.post('/api/reports/{aid}')
def report(aid:str):
    with Session.begin() as s:
        d=snapshot(s,aid);a=d['attribution'];stamp=now().isoformat()
        lines=[f"# {d['account']['name']} 持仓报告",f'生成时间：{stamp}',f"账本版本：{d['ledger_version']}；计价币：{d['currency']}",
          f"已定价资产与现金：{d['known_value']}；估值完整：{d['complete_valuation']}",f"持仓成本：{d['cost']}；浮动盈亏：{d['unrealized']}；已实现盈亏：{d['realized']}",
          '## 盈利与亏损原因',f"持仓价格贡献：{a['market_appreciation']}；买入费用拖累：{a['trade_fee_drag']}",
          f"参考行情前24小时变化：{a['change_24h']}；窗口起点浮盈：{a['opening_pnl']}",*a['notes'],'## 数据范围与限制',*d['warnings'],
          '行情与持仓的完整快照附后，null表示条件不足；不等于0。']
        if aid=='all':
            lines=[f"# 我的投资账户 · 全平台报告",f"生成时间：{stamp}；账本版本：{d['ledger_version']}",'不同币种分别展示，未作外汇折算；所有平台属于同一投资账户。']
            for g in d['groups']:
                lines += [f"## {g['currency']}",f"已定价资产：{g['known_value']}；现金：{g['cash']}；估值完整：{g['complete_valuation']}",f"浮盈：{g['unrealized']}；已实现：{g['realized']}；持仓成本：{g['cost']}",
                  '### 盈利与亏损原因',f"价格贡献：{g['attribution']['market_appreciation']}；买入手续费拖累：{g['attribution']['trade_fee_drag']}",*g['attribution']['notes']]
            lines+=['## 数据范围与限制',*d['warnings']]
        lines+=['## 冻结数据快照','```json',json.dumps(d,ensure_ascii=False,indent=2),'```']
        r=SavedReport(account_id=aid,ledger_version=d['ledger_version'],content='\n\n'.join(lines));s.add(r);s.flush();return {'id':r.id}

@workspace_router.get('/api/reports/{rid}/download')
def download_report(rid:str):
    owner=require_active_owner()
    with Session() as s:
        r=s.scalar(select(SavedReport).where(SavedReport.id==rid,SavedReport.owner_id==owner))
        if not r:raise HTTPException(404)
        return Response(r.content,media_type='text/markdown; charset=utf-8',headers={'Content-Disposition':f'attachment; filename=portfolio-{rid[:8]}.md'})

@workspace_router.get('/api/audit')
def audit():
    with Session() as s:return [{'action':a.action,'target':a.target,'created_at':a.created_at.isoformat()} for a in s.scalars(select(Audit).order_by(Audit.created_at.desc()).limit(50))]

local_access=[Depends(require_local_owner)]
app.include_router(workspace_router,dependencies=local_access)
app.include_router(market_router,dependencies=local_access)
app.include_router(market_chart_router,dependencies=local_access)
app.include_router(position_events_router,dependencies=local_access)
app.include_router(trade_import_router,dependencies=local_access)
app.include_router(fx_router,dependencies=local_access)
app.include_router(calendar_router,dependencies=local_access)
app.include_router(portfolio_live_router,dependencies=local_access)
