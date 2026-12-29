"""Pydantic schemas and strict input validation for H3 read-only analytics."""
from __future__ import annotations

from datetime import date, datetime
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SCHEMA_VERSION = '1'
CALCULATION_VERSION = 2
MAX_RANGE_DAYS = 366
MIN_ANALYTICS_DATE = date(2015, 1, 1)
DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
CURRENCY_RE = re.compile(r'^[A-Z]{2,10}$')
SNAPSHOT_ID_RE = re.compile(r'^[A-Za-z0-9_-]{1,64}$')

AnalyticsStatus = Literal['complete', 'partial', 'unavailable', 'error']
AnalyticsSource = Literal['legacy', 'v3']
ValuationMode = Literal['daily_close']
DayPhase = Literal['historical', 'today', 'future']
SettlementState = Literal[
    'settled',
    'intraday',
    'pending_publish',
    'market_closed',
    'anomaly',
    'unknown',
]


class AnalyticsQueryParams(BaseModel):
    """Strict query parameter contract shared by HTTP routes and local tools.

    `extra='forbid'` rejects scope-expansion parameters such as `owner`, `account`,
    `url`, `sql`, or `path` with HTTP 422.
    """

    model_config = ConfigDict(extra='forbid', populate_by_name=True)

    date_from: date = Field(alias='from')
    date_to: date = Field(alias='to')
    currency: str
    snapshot_id: str | None = None

    @field_validator('date_from', 'date_to', mode='before')
    @classmethod
    def _validate_iso_date(cls, value: object) -> date:
        if isinstance(value, date) and not isinstance(value, datetime):
            return value
        if not isinstance(value, str) or not DATE_RE.fullmatch(value):
            raise ValueError('日期格式无效，仅允许 YYYY-MM-DD。')
        try:
            return date.fromisoformat(value)
        except ValueError as exc:
            raise ValueError('日期无效。') from exc

    @field_validator('currency', mode='before')
    @classmethod
    def _validate_currency(cls, value: object) -> str:
        if not isinstance(value, str) or not CURRENCY_RE.fullmatch(value):
            raise ValueError('币种格式无效，仅允许 2–10 位大写字母（如 USD、CNY）。')
        return value

    @field_validator('snapshot_id', mode='before')
    @classmethod
    def _validate_snapshot_id(cls, value: object) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError('snapshot_id 格式无效。')
        if not value or not value.strip():
            raise ValueError('snapshot_id 不能为空。')
        if not SNAPSHOT_ID_RE.fullmatch(value):
            raise ValueError('snapshot_id 格式无效。')
        return value

    @model_validator(mode='after')
    def _validate_range(self) -> 'AnalyticsQueryParams':
        if self.date_from > self.date_to:
            raise ValueError('开始日期不能晚于结束日期。')
        if self.date_from < MIN_ANALYTICS_DATE:
            raise ValueError(f'开始日期早于支持范围（{MIN_ANALYTICS_DATE.isoformat()}）。')
        span_days = (self.date_to - self.date_from).days + 1
        if span_days > MAX_RANGE_DAYS:
            raise ValueError(f'查询跨度不能超过 {MAX_RANGE_DAYS} 天。')
        return self


