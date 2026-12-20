export type Row = Record<string, string>

export type Quote = {
  price: string
  as_of: string
  source: string
  open24h?: string
  nav_date?: string
  delay_label?: string
  freshness?: string
  market_state?: string
  stale?: boolean
  update_error?: string
}

export type Position = {
  platform?: string
  currency?: string
  source_account_id?: string
  symbol: string
  quantity: string
  cost: string
  average_cost: string
  value: string | null
  pnl: string | null
  return: string | null
  quote: Quote | null
}

export type TimestampRow = {
  source_id: string
  symbol: string
  kind: string
  raw_occurred_at: string
  has_explicit_tz: boolean
  raw_local_dt?: string | null
  utc_iso?: string | null
  bj_display?: string | null
  attribution_date?: string | null
  is_cross_day?: boolean
  dst_issue?: string | null
}

export type DstIssue = {
  source_id?: string
  raw_local_dt?: string
  dst_issue?: string
}

export type StatementSummary = {
  parser?: string
  base_currency?: string
  trade_count?: number
  trade_currencies?: string[]
  by_currency?: Record<string, { count: number; amount_sum: string; fee_sum: string; net_sum: string }>
  grand_totals?: Record<string, { tx_count: number; amount_total: string | null; fee_total: string | null; net_total: string | null }>
  equivalent_totals_ignored?: Record<string, { tx_count: number; amount_total: string | null; fee_total: string | null; net_total: string | null }>
  equivalent_subtotals_ignored_count?: number
  ending_position_count?: number
  explicit_timezone?: string | null
  detected_platform?: string | null
  statement_period?: string | null
  recommended_mode?: 'ledger' | 'record_only' | null
  timezone_detection?: {
    offset?: string | null
    iana?: string | null
    confidence?: 'high' | 'medium' | 'conflict' | 'unknown'
    source?: string
    reasons?: string[]
    auto_confirm?: boolean
    dst_issues?: DstIssue[]
  }
  reconciled?: boolean
  cash_movement_count?: number
  cash_reconciled?: boolean | null
  cash_has_fx_exchange?: boolean
  ledger_ready?: boolean
  cash_changes?: Record<string, {
    currency: string
    starting_cash: string
    ending_cash: string
    movements_sum: string
    movement_count: number
    has_fx_exchange: boolean
    reconciled: boolean
  }>
}

export type Batch = {
  account_id: string
  platform?: string
  currency?: string
  id: string
  filename: string
  status: string
  version: number
  created_at: string
  timestamp_rows?: TimestampRow[]
  preview?: Preview | null
  preview_error?: string | null
  payload: {
    rows?: Row[]
    notes?: string[]
    issues?: { row: number; error: string }[]
    dst_issues?: DstIssue[]
    reconciliation_issues?: string[]
    reconciliation_acknowledged?: boolean
    reconciled?: boolean
    commit_mode?: string
    requires_timezone_confirm?: boolean
    timezone_confirmed?: boolean
    timezone_offset?: string
    timezone_iana?: string
    timezone_mode?: 'auto' | 'manual_override'
    statement_summary?: StatementSummary
    raw_text?: string
  }
}

export type Preview = {
  mode?: string
  note?: string
  new_count: number
  duplicate_count: number
  cash: string | null
  positions: Position[]
  timestamp_rows?: TimestampRow[]
}

export const BATCH_FIELDS = [
  'source_id',
  'occurred_at',
  'kind',
  'symbol',
  'currency',
  'quantity',
  'price',
  'fee',
  'fee_currency',
] as const

export const BATCH_FIELD_LABELS = [
  '来源记录ID',
  '时间（含时区）',
  '类型',
  '资产',
  '计价币',
  '数量',
  '成交价',
  '费用',
  '费用币种',
] as const

export const platformName = (s?: string) => (s === 'Alipay' ? '支付宝' : (s ?? ''))

export const kindNames: Record<string, string> = {
  BUY: '买入',
  SELL: '卖出',
  DEPOSIT: '转入',
  WITHDRAWAL: '转出',
  OPENING: '期初',
  DIVIDEND: '现金收入',
  FEE: '独立费用',
}

export const statusNames: Record<string, string> = {
  queued: '等待解析',
  parsing: '正在解析',
  review: '待核对',
  committed: '已入账',
  retracted: '已撤销',
  failed: '待人工处理',
}

export const fmt = (n: string | number | null | undefined, digits = 2) =>
  n == null
    ? '—'
    : Number(n).toLocaleString('zh-CN', { minimumFractionDigits: digits, maximumFractionDigits: digits })

export const signed = (n: string | number | null | undefined, digits = 2) =>
  n == null ? '—' : `${Number(n) > 0 ? '+' : ''}${fmt(n, digits)}`

export const pct = (n: string | null) => (n == null ? '—' : `${fmt(Number(n) * 100)}%`)

export const formatLocalDate = (s: string) => new Date(s).toLocaleString('zh-CN', { hour12: false })
