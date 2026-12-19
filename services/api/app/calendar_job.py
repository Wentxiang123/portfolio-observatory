"""In-process task run by the portfolio API, scoped to the local owner."""
from datetime import timedelta

from .db import Session, request_owner
from .pnl_calendar import DEFAULT_BACKFILL_DAYS, MAX_BACKFILL_DAYS, bj_today, refresh_calendar_range


def run_calendar_job(*, owner: str, days: int = DEFAULT_BACKFILL_DAYS):
    today = bj_today()
    dates = [today - timedelta(days=i) for i in range(max(1, min(days, MAX_BACKFILL_DAYS)))]
    token = request_owner.set(owner)
    try:
        live_meta = None
        backfill_ctx: dict = {}
        with Session.begin() as session:
            from . import feeder_error_review as fer
            from .position_events import scan_dca_executions
            from .portfolio_live import _notify_subscribers, sample_and_persist_live_day
            dca_meta = scan_dca_executions(session, owner, allow_network=True)
            meta = refresh_calendar_range(session, owner=owner, target_dates=dates)
            try:
                yesterday = today - timedelta(days=1)
                if yesterday in dates:
                    sample_and_persist_live_day(
                        session, owner, target_day=yesterday,
                        force_live=False, allow_network=True, sync_calendar_on_settle=False,
                    )
                live_doc = sample_and_persist_live_day(
                    session, owner, target_day=today,
                    force_live=False, allow_network=True, sync_calendar_on_settle=False,
                    review_backfill_out=backfill_ctx,
                )
                live_meta = {'date': live_doc['date'], 'seq': live_doc['latest_seq']}
            except Exception:
                live_meta = None
        # Notify SSE clients strictly AFTER transaction commit!
        if live_meta is not None:
            _notify_subscribers(owner, {'type': 'update', 'date': live_meta['date'], 'seq': live_meta['seq']})
        if backfill_ctx.get('fund_details'):
            fer.trigger_background_daily_backfill(
                owner,
                backfill_ctx['target_day'],
                backfill_ctx['fund_details'],
                backfill_ctx['fund_cache'],
                backfill_ctx['yahoo_cache'],
            )
        return {'owners': {owner: {**meta, 'dca_scan': dca_meta, 'live_sample': live_meta}}}
    finally:
        request_owner.reset(token)
