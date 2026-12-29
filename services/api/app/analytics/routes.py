"""FastAPI routes for H3 read-only analytics."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import ValidationError
from sqlalchemy.exc import OperationalError, ProgrammingError, TimeoutError as SATimeoutError

from ..local_mode import throttle
from ..research_jobs import (
    ResearchJobResponse,
    _raise_if_missing_table,
    _serialize_job,
    enqueue_analytics_backfill_job,
)
from ..research_profiles import require_active_owner
from .backfill import preview_backfill
from .data_health import build_data_health
from .holding_estimate import compute_holding_estimate
from .lookthrough import (
    delete_private_constituents,
    import_private_constituents,
    list_visible_constituents,
    query_lookthrough,
)
from .queries import (
    query_attribution,
    query_behavior,
    query_coverage,
    query_evidence,
    query_performance,
    query_review,
    query_scopes,
)
from .scenario_vol import compute_multi_asset_scenario, compute_volatility_context
from .schemas import (
    AnalyticsEvidenceParams,
    AnalyticsQueryParams,
    AnalyticsScopesResponse,
    AttributionQueryParams,
    AttributionResponse,
    BackfillEnqueueRequest,
    BackfillPreviewRequest,
    BackfillPreviewResponse,
    BehaviorResponse,
    BenchmarkCode,
    ConstituentDeleteRequest,
    ConstituentDeleteResponse,
    ConstituentImportRequest,
    ConstituentImportResponse,
    ConstituentListResponse,
    CoverageResponse,
    DataHealthResponse,
    EvidenceMetricFilter,
    EvidenceResponse,
    HoldingEstimateResponse,
    LookthroughQueryParams,
    LookthroughResponse,
    MultiAssetScenarioRequest,
    MultiAssetScenarioResponse,
    PerformanceQueryParams,
    PerformanceResponse,
    ReviewGranularity,
    ReviewQueryParams,
    ReviewResponse,
    VolatilityQueryParams,
    VolatilityResponse,
)

router = APIRouter(prefix='/api/analytics', tags=['analytics'])


def _sanitize_validation_errors(exc: ValidationError) -> list[dict[str, Any]]:
    sanitized: list[dict[str, Any]] = []
    for err in exc.errors(include_url=False, include_context=False, include_input=False):
        msg = str(err.get('msg') or '参数校验失败。')
        if msg.startswith('Value error, '):
            msg = msg[len('Value error, '):]
        sanitized.append(
            {
                'loc': [str(part) for part in err.get('loc', ())],
                'msg': msg,
                'type': str(err.get('type') or 'value_error'),
            }
        )
    return sanitized


def _parse_strict_model(request: Request, model_cls):
    raw: dict[str, str] = {}
    seen: set[str] = set()
    for key, val in request.query_params.multi_items():
        if key in seen:
            raise HTTPException(status_code=422, detail='请求包含重复查询参数。')
        seen.add(key)
        raw[key] = val
    try:
        return model_cls.model_validate(raw)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=_sanitize_validation_errors(exc)) from None


def _parse_strict_query_params(request: Request) -> AnalyticsQueryParams:
    return _parse_strict_model(request, AnalyticsQueryParams)


def _parse_strict_evidence_params(request: Request) -> AnalyticsEvidenceParams:
    return _parse_strict_model(request, AnalyticsEvidenceParams)


@router.get('/scopes', response_model=AnalyticsScopesResponse)
def analytics_scopes(request: Request) -> AnalyticsScopesResponse:
    if list(request.query_params.multi_items()):
        raise HTTPException(status_code=422, detail='scopes 接口不接受额外查询参数。')
    owner = require_active_owner()
    try:
        return query_scopes(owner)
    except (HTTPException, OperationalError, SATimeoutError):
        raise
    except Exception:
        raise HTTPException(status_code=500, detail='分析范围暂时不可用，请稍后重试。') from None


@router.get('/coverage', response_model=CoverageResponse)
def analytics_coverage(
    request: Request,
    date_from: str = Query(..., alias='from'),
    date_to: str = Query(..., alias='to'),
    currency: str = Query(...),
    snapshot_id: str | None = Query(default=None),
) -> CoverageResponse:
    owner = require_active_owner()
    params = _parse_strict_query_params(request)
    try:
        return query_coverage(owner, params)
    except (HTTPException, OperationalError, SATimeoutError):
        raise
    except Exception:
        raise HTTPException(status_code=500, detail='分析查询暂时不可用，请稍后重试。') from None


@router.get('/attribution', response_model=AttributionResponse)
def analytics_attribution(
    request: Request,
    date_from: str = Query(..., alias='from'),
    date_to: str = Query(..., alias='to'),
    currency: str = Query(...),
    snapshot_id: str | None = Query(default=None),
    display_currency: str | None = Query(default=None),
) -> AttributionResponse:
    owner = require_active_owner()
    params = _parse_strict_model(request, AttributionQueryParams)
    try:
        return query_attribution(owner, params)
    except (HTTPException, OperationalError, SATimeoutError):
        raise
    except Exception:
        raise HTTPException(status_code=500, detail='分析查询暂时不可用，请稍后重试。') from None


@router.get('/performance', response_model=PerformanceResponse)
def analytics_performance(
    request: Request,
    date_from: str = Query(..., alias='from'),
    date_to: str = Query(..., alias='to'),
    currency: str = Query(...),
    snapshot_id: str | None = Query(default=None),
    benchmark: BenchmarkCode | None = Query(default=None),
    display_currency: str | None = Query(default=None),
) -> PerformanceResponse:
    owner = require_active_owner()
    params = _parse_strict_model(request, PerformanceQueryParams)
    try:
        return query_performance(owner, params)
    except (HTTPException, OperationalError, SATimeoutError):
        raise
    except Exception:
        raise HTTPException(status_code=500, detail='绩效查询暂时不可用，请稍后重试。') from None


@router.get('/review', response_model=ReviewResponse)
def analytics_review(
    request: Request,
    date_from: str = Query(..., alias='from'),
    date_to: str = Query(..., alias='to'),
    currency: str = Query(...),
    snapshot_id: str | None = Query(default=None),
    granularity: ReviewGranularity = Query(default='month'),
    benchmark: BenchmarkCode | None = Query(default=None),
    display_currency: str | None = Query(default=None),
) -> ReviewResponse:
    owner = require_active_owner()
    params = _parse_strict_model(request, ReviewQueryParams)
    try:
        return query_review(owner, params)
    except (HTTPException, OperationalError, SATimeoutError):
        raise
    except Exception:
        raise HTTPException(status_code=500, detail='周期复盘暂时不可用，请稍后重试。') from None


@router.get('/behavior', response_model=BehaviorResponse)
def analytics_behavior(
    request: Request,
    date_from: str = Query(..., alias='from'),
    date_to: str = Query(..., alias='to'),
    currency: str = Query(...),
    snapshot_id: str | None = Query(default=None),
) -> BehaviorResponse:
    owner = require_active_owner()
    params = _parse_strict_query_params(request)
    try:
        return query_behavior(owner, params)
    except (HTTPException, OperationalError, SATimeoutError):
        raise
    except Exception:
        raise HTTPException(status_code=500, detail='账单行为体检暂时不可用，请稍后重试。') from None


@router.get('/evidence', response_model=EvidenceResponse)
def analytics_evidence(
    request: Request,
    date_from: str = Query(..., alias='from'),
    date_to: str = Query(..., alias='to'),
    currency: str = Query(...),
    snapshot_id: str | None = Query(default=None),
    target_date: str | None = Query(default=None, alias='date'),
    metric: EvidenceMetricFilter = Query(default='all'),
    page: int = Query(default=1, ge=1, le=500),
    page_size: int = Query(default=50, ge=1, le=100),
) -> EvidenceResponse:
    owner = require_active_owner()
    params = _parse_strict_evidence_params(request)
    try:
        return query_evidence(owner, params)
    except (HTTPException, OperationalError, SATimeoutError):
        raise
    except Exception:
        raise HTTPException(status_code=500, detail='分析证据暂时不可用，请稍后重试。') from None


@router.post('/backfills/preview', response_model=BackfillPreviewResponse)
def analytics_backfill_preview(body: BackfillPreviewRequest) -> BackfillPreviewResponse:
    """Explicit user-triggered read-only dry-run preview & overlap diff (writes zero rows)."""
    owner = require_active_owner()
    throttle('analytics-backfill-preview:' + owner, 20, 60)
    try:
        res = preview_backfill(
            owner,
            currency=body.currency,
            date_from=body.date_from,
            date_to=body.date_to,
            include_trial=body.include_trial,
            force=body.force,
            allow_overwrite_invalidated_fine=body.allow_overwrite_invalidated_fine,
            fetch_prices=body.fetch_prices,
        )
        return BackfillPreviewResponse.model_validate(res)
    except (HTTPException, OperationalError, SATimeoutError):
        raise
    except Exception:
        raise HTTPException(status_code=500, detail='历史回填试算暂时不可用，请稍后重试。') from None


@router.post('/backfills', status_code=202, response_model=ResearchJobResponse)
def analytics_backfill_enqueue(body: BackfillEnqueueRequest):
    """Explicit user-triggered on-demand daily-close historical backfill (202 + research_jobs ID; NEVER a model tool)."""
    owner = require_active_owner()
    throttle('analytics-backfill:' + owner, 10, 60)
    try:
        job, deduplicated = enqueue_analytics_backfill_job(
            owner,
            currency=body.currency,
            date_from=body.date_from.isoformat(),
            date_to=body.date_to.isoformat(),
            chunk_days=body.chunk_days,
            force=body.force,
            allow_overwrite_invalidated_fine=body.allow_overwrite_invalidated_fine,
            fetch_prices=body.fetch_prices,
            confirmed_input_version=body.confirmed_input_version,
            confirmed_target_evidence_version=body.confirmed_target_evidence_version,
            confirmation_token=body.confirmation_token,
        )
    except ProgrammingError as exc:
        _raise_if_missing_table(exc)
    return _serialize_job(job, deduplicated=deduplicated)


@router.get('/constituents', response_model=ConstituentListResponse)
def analytics_constituents_list(
    parent_key: str | None = Query(default=None),
    as_of: str | None = Query(default=None),
) -> ConstituentListResponse:
    """List visible constituent disclosures (owner private + public DB + static snapshots)."""
    owner = require_active_owner()
    as_of_d = None
    if as_of:
        try:
            as_of_d = LookthroughQueryParams.model_validate({'currency': 'USD', 'as_of': as_of}).as_of
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=_sanitize_validation_errors(exc)) from None
    try:
        batches = list_visible_constituents(owner, parent_key=parent_key, as_of=as_of_d)
        return ConstituentListResponse(batches=batches)
    except (HTTPException, OperationalError, SATimeoutError):
        raise
    except Exception:
        raise HTTPException(status_code=500, detail='成分披露列表暂时不可用，请稍后重试。') from None


@router.post('/constituents/import', response_model=ConstituentImportResponse)
def analytics_constituents_import(body: ConstituentImportRequest) -> ConstituentImportResponse:
    """Explicit owner-isolated private CSV/JSON constituent import (NEVER registered as a model tool)."""
    owner = require_active_owner()
    throttle('analytics-constituents-import:' + owner, 30, 60)
    try:
        return import_private_constituents(owner, body)
    except (HTTPException, OperationalError, SATimeoutError):
        raise
    except Exception:
        raise HTTPException(status_code=500, detail='成分导入失败，请检查文件格式后重试。') from None


@router.delete('/constituents', response_model=ConstituentDeleteResponse)
def analytics_constituents_delete(body: ConstituentDeleteRequest) -> ConstituentDeleteResponse:
    """Delete owner's own private constituent disclosure batch (never touches public rows)."""
    owner = require_active_owner()
    try:
        return delete_private_constituents(owner, body)
    except (HTTPException, OperationalError, SATimeoutError):
        raise
    except Exception:
        raise HTTPException(status_code=500, detail='成分删除失败，请稍后重试。') from None