class AnalyticsScope(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    portfolio: Literal['all'] = 'all'
    date_from: str = Field(alias='from')
    date_to: str = Field(alias='to')


class CoverageSummary(BaseModel):
    expected_days: int
    covered_days: int
    missing_days: int = 0
    estimated_days: int = 0
    stale_days: int = 0


class QualitySummary(BaseModel):
    estimated: bool
    stale: bool
    reconciled: bool
    ledger_version: int | None = None
    missing_ledger_version: bool = False


class EvidenceRef(BaseModel):
    id: str
    metric: str
    kind: str
    date: str | None = None
    amount: str | None = None
    note: str | None = None


class CoverageGap(BaseModel):
    date: str
    status: str
    reasons: list[str] = Field(default_factory=list)
    missing_symbols: list[str] = Field(default_factory=list)
    day_phase: DayPhase = 'historical'
    settlement_state: SettlementState | None = None
    evidence_codes: list[str] = Field(default_factory=list)


class MetricAvailability(BaseModel):
    metric: str
    available: bool
    status: AnalyticsStatus
    reason_codes: list[str] = Field(default_factory=list)


class CoverageData(BaseModel):
    as_of_bj: str | None = None
    today_bj: str | None = None
    first_covered_date: str | None = None
    last_covered_date: str | None = None
    missing_dates: list[str] = Field(default_factory=list)
    estimated_dates: list[str] = Field(default_factory=list)
    stale_dates: list[str] = Field(default_factory=list)
    missing_symbols: list[str] = Field(default_factory=list)
    historical_gap_dates: list[str] = Field(default_factory=list)
    today_pending_dates: list[str] = Field(default_factory=list)
    today_anomaly_dates: list[str] = Field(default_factory=list)
    future_excluded_dates: list[str] = Field(default_factory=list)
    gaps: list[CoverageGap] = Field(default_factory=list)
    metrics: list[MetricAvailability] = Field(default_factory=list)


class AttributionData(BaseModel):
    opening: str | None = None
    closing: str | None = None
    net_flow: str | None = None
    net_pnl: str | None = None
    price_pnl: str | None = None
    dividends: str | None = None
    trade_fees: str | None = None
    standalone_fees: str | None = None
    withholding_tax: str | None = None
    other_fees: str | None = None
    cash_contribution: str | None = None
    unattributed_pnl: str | None = None
    reconcile_diff: str | None = None
    rounding_diff: str | None = None
    asset_net_contribution: str | None = None
    fee_attribution_version: int = 1
    fee_attribution_status: str = 'verified'
    ranking_reliable: bool = False
    ranking_blocked_reason: str | None = None
    by_asset: list['ContributionItem'] = Field(default_factory=list)
    by_market: list['ContributionItem'] = Field(default_factory=list)
    display_conversion: 'DisplayCurrencyAttribution | None' = None


class ContributionItem(BaseModel):
    key: str
    label: str
    market: str | None = None
    kind: Literal['asset', 'market', 'cash', 'unattributed', 'residual']
    pnl: str
    display_pnl: str | None = None
    fee_basis: str | None = None
    embedded_cash_fee: str | None = None
    separate_ledger_cash_fee: str | None = None
    evidence_id: str | None = None


class DisplayCurrencyAttribution(BaseModel):
    display_currency: str
    available: bool
    reason_code: str | None = None
    opening: str | None = None
    closing: str | None = None
    net_flow: str | None = None
    net_pnl: str | None = None
    local_net_in_display: str | None = None
    price_pnl: str | None = None
    dividends: str | None = None
    withholding_tax: str | None = None
    other_fees: str | None = None
    unattributed_pnl: str | None = None
    fx_pnl: str | None = None
    reconcile_diff: str | None = None
    rounding_diff: str | None = None
    fx_estimated_days: int = 0
    fx_missing_dates: list[str] = Field(default_factory=list)
    flow_conversion_method: str | None = None
    flow_conversion_estimated: bool = False
    evidenced_flow_count: int = 0
    estimated_flow_days: int = 0
    legacy_net_flow_days: int = 0
    unverifiable_flow_dates: list[str] = Field(default_factory=list)
    flow_conversion_warnings: list[str] = Field(default_factory=list)
    flow_conversion_note: str = '多笔外部资金流按各自发生日汇率分别折算'


BenchmarkCode = Literal['SP500', 'QQQ', 'CSI300']
ReviewGranularity = Literal['week', 'month', 'quarter', 'year', 'custom']


class AttributionQueryParams(AnalyticsQueryParams):
    display_currency: str | None = None

    @field_validator('display_currency', mode='before')
    @classmethod
    def _validate_opt_currency(cls, value: object) -> str | None:
        if value is None or value == '':
            return None
        if not isinstance(value, str) or not CURRENCY_RE.fullmatch(value):
            raise ValueError('显示币种格式无效，仅允许 2–10 位大写字母（如 CNY、USD）。')
        return value


class PerformanceQueryParams(AnalyticsQueryParams):
    benchmark: BenchmarkCode | None = None
    display_currency: str | None = None

    @field_validator('benchmark', mode='before')
    @classmethod
    def _validate_opt_benchmark(cls, value: object) -> str | None:
        if value is None or value == '':
            return None
        if isinstance(value, str):
            return value.strip().upper()
        return value

    @field_validator('display_currency', mode='before')
    @classmethod
    def _validate_opt_currency(cls, value: object) -> str | None:
        if value is None or value == '':
            return None
        if not isinstance(value, str) or not CURRENCY_RE.fullmatch(value):
            raise ValueError('显示币种格式无效，仅允许 2–10 位大写字母（如 CNY、USD）。')
        return value


class ReviewQueryParams(PerformanceQueryParams):
    granularity: ReviewGranularity = 'month'

    @model_validator(mode='after')
    def _validate_multi_day_review(self) -> 'ReviewQueryParams':
        span_days = (self.date_to - self.date_from).days + 1
        if span_days < 2:
            raise ValueError('复盘摘要仅支持按周、月、季、年或至少 2 天的自定义区间，不支持单日复盘。')
        return self


class DrawdownSummary(BaseModel):
    available: bool
    reason_code: str | None = None
    max_drawdown: str | None = None
    peak_date: str | None = None
    trough_date: str | None = None
    peak_to_trough_days: int | None = None
    recovered: bool | None = None
    recovery_date: str | None = None
    recovery_days: int | None = None
    recovery_label: str | None = None
    dollar_impact: str | None = None
    dollar_impact_basis: str | None = None


class BenchmarkComparison(BaseModel):
    code: BenchmarkCode
    name: str
    symbol: str
    currency: str
    return_basis: str
    available: bool
    reason_code: str | None = None
    common_from: str | None = None
    common_to: str | None = None
    common_days: int = 0
    benchmark_return: str | None = None
    portfolio_common_return: str | None = None
    excess_return: str | None = None
    same_currency: bool = False
    disclosure: str


class RiskMetricsSummary(BaseModel):
    available: bool
    reason_code: str | None = None
    sample_size: int = 0
    min_required_samples: int = 20
    frequency: Literal['daily'] = 'daily'
    annualization_factor: int = 252
    risk_free_rate: str = '0'
    annualized_volatility: str | None = None
    sharpe_ratio: str | None = None
    sortino_ratio: str | None = None
    beta: str | None = None
    correlation: str | None = None


class PerformanceData(BaseModel):
    twr: str | None = None
    twr_method: str | None = None
    twr_timing_assumption: str | None = None
    twr_reason_code: str | None = None
    twr_sample_days: int = 0
    xirr_annualized: str | None = None
    mwr_period_return: str | None = None
    mwr_reason_code: str | None = None
    twr_mwr_diff: str | None = None
    twr_mwr_note: str | None = None
    drawdown: DrawdownSummary
    benchmark: BenchmarkComparison | None = None
    risk_metrics: RiskMetricsSummary
    best_day: dict[str, str | None] | None = None
    worst_day: dict[str, str | None] | None = None


class ReviewConclusionItem(BaseModel):
    id: str
    metric: str
    title: str
    summary: str
    value: str | None = None
    evidence_ids: list[str] = Field(default_factory=list)


class ReviewOperationCounts(BaseModel):
    buy_count: int = 0
    sell_count: int = 0
    dividend_count: int = 0
    fee_count: int = 0
    external_flow_count: int = 0
    total_executed: int = 0


class ReviewContemporaneousEvent(BaseModel):
    event_id: str
    date_bj: str
    published_at: str | None = None
    scheduled_at: str | None = None
    title: str
    event_type: str
    status: str
    status_label: str
    subject_name: str
    observation_window_label: str
    matched_paths: list[str] = Field(default_factory=list)
    known_exposure_ratio: str | None = None
    holdings_basis_label: str = ''
    note: str = '同期事件标记（共现不代表因果）'


class ReviewData(BaseModel):
    granularity: ReviewGranularity
    period_label: str
    attribution: AttributionData
    performance: PerformanceData
    operations: ReviewOperationCounts
    conclusions: list[ReviewConclusionItem] = Field(default_factory=list)
    contemporaneous_events: list[ReviewContemporaneousEvent] = Field(default_factory=list)
    contemporaneous_events_total: int = 0
    contemporaneous_events_has_more: bool = False
    contemporaneous_events_disclaimer: str = (
        '以下事件仅按市场观察窗口与持仓敞口做同期共现标记，共现不代表因果，'
        '不构成收益涨跌的归因解释。'
    )


class LiveVersionMetadata(BaseModel):
    """Independent in-memory live quote metadata (never mixed into daily_close)."""

    day: str
    generation: int
    curve_version: int
    seq: int


class AnalyticsEnvelope(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    tool: str
    schema_version: str = SCHEMA_VERSION
    calculation_version: int = CALCULATION_VERSION
    manual_revision: str
    live_version: LiveVersionMetadata | None = None
    snapshot_id: str
    scope: AnalyticsScope
    source: AnalyticsSource = 'legacy'
    as_of: str
    currency: str
    valuation_mode: ValuationMode = 'daily_close'
    status: AnalyticsStatus
    coverage: CoverageSummary
    quality: QualitySummary
    reason_codes: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    evidence_refs: list[EvidenceRef] = Field(default_factory=list)


class CoverageResponse(AnalyticsEnvelope):
    tool: Literal['get_coverage'] = 'get_coverage'
    as_of_bj: str | None = None
    today_bj: str | None = None
    data: CoverageData


class AttributionResponse(AnalyticsEnvelope):
    tool: Literal['get_attribution'] = 'get_attribution'
    data: AttributionData


class PerformanceResponse(AnalyticsEnvelope):
    tool: Literal['get_performance'] = 'get_performance'
    data: PerformanceData


class BehaviorGroupMetrics(BaseModel):
    group_key: str
    label: str
    trade_count: int = 0
    buy_count: int = 0
    sell_count: int = 0
    total_fees: str | None = '0'
    fees_by_currency: dict[str, str] = Field(default_factory=dict)
    unconverted_fee_currencies: list[str] = Field(default_factory=list)
    fee_degraded_reason: str | None = None
    realized_pnl: str | None = None
    fee_to_profit_ratio: str | None = None
    fee_ratio_hidden_reason: str | None = None
    closed_lot_count: int = 0
    win_lot_count: int = 0
    loss_lot_count: int = 0
    win_rate: str | None = None
    avg_holding_days_all: str | None = None
    avg_holding_days_win: str | None = None
    avg_holding_days_loss: str | None = None


class BehaviorReplayHorizonSummary(BaseModel):
    action: Literal['buy', 'sell']
    horizon_trading_days: Literal[7, 30]
    eligible_count: int = 0
    evaluated_count: int = 0
    unmatured_count: int = 0
    missing_price_count: int = 0
    price_basis_used: list[str] = Field(default_factory=list)
    avg_return: str | None = None
    median_return: str | None = None
    positive_rate: str | None = None


class BehaviorRecordOnlySummary(BaseModel):
    count: int = 0
    buy_count: int = 0
    sell_count: int = 0
    excluded_from_financials: Literal[True] = True
    note: str = '仅记录行已独立统计，未混入财务绩效、费用或 FIFO 持有期计算。'


class BehaviorIncompleteSummary(BaseModel):
    unmatched_sell_count: int = 0
    unmatched_sell_quantity: str = '0'
    missing_cost_or_time_count: int = 0
    partial_sell_count: int = 0
    excluded_reverted_count: int = 0
    excluded_non_executed_count: int = 0
    excluded_baseline_count: int = 0
    unconverted_fee_trade_count: int = 0
    unconverted_fee_lot_count: int = 0
    unconverted_fee_currencies: list[str] = Field(default_factory=list)


class BehaviorData(BaseModel):
    cost_basis_method: Literal['fifo_lot_matching'] = 'fifo_lot_matching'
    cost_basis_note: str = (
        '行为体检按「用户 + 账户 + 标的 + 币种」以 FIFO 批次配对统计已平仓持有天数，与账本移动加权均价成本口径分开展示。'
    )
    hindsight_disclosure: str = (
        '买卖后第 7 / 30 个有效交易日回放使用一致历史价格口径，仅作事后客观走势观察；未到期与缺价样本已单列，不得根据涨跌反向推断当时动机。'
    )
    total_executed_trades: int = 0
    manual_trade_count: int = 0
    dca_trade_count: int = 0
    closed_lot_count: int = 0
    win_lot_count: int = 0
    loss_lot_count: int = 0
    total_fees: str | None = '0'
    fees_by_currency: dict[str, str] = Field(default_factory=dict)
    unconverted_fee_currencies: list[str] = Field(default_factory=list)
    fee_degraded_reason: str | None = None
    total_realized_pnl: str | None = None
    fee_to_profit_ratio: str | None = None
    fee_ratio_hidden_reason: str | None = None
    avg_holding_days_all: str | None = None
    avg_holding_days_win: str | None = None
    avg_holding_days_loss: str | None = None
    by_bucket: list[BehaviorGroupMetrics] = Field(default_factory=list)
    by_market: list[BehaviorGroupMetrics] = Field(default_factory=list)
    by_intent: list[BehaviorGroupMetrics] = Field(default_factory=list)
    replay_summaries: list[BehaviorReplayHorizonSummary] = Field(default_factory=list)
    record_only: BehaviorRecordOnlySummary = Field(default_factory=BehaviorRecordOnlySummary)
    incomplete: BehaviorIncompleteSummary = Field(default_factory=BehaviorIncompleteSummary)


class ReviewResponse(AnalyticsEnvelope):
    tool: Literal['get_review'] = 'get_review'
    data: ReviewData


class BehaviorResponse(AnalyticsEnvelope):
    tool: Literal['get_behavior'] = 'get_behavior'
    data: BehaviorData


EvidenceMetricFilter = Literal[
    'all',
    'net_pnl',
    'net_flow',
    'dividends',
    'trade_fees',
    'standalone_fees',
    'withholding_tax',
]


class AnalyticsEvidenceParams(AnalyticsQueryParams):
    """Strict query parameter contract for read-only A1 period evidence drill-down."""

    target_date: date | None = Field(default=None, alias='date')
    metric: EvidenceMetricFilter = 'all'
    page: int = Field(default=1, ge=1, le=500)
    page_size: int = Field(default=50, ge=1, le=100)

    @field_validator('target_date', mode='before')
    @classmethod
    def _validate_optional_iso_date(cls, value: object) -> date | None:
        if value is None or value == '':
            return None
        if isinstance(value, date) and not isinstance(value, datetime):
            return value
        if not isinstance(value, str) or not DATE_RE.fullmatch(value):
            raise ValueError('单日筛选日期格式无效，仅允许 YYYY-MM-DD。')
        try:
            return date.fromisoformat(value)
        except ValueError as exc:
            raise ValueError('单日筛选日期无效。') from exc

    @model_validator(mode='after')
    def _validate_target_date_in_range(self) -> 'AnalyticsEvidenceParams':
        if self.target_date is not None and not (self.date_from <= self.target_date <= self.date_to):
            raise ValueError('单日筛选日期必须位于查询区间内。')
        return self


class AnalyticsScopeCurrency(BaseModel):
    currency: str
    months: list[str] = Field(default_factory=list)
    covered_days_total: int = 0
    has_current_holdings: bool = False
    has_ledger_events: bool = False
    has_manual_snapshots: bool = False


class AnalyticsScopesResponse(BaseModel):
    portfolio: Literal['all'] = 'all'
    source: AnalyticsSource = 'legacy'
    today_bj: str
    default_month: str
    default_currency: str
    currencies: list[AnalyticsScopeCurrency] = Field(default_factory=list)
    months: list[str] = Field(default_factory=list)
    has_current_holdings: bool = False
    has_historical_calendar: bool = False
    has_ledger_events: bool = False
    has_manual_snapshots: bool = False


class DailyBreakdownItem(BaseModel):
    date: str
    status: str
    opening_total: str | None = None
    closing_total: str | None = None
    net_flow: str | None = None
    net_pnl: str | None = None
    price_pnl: str | None = None
    dividends: str | None = None
    trade_fees: str | None = None
    standalone_fees: str | None = None
    withholding_tax: str | None = None
    unattributed_pnl: str | None = None
    is_estimated: bool = False
    is_stale: bool = False
    reasons: list[str] = Field(default_factory=list)
    missing_symbols: list[str] = Field(default_factory=list)


class EvidenceTradeSummary(BaseModel):
    currency: str
    count: int = 0
    active_count: int = 0
    record_only_count: int = 0
    reverted_count: int = 0
    in_transit_count: int = 0
    buy_amount: str = '0'
    sell_amount: str = '0'
    fee_sum: str = '0'
    dividend_sum: str = '0'
    standalone_fee_sum: str = '0'
    withholding_tax_sum: str = '0'


class EvidenceTradeItem(BaseModel):
    id: str
    occurred_at: str
    occurred_date_bj: str
    action: str
    raw_kind: str
    sub_kind: str = ''
    symbol: str
    related_symbol: str = ''
    currency: str
    quantity: str
    price: str
    amount: str
    fee: str
    fee_currency: str = ''
    status: str
    source_kind: str
    source_label: str
    platform: str = ''
    batch_id: str | None = None
    source_id: str = ''
    intent_tag: str = ''
    is_reverted: bool = False
    is_record_only: bool = False
    is_baseline: bool = False
    note: str = ''


class EvidenceData(BaseModel):
    metric: EvidenceMetricFilter = 'all'
    target_date: str | None = None
    daily_breakdown: list[DailyBreakdownItem] = Field(default_factory=list)
    trade_summary: EvidenceTradeSummary | None = None
    trades: list[EvidenceTradeItem] = Field(default_factory=list)
    total_trades: int = 0
    page: int = 1
    page_size: int = 50
    has_more: bool = False


class EvidenceResponse(AnalyticsEnvelope):
    tool: Literal['get_evidence'] = 'get_evidence'
    data: EvidenceData


class BackfillPreviewRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', populate_by_name=True)

    date_from: date = Field(alias='from')
    date_to: date = Field(alias='to')
    currency: str
    include_trial: bool = True
    force: bool = False
    allow_overwrite_invalidated_fine: bool = False
    fetch_prices: bool = True

    @field_validator('date_from', 'date_to', mode='before')
    @classmethod
    def _validate_iso_date(cls, value: object) -> date:
        if isinstance(value, date) and not isinstance(value, datetime):
            return value
        if not isinstance(value, str) or not DATE_RE.fullmatch(value):
            raise ValueError('日期格式无效，仅允许 YYYY-MM-DD。')
        try:
            return date.fromisoformat(value)
        except ValueError as exc:
            raise ValueError('日期无效。') from exc

    @field_validator('currency', mode='before')
    @classmethod
    def _validate_currency(cls, value: object) -> str:
        if not isinstance(value, str) or not CURRENCY_RE.fullmatch(value):
            raise ValueError('币种格式无效，仅允许 2–10 位大写字母（如 USD、CNY）。')
        return value

    @model_validator(mode='after')
    def _validate_range(self) -> 'BackfillPreviewRequest':
        if self.date_from > self.date_to:
            raise ValueError('开始日期不能晚于结束日期。')
        if self.date_from < MIN_ANALYTICS_DATE:
            raise ValueError(f'开始日期早于支持范围（{MIN_ANALYTICS_DATE.isoformat()}）。')
        if (self.date_to - self.date_from).days + 1 > MAX_RANGE_DAYS:
            raise ValueError(f'单次回填跨度不能超过 {MAX_RANGE_DAYS} 天。')
        return self


class BackfillEnqueueRequest(BackfillPreviewRequest):
    chunk_days: int = Field(default=31, ge=1, le=31)
    confirmed_input_version: str | None = Field(default=None, max_length=120)
    confirmed_target_evidence_version: str | None = Field(default=None, max_length=120)
    confirmation_token: str | None = Field(default=None, max_length=120)


class BackfillDraftClue(BaseModel):
    source_id: str
    filename: str
    status: str
    platform_display: str = ''
    currency_hint: str | None = None
    updated_at: str | None = None
    note: str = '存在待核对导入草稿（仅供参考，不代表其直接导致当前缺口）'


class BackfillTrialProblemDay(BaseModel):
    date: str
    day_phase: DayPhase = 'historical'
    status: str
    issue_type: str
    missing_symbols: list[str] = Field(default_factory=list)
    can_backfill: bool = False
    reasons: list[str] = Field(default_factory=list)


class BackfillInventoryCounts(BaseModel):
    expected_days: int
    existing_fine: int
    existing_daily: int
    missing: int
    estimated: int
    stale: int
    conflict: int
    unrecoverable_days: int


class BackfillTrialSummary(BaseModel):
    computed_days: int
    final_days: int
    partial_days: int
    missing_price_days: int
    overlap_diff_count: int


class BackfillOverlapDiff(BaseModel):
    date: str
    old_granularity: str
    old_status: str
    trial_status: str
    old_net_pnl: str | None = None
    trial_net_pnl: str | None = None
    net_pnl_diff: str | None = None
    reasons: list[str] = Field(default_factory=list)


class BackfillSymbolDiagnostic(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    symbol: str
    canonical_symbol: str
    market: str
    currency: str
    provider_symbol: str | None = None
    mapping_status: str
    status: str
    account_names: list[str] = Field(default_factory=list)


class BackfillActionItem(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    issue_type: str
    title: str
    date_from: str | None = None
    date_to: str | None = None
    day_count: int = 0
    symbols: list[str] = Field(default_factory=list)
    action_kind: str
    action_label: str


class BackfillPreviewResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    dry_run: Literal[True] = True
    portfolio: Literal['all'] = 'all'
    currency: str
    date_from: str = Field(alias='from')
    date_to: str = Field(alias='to')
    as_of_bj: str | None = None
    today_bj: str | None = None
    force: bool = False
    allow_overwrite_invalidated_fine: bool = False
    fetch_prices: bool = True
    input_version: str
    target_evidence_version: str = ''
    confirmation_token: str | None = None
    ledger_version: int | None = None
    calculation_version: int = CALCULATION_VERSION
    first_verifiable_date: str | None = None
    unrecoverable_openings: list[dict[str, str]] = Field(default_factory=list)
    counts: BackfillInventoryCounts
    affected_days: int
    invalidated_months: list[str] = Field(default_factory=list)
    recalc_marks: list[dict[str, object]] = Field(default_factory=list)
    day_states: dict[str, str] = Field(default_factory=dict)
    draft_clues: list[BackfillDraftClue] = Field(default_factory=list)
    checklist_items: list[str] = Field(default_factory=list)
    trial_summary: BackfillTrialSummary | None = None
    trial_problem_days: list[BackfillTrialProblemDay] = Field(default_factory=list)
    trial_problem_days_total: int = 0
    trial_problem_days_truncated: bool = False
    backfillable_from: str | None = None
    backfillable_to: str | None = None
    backfillable_days: int = 0
    overlap_diffs: list[BackfillOverlapDiff] = Field(default_factory=list)
    fx_warnings: list[str] = Field(default_factory=list)
    mapping_digest: str = ''
    symbol_diagnostics: list[BackfillSymbolDiagnostic] = Field(default_factory=list)
    action_items: list[BackfillActionItem] = Field(default_factory=list)


class DataHealthIssue(BaseModel):
    code: str
    severity: Literal['info', 'warn', 'error'] = 'warn'
    title: str
    detail: str
    date_from: str | None = None
    date_to: str | None = None
    day_count: int = 0
    symbols: list[str] = Field(default_factory=list)


class DataHealthAction(BaseModel):
    action_kind: str
    label: str
    currency: str | None = None
    symbol: str | None = None
    target_date: str | None = None
    target_month: str | None = None
    date_from: str | None = None
    date_to: str | None = None


class DataHealthAccountRow(BaseModel):
    account_id: str
    account_name: str
    platform: str
    currency: str
    statement_verified_until: str | None = None
    statement_period_status: Literal['verified', 'partial', 'unknown', 'manual_only']
    price_coverage_status: Literal['complete', 'partial', 'missing', 'pending_today', 'empty', 'liquidated', 'unknown']
    price_covered_days: int = 0
    price_expected_days: int = 0
    missing_price_symbols: list[str] = Field(default_factory=list)
    unmapped_symbols: list[str] = Field(default_factory=list)
    affected_metrics: list[str] = Field(default_factory=list)
    issues: list[DataHealthIssue] = Field(default_factory=list)
    actions: list[DataHealthAction] = Field(default_factory=list)


class DataHealthResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    currency: str
    date_from: str = Field(alias='from')
    date_to: str = Field(alias='to')
    today_bj: str
    yesterday_bj: str
    fetched_at: str
    mapping_digest: str
    rows: list[DataHealthAccountRow] = Field(default_factory=list)
    portfolio_issues: list[DataHealthIssue] = Field(default_factory=list)
    action_items: list[BackfillActionItem] = Field(default_factory=list)


class HoldingEstimateConfirmedFlows(BaseModel):
    dividends: str | None = None
    interest: str | None = None
    withholding_tax: str | None = None
    fees: str | None = None


class HoldingEstimateItem(BaseModel):
    account_id: str
    account_name: str
    platform: str
    symbol: str
    provider_symbol: str | None = None
    market: str
    currency: str
    status: Literal['estimated', 'observe_only']
    degrade_reason: str | None = None
    start_quantity: str | None = None
    end_quantity: str | None = None
    anchor_price_date: str | None = None
    anchor_close: str | None = None
    end_price_date: str | None = None
    end_close: str | None = None
    price_change_pct: str | None = None
    estimated_price_pnl: str | None = None
    has_ex_dividend: bool = False
    market_end_status: str = 'trading_day'
    notes: list[str] = Field(default_factory=list)


class HoldingEstimateComparison(BaseModel):
    estimated_price_pnl: str | None = None
    actual_net_pnl: str | None = None
    actual_price_pnl: str | None = None
    holdings_change_impact: str | None = None
    confirmed_dividends_and_fees: str | None = None
    unexplained_diff: str | None = None
    comparison_note: str = ''


class HoldingEstimateResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    currency: str
    date_from: str = Field(alias='from')
    date_to: str = Field(alias='to')
    report_status: Literal['reconciled', 'holding_estimate', 'observe_only']
    report_status_label: str
    holdings_basis_date: str | None = None
    price_as_of_date: str | None = None
    statement_verified_until: str | None = None
    unconfirmed_items: list[str] = Field(default_factory=list)
    covered_estimate_subtotal: str | None = None
    covered_symbol_count: int = 0
    degraded_symbol_count: int = 0
    missing_symbols: list[str] = Field(default_factory=list)
    confirmed_flows: HoldingEstimateConfirmedFlows
    items: list[HoldingEstimateItem] = Field(default_factory=list)
    actual_vs_estimate: HoldingEstimateComparison | None = None
    disclaimer: str = ''


# ---------------------------------------------------------------------------
# A5: Look-through Constituents, Multi-Asset Scenario & 250-Day Volatility
# ---------------------------------------------------------------------------

ConstituentScope = Literal['public', 'private']
ScenarioMode = Literal['actual', 'lookthrough']
HoldingsSource = Literal['current_portfolio', 'daily_calendar', 'historical_replay', 'unavailable']


class ConstituentImportRow(BaseModel):
    model_config = ConfigDict(extra='forbid')

    parent_key: str = Field(..., min_length=1, max_length=160)
    child_key: str = Field(..., min_length=1, max_length=160)
    child_symbol: str = Field(default='', max_length=80)
    child_name: str = Field(default='', max_length=160)
    weight: str = Field(..., min_length=1, max_length=32)
    report_date: date | None = None
    disclosed_at: datetime | None = None


class ConstituentImportRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')

    csv_text: str | None = Field(default=None, max_length=500_000)
    items: list[ConstituentImportRow] | None = None
    parent_key: str | None = Field(default=None, max_length=160)
    report_date: date | None = None
    disclosed_at: datetime | None = None
    source: str = Field(default='user_csv', min_length=1, max_length=64)
    version: int = Field(default=1, ge=1, le=999)
    replace_existing: bool = True


class ConstituentBatchSummary(BaseModel):
    scope: ConstituentScope
    parent_key: str
    fund_name: str | None = None
    issuer: str | None = None
    report_date: str
    disclosed_at: str
    source: str
    version: int
    row_count: int
    disclosed_weight_sum: str
    undisclosed_weight: str


class ConstituentImportResponse(BaseModel):
    imported_rows: int
    batches: list[ConstituentBatchSummary] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class ConstituentListResponse(BaseModel):
    batches: list[ConstituentBatchSummary] = Field(default_factory=list)


class ConstituentDeleteRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')

    parent_key: str = Field(..., min_length=1, max_length=160)
    report_date: date
    source: str = Field(..., min_length=1, max_length=64)
    version: int = Field(default=1, ge=1, le=999)


class ConstituentDeleteResponse(BaseModel):
    deleted_rows: int


class LookthroughPathItem(BaseModel):
    holding_key: str
    holding_symbol: str
    chain: list[str] = Field(default_factory=list)
    effective_weight: str
    value: str
    is_direct: bool = False
    report_date: str | None = None
    disclosed_at: str | None = None
    source: str | None = None


class LookthroughExposureItem(BaseModel):
    key: str
    symbol: str
    name: str = ''
    direct_value: str = '0'
    lookthrough_value: str = '0'
    total_value: str
    weight_of_portfolio: str | None = None
    is_expanded_leaf: bool = True
    paths: list[LookthroughPathItem] = Field(default_factory=list)


class LookthroughUndisclosedItem(BaseModel):
    parent_key: str
    parent_symbol: str
    undisclosed_weight: str
    undisclosed_value: str
    reason: str
    report_date: str | None = None
    disclosed_at: str | None = None
    source: str | None = None


class ProxyAssociationItem(BaseModel):
    fund_code: str
    holding_key: str
    holding_symbol: str
    proxy_symbol: str
    proxy_ratio: str | None = None
    label: str = ''
    has_actual_disclosure: bool = False
    is_valuation_proxy_only: Literal[True] = True
    note: str = 'FundProxyMappingRow 仅提供估值代理线索，不能证明实际持有比例；未获得实际成分披露时仅展示关联，不折算穿透权重。'


class LookthroughQueryParams(BaseModel):
    model_config = ConfigDict(extra='forbid', populate_by_name=True)

    currency: str
    as_of: date | None = None
    max_depth: int = Field(default=4, ge=1, le=4)

    @field_validator('currency', mode='before')
    @classmethod
    def _validate_currency(cls, value: object) -> str:
        if not isinstance(value, str) or not CURRENCY_RE.fullmatch(value):
            raise ValueError('币种格式无效，仅允许 2–10 位大写字母（如 USD、CNY）。')
        return value

    @field_validator('as_of', mode='before')
    @classmethod
    def _validate_as_of(cls, value: object) -> date | None:
        if value is None or value == '':
            return None
        if isinstance(value, date) and not isinstance(value, datetime):
            return value
        if not isinstance(value, str) or not DATE_RE.fullmatch(value):
            raise ValueError('as_of 日期格式无效，仅允许 YYYY-MM-DD。')
        return date.fromisoformat(value)


class LookthroughResponse(BaseModel):
    tool: Literal['get_lookthrough'] = 'get_lookthrough'
    schema_version: str = SCHEMA_VERSION
    portfolio: Literal['all'] = 'all'
    currency: str
    as_of: str
    holdings_as_of: str = ''
    holdings_source: HoldingsSource = 'current_portfolio'
    historical_holdings_available: bool = True
    historical_holdings_reason: str | None = None
    max_depth: int = 4
    status: AnalyticsStatus = 'complete'
    valued_market_value: str = '0'
    cash: str = '0'
    total_with_cash: str = '0'
    known_exposure_value: str = '0'
    undisclosed_value: str = '0'
    known_exposure_ratio: str | None = None
    undisclosed_ratio: str | None = None
    weight_conserved: bool = True
    exposures: list[LookthroughExposureItem] = Field(default_factory=list)
    undisclosed_items: list[LookthroughUndisclosedItem] = Field(default_factory=list)
    disclosures_used: list[ConstituentBatchSummary] = Field(default_factory=list)
    expanded_parent_keys: list[str] = Field(default_factory=list)
    proxy_associations: list[ProxyAssociationItem] = Field(default_factory=list)
    cycles_detected: list[str] = Field(default_factory=list)
    depth_limited_keys: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class ScenarioShockInput(BaseModel):
    model_config = ConfigDict(extra='forbid')

    target_key: str = Field(..., min_length=1, max_length=160)
    shock_pct: str = Field(..., min_length=1, max_length=32)


class MultiAssetScenarioRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')

    currency: str
    mode: ScenarioMode = 'actual'
    as_of: date | None = None
    shocks: list[ScenarioShockInput] = Field(default_factory=list, max_length=30)
    include_cash_shock: bool = False

    @field_validator('currency', mode='before')
    @classmethod
    def _validate_currency(cls, value: object) -> str:
        if not isinstance(value, str) or not CURRENCY_RE.fullmatch(value):
            raise ValueError('币种格式无效，仅允许 2–10 位大写字母（如 USD、CNY）。')
        return value


class ScenarioBucketResult(BaseModel):
    target_key: str
    symbol: str
    label: str
    bucket_kind: Literal['holding', 'exposure', 'undisclosed', 'cash']
    base_value: str
    shock_pct: str
    delta: str
    post_value: str
    shocked: bool = False


class MultiAssetScenarioResponse(BaseModel):
    currency: str
    mode: ScenarioMode
    as_of: str
    holdings_as_of: str = ''
    holdings_source: HoldingsSource = 'current_portfolio'
    historical_holdings_available: bool = True
    historical_holdings_reason: str | None = None
    cash_untouched: bool = True
    single_shock_per_principal: Literal[True] = True
    principal_conservation_ok: bool = True
    base_valued_market_value: str
    base_cash: str
    base_total_with_cash: str
    total_delta: str
    post_valued_market_value: str
    post_total_with_cash: str
    portfolio_impact_pct: str | None = None
    total_with_cash_impact_pct: str | None = None
    buckets: list[ScenarioBucketResult] = Field(default_factory=list)
    unmatched_shock_keys: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    disclosure: str = '情景模拟仅作假设性敏感度测算，不构成未来收益预测；同一份本金在所选口径下仅承受一次冲击，现金默认不动。'


class VolatilitySeriesItem(BaseModel):
    key: str
    label: str
    series_kind: Literal['portfolio', 'asset']
    market: str | None = None
    price_basis: str | None = None
    window_trading_days: int = 250
    rolling_window_days: int = 20
    min_required_samples: int = 60
    sample_size: int = 0
    rolling_sample_count: int = 0
    sufficient_sample: bool = False
    as_of_date: str | None = None
    window_start_date: str | None = None
    current_vol_20d: str | None = None
    full_window_vol: str | None = None
    min_vol_20d: str | None = None
    median_vol_20d: str | None = None
    max_vol_20d: str | None = None
    percentile_250d: str | None = None
    status_note: str = ''


class VolatilityQueryParams(BaseModel):
    model_config = ConfigDict(extra='forbid')

    currency: str
    as_of: date | None = None
    window_days: int = Field(default=250, ge=20, le=250)

    @field_validator('currency', mode='before')
    @classmethod
    def _validate_currency(cls, value: object) -> str:
        if not isinstance(value, str) or not CURRENCY_RE.fullmatch(value):
            raise ValueError('币种格式无效，仅允许 2–10 位大写字母（如 USD、CNY）。')
        return value

    @field_validator('as_of', mode='before')
    @classmethod
    def _validate_as_of(cls, value: object) -> date | None:
        if value is None or value == '':
            return None
        if isinstance(value, date) and not isinstance(value, datetime):
            return value
        if not isinstance(value, str) or not DATE_RE.fullmatch(value):
            raise ValueError('as_of 日期格式无效，仅允许 YYYY-MM-DD。')
        return date.fromisoformat(value)


class VolatilityResponse(BaseModel):
    tool: Literal['get_volatility'] = 'get_volatility'
    schema_version: str = SCHEMA_VERSION
    portfolio: Literal['all'] = 'all'
    currency: str
    as_of: str
    window_trading_days: int = 250
    min_required_samples: int = 60
    status: AnalyticsStatus = 'complete'
    portfolio_series: VolatilitySeriesItem | None = None
    asset_series: list[VolatilitySeriesItem] = Field(default_factory=list)
    facts_only_disclosure: str = '仅展示过去 250 个有效交易日的历史波动率与分位事实，样本不足时只列统计事实，不输出任何买卖或择时暗示。'
    warnings: list[str] = Field(default_factory=list)
