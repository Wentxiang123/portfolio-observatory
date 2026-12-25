import { useCallback, useEffect, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { api } from '../../api'
import { invalidatePortfolioQueries } from '../../queries'

type PlatformSuggestion = {
  platform_id: string
  display_name: string
  legacy_platform: string
  aliases: string[]
}

type CoverageCounts = {
  trade?: number
  verification?: number
  excluded?: number
  unresolved?: number
}

type SourceSummary = {
  id: string
  filename: string
  suffix: string
  status: string
  latest_version_no: number
  platform_display: string
  platform_id: string
  currency_hint: string | null
  extractor_layer: string | null
  extractor_name: string | null
  l1_certified: boolean
  verdict: 'pass' | 'review' | 'blocked'
  preview_digest: string
  coverage_counts: CoverageCounts
  hard_blocks_count: number
  warnings_count: number
  active_commit_group_id: string | null
  selected_account_id: string | null
  new_account_spec: { name?: string; platform?: string; currency?: string; confirm_create?: boolean } | null
  selected_mode: 'record_only' | 'position_action' | 'ledger'
  timezone_mode: 'auto' | 'manual_override'
  timezone_spec: string | null
  timezone_confirmed: boolean
  created_at: string
  impact_preview?: {
    mode?: string
    included_trade_count?: number
    cash_delta_by_currency?: Record<string, string>
    external_flow_by_currency?: Record<string, string>
    quantity_delta_by_symbol?: Record<string, string>
    fee_missing_count?: number
    suspected_duplicate_count?: number
    exact_duplicate_count?: number
  }
}

type SourceRow = {
  id: string
  row_index: number
  section_name: string
  locator: Record<string, unknown>
  raw_text: string
  role: 'trade' | 'verification' | 'excluded' | 'unresolved'
  role_reason: string
  included: boolean
  external_ref: string
  kind: string
  symbol: string
  trade_currency: string
  quantity: string | null
  price: string | null
  gross_amount: string | null
  net_amount: string | null
  fee: string | null
  fee_currency: string
  fee_missing: boolean
  fee_source: string
  raw_occurred_at: string
  has_explicit_tz: boolean
  raw_local_dt: string
  time_precision: 'datetime' | 'date' | 'unknown'
  occurred_at_utc: string | null
  dst_issue: string | null
  duplicate_status: 'none' | 'exact' | 'suspected' | 'conflict' | 'reimport'
  issues: string[]
  warnings: string[]
}

type AccountCandidate = {
  id: string
  name: string
  platform: string
  currency: string
  match_reason: string
}

type MappingField = {
  key: string
  label: string
}

type SourceSection = {
  section_id?: string
  name: string
  sheet?: string | null
  header_row?: number | null
  row_count: number
  ignored_preamble_rows?: number
  headers?: string[]
  detected_mapping?: Record<string, string>
  ambiguous_columns?: Array<{ canonical: string; candidates: string[] }>
  unmapped_columns?: string[]
  skip_section?: boolean
  manual_mapped?: boolean
  extraction_mode?: string
}

type SourceDetail = SourceSummary & {
  sections?: SourceSection[]
  notes: string[]
  metadata_summary?: {
    timezone_hint?: string | null
    timezone_hint_iana?: string | null
    timezone_hint_evidence?: string | null
    experimental_adapter?: boolean
    [key: string]: unknown
  }
  hard_blocks: Array<{ code: string; row_index?: number; message: string }>
  warnings: Array<{ code: string; row_index?: number; message: string }>
  account_candidates: AccountCandidate[]
  all_accounts?: AccountCandidate[]
  balance_checks: { status?: string; reconciled?: boolean; reason?: string; currencies?: Record<string, { status: string; diff: string | null }> }
  rows: SourceRow[]
}

const ROLE_LABELS: Record<string, string> = {
  trade: '成交/变动',
  verification: '辅助核验',
  excluded: '明确排除',
  unresolved: '未处理',
}

const VERDICT_LABELS: Record<string, string> = {
  pass: '通过',
  review: '待核对',
  blocked: '已阻断',
}

const STATUS_LABELS: Record<string, string> = {
  draft: '草稿',
  review: '待核对',
  blocked: '已阻断',
  committed: '已提交',
  retracted: '已撤销',
  cancelled: '已取消',
  failed: '解析失败',
}

const DUP_LABELS: Record<string, string> = {
  exact: '精确重复（幂等跳过）',
  suspected: '疑似重复（请核对）',
  conflict: '重复冲突（已阻断）',
  reimport: '已撤销后重导（保留审计）',
}

const TZ_CHOICES = [
  'Asia/Shanghai',
  'Asia/Kuala_Lumpur',
  'Asia/Hong_Kong',
  'Asia/Singapore',
  'America/New_York',
  'UTC',
]

export function IngestionWorkbench({
  ownerKey,
  focusSourceId = null,
  onFocusSource,
  onClearFocusSource,
  onInspectBatchTrades,
  onNotice,
  onError,
  onChanged,
}: {
  ownerKey: string
  focusSourceId?: string | null
  onFocusSource?: (sourceId: string) => void
  onClearFocusSource?: () => void
  onInspectBatchTrades?: (batchId: string) => void
  onNotice: (msg: string) => void
  onError: (msg: string) => void
  onChanged?: () => Promise<void>
}) {
  const [platformHint, setPlatformHint] = useState('')
  const [currencyHint, setCurrencyHint] = useState('')
  const [uploading, setUploading] = useState(false)
  const [busy, setBusy] = useState(false)
  const [detail, setDetail] = useState<SourceDetail | null>(null)
  const [evidenceFilter, setEvidenceFilter] = useState<'all' | 'trade' | 'verification' | 'excluded' | 'unresolved'>('all')
  const [localError, setLocalError] = useState('')

  // Review draft state
  const [revAccountId, setRevAccountId] = useState('')
  const [revCreateNew, setRevCreateNew] = useState(false)
  const [revNewName, setRevNewName] = useState('')
  const [revNewCurrency, setRevNewCurrency] = useState('USD')
  const [revMode, setRevMode] = useState<'record_only' | 'position_action' | 'ledger'>('record_only')
  const [revTzMode, setRevTzMode] = useState<'auto' | 'manual_override'>('auto')
  const [revTzSpec, setRevTzSpec] = useState('Asia/Shanghai')
  const [revTzConfirmed, setRevTzConfirmed] = useState(false)
  const [feeEdits, setFeeEdits] = useState<Record<number, string>>({})
  const [timeEdits, setTimeEdits] = useState<Record<number, string>>({})
  const [includeEdits, setIncludeEdits] = useState<Record<number, boolean>>({})
  const [roleEdits, setRoleEdits] = useState<Record<number, { role: string; included: boolean; reason: string }>>({})
  const [showMapping, setShowMapping] = useState(false)
  const [sectionMaps, setSectionMaps] = useState<Record<string, Record<string, string>>>({})
  const [sectionSkips, setSectionSkips] = useState<Record<string, boolean>>({})

  const detailReqRef = useRef(0)
  const activeSourceIdRef = useRef<string | null>(null)
  const focusRef = useRef<string | null>(focusSourceId)

  useEffect(() => {
    focusRef.current = focusSourceId
  }, [focusSourceId])

  const platformsQuery = useQuery({
    queryKey: ['owner', ownerKey, 'ingestion-platforms'] as const,
    queryFn: () => api<{ items: PlatformSuggestion[] }>('/ingestion/platforms'),
    staleTime: 5 * 60_000,
  })
  const mappingFieldsQuery = useQuery({
    queryKey: ['owner', ownerKey, 'ingestion-mapping-fields'] as const,
    queryFn: () => api<{ items: MappingField[] }>('/ingestion/mapping-fields'),
    staleTime: 5 * 60_000,
  })
  const sourcesQuery = useQuery({
    queryKey: ['owner', ownerKey, 'ingestion-sources'] as const,
    queryFn: () => api<{ items: SourceSummary[] }>('/ingestion/sources'),
    staleTime: 10_000,
  })

  const applyDetail = useCallback((d: SourceDetail) => {
    activeSourceIdRef.current = d.id
    setDetail(d)
    setRevAccountId(d.selected_account_id || '')
    setRevCreateNew(Boolean(d.new_account_spec?.confirm_create))
    setRevNewName(d.new_account_spec?.name || (d.platform_display ? `${d.platform_display} · ${d.currency_hint || 'USD'}` : ''))
    setRevNewCurrency(d.new_account_spec?.currency || d.currency_hint || 'USD')
    setRevMode(d.selected_mode || 'record_only')
    setRevTzMode(d.timezone_mode || 'auto')
    setRevTzSpec(d.timezone_spec || d.metadata_summary?.timezone_hint_iana || 'Asia/Shanghai')
    setRevTzConfirmed(Boolean(d.timezone_confirmed))
    setFeeEdits({})
    setTimeEdits({})
    setIncludeEdits({})
    setRoleEdits({})
    const initMaps: Record<string, Record<string, string>> = {}
    const initSkips: Record<string, boolean> = {}
    let shouldOpenMap = false
    for (const sec of d.sections || []) {
      if (sec.section_id && sec.headers?.length && sec.extraction_mode !== 'ibkr_activity_csv') {
        initMaps[sec.section_id] = { ...(sec.detected_mapping || {}) }
        initSkips[sec.section_id] = Boolean(sec.skip_section)
        if ((sec.ambiguous_columns && sec.ambiguous_columns.length > 0) || sec.manual_mapped) {
          shouldOpenMap = true
        }
      }
    }
    setSectionMaps(initMaps)
    setSectionSkips(initSkips)
    setShowMapping(shouldOpenMap)
    setLocalError('')
  }, [])

  const openSource = useCallback(async (sourceId: string) => {
    const reqId = ++detailReqRef.current
    try {
      const d = await api<SourceDetail>(`/ingestion/sources/${encodeURIComponent(sourceId)}`)
      if (detailReqRef.current !== reqId) return
      applyDetail(d)
      onFocusSource?.(sourceId)
    } catch (err) {
      if (detailReqRef.current !== reqId) return
      onError(err instanceof Error ? err.message : '加载导入草稿失败')
    }
  }, [applyDetail, onError, onFocusSource])

  const closeModal = useCallback((clearUrl = true) => {
    detailReqRef.current += 1
    activeSourceIdRef.current = null
    setDetail(null)
    if (clearUrl && focusRef.current) onClearFocusSource?.()
  }, [onClearFocusSource])

  useEffect(() => {
    let cancelled = false
    if (!focusSourceId) {
      detailReqRef.current += 1
      if (activeSourceIdRef.current) {
        activeSourceIdRef.current = null
        void Promise.resolve().then(() => {
          if (!cancelled) setDetail(null)
        })
      }
      return () => {
        cancelled = true
      }
    }
    if (activeSourceIdRef.current === focusSourceId) return
    const reqId = ++detailReqRef.current
    void api<SourceDetail>(`/ingestion/sources/${encodeURIComponent(focusSourceId)}`)
      .then((d) => {
        if (cancelled || detailReqRef.current !== reqId || focusRef.current !== focusSourceId) return
        applyDetail(d)
      })
      .catch(() => {
        if (cancelled || detailReqRef.current !== reqId) return
        onClearFocusSource?.()
      })
    return () => {
      cancelled = true
    }
  }, [focusSourceId, applyDetail, onClearFocusSource])

  useEffect(() => {
    if (!detail) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !busy) closeModal(true)
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [detail, busy, closeModal])

  async function handleDraftUpload(file?: File) {
    if (!file) return
    setUploading(true)
    setLocalError('')
    try {
      const fd = new FormData()
      fd.append('file', file)
      if (platformHint.trim()) fd.append('platform_hint', platformHint.trim())
      if (currencyHint.trim()) fd.append('currency_hint', currencyHint.trim().toUpperCase())
      const d = await api<SourceDetail & { reused_existing?: boolean }>('/ingestion/sources', fd)
      await sourcesQuery.refetch()
      applyDetail(d)
      onFocusSource?.(d.id)
      onNotice(d.reused_existing ? '已找回同文件既有草稿/来源。' : '已生成账户无关导入草稿（未创建财务账户）。')
    } catch (err) {
      onError(err instanceof Error ? err.message : '上传草稿失败')
    } finally {
      setUploading(false)
    }
  }

  async function handleApplyMapping() {
    if (!detail) return
    const editableSecs = (detail.sections || []).filter(
      (s) => s.section_id && s.headers?.length && s.extraction_mode !== 'ibkr_activity_csv',
    )
    if (editableSecs.length === 0) return
    setBusy(true)
    setLocalError('')
    try {
      const payload = {
        section_mappings: editableSecs.map((s) => ({
          section_id: s.section_id!,
          header_row: s.header_row ?? undefined,
          skip_section: Boolean(sectionSkips[s.section_id!]),
          mapping: Object.fromEntries(
            Object.entries(sectionMaps[s.section_id!] || {}).filter(([, v]) => Boolean(v)),
          ),
        })),
        edit_reason: '核对台手工列映射重算',
      }
      const updated = await api<SourceDetail>(
        `/ingestion/sources/${encodeURIComponent(detail.id)}/mapping`,
        payload,
        'PUT',
      )
      await sourcesQuery.refetch()
      applyDetail(updated)
      onNotice(`已从原件重新解析生成 v${updated.latest_version_no}（旧预览摘要已失效）。`)
    } catch (err) {
      setLocalError(err instanceof Error ? err.message : '应用列映射失败')
    } finally {
      setBusy(false)
    }
  }

  async function handleSaveReview(extraOpts?: {
    confirmDateOnlyCashflows?: boolean
    excludeNonTradeCashflows?: boolean
  }) {
    if (!detail) return
    setBusy(true)
    setLocalError('')
    try {
      const rowEdits: Array<Record<string, unknown>> = []
      const touched = new Set<number>([
        ...Object.keys(feeEdits).map(Number),
        ...Object.keys(timeEdits).map(Number),
        ...Object.keys(includeEdits).map(Number),
        ...Object.keys(roleEdits).map(Number),
      ])
      for (const idx of touched) {
        const patch: Record<string, unknown> = { row_index: idx }
        if (idx in feeEdits) patch.fee = feeEdits[idx]
        if (idx in timeEdits) patch.occurred_at = timeEdits[idx]
        if (idx in includeEdits) patch.included = includeEdits[idx]
        if (idx in roleEdits) {
          patch.role = roleEdits[idx].role
          patch.included = roleEdits[idx].included
          patch.reason = roleEdits[idx].reason
        }
        rowEdits.push(patch)
      }
      const body: Record<string, unknown> = {
        selected_mode: revMode,
        timezone_mode: revTzMode,
        timezone_spec: revTzMode === 'manual_override' ? revTzSpec : null,
        timezone_confirmed: revTzConfirmed,
        confirm_date_only_cashflows: Boolean(extraOpts?.confirmDateOnlyCashflows),
        exclude_non_trade_cashflows: Boolean(extraOpts?.excludeNonTradeCashflows),
        row_edits: rowEdits,
      }
      if (revCreateNew) {
        body.new_account_spec = {
          name: revNewName.trim() || `${detail.platform_display || '自定义'} · ${revNewCurrency}`,
          platform: detail.platform_display || 'Custom',
          currency: revNewCurrency.trim().toUpperCase(),
          confirm_create: true,
        }
      } else if (revAccountId) {
        body.selected_account_id = revAccountId
      } else {
        body.clear_account = true
      }
      const updated = await api<SourceDetail>(
        `/ingestion/sources/${encodeURIComponent(detail.id)}/review`,
        body,
        'PUT',
      )
      await sourcesQuery.refetch()
      applyDetail(updated)
      onNotice('已保存核对并重新执行服务端核验。')
    } catch (err) {
      setLocalError(err instanceof Error ? err.message : '保存核对失败')
    } finally {
      setBusy(false)
    }
  }

  async function handleCommit() {
    if (!detail) return
    setBusy(true)
    setLocalError('')
    try {
      const idem = `ing_${detail.id}_v${detail.latest_version_no}_${detail.preview_digest.slice(-10)}`
      const res = await api<{ ok: boolean; batch_id?: string; committed_count?: number; already_committed?: boolean }>(
        `/ingestion/sources/${encodeURIComponent(detail.id)}/commit`,
        {
          version_no: detail.latest_version_no,
          preview_digest: detail.preview_digest,
          idempotency_key: idem,
          mode: detail.selected_mode,
        },
      )
      closeModal(!res.batch_id || !onInspectBatchTrades)
      await sourcesQuery.refetch()
      await invalidatePortfolioQueries(ownerKey)
      await onChanged?.()
      onNotice(res.already_committed ? '该草稿此前已提交，未重复写入。' : `提交成功（新增 ${res.committed_count ?? 0} 条记录）。`)
      if (res.batch_id && onInspectBatchTrades) {
        onInspectBatchTrades(res.batch_id)
      }
    } catch (err) {
      setLocalError(err instanceof Error ? err.message : '提交失败')
    } finally {
      setBusy(false)
    }
  }

  async function handleCancel(sourceId: string) {
    setBusy(true)
    setLocalError('')
    try {
      await api(`/ingestion/sources/${encodeURIComponent(sourceId)}/cancel`, {})
      if (detail?.id === sourceId) closeModal(true)
      await sourcesQuery.refetch()
      onNotice('草稿已取消，未产生任何财务账户或流水写入。')
    } catch (err) {
      const msg = err instanceof Error ? err.message : '取消失败'
      setLocalError(msg)
      onError(msg)
    } finally {
      setBusy(false)
    }
  }

  async function handleRetractGroup(groupId: string) {
    setBusy(true)
    setLocalError('')
    try {
      await api(`/ingestion/commit-groups/${encodeURIComponent(groupId)}/retract`, {})
      closeModal(true)
      await sourcesQuery.refetch()
      await invalidatePortfolioQueries(ownerKey)
      await onChanged?.()
      onNotice('已撤销提交组，凭证与审计链已保留。')
    } catch (err) {
      setLocalError(err instanceof Error ? err.message : '撤销提交组失败')
    } finally {
      setBusy(false)
    }
  }

  const sources = sourcesQuery.data?.items ?? []
  const suggestions = platformsQuery.data?.items ?? []
  const mappingFields = mappingFieldsQuery.data?.items ?? []
  const editableSections = (detail?.sections ?? []).filter(
    (s) => s.section_id && s.headers?.length && s.extraction_mode !== 'ibkr_activity_csv',
  )
  const isIbkrExperimental = Boolean(detail?.extractor_name?.startsWith('ibkr_activity_csv'))
  const tzHintIana = detail?.metadata_summary?.timezone_hint_iana || null
  const tzHintRaw = detail?.metadata_summary?.timezone_hint || null
  const tzHintEvidence = detail?.metadata_summary?.timezone_hint_evidence || null
  const hasNonEquityTradeRows = Boolean(
    detail?.rows.some((r) => r.role === 'trade' && !['BUY', 'SELL'].includes(r.kind)),
  )
  const nonTradeCashflowCount = (detail?.rows ?? []).filter(
    (r) => r.role === 'trade' && r.included && !['BUY', 'SELL'].includes(r.kind),
  ).length
  const dateOnlyCashflowCount = (detail?.rows ?? []).filter(
    (r) =>
      r.role === 'trade' &&
      r.included &&
      ['DEPOSIT', 'WITHDRAWAL', 'DIVIDEND', 'FEE'].includes(r.kind) &&
      r.time_precision === 'date' &&
      !r.occurred_at_utc,
  ).length
  const filteredRows = (detail?.rows ?? []).filter((r) => evidenceFilter === 'all' || r.role === evidenceFilter)
  const canCommit = Boolean(
    detail &&
    ['review', 'draft'].includes(detail.status) &&
    detail.hard_blocks.length === 0 &&
    detail.preview_digest,
  )

  return (
    <section className="card ingestion-workbench" aria-label="多格式导入草稿与核对台">
      <div className="section-heading wrap-heading">
        <div>
          <h2>导入草稿与核对台</h2>
          <small className="muted">先保存草稿并解析，再绑定账户与确认模式（取消或坏文件不产生任何财务写入）</small>
        </div>
        <button type="button" className="text-button" onClick={() => void sourcesQuery.refetch()}>
          刷新草稿
        </button>
      </div>

      <div className="import-source-bar ingestion-upload-bar">
        <label>
          平台提示（开放输入）
          <input
            type="text"
            aria-label="草稿平台提示"
            list="m1a-platform-hints"
            placeholder="可选，如 IBKR / 自定义券商"
            value={platformHint}
            onChange={(e) => setPlatformHint(e.target.value)}
          />
          <datalist id="m1a-platform-hints">
            {suggestions.map((s) => (
              <option key={s.platform_id} value={s.display_name} />
            ))}
          </datalist>
        </label>
        <label>
          币种提示（可选）
          <input
            type="text"
            aria-label="草稿币种提示"
            placeholder="如 USD / CNY"
            maxLength={10}
            value={currencyHint}
            onChange={(e) => setCurrencyHint(e.target.value.toUpperCase())}
          />
        </label>
        <label className={`primary file-button ${uploading ? 'disabled' : ''}`}>
          {uploading ? '解析草稿中…' : '上传为草稿'}
          <input
            type="file"
            aria-label="上传账单为草稿"
            disabled={uploading}
            accept=".csv,.tsv,.txt,.xlsx,.xls,.json,.pdf,.png,.jpg,.jpeg,.webp"
            onChange={(e) => {
              void handleDraftUpload(e.target.files?.[0])
              e.target.value = ''
            }}
          />
        </label>
      </div>

      {sources.length > 0 && (
        <div className="batch-list" style={{ marginTop: 12 }}>
          {sources.map((s) => {
            const cov = s.coverage_counts || {}
            return (
              <div key={s.id}>
                <span className="document-icon">{(s.suffix || 'FILE').replace('.', '').toUpperCase()}</span>
                <div className="batch-name">
                  <b>{s.filename}</b>
                  <small>
                    {s.platform_display || '未指定平台'} · {s.extractor_layer || 'L2'} · v{s.latest_version_no}
                    {' · '}成交 {cov.trade ?? 0} / 核验 {cov.verification ?? 0} / 排除 {cov.excluded ?? 0} / 未处理 {cov.unresolved ?? 0}
                  </small>
                </div>
                <span className={`pill ${s.verdict === 'pass' ? 'green' : s.verdict === 'blocked' ? 'warn' : ''}`}>
                  {STATUS_LABELS[s.status] ?? s.status} · {VERDICT_LABELS[s.verdict] ?? s.verdict}
                </span>
                <button type="button" className="secondary" onClick={() => void openSource(s.id)}>
                  {s.status === 'committed' ? '查看追溯' : '打开核对台'}
                </button>
                {!['committed', 'retracted', 'cancelled'].includes(s.status) && (
                  <button type="button" className="text-button" disabled={busy} onClick={() => void handleCancel(s.id)}>
                    取消
                  </button>
                )}
              </div>
            )
          })}
        </div>
      )}

      {detail && (
        <div className="modal-backdrop">
          <section className="modal modal-wide" role="dialog" aria-modal="true" aria-label="导入草稿核对台">
            <div className="modal-header">
              <div>
                <h2>{detail.filename}</h2>
                <small className="muted">
                  平台：{detail.platform_display || '未指定'}（{detail.platform_id}）
                  {' · '}路径：{detail.extractor_layer} / {detail.extractor_name}
                  {' · '}版本 v{detail.latest_version_no}
                  {' · '}核验：{VERDICT_LABELS[detail.verdict] ?? detail.verdict}
                  {isIbkrExperimental ? ' · 实验性版式（强制人工核对）' : ''}
                </small>
              </div>
              <button type="button" className="close" aria-label="关闭草稿核对台" onClick={() => closeModal(true)}>×</button>
            </div>

            <div className="modal-body ingestion-modal-body">
              {localError && <div className="error" role="alert">{localError}</div>}

              <div className="ingestion-controls-grid">
                <label>
                  写入模式
                  <select
                    aria-label="草稿写入模式"
                    disabled={detail.status === 'committed'}
                    value={revMode}
                    onChange={(e) => setRevMode(e.target.value as 'record_only' | 'position_action' | 'ledger')}
                  >
                    <option value="record_only">仅记录交易明细（不改现金/持仓）</option>
                    <option value="position_action">持仓操作（按操作规则变动）</option>
                    <option value="ledger">严格账本（校验完整余额连续性）</option>
                  </select>
                </label>
                <label>
                  时间依据
                  <select
                    aria-label="草稿时间依据"
                    disabled={detail.status === 'committed'}
                    value={revTzMode}
                    onChange={(e) => setRevTzMode(e.target.value as 'auto' | 'manual_override')}
                  >
                    <option value="auto">按文件识别（显式时区不可改写）</option>
                    <option value="manual_override">指定无时区记录 IANA 时区</option>
                  </select>
                </label>
                {revTzMode === 'manual_override' && (
                  <label>
                    IANA 时区
                    <select aria-label="草稿指定时区" disabled={detail.status === 'committed'} value={revTzSpec} onChange={(e) => setRevTzSpec(e.target.value)}>
                      {TZ_CHOICES.map((tz) => <option key={tz} value={tz}>{tz}</option>)}
                    </select>
                  </label>
                )}
                <label style={{ display: 'flex', alignItems: 'center', gap: 6, alignSelf: 'end' }}>
                  <input
                    type="checkbox"
                    disabled={detail.status === 'committed'}
                    checked={revTzConfirmed}
                    onChange={(e) => setRevTzConfirmed(e.target.checked)}
                  />
                  已核实无时区记录原时区
                </label>
              </div>

              {(tzHintIana || tzHintRaw) && (
                <div className="info-note" role="note" aria-label="账单时区证据提示" style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', justifyContent: 'space-between', gap: 8 }}>
                  <span>
                    <b>时区证据提示</b>：检测到
                    {tzHintIana === 'America/New_York' ? '东部时间（建议选择 America/New_York）' : ` ${tzHintIana || tzHintRaw}`}
                    {tzHintEvidence ? ` — 原文「${tzHintEvidence}」` : ''}
                    。系统不会默认自动确认，请选择对应 IANA 时区并勾选“已核实无时区记录原时区”。
                  </span>
                  {detail.status !== 'committed' && tzHintIana && TZ_CHOICES.includes(tzHintIana) && (revTzMode !== 'manual_override' || revTzSpec !== tzHintIana) && (
                    <button
                      type="button"
                      className="secondary small"
                      onClick={() => {
                        setRevTzMode('manual_override')
                        setRevTzSpec(tzHintIana)
                      }}
                    >
                      填入 {tzHintIana}（仍需勾选确认）
                    </button>
                  )}
                </div>
              )}

              {detail.notes.length > 0 && (
                <div className="info-note" aria-label="解析说明摘要">
                  <b>解析说明</b>：{detail.notes.join(' ')}
                </div>
              )}

              <div className="ingestion-account-box">
                <b>账户绑定（禁止自动猜测多账户）</b>
                <div className="action-group" style={{ flexWrap: 'wrap', marginTop: 6 }}>
                  <select
                    aria-label="选择绑定账户"
                    disabled={detail.status === 'committed' || revCreateNew}
                    value={revAccountId}
                    onChange={(e) => {
                      setRevAccountId(e.target.value)
                      setRevCreateNew(false)
                    }}
                  >
                    <option value="">请选择已有账户…</option>
                    {(detail.all_accounts && detail.all_accounts.length > 0 ? detail.all_accounts : detail.account_candidates).map((a) => (
                      <option key={a.id} value={a.id}>{a.name}（{a.platform} · {a.currency}）— {a.match_reason}</option>
                    ))}
                  </select>
                  <label style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                    <input
                      type="checkbox"
                      disabled={detail.status === 'committed'}
                      checked={revCreateNew}
                      onChange={(e) => {
                        setRevCreateNew(e.target.checked)
                        if (e.target.checked) setRevAccountId('')
                      }}
                    />
                    明确新建账户
                  </label>
                  {revCreateNew && (
                    <>
                      <input
                        aria-label="新建账户名称"
                        placeholder="账户名称"
                        value={revNewName}
                        onChange={(e) => setRevNewName(e.target.value)}
                      />
                      <input
                        aria-label="新建账户币种"
                        placeholder="币种如 USD"
                        maxLength={10}
                        style={{ width: 90 }}
                        value={revNewCurrency}
                        onChange={(e) => setRevNewCurrency(e.target.value.toUpperCase())}
                      />
                    </>
                  )}
                </div>
              </div>

              {detail.hard_blocks.length > 0 && (
                <div className="error" role="alert">
                  <b>硬阻断错误（不可覆盖，共 {detail.hard_blocks.length} 项）</b>
                  <ul className="quality-list" style={{ marginTop: 4 }}>
                    {detail.hard_blocks.map((b, i) => <li key={`${b.code}-${i}`}>{b.message}</li>)}
                  </ul>
                  {detail.status !== 'committed' && (
                    <div className="action-group" style={{ marginTop: 8 }}>
                      {(revMode === 'record_only' || revMode === 'position_action') && nonTradeCashflowCount > 0 && (
                        <button
                          type="button"
                          className="secondary small"
                          disabled={busy}
                          onClick={() => void handleSaveReview({ excludeNonTradeCashflows: true })}
                        >
                          一键跳过 {nonTradeCashflowCount} 条非成交现金流（存款/股息/税费）
                        </button>
                      )}
                      {revMode === 'ledger' && dateOnlyCashflowCount > 0 && (
                        <button
                          type="button"
                          className="secondary small"
                          disabled={busy || !revTzConfirmed || revTzMode !== 'manual_override'}
                          title={!revTzConfirmed || revTzMode !== 'manual_override' ? '请先在上方选择 IANA 时区并勾选确认原时区' : ''}
                          onClick={() => void handleSaveReview({ confirmDateOnlyCashflows: true })}
                        >
                          确认 {dateOnlyCashflowCount} 条纯日期现金流按结算日（00:00）归属入账
                        </button>
                      )}
                    </div>
                  )}
                </div>
              )}

              {detail.warnings.length > 0 && (
                <div className="info-note">
                  <b>核对提醒（{detail.warnings.length} 项）</b>：{detail.warnings.slice(0, 4).map((w) => w.message).join('；')}
                </div>
              )}

              {editableSections.length > 0 && !['committed', 'cancelled', 'retracted'].includes(detail.status) && (
                <div className="ingestion-account-box" aria-label="手工列映射面板">
                  <div className="section-heading wrap-heading">
                    <b>手工列映射（共 {editableSections.length} 个分段/工作表）</b>
                    <button type="button" className="text-button" onClick={() => setShowMapping((v) => !v)}>
                      {showMapping ? '收起映射' : '展开映射'}
                    </button>
                  </div>
                  {showMapping && (
                    <div style={{ display: 'flex', flexDirection: 'column', gap: 10, marginTop: 8 }}>
                      {editableSections.map((sec) => {
                        const sid = sec.section_id!
                        const curMap = sectionMaps[sid] || {}
                        const hdrs = sec.headers || []
                        return (
                          <div key={sid} style={{ border: '1px solid var(--line)', borderRadius: 8, padding: 8 }}>
                            <div className="section-heading wrap-heading" style={{ marginBottom: 6 }}>
                              <small>
                                <b>{sec.sheet || sec.name}</b>（{sid} · 表头行 #{sec.header_row ?? '—'} · 数据 {sec.row_count} 行
                                {sec.ignored_preamble_rows ? ` · 前置说明 ${sec.ignored_preamble_rows} 行` : ''}）
                              </small>
                              <label style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
                                <input
                                  type="checkbox"
                                  aria-label={`忽略分段 ${sid}`}
                                  checked={Boolean(sectionSkips[sid])}
                                  onChange={(e) => setSectionSkips((prev) => ({ ...prev, [sid]: e.target.checked }))}
                                />
                                <small>忽略此分段</small>
                              </label>
                            </div>
                            {(sec.ambiguous_columns?.length ?? 0) > 0 && (
                              <small className="negative" style={{ display: 'block', marginBottom: 6 }}>
                                歧义列：{sec.ambiguous_columns!.map((a) => `${a.canonical} ← [${a.candidates.join(', ')}]`).join('；')}
                              </small>
                            )}
                            {!sectionSkips[sid] && (
                              <div className="ingestion-controls-grid">
                                {mappingFields.map((mf) => (
                                  <label key={mf.key} style={{ fontSize: 12 }}>
                                    {mf.label}
                                    <select
                                      aria-label={`${sid} 映射 ${mf.key}`}
                                      value={curMap[mf.key] || ''}
                                      onChange={(e) =>
                                        setSectionMaps((prev) => ({
                                          ...prev,
                                          [sid]: { ...(prev[sid] || {}), [mf.key]: e.target.value },
                                        }))
                                      }
                                    >
                                      <option value="">— 未映射 —</option>
                                      {hdrs.map((h) => (
                                        <option key={h} value={h}>{h}</option>
                                      ))}
                                    </select>
                                  </label>
                                ))}
                              </div>
                            )}
                          </div>
                        )
                      })}
                      <div>
                        <button type="button" className="secondary" disabled={busy} onClick={() => void handleApplyMapping()}>
                          应用映射并从原件重算
                        </button>
                      </div>
                    </div>
                  )}
                </div>
              )}

              <div className="ingestion-panes">
                <div className="ingestion-evidence-pane">
                  <div className="section-heading wrap-heading">
                    <h3>原文证据（覆盖 {detail.rows.length} 行）</h3>
                    <div className="action-group">
                      {(['all', 'trade', 'verification', 'excluded', 'unresolved'] as const).map((rk) => (
                        <button
                          key={rk}
                          type="button"
                          className={`preset-btn ${evidenceFilter === rk ? 'active' : ''}`}
                          onClick={() => setEvidenceFilter(rk)}
                        >
                          {rk === 'all' ? '全部' : ROLE_LABELS[rk]}
                        </button>
                      ))}
                    </div>
                  </div>
                  <div className="ingestion-scroll-list">
                    {filteredRows.map((r) => (
                      <div key={r.id} className={`ingestion-ev-row role-${r.role}`}>
                        <div>
                          <span className="pill">{ROLE_LABELS[r.role] ?? r.role}</span>{' '}
                          <small className="mono">
                            #{r.row_index} ({String(r.locator?.sheet || r.section_name)}
                            {r.locator?.row ? ` · R${String(r.locator.row)}` : ''})
                          </small>
                        </div>
                        <small>{r.role_reason}</small>
                        <code className="mono">{r.raw_text || '—'}</code>
                      </div>
                    ))}
                  </div>
                </div>

                <div className="ingestion-candidates-pane">
                  <div className="section-heading wrap-heading">
                    <h3>候选字段与核验明细</h3>
                    {detail.status !== 'committed' && revMode === 'record_only' && hasNonEquityTradeRows && (
                      <button
                        type="button"
                        className="text-button"
                        onClick={() => {
                          const next: Record<number, boolean> = {}
                          for (const r of detail.rows) {
                            if (r.role === 'trade') {
                              next[r.row_index] = r.kind === 'BUY' || r.kind === 'SELL'
                            }
                          }
                          setIncludeEdits(next)
                        }}
                      >
                        仅勾选股票/ETF买卖成交
                      </button>
                    )}
                  </div>
                  <div className="table-scroll">
                    <table>
                      <thead>
                        <tr>
                          <th>纳入</th>
                          <th>标的 / 类型</th>
                          <th>原始时间 / 解析结果</th>
                          <th>数量 / 价格</th>
                          <th>费用（缺失≠0）</th>
                          <th>状态</th>
                        </tr>
                      </thead>
                      <tbody>
                        {filteredRows.map((r) => (
                          <tr key={r.id}>
                            <td>
                              <input
                                type="checkbox"
                                aria-label={`纳入第 ${r.row_index} 行`}
                                disabled={detail.status === 'committed' || r.role !== 'trade'}
                                checked={r.row_index in includeEdits ? includeEdits[r.row_index] : r.included}
                                onChange={(e) => setIncludeEdits((prev) => ({ ...prev, [r.row_index]: e.target.checked }))}
                              />
                            </td>
                            <td>
                              <b>{r.symbol || '—'}</b>
                              <small>{r.kind || '—'} · {r.trade_currency || '—'}</small>
                              {r.external_ref && <small className="mono">#{r.external_ref}</small>}
                            </td>
                            <td>
                              <small className="mono">{r.raw_occurred_at || '—'}</small>
                              {r.time_precision === 'date' ? (
                                <small className="negative">纯日期（未编 15:00）</small>
                              ) : r.occurred_at_utc ? (
                                <small className="mono">{r.occurred_at_utc}</small>
                              ) : (
                                <small className="negative">待补时刻/时区</small>
                              )}
                              {detail.status !== 'committed' && r.role === 'trade' && !r.has_explicit_tz && (
                                <input
                                  aria-label={`补充第 ${r.row_index} 行时间`}
                                  placeholder="ISO时间 如 2026-10-06T10:00:00+08:00"
                                  style={{ width: 200, marginTop: 4 }}
                                  value={timeEdits[r.row_index] ?? ''}
                                  onChange={(e) => setTimeEdits((prev) => ({ ...prev, [r.row_index]: e.target.value }))}
                                />
                              )}
                            </td>
                            <td className="mono">{r.quantity ?? '—'} × {r.price ?? '—'}</td>
                            <td>
                              {detail.status !== 'committed' && r.role === 'trade' ? (
                                <input
                                  aria-label={`第 ${r.row_index} 行费用`}
                                  placeholder={r.fee_missing ? '缺失（留空不作0）' : '0'}
                                  style={{ width: 100 }}
                                  value={r.row_index in feeEdits ? feeEdits[r.row_index] : (r.fee ?? '')}
                                  onChange={(e) => setFeeEdits((prev) => ({ ...prev, [r.row_index]: e.target.value }))}
                                />
                              ) : (
                                <span className={r.fee_missing ? 'negative' : 'mono'}>
                                  {r.fee_missing ? '缺失' : `${r.fee ?? '—'} ${r.fee_currency}`}
                                </span>
                              )}
                            </td>
                            <td>
                              {r.duplicate_status !== 'none' && (
                                <small className="pill warn">{DUP_LABELS[r.duplicate_status] ?? r.duplicate_status}</small>
                              )}
                              {r.issues.map((m, i) => <small key={i} className="negative" style={{ display: 'block' }}>{m}</small>)}
                              {r.warnings.map((m, i) => <small key={i} style={{ display: 'block' }}>{m}</small>)}
                              {detail.status !== 'committed' && r.role === 'unresolved' && (
                                <div style={{ marginTop: 4 }}>
                                  {roleEdits[r.row_index]?.role === 'excluded' ? (
                                    <button
                                      type="button"
                                      className="text-button"
                                      onClick={() =>
                                        setRoleEdits((prev) => {
                                          const next = { ...prev }
                                          delete next[r.row_index]
                                          return next
                                        })
                                      }
                                    >
                                      已标排除（待保存）· 取消
                                    </button>
                                  ) : (
                                    <button
                                      type="button"
                                      className="secondary small"
                                      aria-label={`明确排除第 ${r.row_index} 行`}
                                      onClick={() =>
                                        setRoleEdits((prev) => ({
                                          ...prev,
                                          [r.row_index]: {
                                            role: 'excluded',
                                            included: false,
                                            reason: '人工确认排除未处理行',
                                          },
                                        }))
                                      }
                                    >
                                      明确排除
                                    </button>
                                  )}
                                </div>
                              )}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>
              </div>
            </div>

            <div className="modal-footer">
              <div style={{ flexDirection: 'column', alignItems: 'flex-start', gap: 2 }}>
                <small>
                  余额核验：{detail.balance_checks?.status === 'reconciled'
                    ? '已平账'
                    : detail.balance_checks?.status === 'mismatch'
                      ? `不平${detail.balance_checks?.reason ? `（${detail.balance_checks.reason}）` : ''}`
                      : `无法核验（${detail.balance_checks?.reason || '缺少期初或期末余额，严格账本需包含 opening_balance/closing_balance 核验行'}）`}
                  {' · '}
                  {detail.selected_mode === 'position_action'
                    ? `外部资金流：${Object.keys(detail.impact_preview?.external_flow_by_currency ?? {}).length
                        ? Object.entries(detail.impact_preview!.external_flow_by_currency!).map(([c, v]) => `${c} ${v}`).join('，')
                        : '0'}（持仓变动：${Object.keys(detail.impact_preview?.quantity_delta_by_symbol ?? {}).length
                        ? Object.entries(detail.impact_preview!.quantity_delta_by_symbol!).map(([k, v]) => `${k} ${v}`).join('，')
                        : '0'}，不动现金）`
                    : detail.selected_mode === 'record_only'
                      ? '现金与持仓变动：0（仅记录明细）'
                      : `现金变动：${Object.keys(detail.impact_preview?.cash_delta_by_currency ?? {}).length
                          ? Object.entries(detail.impact_preview!.cash_delta_by_currency!).map(([c, v]) => `${c} ${v}`).join('，')
                          : '0'}`}
                </small>
                <a className="text-button" href={`/api/ingestion/sources/${encodeURIComponent(detail.id)}/original`} target="_blank" rel="noreferrer">
                  打开原件 ↗
                </a>
              </div>
              <div>
                {detail.status === 'committed' && detail.active_commit_group_id && (
                  <button type="button" className="danger-button" disabled={busy} onClick={() => void handleRetractGroup(detail.active_commit_group_id!)}>
                    撤销提交组
                  </button>
                )}
                {!['committed', 'retracted', 'cancelled'].includes(detail.status) && (
                  <>
                    <button type="button" className="text-button" disabled={busy} onClick={() => void handleCancel(detail.id)}>
                      取消草稿
                    </button>
                    <button type="button" className="secondary" disabled={busy} onClick={() => void handleSaveReview()}>
                      保存并重算
                    </button>
                    <button type="button" className="primary" disabled={busy || !canCommit} onClick={() => void handleCommit()}>
                      确认提交
                    </button>
                  </>
                )}
                <button type="button" className="secondary" onClick={() => closeModal(true)}>关闭</button>
              </div>
            </div>
          </section>
        </div>
      )}
    </section>
  )
}
