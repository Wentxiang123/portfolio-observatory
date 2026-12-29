import { useCallback, useEffect, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { api } from '../../api'
import { invalidatePortfolioQueries } from '../../queries'
import {
  M2PackageCreatorBar,
  M2PackageDialogSection,
  type OverlapCandidate,
  type PackageAttachment,
  type RowLocator,
} from './M2PackagePanel'
import { ImportReceiptCard } from '../review/ImportReceiptCard'
import { BrokerGuidedImportPanel, type GuidedContext } from './BrokerGuidedImportPanel'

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
  selected_mode: 'record_only' | 'position_action' | 'ledger' | 'manual_snapshot'
  timezone_mode: 'auto' | 'manual_override'
  timezone_spec: string | null
  timezone_confirmed: boolean
  created_at: string
  impact_preview?: {
    mode?: string
    included_trade_count?: number
    seed_currency?: string
    opening_seed_by_currency?: Record<string, string>
    period_cash_delta_by_currency?: Record<string, string>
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
  raw_data?: { related_symbol?: string; intent_tag?: string; snapshot_as_of?: string; source_choice?: string }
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
  source_kind?: string
  attachments?: PackageAttachment[]
  overlap_candidates?: OverlapCandidate[]
  sections?: SourceSection[]
  notes: string[]
  metadata_summary?: {
    timezone_hint?: string | null
    timezone_hint_iana?: string | null
    timezone_hint_evidence?: string | null
    timezone_detection?: { iana?: string | null; offset?: string | null; reasons?: string[] } | null
    detected_platform?: string | null
    experimental_adapter?: boolean
    statement_kind?: string
    review_snapshot_currency?: string | null
    review_excluded_row_indices?: number[]
    [key: string]: unknown
  }
  hard_blocks: Array<{ code: string; row_index?: number; message: string }>
  warnings: Array<{ code: string; row_index?: number; message: string }>
  account_candidates: AccountCandidate[]
  all_accounts?: AccountCandidate[]
  balance_checks: {
    status?: string
    reconciled?: boolean
    positions_reconciled?: boolean
    zero_trade_verified?: boolean
    reason?: string
    currencies?: Record<string, {
      status: string; opening?: string; delta?: string; expected_closing?: string; closing?: string; diff: string | null
    }>
    positions?: {
      status?: string
      reconciled?: boolean
      reason?: string
      symbols?: Record<string, {
        status: string; opening?: string | null; delta?: string; expected_closing?: string; closing?: string | null; diff: string | null
      }>
    }
  }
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
  extracting: '识别中',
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
  onOpenPositions,
  onOpenReviewMonth,
  onNotice,
  onError,
  onChanged,
}: {
  ownerKey: string
  focusSourceId?: string | null
  onFocusSource?: (sourceId: string) => void
  onClearFocusSource?: () => void
  onInspectBatchTrades?: (batchId: string) => void
  onOpenPositions?: () => void
  onOpenReviewMonth?: (params: { month?: string; currency?: string; focusGroupId: string }) => void
  onNotice: (msg: string) => void
  onError: (msg: string) => void
  onChanged?: () => Promise<void>
}) {
  const [platformHint, setPlatformHint] = useState('')
  const [currencyHint, setCurrencyHint] = useState('')
  const [uploading, setUploading] = useState(false)
  const [busy, setBusy] = useState(false)
  const [detail, setDetail] = useState<SourceDetail | null>(null)
  const [guidedRefreshNonce, setGuidedRefreshNonce] = useState(0)
  const guidedCtxRef = useRef<GuidedContext | null>(null)
  const [evidenceFilter, setEvidenceFilter] = useState<'actionable' | 'all' | 'trade' | 'verification' | 'excluded' | 'unresolved'>('actionable')
  const [showAllBlocks, setShowAllBlocks] = useState(false)
  const [localError, setLocalError] = useState('')
  const [highlightedLocator, setHighlightedLocator] = useState<RowLocator | null>(null)
  const [lastReceipt, setLastReceipt] = useState<{ sourceId: string; groupId: string; alreadyCommitted: boolean } | null>(null)

  // Review draft state
  const [revAccountId, setRevAccountId] = useState('')
  const [revCreateNew, setRevCreateNew] = useState(false)
  const [revNewName, setRevNewName] = useState('')
  const [revNewCurrency, setRevNewCurrency] = useState('USD')
  const [revMode, setRevMode] = useState<'record_only' | 'position_action' | 'ledger' | 'manual_snapshot'>('record_only')
  const [revTzMode, setRevTzMode] = useState<'auto' | 'manual_override'>('auto')
  const [revTzSpec, setRevTzSpec] = useState('Asia/Shanghai')
  const [revTzConfirmed, setRevTzConfirmed] = useState(false)
  const [metaEdits, setMetaEdits] = useState<Record<number, { related_symbol?: string; intent_tag?: string }>>({})
  const [feeEdits, setFeeEdits] = useState<Record<number, string>>({})
  const [grossEdits, setGrossEdits] = useState<Record<number, string>>({})
  const [sourceChoiceEdits, setSourceChoiceEdits] = useState<Record<number, string>>({})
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
    const gCtx = guidedCtxRef.current
    const canPreFillFromGuide = Boolean(
      gCtx && !d.selected_account_id && !d.new_account_spec?.confirm_create && !['committed', 'retracted', 'cancelled'].includes(d.status) && d.latest_version_no <= 1,
    )
    const availAccounts = d.all_accounts && d.all_accounts.length > 0 ? d.all_accounts : d.account_candidates
    const guidedAcctValid = Boolean(canPreFillFromGuide && gCtx?.accountId && availAccounts.some((a) => a.id === gCtx.accountId))
    setRevAccountId(d.selected_account_id || (guidedAcctValid && gCtx ? gCtx.accountId : ''))
    setRevCreateNew(Boolean(d.new_account_spec?.confirm_create))
    setRevNewName(d.new_account_spec?.name || (d.platform_display ? `${d.platform_display} · ${d.currency_hint || 'USD'}` : ''))
    setRevNewCurrency(d.new_account_spec?.currency || d.currency_hint || 'USD')
    setRevMode(d.selected_mode && d.selected_mode !== 'record_only' ? d.selected_mode : (canPreFillFromGuide && gCtx ? gCtx.mode : (d.selected_mode || 'record_only')))
    setRevTzMode(d.timezone_mode || 'auto')
    setRevTzSpec(
      d.timezone_spec
      || d.metadata_summary?.timezone_hint_iana
      || d.metadata_summary?.timezone_detection?.iana
      || 'Asia/Shanghai',
    )
    setRevTzConfirmed(Boolean(d.timezone_confirmed))
    setFeeEdits({})
    setGrossEdits({})
    setSourceChoiceEdits({})
    setMetaEdits({})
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
    setShowAllBlocks(false)
    setLocalError('')
    const hasActionable = d.rows.some((r) => r.role === 'trade' || r.role === 'unresolved')
    setEvidenceFilter(hasActionable ? 'actionable' : 'all')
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
    mode?: 'record_only' | 'position_action' | 'ledger'
    tzMode?: 'auto' | 'manual_override'
    tzSpec?: string
    tzConfirmed?: boolean
    createNewAccount?: boolean
    accountId?: string
    seedOpeningCash?: boolean
    confirmDateOnlyCashflows?: boolean
    excludeNonTradeCashflows?: boolean
  }) {
    if (!detail) return
    setBusy(true)
    setLocalError('')
    try {
      const rowEdits: Array<Record<string, unknown>> = []
      const touched = new Set<number>([
        ...Object.keys(metaEdits).map(Number),
        ...Object.keys(feeEdits).map(Number),
        ...Object.keys(grossEdits).map(Number),
        ...Object.keys(sourceChoiceEdits).map(Number),
        ...Object.keys(timeEdits).map(Number),
        ...Object.keys(includeEdits).map(Number),
        ...Object.keys(roleEdits).map(Number),
      ])
      for (const idx of touched) {
        const patch: Record<string, unknown> = { row_index: idx, ...metaEdits[idx] }
        if (idx in feeEdits) patch.fee = feeEdits[idx]
        if (idx in grossEdits) patch.gross_amount = grossEdits[idx]
        if (idx in sourceChoiceEdits) patch.source_choice = sourceChoiceEdits[idx]
        if (idx in timeEdits) patch.occurred_at = timeEdits[idx]
        if (idx in includeEdits) patch.included = includeEdits[idx]
        if (idx in roleEdits) {
          patch.role = roleEdits[idx].role
          patch.included = roleEdits[idx].included
          patch.reason = roleEdits[idx].reason
        }
        rowEdits.push(patch)
      }
      const effMode = extraOpts?.mode ?? revMode
      const effTzMode = extraOpts?.tzMode ?? revTzMode
      const effTzSpec = extraOpts?.tzSpec ?? revTzSpec
      const effTzConfirmed = extraOpts?.tzConfirmed ?? revTzConfirmed
      const effCreateNew = extraOpts?.createNewAccount ?? revCreateNew
      const effAccountId = extraOpts?.accountId !== undefined ? extraOpts.accountId : revAccountId
      const selectedAcctObj = (detail.all_accounts ?? detail.account_candidates ?? []).find(
        (a) => a.id === effAccountId,
      )
      const excludedRowIndices =
        effMode === 'manual_snapshot'
          ? detail.rows
              .filter((r) => {
                const effRole = roleEdits[r.row_index]?.role ?? r.role
                const effInc = r.row_index in includeEdits ? includeEdits[r.row_index] : (roleEdits[r.row_index]?.included ?? r.included)
                return !effInc || effRole !== 'trade'
              })
              .map((r) => r.row_index)
          : undefined
      const body: Record<string, unknown> = {
        selected_mode: effMode,
        timezone_mode: effTzMode,
        timezone_spec: effTzMode === 'manual_override' ? effTzSpec : null,
        timezone_confirmed: effTzConfirmed,
        confirm_date_only_cashflows: Boolean(extraOpts?.confirmDateOnlyCashflows),
        exclude_non_trade_cashflows: Boolean(extraOpts?.excludeNonTradeCashflows),
        seed_opening_cash: Boolean(extraOpts?.seedOpeningCash),
        ...(effMode === 'manual_snapshot'
          ? {
              snapshot_currency: selectedAcctObj?.currency || undefined,
              excluded_row_indices: excludedRowIndices,
            }
          : {}),
        row_edits: rowEdits,
      }
      if (effCreateNew) {
        body.new_account_spec = {
          name: revNewName.trim() || `${detail.platform_display || '自定义'} · ${revNewCurrency}`,
          platform: detail.platform_display || 'Custom',
          currency: revNewCurrency.trim().toUpperCase(),
          confirm_create: true,
        }
      } else if (effAccountId) {
        body.selected_account_id = effAccountId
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
      if (updated.hard_blocks.length === 0) {
        onNotice('核验已全部通过，核对无误后点击「确认提交」即可入账。')
      } else {
        onNotice('已保存核对并重新执行服务端核验。')
      }
    } catch (err) {
      setLocalError(err instanceof Error ? err.message : '保存核对失败')
    } finally {
      setBusy(false)
    }
  }

  async function handleOneClickCommit(preset: 'recommended' | 'equity_only') {
    if (!detail) return
    setBusy(true)
    setLocalError('')
    try {
      const useExistingId = revAccountId || (!revCreateNew && uniqueAccountCandidate ? uniqueAccountCandidate.id : '')
      const shouldCreateNew = !useExistingId
      const targetMode = preset === 'equity_only'
        ? 'record_only'
        : (hasReconciledLedger || hasNonEquityTradeRows ? 'ledger' : revMode)
      const body: Record<string, unknown> = {
        selected_mode: targetMode,
        timezone_mode: 'manual_override',
        timezone_spec: recommendedTz,
        timezone_confirmed: true,
        confirm_date_only_cashflows: preset === 'recommended' && dateOnlyCashflowCount > 0,
        exclude_non_trade_cashflows: preset === 'equity_only' && hasNonEquityTradeRows,
        seed_opening_cash: preset === 'recommended' && (Boolean(seedCurrency) || hasReconciledLedger),
        row_edits: [],
      }
      if (shouldCreateNew) {
        const fallbackPlatform = detail.platform_display || detail.metadata_summary?.detected_platform || '自定义'
        body.new_account_spec = {
          name: revNewName.trim() || `${fallbackPlatform} · ${revNewCurrency}`,
          platform: fallbackPlatform,
          currency: revNewCurrency.trim().toUpperCase(),
          confirm_create: true,
        }
      } else {
        body.selected_account_id = useExistingId
      }
      let updated = await api<SourceDetail>(
        `/ingestion/sources/${encodeURIComponent(detail.id)}/review`,
        body,
        'PUT',
      )
      if (
        preset === 'recommended'
        && updated.hard_blocks.length > 0
        && updated.hard_blocks.every((b) => b.code === 'opening_cash_unseeded')
      ) {
        updated = await api<SourceDetail>(
          `/ingestion/sources/${encodeURIComponent(detail.id)}/review`,
          { ...body, seed_opening_cash: true },
          'PUT',
        )
      }
      await sourcesQuery.refetch()
      applyDetail(updated)
      if (updated.hard_blocks.length > 0 || !updated.preview_digest) {
        onNotice('已应用推荐配置，请处理剩余核对项后再提交。')
        return
      }
      const idem = `ing_${updated.id}_v${updated.latest_version_no}_${updated.preview_digest.slice(-10)}`
      const res = await api<{ ok: boolean; commit_group_id?: string; batch_id?: string; committed_count?: number; already_committed?: boolean }>(
        `/ingestion/sources/${encodeURIComponent(updated.id)}/commit`,
        {
          version_no: updated.latest_version_no,
          preview_digest: updated.preview_digest,
          idempotency_key: idem,
          mode: updated.selected_mode,
        },
      )
      await sourcesQuery.refetch()
      await invalidatePortfolioQueries(ownerKey)
      await onChanged?.()
      if (res.commit_group_id) {
        setLastReceipt({
          sourceId: updated.id,
          groupId: res.commit_group_id,
          alreadyCommitted: Boolean(res.already_committed),
        })
      }
      await openSource(updated.id)
      setGuidedRefreshNonce((n) => n + 1)
      onNotice(res.already_committed ? '该草稿此前已提交，未重复写入（已展示提交回执）。' : `一键入账成功（新增 ${res.committed_count ?? 0} 条记录，请查看下方回执）。`)
    } catch (err) {
      setLocalError(err instanceof Error ? err.message : '一键核验并提交失败')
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
      const selectedAcctObj = (detail.all_accounts ?? detail.account_candidates ?? []).find(
        (a) => a.id === detail.selected_account_id,
      )
      const boundSnapCur = detail.metadata_summary?.review_snapshot_currency || selectedAcctObj?.currency || undefined
      const boundExclIndices =
        detail.selected_mode === 'manual_snapshot'
          ? (detail.metadata_summary?.review_excluded_row_indices ??
              detail.rows.filter((r) => !r.included || r.role !== 'trade').map((r) => r.row_index))
          : undefined
      const res = await api<{ ok: boolean; commit_group_id?: string; batch_id?: string; committed_count?: number; already_committed?: boolean }>(
        `/ingestion/sources/${encodeURIComponent(detail.id)}/commit`,
        {
          version_no: detail.latest_version_no,
          preview_digest: detail.preview_digest,
          idempotency_key: idem,
          mode: detail.selected_mode,
          ...(detail.selected_mode === 'manual_snapshot'
            ? {
                account_id: detail.selected_account_id || undefined,
                snapshot_currency: boundSnapCur,
                excluded_row_indices: boundExclIndices,
              }
            : {}),
        },
      )
      await sourcesQuery.refetch()
      await invalidatePortfolioQueries(ownerKey)
      await onChanged?.()
      if (res.commit_group_id) {
        setLastReceipt({
          sourceId: detail.id,
          groupId: res.commit_group_id,
          alreadyCommitted: Boolean(res.already_committed),
        })
      }
      await openSource(detail.id)
      setGuidedRefreshNonce((n) => n + 1)
      onNotice(res.already_committed ? '该草稿此前已提交，未重复写入（已展示提交回执）。' : `提交成功（新增 ${res.committed_count ?? 0} 条记录，请查看回执）。`)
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
      setLastReceipt(null)
      setGuidedRefreshNonce((n) => n + 1)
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
  const tzHintIana = detail?.metadata_summary?.timezone_hint_iana || detail?.metadata_summary?.timezone_detection?.iana || null
  const tzHintRaw = detail?.metadata_summary?.timezone_hint || detail?.metadata_summary?.timezone_detection?.offset || null
  const tzHintEvidence = detail?.metadata_summary?.timezone_hint_evidence || detail?.metadata_summary?.timezone_detection?.reasons?.[0] || null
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
  const filteredRows = (detail?.rows ?? []).filter((r) => {
    if (evidenceFilter === 'all') return true
    if (evidenceFilter === 'actionable') return r.role === 'trade' || r.role === 'unresolved'
    return r.role === evidenceFilter
  })
  const roleCounts = {
    actionable: (detail?.rows ?? []).filter((r) => r.role === 'trade' || r.role === 'unresolved').length,
    trade: (detail?.rows ?? []).filter((r) => r.role === 'trade').length,
    unresolved: (detail?.rows ?? []).filter((r) => r.role === 'unresolved').length,
    verification: (detail?.rows ?? []).filter((r) => r.role === 'verification').length,
    excluded: (detail?.rows ?? []).filter((r) => r.role === 'excluded').length,
    all: (detail?.rows ?? []).length,
  }
  const recommendedTz = tzHintIana && TZ_CHOICES.includes(tzHintIana) ? tzHintIana : revTzSpec
  const hasReconciledLedger = detail?.balance_checks?.status === 'reconciled'
  const uniqueAccountCandidate = detail?.account_candidates?.length === 1 ? detail.account_candidates[0] : null
  const groupedHardBlocks = (() => {
    const map = new Map<string, { code: string; count: number; sample: string }>()
    for (const b of detail?.hard_blocks ?? []) {
      const prev = map.get(b.code)
      if (prev) prev.count += 1
      else map.set(b.code, { code: b.code, count: 1, sample: b.message })
    }
    return Array.from(map.values())
  })()
  const canOneClickSetup = Boolean(
    detail &&
    !['committed', 'retracted', 'cancelled'].includes(detail.status) &&
    detail.hard_blocks.length > 0 &&
    detail.hard_blocks.every((b) =>
      ['account_unbound', 'missing_timezone', 'timezone_unconfirmed', 'date_only_time', 'mode_kind_mismatch', 'opening_cash_unseeded'].includes(b.code),
    ),
  )
  const seedCurrency = detail?.impact_preview?.seed_currency
  const sameAccount = revCreateNew
    ? Boolean(detail?.new_account_spec && detail.new_account_spec.currency === revNewCurrency && detail.new_account_spec.name === revNewName.trim())
    : Boolean(revAccountId && detail?.selected_account_id === revAccountId)
  const canCommit = Boolean(
    [metaEdits, feeEdits, grossEdits, sourceChoiceEdits, timeEdits, includeEdits, roleEdits].every(edits => Object.keys(edits).length === 0) &&
    sameAccount && revMode === detail?.selected_mode &&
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

      <BrokerGuidedImportPanel
        ownerKey={ownerKey}
        refreshNonce={guidedRefreshNonce}
        sources={sources}
        onGuidedContextChange={(ctx) => {
          guidedCtxRef.current = ctx
          setPlatformHint(ctx.platformHint)
          if (ctx.currency) setCurrencyHint(ctx.currency)
        }}
        onSourcesUploaded={async () => {
          await sourcesQuery.refetch()
        }}
        onOpenSource={(sid) => void openSource(sid)}
      />

      <M2PackageCreatorBar
        onCreated={(sid) => {
          void sourcesQuery.refetch()
          void openSource(sid)
        }}
      />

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

              {(() => {
                const receiptGroupId =
                  (lastReceipt?.sourceId === detail.id ? lastReceipt.groupId : null) ||
                  detail.active_commit_group_id
                if (!receiptGroupId || detail.status === 'cancelled') return null
                return (
                  <ImportReceiptCard
                    groupId={receiptGroupId}
                    alreadyCommitted={Boolean(lastReceipt?.sourceId === detail.id && lastReceipt.alreadyCommitted)}
                    onInspectBatchTrades={(bid) => {
                      closeModal(false)
                      onInspectBatchTrades?.(bid)
                    }}
                    onOpenPositions={() => {
                      closeModal(false)
                      onOpenPositions?.()
                    }}
                    onOpenReviewMonth={(params) => {
                      closeModal(false)
                      onOpenReviewMonth?.(params)
                    }}
                  />
                )
              })()}

              {canOneClickSetup && (
                <div
                  className="info-note"
                  role="region"
                  aria-label="一键快速核对向导"
                  style={{
                    border: '1px solid var(--accent, #2563eb)',
                    background: 'var(--bg-soft, #f8fafc)',
                    padding: '12px 14px',
                    borderRadius: 10,
                    display: 'flex',
                    flexDirection: 'column',
                    gap: 8,
                  }}
                >
                  <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', justifyContent: 'space-between', gap: 8 }}>
                    <div>
                      <b>丝滑入账（已自动识别全部标准配置）</b>
                      <small style={{ display: 'block', marginTop: 2 }}>
                        已识别 {roleCounts.trade} 条有效经济记录
                        {hasReconciledLedger ? ' · 账单现金余额已严格平账' : ''}
                        {tzHintIana ? ` · 原文时区 ${tzHintIana}` : ''}
                        {dateOnlyCashflowCount > 0 ? ` · ${dateOnlyCashflowCount} 条存款/股息/税费按结算日归属` : ''}
                        {revAccountId
                          ? ' · 已选定目标账户'
                          : revCreateNew
                            ? ` · 将新建账户「${revNewName.trim() || `${detail.platform_display || '自定义'} · ${revNewCurrency}`}」`
                            : uniqueAccountCandidate
                              ? ` · 自动匹配唯一账户「${uniqueAccountCandidate.name}」`
                              : ` · 将新建账户「${revNewName.trim() || `${detail.platform_display || 'IBKR'} · ${revNewCurrency}`}」`}
                      </small>
                    </div>
                    <div className="action-group" style={{ flexWrap: 'wrap' }}>
                      <button
                        type="button"
                        className="primary"
                        disabled={busy}
                        onClick={() => void handleOneClickCommit('recommended')}
                      >
                        一键核验并提交入账
                      </button>
                      {hasNonEquityTradeRows && (
                        <button
                          type="button"
                          className="secondary"
                          disabled={busy}
                          onClick={() => void handleOneClickCommit('equity_only')}
                        >
                          仅导入股票/ETF 买卖（不动现金）
                        </button>
                      )}
                    </div>
                  </div>
                </div>
              )}

              {(detail.source_kind === 'package' || detail.source_kind === 'derived_snapshot') && (
                <M2PackageDialogSection
                  sourceId={detail.id}
                  sourceKind={detail.source_kind}
                  sourceStatus={detail.status}
                  activeCommitGroupId={detail.active_commit_group_id}
                  selectedAccountId={detail.selected_account_id}
                  selectedMode={detail.selected_mode}
                  statementKind={detail.metadata_summary?.statement_kind}
                  snapshotRows={detail.rows
                    .filter((r) => r.kind === 'HOLDING_SNAPSHOT')
                    .map((r) => ({
                      symbol: r.symbol,
                      trade_currency: r.trade_currency,
                      quantity: r.quantity,
                      gross_amount: r.gross_amount,
                    }))}
                  attachments={detail.attachments ?? []}
                  overlapCandidates={detail.overlap_candidates ?? []}
                  rowLocators={Object.fromEntries(
                    detail.rows.map((r) => [r.row_index, (r.locator || {}) as RowLocator]),
                  )}
                  highlightedLocator={highlightedLocator}
                  onClearHighlight={() => setHighlightedLocator(null)}
                  onSyncDetail={() => {
                    void sourcesQuery.refetch()
                    void openSource(detail.id)
                  }}
                  onOpenDerivedSource={(derivedId) => {
                    void sourcesQuery.refetch()
                    void openSource(derivedId)
                  }}
                />
              )}

              <div className="ingestion-controls-grid">
                <label>
                  写入模式
                  <select
                    aria-label="草稿写入模式"
                    disabled={detail.status === 'committed'}
                    value={revMode}
                    onChange={(e) => setRevMode(e.target.value as 'record_only' | 'position_action' | 'ledger' | 'manual_snapshot')}
                  >
                    <option value="record_only">仅记录交易明细（不改现金/持仓）</option>
                    <option value="position_action">持仓操作（按操作规则变动）</option>
                    <option value="ledger">严格账本（校验完整余额连续性）</option>
                    <option value="manual_snapshot">持仓快照（独立写入手填持仓，仅选真实账户与单一币种）</option>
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
                <div className={canOneClickSetup ? 'info-note' : 'error'} role="alert">
                  <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8, flexWrap: 'wrap' }}>
                    <b>
                      {canOneClickSetup
                        ? `标准待确认项（共 ${detail.hard_blocks.length} 条，分属 ${groupedHardBlocks.length} 类 · 点「一键核验并提交入账」可一次完成）`
                        : `硬阻断错误（不可覆盖，共 ${detail.hard_blocks.length} 条，分属 ${groupedHardBlocks.length} 类）`}
                    </b>
                    {detail.hard_blocks.length > groupedHardBlocks.length && (
                      <button type="button" className="text-button" onClick={() => setShowAllBlocks((v) => !v)}>
                        {showAllBlocks ? '收起逐行详情' : `展开全部 ${detail.hard_blocks.length} 条明细`}
                      </button>
                    )}
                  </div>
                  <ul className="quality-list" style={{ marginTop: 4 }}>
                    {showAllBlocks
                      ? detail.hard_blocks.map((b, i) => <li key={`${b.code}-${i}`}>{b.message}</li>)
                      : groupedHardBlocks.map((g) => (
                          <li key={g.code}>
                            {g.count > 1 ? `【共 ${g.count} 条】${g.sample}` : g.sample}
                          </li>
                        ))}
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
                          disabled={busy}
                          onClick={() =>
                            void handleSaveReview({
                              tzMode: 'manual_override',
                              tzSpec: recommendedTz,
                              tzConfirmed: true,
                              confirmDateOnlyCashflows: true,
                            })
                          }
                        >
                          一键确认 {recommendedTz} 时区及 {dateOnlyCashflowCount} 条纯日期现金流按结算日归属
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
                    <h3>原文证据（显示 {filteredRows.length} / 共 {detail.rows.length} 行）</h3>
                    <div className="action-group">
                      {(['actionable', 'trade', 'unresolved', 'verification', 'excluded', 'all'] as const).map((rk) => {
                        const label = rk === 'actionable' ? '待入账' : rk === 'all' ? '全部' : ROLE_LABELS[rk]
                        return (
                          <button
                            key={rk}
                            type="button"
                            aria-label={label}
                            className={`preset-btn ${evidenceFilter === rk ? 'active' : ''}`}
                            onClick={() => setEvidenceFilter(rk)}
                          >
                            {label} ({roleCounts[rk]})
                          </button>
                        )
                      })}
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
                        {filteredRows.map((r) =>
                          r.role !== 'trade' && r.role !== 'unresolved' ? (
                            <tr key={r.id}>
                              <td>
                                <span className="pill">{ROLE_LABELS[r.role] ?? r.role}</span>
                              </td>
                              <td>
                                <b>{r.section_name}</b>
                                <small className="mono">#{r.row_index}{r.kind ? ` · ${r.kind}` : ''}</small>
                              </td>
                              <td colSpan={3}>
                                <small className="muted">{r.role_reason}</small>
                              </td>
                              <td>
                                <small className="muted">不计入成交</small>
                              </td>
                            </tr>
                          ) : (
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
                              {Boolean((r.locator as RowLocator | undefined)?.attachment_id) && (
                                <button
                                  type="button"
                                  className="text-button"
                                  style={{ display: 'block', fontSize: 11, padding: 0 }}
                                  onClick={() => setHighlightedLocator(r.locator as RowLocator)}
                                >
                                  原图定位
                                </button>
                              )}
                              <small>{r.kind || '—'} · {r.trade_currency || '—'}</small>
                              {r.external_ref && <small className="mono">#{r.external_ref}</small>}
                            </td>
                            <td>
                              <small className="mono">{r.raw_occurred_at || '—'}</small>
                              {r.role !== 'trade' ? (
                                <small className="muted">{r.role_reason}</small>
                              ) : r.time_precision === 'date' ? (
                                <small className="negative">纯日期（未编 15:00）</small>
                              ) : r.occurred_at_utc ? (
                                <small className="mono">{r.occurred_at_utc}</small>
                              ) : (
                                <small className="negative">待补时刻/时区</small>
                              )}
                              {detail.status !== 'committed' && r.role === 'trade' && (!r.has_explicit_tz || r.kind === 'HOLDING_SNAPSHOT') && (
                                <input
                                  aria-label={r.kind === 'HOLDING_SNAPSHOT' ? `第 ${r.row_index} 行快照时点` : `补充第 ${r.row_index} 行时间`}
                                  placeholder="带时区ISO时间 如 2026-10-06T10:00:00+08:00"
                                  style={{ width: 200, marginTop: 4 }}
                                  value={r.row_index in timeEdits ? timeEdits[r.row_index] : (r.kind === 'HOLDING_SNAPSHOT' ? (r.raw_data?.snapshot_as_of ?? r.raw_occurred_at ?? '') : '')}
                                  onChange={(e) => setTimeEdits((prev) => ({ ...prev, [r.row_index]: e.target.value }))}
                                />
                              )}
                            </td>
                            <td className="mono">{r.quantity ?? '—'} × {r.price ?? '—'}
                              {detail.status !== 'committed' && r.kind === 'HOLDING_SNAPSHOT' && (
                                <input
                                  aria-label={`第 ${r.row_index} 行快照市值`}
                                  placeholder="快照市值"
                                  style={{ width: 106, display: 'block', marginTop: 4 }}
                                  value={r.row_index in grossEdits ? grossEdits[r.row_index] : (r.gross_amount ?? '')}
                                  onChange={(e) => setGrossEdits((prev) => ({ ...prev, [r.row_index]: e.target.value }))}
                                />
                              )}
                              {r.role === 'trade' && ['BUY', 'SELL', 'DIVIDEND', 'FEE'].includes(r.kind) && (() => {
                                const linked = ['DIVIDEND', 'FEE'].includes(r.kind)
                                const field = linked ? 'related_symbol' : 'intent_tag'
                                const label = linked ? '关联代码' : '交易动机'
                                return <input aria-label={`第 ${r.row_index} 行${label}`} placeholder={label}
                                  style={{ width: 106, display: 'block' }} maxLength={linked ? 40 : 32}
                                  disabled={busy || ['committed', 'retracted', 'cancelled'].includes(detail.status)}
                                  value={metaEdits[r.row_index]?.[field] ?? r.raw_data?.[field] ?? ''}
                                  onChange={(e) => {
                                    const value = e.target.value
                                    setMetaEdits(prev => ({ ...prev, [r.row_index]: { ...prev[r.row_index], [field]: value } }))
                                  }} />
                              })()}
                            </td>
                            <td>
                              {detail.status !== 'committed' && r.kind === 'HOLDING_SNAPSHOT' ? (
                                <select
                                  aria-label={`第 ${r.row_index} 行来源选择`}
                                  style={{ width: 112 }}
                                  value={r.row_index in sourceChoiceEdits ? sourceChoiceEdits[r.row_index] : (r.raw_data?.source_choice ?? '')}
                                  onChange={(e) => setSourceChoiceEdits((prev) => ({ ...prev, [r.row_index]: e.target.value }))}
                                >
                                  <option value="">来源：默认</option>
                                  <option value="manual">以手填快照为准</option>
                                  <option value="ledger">以账本持仓为准</option>
                                </select>
                              ) : detail.status !== 'committed' && r.role === 'trade' ? (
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
                          ),
                        )}
                      </tbody>
                    </table>
                  </div>
                </div>
              </div>
            </div>

            <div className="modal-footer">
              <div style={{ flexDirection: 'column', alignItems: 'flex-start', gap: 2 }}>
                <small>
                  {revMode === 'ledger' && Object.entries(detail.balance_checks?.currencies ?? {}).map(([cur, b]) => (
                    <span key={cur} style={{ display: 'block' }}>{cur} 期初 {b.opening ?? '—'} · 期内净变动 {b.delta ?? '—'} · 预计期末 {b.expected_closing ?? '—'} · 账单期末 {b.closing ?? '—'} · 差额 {b.diff ?? '—'}</span>
                  ))}
                  {revMode === 'ledger' && detail.balance_checks?.positions && (
                    <span aria-label="证券持仓核验" style={{ display: 'block', marginTop: 2 }}>
                      证券持仓核验：{detail.balance_checks.positions.status === 'reconciled'
                        ? '已平账'
                        : detail.balance_checks.positions.status === 'mismatch'
                          ? '存在差异（已阻断完整对账）'
                          : `待核（${detail.balance_checks.positions.reason || '缺少期初或期末持仓证据'}）`}
                      {Object.entries(detail.balance_checks.positions.symbols ?? {}).length > 0 && (
                        <>
                          {' · '}
                          {Object.entries(detail.balance_checks.positions.symbols ?? {})
                            .map(([sym, p]) => `${sym}: 期初 ${p.opening ?? '缺失'} + 变动 ${p.delta ?? '0'} vs 期末 ${p.closing ?? '缺失'}`)
                            .join('；')}
                        </>
                      )}
                    </span>
                  )}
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
                    {revMode === 'ledger' && sameAccount && seedCurrency && revTzConfirmed && (
                      <button type="button" className="secondary" disabled={busy}
                        onClick={() => void handleSaveReview({ seedOpeningCash: true })}>
                        确认建立期初现金 {detail.balance_checks?.currencies?.[seedCurrency]?.opening} {seedCurrency} 并重算
                      </button>
                    )}
                    <button type="button" className="secondary" disabled={busy} onClick={() => void handleSaveReview()}>
                      保存并重算
                    </button>
                    {canOneClickSetup && (
                      <button type="button" className="primary" disabled={busy} onClick={() => void handleOneClickCommit('recommended')}>
                        一键核验并提交入账
                      </button>
                    )}
                    <button type="button" className={canOneClickSetup ? 'secondary' : 'primary'} disabled={busy || !canCommit} onClick={() => void handleCommit()}>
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