@router.get('/lookthrough', response_model=LookthroughResponse)
def analytics_lookthrough(
    request: Request,
    currency: str = Query(...),
    as_of: str | None = Query(default=None),
    max_depth: int = Query(default=4, ge=1, le=4),
) -> LookthroughResponse:
    """Read-only multi-layer look-through exposure resolution with point-in-time `as_of` filtering."""
    owner = require_active_owner()
    params = _parse_strict_model(request, LookthroughQueryParams)
    try:
        return query_lookthrough(
            owner,
            currency=params.currency,
            as_of=params.as_of,
            max_depth=params.max_depth,
        )
    except (HTTPException, OperationalError, SATimeoutError):
        raise
    except Exception:
        raise HTTPException(status_code=500, detail='穿透暴露计算暂时不可用，请稍后重试。') from None


@router.post('/scenario', response_model=MultiAssetScenarioResponse)
def analytics_scenario(body: MultiAssetScenarioRequest) -> MultiAssetScenarioResponse:
    """Read-only multi-asset scenario simulation (mutually exclusive actual vs lookthrough mode)."""
    owner = require_active_owner()
    try:
        return compute_multi_asset_scenario(owner, body)
    except (HTTPException, OperationalError, SATimeoutError):
        raise
    except Exception:
        raise HTTPException(status_code=500, detail='多资产情景模拟暂时不可用，请稍后重试。') from None


