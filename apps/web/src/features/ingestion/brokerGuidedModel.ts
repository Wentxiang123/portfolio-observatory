export type FirstClassBroker = 'ibkr' | 'moomoo' | 'other'
export type ImportTaskKind = 'monthly_ledger' | 'mid_month_record' | 'quick_snapshot'

export type BrokerTaskGuide = {
  broker: FirstClassBroker
  brokerLabel: string
  task: ImportTaskKind
  taskLabel: string
  platformHint: string
  recommendedMode: 'ledger' | 'record_only' | 'manual_snapshot'
  recommendedFile: string
  verificationPromise: string
  caution: string
}

export type AccountCoverageData = {
  account_id: string
  account_name: string
  platform: string
  currency: string
  latest_verifiable_opening: string | null
  statement_verified_until: string | null
  has_gaps: boolean
  verified_ranges: Array<{ from: string; to: string }>
  gaps: Array<{ from: string; to: string; days: number }>
  record_only_ranges: Array<{ from: string; to: string }>
  unverified_ledger_groups: number
  current_month_status: string
  current_month_note: string
}

export type MultiMonthPreviewData = {
  account_id: string
  account_name: string
  currency: string
  chain_continuous: boolean
  all_months_verified: boolean
  continuous_verified: boolean
  range_from: string | null
  range_to: string | null
  ordered_items: Array<{
    order_index: number
    source_id: string
    filename: string
    status: string
    selected_mode?: string
    selected_account_id?: string | null
    latest_version_no: number
    active_commit_group_id: string | null
    verdict: string
    statement_from: string | null
    statement_to: string | null
    statement_type: string
    cash_reconciled: boolean
    positions_reconciled: boolean
    month_verified?: boolean
    account_matches?: boolean
    currency_matches?: boolean
    platform_matches?: boolean
    opening_cash: string | null
    closing_cash: string | null
    has_explicit_opening_positions: boolean
    has_closing_positions: boolean
    can_verify_independently: boolean
    issues: Array<{ code: string; message: string }>
  }>
  transitions: Array<{
    from_source_id: string
    to_source_id: string
    from_period_to: string | null
    to_period_from: string | null
    date_contiguous: boolean
    cash_continuous: boolean | null
    positions_continuous: boolean | null
    issues: Array<{ code: string; message: string }>
  }>
  duplicate_periods: Array<{
    code: string
    statement_from: string
    statement_to: string
    first_source_id: string
    duplicate_source_id: string
    message: string
  }>
  missing_gaps: Array<{
    from: string
    to: string
    days: number
    between_sources: string[]
  }>
  issues: Array<{ code: string; message: string; source_id?: string }>
}

export const FIRST_CLASS_BROKERS: Array<{ id: FirstClassBroker; label: string; platformHint: string; subtitle: string }> = [
  { id: 'ibkr', label: 'IBKR 盈透证券', platformHint: 'IBKR', subtitle: '优先导出 Activity Statement CSV（含 Cash Report / Trades / Open Positions / MTM）' },
  { id: 'moomoo', label: 'moomoo 富途', platformHint: 'moomoo', subtitle: '优先导出英文月结单 PDF（含 Beginning/Ending Positions 与 Changes in Cash）' },
  { id: 'other', label: '其他券商 / 通用表格', platformHint: '', subtitle: '支持 CSV / Excel / PDF / 截图，按核对台手工列映射导入' },
]

export const IMPORT_TASKS: Array<{ id: ImportTaskKind; label: string; desc: string }> = [
  { id: 'monthly_ledger', label: '补齐正式月结单（严格账本）', desc: '现金与证券持仓双平账，推进账户对账截止日' },
  { id: 'mid_month_record', label: '仅记录月中成交（观察档）', desc: '先记一笔交易复盘，待正式月结单出炉后再升级并去重' },
  { id: 'quick_snapshot', label: '录入当前持仓快照', desc: '不改动现金账本，用于观察当前持仓与估值' },
]

export function getBrokerTaskGuide(broker: FirstClassBroker, task: ImportTaskKind): BrokerTaskGuide {
  const brokerMeta = FIRST_CLASS_BROKERS.find((b) => b.id === broker) ?? FIRST_CLASS_BROKERS[2]
  const taskMeta = IMPORT_TASKS.find((t) => t.id === task) ?? IMPORT_TASKS[0]

  if (broker === 'ibkr') {
    if (task === 'monthly_ledger') {
      return {
        broker,
        brokerLabel: brokerMeta.label,
        task,
        taskLabel: taskMeta.label,
        platformHint: 'IBKR',
        recommendedMode: 'ledger',
        recommendedFile: 'IBKR Activity Statement CSV（推荐包含 Cash Report、Trades、Open Positions 与 Mark-to-Market Performance Summary）',
        verificationPromise: '同时校验期初/期末现金与证券持仓数量；无交易但余额核平的月份亦可推进对账截止日。',
        caution: '请按自然月顺序提交；若账户已有更晚账期的期初基线，需先撤回或从最早月起顺序导入。',
      }
    }
    if (task === 'mid_month_record') {
      return {
        broker,
        brokerLabel: brokerMeta.label,
        task,
        taskLabel: taskMeta.label,
        platformHint: 'IBKR',
        recommendedMode: 'record_only',
        recommendedFile: 'IBKR 月中成交导出 CSV / Trade Confirmation',
        verificationPromise: '仅留档交易明细，不影响正式现金账本；次月上传正式月结单升级严格账本时自动去重并保留原凭证。',
        caution: '当月正式月结单未出前，不会推进账户严格对账截止日。',
      }
    }
    return {
      broker,
      brokerLabel: brokerMeta.label,
      task,
      taskLabel: taskMeta.label,
      platformHint: 'IBKR',
      recommendedMode: 'manual_snapshot',
      recommendedFile: 'IBKR 持仓导出 CSV 或持仓页面截图',
      verificationPromise: '写入当前持仓快照，与严格账本清晰隔离。',
      caution: '快照不包含现金流水，不会替代正式月结单对账。',
    }
  }

  if (broker === 'moomoo') {
    if (task === 'monthly_ledger') {
      return {
        broker,
        brokerLabel: brokerMeta.label,
        task,
        taskLabel: taskMeta.label,
        platformHint: 'moomoo',
        recommendedMode: 'ledger',
        recommendedFile: 'moomoo 英文月结单 PDF（Monthly Statement，含 Beginning/Ending Positions 与 Changes in Cash）',
        verificationPromise: '自动忽略本位币 Equivalent 等值行，分别校验现金与证券持仓；空仓期初（Total Number: 0）自动识别。',
        caution: '如月结单含未配对跨币种换汇（Currency Exchange），将阻断严格账本确认且绝不将换汇视为外部入金。',
      }
    }
    if (task === 'mid_month_record') {
      return {
        broker,
        brokerLabel: brokerMeta.label,
        task,
        taskLabel: taskMeta.label,
        platformHint: 'moomoo',
        recommendedMode: 'record_only',
        recommendedFile: 'moomoo 月中成交导出 CSV / 交割单 PDF',
        verificationPromise: '仅留档成交记录；待月结单出炉重传或上传正式 PDF 升级为严格账本时自动去重。',
        caution: '仅记录模式不计入严格账本现金余额。',
      }
    }
    return {
      broker,
      brokerLabel: brokerMeta.label,
      task,
      taskLabel: taskMeta.label,
      platformHint: 'moomoo',
      recommendedMode: 'manual_snapshot',
      recommendedFile: 'moomoo 持仓页面截图或导出表格',
      verificationPromise: '写入当前持仓快照，不影响严格账本现金。',
      caution: '快照不替代正式月结单。',
    }
  }

  return {
    broker: 'other',
    brokerLabel: brokerMeta.label,
    task,
    taskLabel: taskMeta.label,
    platformHint: '',
    recommendedMode: task === 'monthly_ledger' ? 'ledger' : task === 'quick_snapshot' ? 'manual_snapshot' : 'record_only',
    recommendedFile: '券商标准 CSV / Excel / PDF / 截图（可在核对台手工映射列）',
    verificationPromise: '核对台展示原文证据与逐行校验结果，无平账证据时绝不标为已平账。',
    caution: '非标准版式请先在核对台确认时区、费用与期初期末余额。',
  }
}

export function formatCoverageSummary(cov: AccountCoverageData | null): string {
  if (!cov) return '尚未选择账户或暂无对账覆盖记录。'
  if (!cov.statement_verified_until) {
    return `${cov.account_name}（${cov.currency}）尚未有已双平账的正式月结单。${cov.current_month_note}`
  }
  const base = `${cov.account_name}（${cov.currency}）连续核对区间：${cov.latest_verifiable_opening ?? '—'} 至 ${cov.statement_verified_until}`
  if (cov.has_gaps && cov.gaps.length > 0) {
    const gapDesc = cov.gaps.map((g) => `${g.from} ~ ${g.to}`).join('、')
    return `${base}；存在中间缺口（${gapDesc}），不可按最晚月份冒充连续完整。`
  }
  return `${base}（无中间缺口）。${cov.current_month_note}`
}

export function summarizeMultiMonthPreview(data: MultiMonthPreviewData): {
  badge: string
  tone: 'green' | 'warn' | 'neutral'
  headline: string
} {
  if (data.continuous_verified) {
    return {
      badge: '全部逐月已核对入账',
      tone: 'green',
      headline: `共 ${data.ordered_items.length} 份账单（${data.range_from ?? '—'} 至 ${data.range_to ?? '—'}），全部已按严格账本双平账提交且跨月连续。`,
    }
  }
  if (data.chain_continuous) {
    return {
      badge: '草稿跨月衔接正常（待逐月核对提交）',
      tone: 'neutral',
      headline: `共 ${data.ordered_items.length} 份账单（${data.range_from ?? '—'} 至 ${data.range_to ?? '—'}），账期、现金与持仓跨月衔接正常；请按序号逐月打开核对台确认并提交。`,
    }
  }
  const reasons: string[] = []
  if (data.duplicate_periods.length > 0) reasons.push(`${data.duplicate_periods.length} 处同月重复`)
  if (data.missing_gaps.length > 0) reasons.push(`${data.missing_gaps.length} 处中间缺月`)
  const otherBreaks = data.issues.filter((i) => !['duplicate_period', 'missing_month_gap'].includes(i.code)).length
  if (otherBreaks > 0) reasons.push(`${otherBreaks} 处衔接或账期/账户异常`)
  return {
    badge: '存在缺口或衔接异常',
    tone: 'warn',
    headline: `共 ${data.ordered_items.length} 份账单，检测到：${reasons.join('、') || '待核对项'}；各月仍保留独立解析版本，可逐月核查或补齐缺月。`,
  }
}