@router.get('/volatility', response_model=VolatilityResponse)
def analytics_volatility(
    request: Request,
    currency: str = Query(...),
    as_of: str | None = Query(default=None),
    window_days: int = Query(default=250, ge=20, le=250),
) -> VolatilityResponse:
    """Read-only 250-valid-trading-day volatility percentile context (facts only, zero buy/sell hints)."""
    owner = require_active_owner()
    params = _parse_strict_model(request, VolatilityQueryParams)
    try:
        return compute_volatility_context(
            owner,
            currency=params.currency,
            as_of=params.as_of,
            window_days=params.window_days,
        )
    except (HTTPException, OperationalError, SATimeoutError):
        raise
    except Exception:
        raise HTTPException(status_code=500, detail='波动背景计算暂时不可用，请稍后重试。') from None


@router.get('/data-health', response_model=DataHealthResponse)
def analytics_data_health(
    request: Request,
    currency: str = Query(...),
    date_from: str | None = Query(default=None, alias='from'),
    date_to: str | None = Query(default=None, alias='to'),
) -> DataHealthResponse:
    """Data Health & Todo Center: per-account statement verification, mapping gaps,
    missing price ranges, and actionable remediation items (read-only)."""
    owner = require_active_owner()
    try:
        from datetime import date as _date

        d_from = _date.fromisoformat(date_from) if date_from else None
        d_to = _date.fromisoformat(date_to) if date_to else None
    except ValueError:
        raise HTTPException(status_code=422, detail='日期格式须为 YYYY-MM-DD。') from None
    try:
        payload = build_data_health(owner, currency=currency, date_from=d_from, date_to=d_to)
        return DataHealthResponse.model_validate(payload)
    except (HTTPException, OperationalError, SATimeoutError):
        raise
    except Exception:
        raise HTTPException(status_code=500, detail='数据健康诊断暂时不可用，请稍后重试。') from None


@router.get('/holding-estimate', response_model=HoldingEstimateResponse)
def analytics_holding_estimate(
    request: Request,
    currency: str = Query(...),
    date_from: str = Query(..., alias='from'),
    date_to: str = Query(..., alias='to'),
) -> HoldingEstimateResponse:
    """Step 08.4 read-only Holding-Period Estimate (never writes daily closes or formal returns)."""
    owner = require_active_owner()
    try:
        from datetime import date as _date

        d_from = _date.fromisoformat(date_from)
        d_to = _date.fromisoformat(date_to)
    except ValueError:
        raise HTTPException(status_code=422, detail='日期格式须为 YYYY-MM-DD。') from None
    if d_from > d_to:
        raise HTTPException(status_code=422, detail='起始日期不能晚于结束日期。')
    try:
        payload = compute_holding_estimate(owner, currency=currency, date_from=d_from, date_to=d_to)
        return HoldingEstimateResponse.model_validate(payload)
    except (HTTPException, OperationalError, SATimeoutError):
        raise
    except Exception:
        raise HTTPException(status_code=500, detail='持有期估算暂时不可用，请稍后重试。') from None
