import { Fragment, Suspense, lazy, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { api, parseApiError, type ApiIssue } from './api'
import { HoldingLinkControl } from './HoldingLinkControl'
import { InstrumentPicker } from './InstrumentPicker'
import { ManualBatchModal } from './ManualBatchModal'
import { PositionActionModal, type PositionActionTarget } from './PositionActionModal'
import { TradeImportModal } from './TradeImportModal'
import { DcaPlanDrawer } from './DcaPlanDrawer'
import { ResearchProfileDrawer } from './ResearchProfileDrawer'
import { TotalAssetsCard } from './TotalAssetsCard'
import { PortfolioLiveChartCard } from './PortfolioLiveChartCard'

const LiveMarketDrawer = lazy(() => import('./LiveMarketDrawer'))
const SHOW_EXTERNAL_LINKS_STORAGE_KEY = 'portfolio_show_external_market_links'

function canOpenInAppChart(item: {
  asset_type?: string | null
  market?: string | null
  confirmed?: boolean
  instrument_confirmed?: boolean
}): boolean {
  const confirmed = Boolean(item.confirmed ?? item.instrument_confirmed)
  if (!confirmed) return false
  const t = (item.asset_type || '').toLowerCase()
  const m = (item.market || '').toUpperCase()
  if (t === 'fund' || m === 'FUND_CN') return false
  return t === 'stock' || t === 'etf' || t === 'crypto'
}
import {
  AGGREGATED_PROFIT_KIND_LABELS,
  ASSET_TYPE_LABELS,
  COMMON_CURRENCIES,
  IdempotentRequestState,
  MARKET_OPTIONS,
  PROFIT_KIND_LABELS,
  analyzeManualCostDraft,
  buildManualInputFromDraft,
  buildManualInputFromItem,
  convertCurrencyAmount,
  divideExactDecimalStrings,
  fieldLabel,
  findMatchingManualItem,
  formatDateTime,
  formatFlexibleNumber,
  formatPct,
  formatSigned,
  isUnassignedAccountId,
  localDatetimeToIsoWithOffset,
  normalizeSymbolKey,
  parseExactDecimal,
  platformLabel,
  pnlClass,
  resolveMarketLink,
  sourceDisplayLabel,
  sourceFreeDiscriminator,
  storageAccountId,
  sumExactDecimalStrings,
  toDatetimeLocalValue,
  trimDecimalForInput,
  type Account,
  type AssetType,
  type BatchDraftRow,
  type ExcludedLedgerItem,
  type FxRates,
  type HoldingSource,
  type HoldingView,
  type LedgerExclusionResult,
  type ManualBatchResult,
  type ManualDeleteResult,
  type ManualHoldingInput,
  type ManualItem,
  type ManualPreviewResult,
  type ManualQuoteVerifyResult,
  type ManualReferenceQuoteResult,
  type PortfolioAsset,
  type PortfolioInsights,
  type ProfitKind,
  type ViewPosition,
} from './holdings'
import {
  findAuthoritativeAssetKey,
  previewCanonicalAssetKey,
  resolveAssetDisplay,
  upsertProfilesApi,
  resolveInstrumentsApi,
  type ProfileUpsertRow,
  type PendingProfileDraft,
  type ResearchProfile,
  type ResolveCandidate,
} from './researchProfiles'

type ManualHoldingsManagerProps = {
  accounts: Account[]
  holdingView: HoldingView | undefined
  ledgerPositions: { source_account_id?: string; symbol: string }[]
  profilesByKey?: Record<string, ResearchProfile>
  portfolioInsights?: PortfolioInsights
  fxRates?: FxRates
  displayCurrency?: string
  onChangeDisplayCurrency?: (currency: string) => void
  onRefreshFx?: () => Promise<void>
  refreshingFx?: boolean
  focusAssetKey?: string | null
  onClearFocus?: () => void
  onReload: () => Promise<void>
  onNotice: (msg: string) => void
  onError: (msg: string) => void
  onOpenInsights?: (currency?: string) => void
}

type HistoryTarget = {
  accountId: string
  sourceLabel: string
  currency: string
  symbol: string
}

type DeleteManualTarget = {
  item: ManualItem
  sourceLabel: string
  hasLedgerOverlap: boolean
}

type ExcludeLedgerTarget = {
  accountId: string
  symbol: string
  currency: string
  sourceLabel: string
  hasManualOverlap: boolean
}

type RefQuoteTarget = {
  accountId: string
  symbol: string
  currency: string
  sourceLabel: string
  assetType: AssetType
  market: string
  marketSymbol: string
  existingPrice: string
  existingError: string | null
}

function makeEmptySingleDraft(accountId = '', currency = 'CNY'): BatchDraftRow {
  return {
    uid: crypto.randomUUID(),
    account_id: accountId,
    currency,
    symbol: '',
    value: '',
    profit: '',
    profit_kind: 'unspecified',
    cost: '',
    cost_mode: 'total',
    quantity: '',
    asset_type: 'other',
    market: '',
    market_symbol: '',
    note: '',
    as_of_local: toDatetimeLocalValue(),
    source_choice: null,
  }
}

const EMPTY_POSITIONS: ViewPosition[] = []
const EMPTY_GROUPS: HoldingView['groups'] = []
const EMPTY_MANUAL_ITEMS: ManualItem[] = []
const EMPTY_EXCLUDED_LEDGER: ExcludedLedgerItem[] = []

function toAssetType(raw?: string | null): AssetType {
  if (raw === 'stock' || raw === 'etf' || raw === 'fund' || raw === 'crypto' || raw === 'other') return raw
  return 'other'
}

function fallbackAssetsFromPositions(positions: ViewPosition[]): PortfolioAsset[] {
  return positions.map((pos) => ({
    key: pos.instrument_key ?? `unconfirmed:${pos.account_id}:${pos.symbol}`,
    confirmed: Boolean(pos.instrument_confirmed),
    symbol: pos.symbol,
    currency: pos.currency,
    asset_type: pos.asset_type,
    market: pos.market,
    market_symbol: pos.market_symbol,
    market_url: pos.market_url,
    value: pos.value,
    known_value: pos.value,
    value_complete: pos.value != null,
    cost: pos.cost,
    quantity: pos.quantity,
    profit: pos.profit,
    return: pos.return,
    profit_kind: pos.profit_kind,
    as_of: pos.as_of,
    mixed_as_of: false,
    row_count: 1,
    has_manual: pos.source === 'manual',
    has_ledger: pos.source === 'ledger',
    conflict_count: pos.conflict ? 1 : 0,
    needs_choice_count: pos.needs_choice ? 1 : 0,
    conflict: pos.conflict,
    needs_choice: pos.needs_choice,
    sources: [
      {
        account_id: pos.account_id,
        account_name: pos.account_name,
        platform: pos.platform,
        has_source: pos.has_source ?? !isUnassignedAccountId(pos.account_id),
        source: pos.source,
      },
    ],
    rows: [pos],
  }))
}

function draftTargetKey(d: BatchDraftRow): string {
  const acc = d.account_id.trim()
  if (acc) return acc
  if (d.source_free_account_id) return d.source_free_account_id
  const base = storageAccountId('', d.currency)
  if (!base) return ''
  const disc = sourceFreeDiscriminator({
    asset_type: d.asset_type,
    market: d.market,
    market_symbol: d.market_symbol,
    symbol: d.symbol,
    currency: d.currency,
  })
  return `${base}:${disc ?? ''}`
}

export function ManualHoldingsManager({
  accounts,
  holdingView,
  ledgerPositions,
  profilesByKey,
  portfolioInsights,
  fxRates,
  displayCurrency = 'CNY',
  onChangeDisplayCurrency,
  onRefreshFx,
  refreshingFx = false,
  focusAssetKey,
  onClearFocus,
  onReload,
  onNotice,
  onError,
  onOpenInsights,
}: ManualHoldingsManagerProps) {
  const positions = holdingView?.positions ?? EMPTY_POSITIONS
  const assets = useMemo(
    () => holdingView?.assets ?? fallbackAssetsFromPositions(positions),
    [holdingView?.assets, positions],
  )
  const [naming, setNaming] = useState(false)
  const unnamed = assets.filter(a => a.confirmed && a.market && !profilesByKey?.[a.key] &&
    ['stock', 'etf', 'fund', 'crypto'].includes(a.asset_type))
  async function identifyHoldings() {
    if (naming || !unnamed.length) return
    setNaming(true)
    let saved = 0
    try {
      // Resolve by public identity only. Never send a holding key to an external provider.
      for (let start = 0; start < unnamed.length; start += 8) {
        const batch = unnamed.slice(start, start + 8)
        const inputs = batch.map((a, i) => ({
          client_row_id: String(i), symbol: a.symbol, market_symbol: a.market_symbol,
          currency: a.currency, market: a.market, asset_type: toAssetType(a.asset_type),
        }))
        const local = await resolveInstrumentsApi(inputs, false)
        const missing = inputs.filter(row => local.results.some(
          r => r.client_row_id === row.client_row_id && r.status === 'no_match' && !r.is_derivative))
        const remote = missing.length ? (await resolveInstrumentsApi(missing, true)).results : []
        const updates: ProfileUpsertRow[] = []
        for (const result of [...local.results, ...remote]) {
          if (!result.auto_prefill || result.status !== 'matched' || result.candidates.length !== 1) continue
          const a = batch[Number(result.client_row_id)]
          const c = result.candidates[0]
          if (!a || c.existing_profile_id || c.conflicts.length || c.market !== a.market ||
              c.currency !== a.currency || c.asset_type !== a.asset_type) continue
          updates.push({
            client_row_id: result.client_row_id, asset_key: a.key, raw_symbol: a.symbol,
            display_name: c.display_name, asset_type: c.asset_type, market: c.market,
            currency: c.currency, canonical_code: c.canonical_code, provider_symbol: c.provider_symbol,
            exchange: c.exchange, external_ids: c.external_ids, source: c.source,
          })
        }
        if (updates.length) saved += (await upsertProfilesApi(updates)).saved
      }
      onNotice('平台已补齐 ' + saved + ' 个名称，另有 ' + (unnamed.length - saved) + ' 个待核对。')
    } catch (err) {
      onError('已补齐 ' + saved + ' 个名称。' + parseApiError(err).message)
    } finally {
      await onReload().catch(() => onError('请刷新组合查看最新档案。'))
      setNaming(false)
    }
  }
  const [cashEdit, setCashEdit] = useState<{currency:string; amount:string; expected:string|null} | null>(null)
  const [savingCash, setSavingCash] = useState(false)
  const [cashError, setCashError] = useState('')
  const groups = holdingView?.groups ?? EMPTY_GROUPS
  const cashGroups = useMemo(
    () => groups.filter((g) => (parseExactDecimal(g.cash)?.unscaled ?? 0n) > 0n),
    [groups],
  )
  const currencyDenomByCode = useMemo(() => {
    const map: Record<string, string> = {}
    for (const c of portfolioInsights?.currencies ?? []) {
      map[c.currency] = c.total_with_cash
    }
    for (const g of groups) {
      if (!map[g.currency]) map[g.currency] = g.total_value
    }
    return map
  }, [portfolioInsights, groups])
  const convertedGrandTotal = useMemo(() => {
    const rates = fxRates?.rates
    if (!rates || !Object.keys(rates).length || groups.length <= 1) return null
    const converted: string[] = []
    for (const g of groups) {
      const conv = convertCurrencyAmount(g.total_value, g.currency, displayCurrency, rates)
      if (conv == null) return null
      converted.push(conv)
    }
    const total = sumExactDecimalStrings(converted)
    const dec = parseExactDecimal(total)
    return dec && dec.unscaled > 0n ? total : null
  }, [groups, fxRates, displayCurrency])

  function formatWeightBadge(amount: string | null | undefined, currency: string): string | null {
    if (amount == null) return null
    const dec = parseExactDecimal(amount)
    if (!dec || dec.unscaled <= 0n) return null
    const curDenom = currencyDenomByCode[currency]
    const curWeight = curDenom ? divideExactDecimalStrings(amount, curDenom) : null
    if (convertedGrandTotal && fxRates?.rates) {
      const conv = convertCurrencyAmount(amount, currency, displayCurrency, fxRates.rates)
      const globalWeight = conv ? divideExactDecimalStrings(conv, convertedGrandTotal) : null
      if (globalWeight && curWeight) {
        return `占总仓位 ${formatPct(globalWeight)} · 占 ${currency} ${formatPct(curWeight)}`
      }
      if (globalWeight) return `占总仓位 ${formatPct(globalWeight)}`
    }
    return curWeight ? `仓位占比 ${formatPct(curWeight)}` : null
  }

  function renderCashPositionRow(g: HoldingView['groups'][number]) {
    const weightBadge = formatWeightBadge(g.cash, g.currency)
    return (
      <tr key={`cash:${g.currency}`} className="row-cash-position">
        <td>
          <div className="asset-cell">
            <span className="asset-symbol cash-symbol">¥</span>
            <div>
              <div className="asset-title-line">
                <b>{g.currency} 现金</b>
                <span className="currency-tag">{g.currency}</span>
                <span className="pill">现金仓位</span>
              </div>
              <small>
                现金资产 · 计入总仓位与占比
                {g.manual_cash != null ? ' · 手填覆盖账本余额' : ' · 来自已入账账本余额'}
              </small>
            </div>
          </div>
        </td>
        <td>
          <span className={`pill ${g.manual_cash != null ? 'green' : ''}`}>
            {g.manual_cash != null ? '手填现金' : '账本现金'}
          </span>
        </td>
        <td>
          <b>
            {formatFlexibleNumber(g.cash, 4)} {g.currency}
          </b>
          {weightBadge && <small className="weight-inline-meta">{weightBadge}</small>}
        </td>
        <td className="muted">
          —<small>现金无价格波动</small>
        </td>
        <td>
          <div>可用余额：{formatFlexibleNumber(g.cash, 4)}</div>
          <small>账本现金：{formatFlexibleNumber(g.ledger_cash ?? '0', 4)}</small>
        </td>
        <td className="muted">—</td>
        <td>
          <div className="row-actions">
            <button
              type="button"
              className="text-button"
              onClick={() => editCash(g.currency)}
            >
              调整现金
            </button>
          </div>
        </td>
      </tr>
    )
  }
  const manualItems = holdingView?.manual_items ?? EMPTY_MANUAL_ITEMS
  const excludedLedgerItems = holdingView?.excluded_ledger_items ?? EMPTY_EXCLUDED_LEDGER
  const archivedItems = useMemo(() => manualItems.filter((m) => m.archived), [manualItems])
  const conflictPositions = useMemo(() => positions.filter((p) => p.needs_choice), [positions])
  const costConflictPositions = useMemo(() => positions.filter((p) => p.cost_conflict), [positions])
  const verifiableManualPositions = useMemo(
    () => positions.filter((p) => p.source === 'manual' && p.quote_verifiable),
    [positions],
  )

  const [viewMode, setViewMode] = useState<'asset' | 'source'>('asset')
  const [chartAsset, setChartAsset] = useState<{ key: string; name: string } | null>(null)
  const [actionTarget, setActionTarget] = useState<PositionActionTarget | null>(null)
  const [tradeImportOpen, setTradeImportOpen] = useState(false)
  const [tradeImportTarget, setTradeImportTarget] = useState<PositionActionTarget | null>(null)
  const [dcaOpen, setDcaOpen] = useState(false)
  const [dcaInitialTab, setDcaInitialTab] = useState<'pending' | 'in_transit' | 'plans'>('pending')
  const [dcaPendingCount, setDcaPendingCount] = useState(0)
  const [inTransitCount, setInTransitCount] = useState(0)
  const refreshPendingQueues = useCallback(() => {
    void api<{ pending_count: number }>('/dca/plans')
      .then((res) => setDcaPendingCount(res.pending_count || 0))
      .catch(() => {})
    void api<{ items: { settlement_status?: string; reverted?: boolean }[] }>('/position-actions')
      .then((res) => {
        setInTransitCount((res.items || []).filter((a) => !a.reverted && a.settlement_status === 'in_transit').length)
      })
      .catch(() => {})
  }, [])
  useEffect(() => {
    refreshPendingQueues()
  }, [holdingView.assets.length, refreshPendingQueues])
  const [showExternalLinks, setShowExternalLinks] = useState<boolean>(() => {
    try {
      return window.localStorage.getItem(SHOW_EXTERNAL_LINKS_STORAGE_KEY) === '1'
    } catch {
      return false
    }
  })
  const toggleExternalLinks = () => {
    setShowExternalLinks((prev) => {
      const next = !prev
      try {
        window.localStorage.setItem(SHOW_EXTERNAL_LINKS_STORAGE_KEY, next ? '1' : '0')
      } catch {
        // Ignore storage errors
      }
      return next
    })
  }
  const [expandedKeys, setExpandedKeys] = useState<Record<string, boolean>>({})
  const assetRowRefs = useRef<Record<string, HTMLTableRowElement | null>>({})

  useEffect(() => {
    if (!focusAssetKey) return
    const raf = window.requestAnimationFrame(() => {
      setViewMode('asset')
      setExpandedKeys((prev) => ({ ...prev, [focusAssetKey]: true }))
      assetRowRefs.current[focusAssetKey]?.scrollIntoView({ behavior: 'smooth', block: 'center' })
    })
    return () => window.cancelAnimationFrame(raf)
  }, [focusAssetKey])

  const excludedLedgerKeySet = useMemo(() => {
    const keys = new Set<string>()
    for (const item of excludedLedgerItems) {
      keys.add(`${item.account_id}:${normalizeSymbolKey(item.symbol)}`)
    }
    return keys
  }, [excludedLedgerItems])

  const ledgerKeys = useMemo(() => {
    const keys = new Set<string>()
    for (const p of ledgerPositions) {
      if (p.source_account_id && p.symbol) {
        const k = `${p.source_account_id}:${normalizeSymbolKey(p.symbol)}`
        if (!excludedLedgerKeySet.has(k)) keys.add(k)
      }
    }
    for (const p of positions) {
      if (p.source === 'ledger' || p.conflict) {
        const k = `${p.account_id}:${normalizeSymbolKey(p.symbol)}`
        if (!excludedLedgerKeySet.has(k)) keys.add(k)
      }
    }
    return keys
  }, [ledgerPositions, positions, excludedLedgerKeySet])

  // Action busy state for inline mutations (source choice / clear / restore / ledger exclude)
  const [actionBusyKey, setActionBusyKey] = useState('')
  const inlineIdempotencyRef = useRef(new IdempotentRequestState())
  const deleteIdempotencyRef = useRef(new IdempotentRequestState())

  // Batch modal
  const [batchOpen, setBatchOpen] = useState(false)

  // Cleared & excluded ledger section toggles
  const [showArchived, setShowArchived] = useState(false)
  const [showExcludedLedger, setShowExcludedLedger] = useState(false)

  // Secondary confirmation modals
  const [deleteTarget, setDeleteTarget] = useState<DeleteManualTarget | null>(null)
  const [deleteBusy, setDeleteBusy] = useState(false)
  const [deleteError, setDeleteError] = useState('')
  const [excludeLedgerTarget, setExcludeLedgerTarget] = useState<ExcludeLedgerTarget | null>(null)
  const [excludeBusy, setExcludeBusy] = useState(false)
  const [excludeError, setExcludeError] = useState('')

  // Active stock/ETF reference quote verification & manual reference price fallback
  const [verifyingQuotes, setVerifyingQuotes] = useState(false)
  const [refQuoteTarget, setRefQuoteTarget] = useState<RefQuoteTarget | null>(null)
  const [refPriceInput, setRefPriceInput] = useState('')
  const [refAsOfLocal, setRefAsOfLocal] = useState(() => toDatetimeLocalValue())
  const [refSourceInput, setRefSourceInput] = useState('手动输入')
  const [refQuoteBusy, setRefQuoteBusy] = useState(false)
  const [refQuoteError, setRefQuoteError] = useState('')

  // Single-item Add/Edit modal
  const [editorOpen, setEditorOpen] = useState(false)
  const [editorTitle, setEditorTitle] = useState('新增手动仓位')
  const [lockedVersion, setLockedVersion] = useState<{
    storageId: string
    symbolKey: string
    expectedId: string | null
  } | null>(null)
  const [pendingSingleItem, setPendingSingleItem] = useState<ManualHoldingInput | null>(null)
  const [draft, setDraft] = useState<BatchDraftRow>(() => makeEmptySingleDraft('', 'CNY'))
  const draftRef = useRef<BatchDraftRow>(draft)
  const candidateMarketSymbolRef = useRef<string | null>(null)
  const profileDraftPreloadedRef = useRef(false)
  const [pickerIdentitySeq, setPickerIdentitySeq] = useState(0)
  const [editorBusy, setEditorBusy] = useState(false)
  const [editorError, setEditorError] = useState('')
  const [editorIssues, setEditorIssues] = useState<ApiIssue[]>([])
  const [editorPreviewMsg, setEditorPreviewMsg] = useState('')
  const [editorRetryable, setEditorRetryable] = useState(false)
  const singleIdempotencyRef = useRef(new IdempotentRequestState())

  // P0b profile identification, merge-impact preview, and save-then-bind retry state
  const [profileDraft, setProfileDraft] = useState<PendingProfileDraft | null>(null)
  const [originalEditMeta, setOriginalEditMeta] = useState<{
    assetKey: string
    assetType: string
    market: string
    marketSymbol: string
    initialProfileName: string
  } | null>(null)
  const [mergeImpactConfirmed, setMergeImpactConfirmed] = useState(false)
  const [pendingBindAfterSave, setPendingBindAfterSave] = useState<{
    assetKey: string
    symbol: string
    profileDraft: PendingProfileDraft
  } | null>(null)
  const [bindBusy, setBindBusy] = useState(false)
  const [bindError, setBindError] = useState('')
  const [profileDrawerTarget, setProfileDrawerTarget] = useState<{
    profile: ResearchProfile | null
    asset: PortfolioAsset | null
  } | null>(null)

  // Optional inline account creation inside single editor
  const [showNewAccount, setShowNewAccount] = useState(false)
  const [newAccName, setNewAccName] = useState('')
  const [newAccPlatform, setNewAccPlatform] = useState('Alipay')
  const [newAccCurrency, setNewAccCurrency] = useState('CNY')
  const [creatingAcc, setCreatingAcc] = useState(false)

  // History modal
  const [historyTarget, setHistoryTarget] = useState<HistoryTarget | null>(null)
  const [historyItems, setHistoryItems] = useState<ManualItem[]>([])
  const [historyLoading, setHistoryLoading] = useState(false)
  const [historyError, setHistoryError] = useState('')

  const currencyChoices = useMemo(() => {
    const set = new Set<string>(COMMON_CURRENCIES)
    for (const a of accounts) set.add(a.currency)
    for (const m of manualItems) if (m.currency) set.add(m.currency)
    if (draft.currency) set.add(draft.currency)
    return [...set]
  }, [accounts, manualItems, draft.currency])

  function editCash(currency: string) {
    const group = groups.find(g => g.currency === currency)
    setCashError('')
    setCashEdit({currency, amount:group?.manual_cash ?? '', expected:group?.manual_cash ?? null})
  }
  async function saveCash(reset: boolean) {
    if (!cashEdit || savingCash) return
    setSavingCash(true)
    setCashError('')
    try {
      await api('/portfolio/cash', {...cashEdit, amount:reset ? null : cashEdit.amount.trim()}, 'PUT')
      setCashEdit(null)
      onNotice(cashEdit.currency + (reset ? ' 已恢复账本现金。' : ' 现金余额已保存。'))
      await onReload().catch(() => onError('现金已保存，请刷新查看。'))
    } catch (err) {
      setCashError(parseApiError(err).message)
    } finally {
      setSavingCash(false)
    }
  }
  const selectedEditorAccount = useMemo(
    () => accounts.find((a) => a.id === draft.account_id) ?? null,
    [accounts, draft.account_id],
  )

  function isAssetExpanded(asset: PortfolioAsset): boolean {
    if (Object.prototype.hasOwnProperty.call(expandedKeys, asset.key)) {
      return expandedKeys[asset.key]
    }
    return asset.row_count > 1 && asset.needs_choice
  }

  function toggleAssetExpanded(asset: PortfolioAsset) {
    const current = isAssetExpanded(asset)
    setExpandedKeys((prev) => ({ ...prev, [asset.key]: !current }))
  }

  function resetEditorFeedback() {
    setEditorError('')
    setEditorIssues([])
    setEditorPreviewMsg('')
    setEditorRetryable(false)
    setPendingSingleItem(null)
  }

  function openAddModal(prefill?: Partial<BatchDraftRow>, title = '新增手动仓位') {
    const prefillAcc = prefill?.account_id ? accounts.find((a) => a.id === prefill.account_id) : undefined
    const base = makeEmptySingleDraft(
      prefill?.account_id ?? '',
      prefill?.currency ?? prefillAcc?.currency ?? 'CNY',
    )
    const nextDraft = { ...base, ...prefill }
    draftRef.current = nextDraft
    setDraft(nextDraft)
    candidateMarketSymbolRef.current = null
    profileDraftPreloadedRef.current = false
    setPickerIdentitySeq(0)
    const targetKey = draftTargetKey(nextDraft)
    const initialExisting = findMatchingManualItem(
      manualItems,
      nextDraft.account_id,
      nextDraft.symbol,
      nextDraft.currency,
      {
        source_free_account_id: nextDraft.source_free_account_id,
        asset_type: nextDraft.asset_type,
        market: nextDraft.market,
        market_symbol: nextDraft.market_symbol,
      },
    )
    setLockedVersion(
      targetKey && nextDraft.symbol.trim()
        ? {
            storageId: initialExisting?.account_id ?? targetKey,
            symbolKey: normalizeSymbolKey(nextDraft.symbol),
            expectedId: initialExisting?.id ?? null,
          }
        : null,
    )
    setEditorTitle(title)
    setShowNewAccount(false)
    setProfileDraft(null)
    setOriginalEditMeta(null)
    setMergeImpactConfirmed(false)
    setPendingBindAfterSave(null)
    setBindError('')
    resetEditorFeedback()
    singleIdempotencyRef.current.reset()
    setEditorOpen(true)
  }

  function openEditManualModal(item: ManualItem) {
    const isSourceFree = item.has_source === false || isUnassignedAccountId(item.account_id)
    const matchedPos = positions.find(
      (p) => p.account_id === item.account_id && normalizeSymbolKey(p.symbol) === normalizeSymbolKey(item.symbol),
    )
    const existingKey = matchedPos?.instrument_key ?? ''
    const existingProfile = existingKey && profilesByKey ? profilesByKey[existingKey] ?? null : null
    const nextDraft: BatchDraftRow = {
      uid: crypto.randomUUID(),
      account_id: isSourceFree ? '' : item.account_id,
      source_free_account_id: isSourceFree ? item.account_id : undefined,
      currency: item.currency,
      symbol: item.symbol,
      value: trimDecimalForInput(item.value),
      profit: trimDecimalForInput(item.profit),
      profit_kind: item.profit_kind ?? 'unspecified',
      cost: trimDecimalForInput(item.cost),
      cost_mode: 'total',
      quantity: trimDecimalForInput(item.quantity),
      asset_type: toAssetType(item.asset_type),
      market: item.market ?? '',
      market_symbol: item.market_symbol ?? '',
      note: item.note ?? '',
      as_of_local: toDatetimeLocalValue(),
      source_choice: item.source_choice,
    }
    draftRef.current = nextDraft
    setDraft(nextDraft)
    candidateMarketSymbolRef.current = null
    profileDraftPreloadedRef.current = Boolean(existingProfile)
    setPickerIdentitySeq(0)
    setLockedVersion({
      storageId: item.account_id,
      symbolKey: normalizeSymbolKey(item.symbol),
      expectedId: item.id,
    })
    setOriginalEditMeta(
      existingKey
        ? {
            assetKey: existingKey,
            assetType: item.asset_type,
            market: item.market ?? '',
            marketSymbol: item.market_symbol ?? '',
            initialProfileName: existingProfile?.display_name ?? '',
          }
        : null,
    )
    setProfileDraft(
      existingProfile
        ? {
            display_name: existingProfile.display_name,
            asset_type: toAssetType(existingProfile.asset_type),
            market: existingProfile.market,
            currency: existingProfile.currency || item.currency,
            raw_symbol: existingProfile.raw_symbol || item.symbol,
            canonical_code: existingProfile.canonical_code,
            provider_symbol: existingProfile.provider_symbol,
            exchange: existingProfile.exchange,
            external_ids: existingProfile.external_ids ?? {},
            source: existingProfile.field_sources?.display_name || 'manual',
            manual_name: Boolean(existingProfile.manual_locks?.display_name),
            existing_profile_id: existingProfile.id,
            expected_version: existingProfile.version,
          }
        : null,
    )
    setMergeImpactConfirmed(false)
    setPendingBindAfterSave(null)
    setBindError('')
    setEditorTitle(`编辑手动仓位 · ${item.symbol}`)
    setShowNewAccount(false)
    resetEditorFeedback()
    singleIdempotencyRef.current.reset()
    setEditorOpen(true)
  }

  function openOverrideLedgerModal(pos: ViewPosition) {
    openAddModal(
      {
        account_id: pos.has_source === false || isUnassignedAccountId(pos.account_id) ? '' : pos.account_id,
        currency: pos.currency,
        symbol: pos.symbol,
        value: trimDecimalForInput(pos.value),
        profit: trimDecimalForInput(pos.profit),
        profit_kind: pos.profit_kind ?? 'unspecified',
        cost: trimDecimalForInput(pos.cost),
        quantity: trimDecimalForInput(pos.quantity),
        asset_type: toAssetType(pos.asset_type),
        market: pos.market ?? '',
        market_symbol: pos.market_symbol ?? '',
        source_choice: 'manual',
      },
      `手填补录 / 覆盖 · ${pos.symbol}`,
    )
  }

  function updateDraft(patch: Partial<BatchDraftRow>, options?: { fromCandidate?: boolean }) {
    const prev = draftRef.current
    const next: BatchDraftRow = { ...prev, ...patch }
    if (patch.account_id !== undefined) {
      if (patch.account_id !== prev.account_id) {
        next.source_free_account_id = undefined
      }
      const acc = accounts.find((a) => a.id === patch.account_id)
      if (acc) {
        next.currency = acc.currency
      }
    }
    if (patch.currency !== undefined && patch.currency !== prev.currency) {
      next.source_free_account_id = undefined
    }
    if (patch.symbol !== undefined && normalizeSymbolKey(patch.symbol) !== normalizeSymbolKey(prev.symbol)) {
      next.source_free_account_id = undefined
    }

    const symbolChanged = patch.symbol !== undefined && next.symbol.trim() !== prev.symbol.trim()
    const assetTypeChanged = patch.asset_type !== undefined && next.asset_type !== prev.asset_type
    const marketChanged =
      patch.market !== undefined && next.market.trim().toUpperCase() !== prev.market.trim().toUpperCase()
    const currencyChanged =
      (patch.currency !== undefined || patch.account_id !== undefined) &&
      next.currency.trim().toUpperCase() !== prev.currency.trim().toUpperCase()
    const accountChanged = patch.account_id !== undefined && next.account_id !== prev.account_id
    const marketSymbolChanged =
      patch.market_symbol !== undefined && next.market_symbol.trim() !== prev.market_symbol.trim()
    const identityChanged =
      symbolChanged ||
      assetTypeChanged ||
      marketChanged ||
      currencyChanged ||
      accountChanged ||
      marketSymbolChanged

    if (!options?.fromCandidate && identityChanged) {
      const candMktSym = candidateMarketSymbolRef.current
      if (patch.market_symbol !== undefined) {
        candidateMarketSymbolRef.current = null
      } else if (candMktSym && prev.market_symbol.trim() === candMktSym) {
        next.market_symbol = ''
        candidateMarketSymbolRef.current = null
      }

      const wasPreloaded = profileDraftPreloadedRef.current
      profileDraftPreloadedRef.current = false
      setProfileDraft((prevProfile) => {
        if (!prevProfile) return null
        if (!prevProfile.manual_name || wasPreloaded) {
          return null
        }
        const effCurrency =
          accounts.find((a) => a.id === next.account_id)?.currency ?? next.currency
        const cleanSym = next.symbol.trim()
        const cleanMktSym = next.market_symbol.trim()
        return {
          ...prevProfile,
          asset_type: next.asset_type,
          market: next.market,
          currency: effCurrency,
          raw_symbol: cleanSym,
          canonical_code: cleanMktSym || cleanSym,
          provider_symbol: cleanMktSym || cleanSym,
          exchange: '',
          external_ids: {},
          source: 'manual',
          manual_name: true,
          existing_profile_id: null,
          expected_version: null,
        }
      })
      setPickerIdentitySeq((seq) => seq + 1)
    }

    if (
      patch.account_id !== undefined ||
      patch.currency !== undefined ||
      patch.symbol !== undefined ||
      (!next.source_free_account_id &&
        (patch.asset_type !== undefined ||
          patch.market !== undefined ||
          patch.market_symbol !== undefined ||
          next.market_symbol !== prev.market_symbol))
    ) {
      const key = normalizeSymbolKey(next.symbol)
      const targetKey = draftTargetKey(next)
      if (!lockedVersion || lockedVersion.storageId !== targetKey || lockedVersion.symbolKey !== key) {
        const matched = findMatchingManualItem(manualItems, next.account_id, next.symbol, next.currency, {
          source_free_account_id: next.source_free_account_id,
          asset_type: next.asset_type,
          market: next.market,
          market_symbol: next.market_symbol,
        })
        setLockedVersion(
          targetKey && key
            ? { storageId: matched?.account_id ?? targetKey, symbolKey: key, expectedId: matched?.id ?? null }
            : null,
        )
      }
    }

    draftRef.current = next
    setDraft(next)

    if (
      patch.asset_type !== undefined ||
      patch.market !== undefined ||
      patch.market_symbol !== undefined ||
      next.market_symbol !== prev.market_symbol
    ) {
      setMergeImpactConfirmed(false)
    }
    resetEditorFeedback()
  }

  const currentStorageId = draftTargetKey(draft)

  const matchedExistingInEditor = useMemo(() => {
    const key = normalizeSymbolKey(draft.symbol)
    if (lockedVersion && lockedVersion.storageId === currentStorageId && lockedVersion.symbolKey === key) {
      if (!lockedVersion.expectedId) return undefined
      return manualItems.find((m) => m.id === lockedVersion.expectedId)
    }
    return findMatchingManualItem(manualItems, draft.account_id, draft.symbol, draft.currency, {
      source_free_account_id: draft.source_free_account_id,
      asset_type: draft.asset_type,
      market: draft.market,
      market_symbol: draft.market_symbol,
    })
  }, [
    lockedVersion,
    manualItems,
    currentStorageId,
    draft.account_id,
    draft.source_free_account_id,
    draft.currency,
    draft.symbol,
    draft.asset_type,
    draft.market,
    draft.market_symbol,
  ])

  const lockedExpectedId = useMemo(() => {
    const key = normalizeSymbolKey(draft.symbol)
    if (lockedVersion && lockedVersion.storageId === currentStorageId && lockedVersion.symbolKey === key) {
      return lockedVersion.expectedId
    }
    return matchedExistingInEditor?.id ?? null
  }, [lockedVersion, currentStorageId, draft.symbol, matchedExistingInEditor])

  const editorHasLedgerConflict = useMemo(() => {
    if (!draft.account_id || !draft.symbol.trim()) return false
    return ledgerKeys.has(`${draft.account_id}:${normalizeSymbolKey(draft.symbol)}`)
  }, [draft.account_id, draft.symbol, ledgerKeys])

  const editorCostAnalysis = useMemo(
    () =>
      analyzeManualCostDraft({
        value: draft.value,
        cost: draft.cost,
        cost_mode: draft.cost_mode ?? 'total',
        quantity: draft.quantity,
        profit: draft.profit,
        profit_kind: draft.profit_kind,
      }),
    [draft.value, draft.cost, draft.cost_mode, draft.quantity, draft.profit, draft.profit_kind],
  )

  const mergeImpactPreview = useMemo(() => {
    if (!originalEditMeta) return null
    const changedStruct =
      draft.asset_type !== originalEditMeta.assetType ||
      (draft.market || '') !== originalEditMeta.market ||
      (draft.market_symbol || '') !== originalEditMeta.marketSymbol
    if (!changedStruct) return null
    const effCur = selectedEditorAccount?.currency ?? draft.currency
    const preview = previewCanonicalAssetKey({
      accountId: draft.account_id || draft.source_free_account_id || '',
      symbol: draft.symbol,
      currency: effCur,
      assetType: draft.asset_type,
      market: draft.market,
      marketSymbol: draft.market_symbol,
    })
    if (preview.key === originalEditMeta.assetKey) return null
    const targetAsset = assets.find((a) => a.key === preview.key) ?? null
    const oldProfile = profilesByKey?.[originalEditMeta.assetKey] ?? null
    return {
      oldKey: originalEditMeta.assetKey,
      newKey: preview.key,
      confirmed: preview.confirmed,
      willMergeWithExisting: Boolean(targetAsset),
      existingMergeRowCount: targetAsset?.row_count ?? 0,
      oldProfileName: oldProfile?.display_name ?? null,
    }
  }, [
    originalEditMeta,
    draft.asset_type,
    draft.market,
    draft.market_symbol,
    draft.account_id,
    draft.source_free_account_id,
    draft.symbol,
    draft.currency,
    selectedEditorAccount,
    assets,
    profilesByKey,
  ])

  function handleApplyPickerCandidate(cand: ResolveCandidate) {
    const latestDraft = draftRef.current
    const latestAccount = accounts.find((a) => a.id === latestDraft.account_id) ?? null
    const candidateMarketSym = (cand.provider_symbol || cand.canonical_code || '').trim()
    const nextPatch: Partial<BatchDraftRow> = {
      asset_type: cand.asset_type,
      market: cand.market,
      market_symbol: candidateMarketSym,
    }
    if (!latestDraft.account_id && cand.currency) {
      nextPatch.currency = cand.currency
    }
    candidateMarketSymbolRef.current = candidateMarketSym || null
    profileDraftPreloadedRef.current = false
    updateDraft(nextPatch, { fromCandidate: true })
    setMergeImpactConfirmed(false)
    setProfileDraft((prev) => {
      const keepManual = Boolean(prev?.manual_name && prev.display_name.trim())
      const sameExistingProfile = Boolean(
        cand.existing_profile_id && prev?.existing_profile_id === cand.existing_profile_id,
      )
      return {
        display_name: keepManual ? prev!.display_name : cand.display_name,
        asset_type: cand.asset_type,
        market: cand.market,
        currency: latestAccount?.currency ?? (cand.currency || latestDraft.currency),
        raw_symbol: cand.raw_symbol || latestDraft.symbol.trim(),
        canonical_code: cand.canonical_code,
        provider_symbol: cand.provider_symbol,
        exchange: cand.exchange,
        external_ids: cand.external_ids ?? {},
        source: keepManual ? 'manual' : cand.source,
        manual_name: keepManual,
        existing_profile_id: cand.existing_profile_id ?? null,
        expected_version: sameExistingProfile ? prev?.expected_version ?? null : null,
      }
    })
  }

  function openRefQuoteModal(pos: ViewPosition) {
    setRefQuoteError('')
    setRefPriceInput(trimDecimalForInput(pos.reference_quote?.price ?? null))
    setRefAsOfLocal(toDatetimeLocalValue())
    setRefSourceInput('手动输入')
    setRefQuoteTarget({
      accountId: pos.account_id,
      symbol: pos.symbol,
      currency: pos.currency,
      sourceLabel: sourceDisplayLabel(pos),
      assetType: toAssetType(pos.asset_type),
      market: pos.market ?? '',
      marketSymbol: pos.market_symbol ?? '',
      existingPrice: pos.reference_quote?.price ?? '',
      existingError: pos.reference_quote?.error ?? null,
    })
  }

  async function handleVerifyManualQuotes(keys?: string[]) {
    setVerifyingQuotes(true)
    onError('')
    let res: ManualQuoteVerifyResult
    try {
      res = await api<ManualQuoteVerifyResult>('/manual-holdings/quotes/verify', {
        keys: keys ?? [],
      })
    } catch (err) {
      const parsed = parseApiError(err)
      onError(`核验行情失败：${parsed.message}`)
      setVerifyingQuotes(false)
      return
    }
    try {
      await onReload()
      if (res.checked === 0) {
        onNotice(res.message || '当前没有可核验的股票或 ETF 手填持仓（请先标注品种与所属市场）。')
      } else if (res.failed === 0) {
        const hasClosed = res.results.some((r) => r.ok && r.freshness?.includes('休市'))
        onNotice(
          `已完成 ${res.checked} 项股票/ETF 参考行情核验（更新成功 ${res.updated} 项${hasClosed ? '，休市期采用最近交易日收盘参考' : ''}）。`,
        )
      } else {
        const failedSyms = res.results
          .filter((r) => !r.ok)
          .map((r) => r.symbol)
          .join('、')
        onNotice(
          `已核验 ${res.checked} 项股票/ETF 参考行情：成功 ${res.updated} 项，失败 ${res.failed} 项（${failedSyms}）。失败项未误算，可在对应行点「参考价」手动输入兜底。`,
        )
      }
    } catch (reloadErr) {
      const parsed = parseApiError(reloadErr)
      onNotice('参考行情核验已完成，但刷新页面数据失败，请手动刷新页面查看最新结果。')
      onError(`刷新页面失败：${parsed.message}`)
    } finally {
      setVerifyingQuotes(false)
    }
  }

  async function handleSaveRefQuote() {
    if (!refQuoteTarget) return
    const target = refQuoteTarget
    if (!refPriceInput.trim()) {
      setRefQuoteError('请填写大于 0 的参考单价。')
      return
    }
    setRefQuoteBusy(true)
    setRefQuoteError('')
    onError('')
    let res: ManualReferenceQuoteResult
    try {
      res = await api<ManualReferenceQuoteResult>('/manual-holdings/reference-quotes', {
        account_id: target.accountId,
        symbol: target.symbol,
        currency: target.currency,
        price: refPriceInput.trim(),
        as_of: localDatetimeToIsoWithOffset(refAsOfLocal),
        source: refSourceInput.trim() || '手动输入',
        asset_type: target.assetType,
        market: target.market,
        market_symbol: target.marketSymbol,
      })
    } catch (err) {
      const parsed = parseApiError(err)
      setRefQuoteError(parsed.message)
      setRefQuoteBusy(false)
      return
    }
    setRefQuoteTarget(null)
    try {
      await onReload()
      const staleNote = res.reference_quote?.stale
        ? '（该参考价时间早于最近交易日收盘，已标记过期且不会用于估算或对账）'
        : '（已用于缺数量估算与市值对账，不改写原始手填历史）'
      onNotice(`已保存 ${target.symbol} 参考价 ${refPriceInput.trim()} ${target.currency}${staleNote}。`)
    } catch (reloadErr) {
      const parsed = parseApiError(reloadErr)
      onNotice(`参考价已保存，但刷新页面数据失败，请手动刷新页面查看最新结果。`)
      onError(`刷新页面失败：${parsed.message}`)
    } finally {
      setRefQuoteBusy(false)
    }
  }

  function buildSingleInput(): ManualHoldingInput {
    return buildManualInputFromDraft(draft, manualItems, {
      archived: false,
      explicitExpectedId: lockedExpectedId,
    })
  }

  async function handleEditorPreview() {
    setEditorBusy(true)
    resetEditorFeedback()
    try {
      const item = buildSingleInput()
      const res = await api<ManualPreviewResult>('/manual-holdings/preview', { items: [item] })
      setPendingSingleItem(item)
      setEditorPreviewMsg(`预检通过（仅只读校验，共 ${res.saved} 条），可直接保存。`)
    } catch (err) {
      const parsed = parseApiError(err)
      setEditorError(parsed.message)
      setEditorIssues(parsed.issues)
    } finally {
      setEditorBusy(false)
    }
  }

  async function handleRetryProfileBind() {
    if (!pendingBindAfterSave) return
    const { assetKey, symbol, profileDraft: pDraft } = pendingBindAfterSave
    setBindBusy(true)
    setBindError('')
    try {
      const existingProf = profilesByKey?.[assetKey] ?? null
      await upsertProfilesApi([
        {
          client_row_id: 'single-bind-retry',
          asset_key: assetKey,
          display_name: pDraft.display_name.trim(),
          asset_type: pDraft.asset_type,
          market: pDraft.market,
          currency: pDraft.currency,
          raw_symbol: pDraft.raw_symbol || symbol,
          canonical_code: pDraft.canonical_code,
          provider_symbol: pDraft.provider_symbol,
          exchange: pDraft.exchange,
          external_ids: pDraft.external_ids,
          source: pDraft.manual_name ? 'manual' : pDraft.source,
          manual_name: pDraft.manual_name,
          profile_id: existingProf?.id ?? pDraft.existing_profile_id ?? null,
          expected_version: existingProf?.version ?? pDraft.expected_version ?? null,
        },
      ])
      setPendingBindAfterSave(null)
      setEditorOpen(false)
      await onReload()
      onNotice(`已为 ${symbol} 绑定研究档案「${pDraft.display_name.trim()}」。`)
    } catch (err) {
      setBindError(parseApiError(err).message)
    } finally {
      setBindBusy(false)
    }
  }

  async function handleEditorSave() {
    if (pendingBindAfterSave) {
      await handleRetryProfileBind()
      return
    }
    if (editorCostAnalysis.unitCostNeedsQuantity) {
      setEditorError('按单位成本录入时请先填写大于 0 的持有数量，以便换算为总成本。')
      return
    }
    if (editorCostAnalysis.conflict) {
      setEditorError(`${editorCostAnalysis.conflict.message} 请先修正总成本或使用上方一键换算后再保存。`)
      return
    }
    if (mergeImpactPreview && !mergeImpactConfirmed) {
      setEditorError('您更改了品种、市场或行情代码导致聚合键变化，请先核对合并影响预览并勾选确认后再保存。')
      return
    }
    setEditorBusy(true)
    setEditorError('')
    setEditorIssues([])
    setBindError('')
    let item: ManualHoldingInput
    try {
      item = pendingSingleItem ?? buildSingleInput()
      setPendingSingleItem(item)
      const requestId = singleIdempotencyRef.current.getRequestId([item])
      await api<ManualBatchResult>('/manual-holdings/batch', {
        request_id: requestId,
        items: [item],
      })
    } catch (err) {
      const parsed = parseApiError(err)
      setEditorError(parsed.message)
      setEditorIssues(parsed.issues)
      setEditorRetryable(true)
      setEditorBusy(false)
      return
    }
    // Holding is now durably saved; reset idempotency so holding will NEVER be re-submitted.
    singleIdempotencyRef.current.reset()
    setPendingSingleItem(null)

    const shouldBindProfile = Boolean(
      profileDraft &&
        profileDraft.display_name.trim() &&
        (!originalEditMeta ||
          !profileDraftPreloadedRef.current ||
          profileDraft.display_name.trim() !== originalEditMeta.initialProfileName ||
          !originalEditMeta.initialProfileName),
    )

    if (shouldBindProfile && profileDraft) {
      try {
        const freshDash = await api<{ holding_view?: HoldingView }>('/dashboard/all')
        const effectiveCur = selectedEditorAccount?.currency ?? draft.currency
        const found = findAuthoritativeAssetKey(freshDash.holding_view, {
          accountId: item.account_id,
          currency: effectiveCur,
          symbol: item.symbol,
          assetType: item.asset_type ?? 'other',
          market: item.market ?? '',
          marketSymbol: item.market_symbol ?? '',
        })
        if (!found) {
          throw new Error('持仓已保存，但未能匹配到最新聚合键，请刷新后在「消息观察」绑定档案。')
        }
        const existingProf = profilesByKey?.[found.assetKey] ?? null
        try {
          await upsertProfilesApi([
            {
              client_row_id: 'single-bind',
              asset_key: found.assetKey,
              display_name: profileDraft.display_name.trim(),
              asset_type: profileDraft.asset_type,
              market: profileDraft.market || item.market || '',
              currency: profileDraft.currency || effectiveCur,
              raw_symbol: profileDraft.raw_symbol || item.symbol,
              canonical_code: profileDraft.canonical_code,
              provider_symbol: profileDraft.provider_symbol,
              exchange: profileDraft.exchange,
              external_ids: profileDraft.external_ids,
              source: profileDraft.manual_name ? 'manual' : profileDraft.source,
              manual_name: profileDraft.manual_name,
              profile_id: existingProf?.id ?? (found.assetKey === originalEditMeta?.assetKey ? profileDraft.existing_profile_id : null) ?? null,
              expected_version: existingProf?.version ?? (found.assetKey === originalEditMeta?.assetKey ? profileDraft.expected_version : null) ?? null,
            },
          ])
        } catch (bindErr) {
          setPendingBindAfterSave({
            assetKey: found.assetKey,
            symbol: item.symbol,
            profileDraft,
          })
          setBindError(parseApiError(bindErr).message)
          void onReload().catch(() => {})
          setEditorBusy(false)
          return
        }
      } catch (err) {
        setEditorOpen(false)
        await onReload().catch(() => {})
        onNotice(`手动仓位 ${item.symbol} 已保存；${parseApiError(err).message}`)
        setEditorBusy(false)
        return
      }
    }

    setEditorOpen(false)
    try {
      await onReload()
      onNotice(
        shouldBindProfile && profileDraft
          ? `已保存手动仓位 ${item.symbol} 并绑定研究档案「${profileDraft.display_name.trim()}」。`
          : `已保存手动仓位 ${item.symbol}。`,
      )
    } catch (reloadErr) {
      const parsed = parseApiError(reloadErr)
      onNotice(`手动仓位 ${item.symbol} 已保存，但刷新页面数据失败，请手动刷新页面查看最新结果。`)
      onError(`保存已完成，刷新页面失败：${parsed.message}`)
    } finally {
      setEditorBusy(false)
    }
  }

  async function handleCreateAccountInEditor() {
    if (!newAccName.trim() || !newAccPlatform.trim() || !newAccCurrency.trim()) {
      setEditorError('请填写新来源账户的名称、平台与币种。')
      return
    }
    setCreatingAcc(true)
    setEditorError('')
    try {
      const created = await api<Account>('/accounts', {
        name: newAccName.trim(),
        platform: newAccPlatform.trim(),
        currency: newAccCurrency.trim().toUpperCase(),
      })
      await onReload()
      updateDraft({ account_id: created.id, currency: created.currency })
      setNewAccName('')
      setShowNewAccount(false)
      onNotice(`已添加来源账户：${created.name}（${platformLabel(created.platform)} · ${created.currency}）`)
    } catch (err) {
      const parsed = parseApiError(err)
      setEditorError(parsed.message)
    } finally {
      setCreatingAcc(false)
    }
  }

  async function mutateManualItem(
    item: ManualItem,
    overrides: Partial<ManualHoldingInput>,
    busyKey: string,
    successLabel: string,
  ) {
    setActionBusyKey(busyKey)
    onError('')
    const input = buildManualInputFromItem(item, overrides)
    const requestId = inlineIdempotencyRef.current.getRequestId([input])
    try {
      await api<ManualBatchResult>('/manual-holdings/batch', {
        request_id: requestId,
        items: [input],
      })
    } catch (err) {
      const parsed = parseApiError(err)
      onError(parsed.message)
      setActionBusyKey('')
      return
    }
    inlineIdempotencyRef.current.reset()
    try {
      await onReload()
      onNotice(successLabel)
    } catch (reloadErr) {
      const parsed = parseApiError(reloadErr)
      onNotice(`${successLabel}，但刷新页面数据失败，请手动刷新页面查看最新结果。`)
      onError(`操作已完成，刷新页面失败：${parsed.message}`)
    } finally {
      setActionBusyKey('')
    }
  }

  async function openHistory(target: HistoryTarget) {
    setHistoryTarget(target)
    setHistoryItems([])
    setHistoryError('')
    setHistoryLoading(true)
    try {
      const list = await api<ManualItem[]>(
        `/manual-holdings/${encodeURIComponent(target.accountId)}/${encodeURIComponent(target.symbol)}/history`,
      )
      setHistoryItems(list)
    } catch (err) {
      const parsed = parseApiError(err)
      setHistoryError(parsed.message)
    } finally {
      setHistoryLoading(false)
    }
  }

  function editorHasFieldError(fieldName: string): boolean {
    return editorIssues.some((i) => i.field === fieldName)
  }

  function renderSourceChoiceControl(pos: ViewPosition, matchedManual: ManualItem | undefined) {
    const choiceBusy = actionBusyKey === `choice:${pos.account_id}:${pos.symbol}`
    const currentChoice: HoldingSource | null = matchedManual?.source_choice ?? null
    return (
      <div className="source-cell">
        <span
          className={`pill ${
            pos.needs_choice ? 'warn' : pos.source === 'manual' ? 'green' : ''
          }`}
        >
          {pos.needs_choice
            ? '冲突 · 待确认'
            : pos.source === 'manual'
              ? '采用手填'
              : '采用账单'}
        </span>
        {(pos.conflict || pos.needs_choice) && matchedManual && (
          <div
            className="choice-segmented"
            role="group"
            aria-label={`${pos.symbol} 来源选择`}
          >
            {currentChoice === null && (
              <span className="choice-pending-tag" title="冲突仓位尚未显式选择，暂按账单值计入">
                待确认
              </span>
            )}
            {(
              [
                { val: 'manual', label: '采用手填' },
                { val: 'ledger', label: '采用账单' },
              ] as { val: HoldingSource; label: string }[]
            ).map((opt) => {
              const active = currentChoice === opt.val
              return (
                <button
                  key={opt.val}
                  type="button"
                  disabled={choiceBusy || active}
                  className={active ? 'choice-active' : ''}
                  onClick={() =>
                    void mutateManualItem(
                      matchedManual,
                      { source_choice: opt.val },
                      `choice:${pos.account_id}:${pos.symbol}`,
                      `${pos.symbol} 来源已切换为「${opt.label}」`,
                    )
                  }
                >
                  {opt.label}
                </button>
              )
            })}
          </div>
        )}
      </div>
    )
  }

  function openDeleteConfirm(item: ManualItem) {
    const key = `${item.account_id}:${normalizeSymbolKey(item.symbol)}`
    deleteIdempotencyRef.current.reset()
    setDeleteError('')
    setDeleteTarget({
      item,
      sourceLabel: sourceDisplayLabel(item),
      hasLedgerOverlap: ledgerKeys.has(key),
    })
  }

  async function confirmDeleteManual() {
    if (!deleteTarget) return
    const { item, sourceLabel } = deleteTarget
    setDeleteBusy(true)
    setDeleteError('')
    onError('')
    const payload = {
      account_id: item.account_id,
      symbol: item.symbol,
      expected_id: item.id,
    }
    const requestId = deleteIdempotencyRef.current.getRequestId(payload)
    let res: ManualDeleteResult
    try {
      res = await api<ManualDeleteResult>('/manual-holdings/delete', {
        ...payload,
        request_id: requestId,
      })
    } catch (err) {
      const parsed = parseApiError(err)
      setDeleteError(parsed.message)
      setDeleteBusy(false)
      return
    }
    deleteIdempotencyRef.current.reset()
    setDeleteTarget(null)
    try {
      await onReload()
      onNotice(
        `已永久删除手动仓位 ${item.symbol}（${sourceLabel} · ${item.currency}，已清除全部 ${res.deleted} 条历史记录）。`,
      )
    } catch (reloadErr) {
      const parsed = parseApiError(reloadErr)
      onNotice(
        `手动仓位 ${item.symbol}（${sourceLabel} · ${item.currency}）已永久删除，但刷新页面数据失败，请手动刷新页面查看最新结果。`,
      )
      onError(`删除已完成，刷新页面失败：${parsed.message}`)
    } finally {
      setDeleteBusy(false)
    }
  }

  function openExcludeLedgerConfirm(pos: ViewPosition, hasManualOverlap: boolean) {
    setExcludeError('')
    setExcludeLedgerTarget({
      accountId: pos.account_id,
      symbol: pos.symbol,
      currency: pos.currency,
      sourceLabel: sourceDisplayLabel(pos),
      hasManualOverlap,
    })
  }

  async function confirmExcludeLedger() {
    if (!excludeLedgerTarget) return
    const target = excludeLedgerTarget
    setExcludeBusy(true)
    setExcludeError('')
    onError('')
    try {
      await api<LedgerExclusionResult>('/ledger-holdings/exclude', {
        account_id: target.accountId,
        symbol: target.symbol,
        excluded: true,
      })
    } catch (err) {
      const parsed = parseApiError(err)
      setExcludeError(parsed.message)
      setExcludeBusy(false)
      return
    }
    setExcludeLedgerTarget(null)
    try {
      await onReload()
      onNotice(
        `已将账单持仓 ${target.symbol}（${target.sourceLabel} · ${target.currency}）从组合中移除，可随时在「已移除的账单持仓」中恢复。`,
      )
    } catch (reloadErr) {
      const parsed = parseApiError(reloadErr)
      onNotice(
        `账单持仓 ${target.symbol}（${target.sourceLabel} · ${target.currency}）已从组合中移除，但刷新页面数据失败，请手动刷新页面查看最新结果。`,
      )
      onError(`移除已完成，刷新页面失败：${parsed.message}`)
    } finally {
      setExcludeBusy(false)
    }
  }

  async function restoreExcludedLedger(item: ExcludedLedgerItem) {
    const busyKey = `restore-ledger:${item.account_id}:${item.symbol}`
    setActionBusyKey(busyKey)
    onError('')
    try {
      await api<LedgerExclusionResult>('/ledger-holdings/exclude', {
        account_id: item.account_id,
        symbol: item.symbol,
        excluded: false,
      })
      await onReload()
      onNotice(`已恢复账单持仓 ${item.symbol}（${sourceDisplayLabel(item)} · ${item.currency}）到组合。`)
    } catch (err) {
      const parsed = parseApiError(err)
      onError(parsed.message)
    } finally {
      setActionBusyKey('')
    }
  }

  function renderRowActions(pos: ViewPosition, matchedManual: ManualItem | undefined) {
    const clearBusy = actionBusyKey === `clear:${pos.account_id}:${pos.symbol}`
    if (matchedManual) {
      const hasOverlap = Boolean(pos.conflict)
      return (
        <div className="row-actions">
          <button
            type="button"
            className="text-button"
            onClick={() => openEditManualModal(matchedManual)}
          >
            {hasOverlap ? '编辑手填' : '编辑'}
          </button>
          <button
            type="button"
            className="text-button"
            title="查看或手动输入该标的参考单价（用于缺数量估算或行情对账）"
            onClick={() => openRefQuoteModal(pos)}
          >
            参考价
          </button>
          <button
            type="button"
            className="text-button"
            onClick={() =>
              void openHistory({
                accountId: matchedManual.account_id,
                sourceLabel: sourceDisplayLabel(matchedManual),
                currency: matchedManual.currency,
                symbol: matchedManual.symbol,
              })
            }
          >
            历史
          </button>
          <button
            type="button"
            className="text-button"
            disabled={clearBusy}
            title={
              hasOverlap
                ? '清仓后将移出手填记录并保留历史，组合会自动改为展示同来源账单持仓'
                : '移出当前组合并保留历史，可随时恢复'
            }
            onClick={() =>
              void mutateManualItem(
                matchedManual,
                { archived: true },
                `clear:${pos.account_id}:${pos.symbol}`,
                hasOverlap
                  ? `已清仓手动仓位 ${matchedManual.symbol}（${sourceDisplayLabel(matchedManual)} · ${matchedManual.currency}），历史已保留可随时恢复；因同来源存在账单持仓，组合已自动改为展示账单持仓（如需一并移出，可对账单行点「从组合移除」）。`
                  : `已清仓手动仓位 ${matchedManual.symbol}（历史已保留，可随时恢复）`,
              )
            }
          >
            {clearBusy ? '清仓中…' : hasOverlap ? '清仓手填' : '清仓'}
          </button>
          <button
            type="button"
            className="danger-action-btn"
            onClick={() => openDeleteConfirm(matchedManual)}
          >
            {hasOverlap ? '删除手填' : '删除'}
          </button>
          {hasOverlap && (
            <button
              type="button"
              className="text-button danger-text"
              onClick={() => openExcludeLedgerConfirm(pos, true)}
            >
              移除账单
            </button>
          )}
        </div>
      )
    }
    return (
      <div className="row-actions">
        <button
          type="button"
          className="text-button"
          onClick={() => openOverrideLedgerModal(pos)}
        >
          手填覆盖
        </button>
        <button
          type="button"
          className="text-button danger-text"
          onClick={() => openExcludeLedgerConfirm(pos, false)}
        >
          从组合移除
        </button>
      </div>
    )
  }

  function renderEvidenceSummary(pos: ViewPosition) {
    if (pos.source === 'ledger') {
      return (
        <div className="evidence-tags">
          {pos.quote_source ? (
            <small>
              行情证据：{pos.quote_source}
              {pos.quote_price ? ` · 单价 ${formatFlexibleNumber(pos.quote_price, 6)} ${pos.currency}` : ''}
              {pos.quote_nav_date ? ` · 净值日期 ${pos.quote_nav_date}` : ''}
              {pos.quote_delay_label ? ` · ${pos.quote_delay_label}` : ''}
              {pos.quote_freshness ? ` · ${pos.quote_freshness}` : ''}
            </small>
          ) : (
            <small>账单持仓 · 暂无估值行情（原币种未估值不折算）</small>
          )}
        </div>
      )
    }
    const rq = pos.reference_quote
    const rec = pos.quote_reconciliation
    return (
      <div className="evidence-tags">
        {pos.cost_conflict && pos.cost_conflict_message && (
          <small className="conflict-tag">
            ⚠ {pos.cost_conflict_message}
          </small>
        )}
        {!pos.cost_conflict && pos.cost_source === 'derived_from_holding_profit' && pos.cost != null && (
          <small>
            总成本 {formatFlexibleNumber(pos.cost, 4)} {pos.currency} 由「市值 − 持仓盈亏」推算（原记录未填总成本，不改写历史）
          </small>
        )}
        {pos.quantity_is_estimated && pos.quantity != null && rq?.price && (
          <small>
            数量约 {formatFlexibleNumber(pos.quantity, 6)} 按「市值 ÷ 参考价 {formatFlexibleNumber(rq.price, 4)}」估算（不改写原始手填记录）
          </small>
        )}
        {rec && (
          <small className={rec.status === 'mismatch' ? 'conflict-tag' : ''}>
            {rec.status === 'stale_quote'
              ? `行情对账：${rec.message}`
              : `行情对账：参考价 ${formatFlexibleNumber(rec.reference_price, 4)} × 数量 = ${formatFlexibleNumber(rec.quote_value, 4)} ${pos.currency}，偏差 ${formatSigned(rec.value_diff, 2)}${rec.value_diff_pct != null ? `（${formatPct(rec.value_diff_pct, true)}）` : ''} · ${rec.message}`}
          </small>
        )}
        {rq && (
          <small className={rq.error || rq.stale ? 'conflict-tag' : ''}>
            {rq.price != null ? (
              <>
                参考价：{formatFlexibleNumber(rq.price, 4)} {rq.currency} · {rq.source ?? '参考行情'}
                {rq.freshness ? ` · ${rq.freshness}` : ''}
                {rq.as_of ? ` · 价格时间 ${formatDateTime(rq.as_of)}` : ''}
                {rq.error ? ` · 最近核验失败：${rq.error}` : ''}
              </>
            ) : (
              <>
                行情核验失败：{rq.error ?? '暂不可用'}（未估算数量或对账，可点「参考价」手动输入）
              </>
            )}
          </small>
        )}
        {pos.note && <small>备注：{pos.note}</small>}
        {!pos.cost_conflict && pos.cost_source === 'entered' && pos.reported_profit != null && pos.reported_profit_kind !== 'holding' && (
          <small>
            原填收益：{formatSigned(pos.reported_profit, 2)}（
            {PROFIT_KIND_LABELS[pos.reported_profit_kind ?? 'unspecified']}）；已按 市值−总成本 核算持仓盈亏
          </small>
        )}
        {!pos.note && !pos.cost_conflict && !rq && pos.cost_source !== 'derived_from_holding_profit' && (
          <small>手动估值快照 · 可点「历史」追溯每次更新</small>
        )}
      </div>
    )
  }

  function renderUnderlyingRow(pos: ViewPosition, nested: boolean, parentSymbol?: string) {
    const matchedManual = pos.manual_id
      ? manualItems.find((m) => m.id === pos.manual_id)
      : undefined
    const rowKey = `${nested ? 'sub:' : ''}${pos.account_id}:${pos.symbol}:${pos.source}`
    const srcLabel = sourceDisplayLabel(pos)

    return (
      <tr
        key={rowKey}
        className={`${nested ? 'row-subitem' : ''} ${pos.needs_choice ? 'row-conflict' : ''}`.trim()}
      >
        <td>
          {nested ? (
            <div className="subitem-identity">
              <span className="subitem-branch" aria-hidden="true">└</span>
              <div>
                <b>{srcLabel}</b>
                <small>
                  {pos.currency}
                  {parentSymbol && pos.symbol !== parentSymbol ? ` · 原始代码 ${pos.symbol}` : ''}
                  {pos.market ? ` · ${pos.market}` : ''}
                  {pos.market_symbol && pos.market_symbol !== pos.symbol ? ` (${pos.market_symbol})` : ''}
                </small>
                {renderEvidenceSummary(pos)}
              </div>
            </div>
          ) : (
            (() => {
              const disp = resolveAssetDisplay(pos.symbol, pos.instrument_key, profilesByKey)
              return (
            <div className="asset-ident">
              <span className="asset-symbol">{pos.symbol.slice(0, 1)}</span>
              <div className="asset-ident-body">
                <div className="asset-title-line">
                  <b>{disp.symbol}</b>
                  {disp.officialName && disp.officialName !== disp.symbol && (
                    <span className="official-name">{disp.officialName}</span>
                  )}
                </div>
                <small>
                  {srcLabel} · {pos.currency}
                </small>
                <small>
                  {ASSET_TYPE_LABELS[pos.asset_type] ?? pos.asset_type}
                  {pos.market ? ` · ${pos.market}` : ''}
                  {pos.market_symbol && pos.market_symbol !== pos.symbol
                    ? ` (${pos.market_symbol})`
                    : ''}
                </small>
                {renderEvidenceSummary(pos)}
              </div>
            </div>
              )
            })()
          )}
        </td>
        <td>{renderSourceChoiceControl(pos, matchedManual)}</td>
        <td>
          <b>
            {pos.value != null
              ? `${formatFlexibleNumber(pos.value, 4)} ${pos.currency}`
              : '—'}
          </b>
          {!nested && (() => {
            const wb = formatWeightBadge(pos.value, pos.currency)
            return wb ? <small className="weight-inline-meta">{wb}</small> : null
          })()}
          <small>估值时间 {formatDateTime(pos.as_of)}</small>
        </td>
        <td className={pnlClass(pos.profit)}>
          {pos.profit != null ? formatSigned(pos.profit, 2) : '—'}
          {pos.return != null && <small>{formatPct(pos.return)}</small>}
          <small className="profit-kind-label">
            {PROFIT_KIND_LABELS[pos.profit_kind] ?? pos.profit_kind}
          </small>
        </td>
        <td>
          <div>
            总成本：{formatFlexibleNumber(pos.cost, 4)}
            {pos.cost != null && pos.cost_is_estimated && <span className="est-tag">推算</span>}
            {pos.cost_conflict && <span className="pill warn compact-pill">冲突</span>}
          </div>
          {pos.cost_conflict && pos.entered_cost != null && (
            <small className="conflict-tag">原填总成本：{formatFlexibleNumber(pos.entered_cost, 4)}</small>
          )}
          {pos.avg_cost != null && (
            <small>
              均价：{formatFlexibleNumber(pos.avg_cost, 4)}
              {pos.avg_cost_is_estimated ? '（估算）' : ''}
            </small>
          )}
          <small>
            数量：{pos.quantity != null ? `${pos.quantity_is_estimated ? '约 ' : ''}${formatFlexibleNumber(pos.quantity, 8)}` : '—'}
            {pos.quantity != null && pos.quantity_is_estimated && <span className="est-tag">行情估算</span>}
          </small>
        </td>
        <td>
          <div className="link-actions compact">
            {canOpenInAppChart(pos) && pos.instrument_key && (
              <button
                type="button"
                className="text-button"
                onClick={() => setChartAsset({ key: pos.instrument_key!, name: pos.symbol })}
              >
                站内行情
              </button>
            )}
            {showExternalLinks && (
              <HoldingLinkControl
                accountId={pos.account_id}
                symbol={pos.symbol}
                meta={{
                  symbol: pos.symbol,
                  asset_type: pos.asset_type,
                  market: pos.market,
                  market_symbol: pos.market_symbol,
                  market_url: pos.market_url,
                  platform: pos.platform,
                  currency: pos.currency,
                }}
                onUpdated={onReload}
              />
            )}
            {!canOpenInAppChart(pos) && !showExternalLinks && <span className="muted">—</span>}
          </div>
        </td>
        <td>{renderRowActions(pos, matchedManual)}</td>
      </tr>
    )
  }

  return (
    <>
      {groups.length > 0 && onChangeDisplayCurrency && onRefreshFx && (
        <TotalAssetsCard
          groups={groups}
          fxRates={fxRates}
          displayCurrency={displayCurrency}
          onChangeCurrency={onChangeDisplayCurrency}
          onRefreshFx={onRefreshFx}
          refreshingFx={refreshingFx}
        />
      )}
      {groups.length > 0 && (
        <PortfolioLiveChartCard
          displayCurrency={displayCurrency}
          profilesByKey={profilesByKey}
          onOpenCalendar={() => {
            window.location.hash = '#calendar'
          }}
        />
      )}
      <section className="card cash-panel">
        <div className="section-heading">
          <h2>现金余额</h2>
          {!cashEdit && <button className="secondary" onClick={() => editCash(groups[0]?.currency ?? 'CNY')}>＋ 添加现金</button>}
        </div>
        {cashEdit ? <form onSubmit={e => {e.preventDefault();void saveCash(false)}}>
          <p>填写该币种的现金总余额，包含账本中的现金。保存后优先使用手填值，直至恢复账本余额。不会改动交易记录。</p>
          <div className="action-group">
            <label>现金币种<select disabled={savingCash} value={cashEdit.currency} onChange={e=>editCash(e.target.value)}>
              {[...new Set([...currencyChoices,...groups.map(g=>g.currency)])].map(c=><option key={c}>{c}</option>)}
            </select></label>
            <label>现金总余额<input required disabled={savingCash} inputMode="decimal" placeholder="0.00" pattern="[0-9]{1,18}([.][0-9]{1,12})?" value={cashEdit.amount} onChange={e=>setCashEdit({...cashEdit,amount:e.target.value})}/></label>
            <button className="primary" disabled={savingCash}>保存现金</button>
            {cashEdit.expected !== null && <button type="button" className="secondary" disabled={savingCash} onClick={()=>void saveCash(true)}>恢复账本余额</button>}
            <button type="button" disabled={savingCash} onClick={()=>setCashEdit(null)}>取消</button>
          </div>
          <small>账本现金 {formatFlexibleNumber(groups.find(g=>g.currency===cashEdit.currency)?.ledger_cash ?? '0', 4)} {cashEdit.currency}</small>
          {cashError && <p role="alert" className="error">{cashError}</p>}
        </form> : <span className="muted">现金已计入仓位与仓位占比；上方总资产支持按参考汇率折算汇总，下方保留各原币种组合总值。</span>}
      </section>
      {groups.length > 0 && (
        <div className="currency-grid holdings-summary-grid">
          {groups.map((g) => {
            const assetCount = g.asset_count ?? g.count
            return (
              <section className="card currency-card compact-currency-card" key={g.currency}>
                <div className="section-heading">
                  <div>
                    <span className="eyebrow">PERSONAL PORTFOLIO · {g.currency}</span>
                    <h2>{g.currency} 组合总值</h2>
                  </div>
                  <span className="pill green">
                    {assetCount} 项资产{g.count > assetCount ? ` · ${g.count} 条来源` : ''}
                  </span>
                </div>
                <strong className="currency-value">
                  {formatFlexibleNumber(g.total_value, 4)} <small>{g.currency}</small>
                </strong>
                <p className="muted">
                  持仓市值 {formatFlexibleNumber(g.market_value, 4)} · {g.manual_cash != null ? '手填现金' : '账本现金'}{' '}
                  {formatFlexibleNumber(g.cash, 4)} ·{' '}
                  {g.complete ? '估值完整' : '含缺价项（未补齐估值）'}
                  {!cashEdit && <button className="text-button" onClick={()=>editCash(g.currency)}>调整 {g.currency} 现金</button>}
                </p>
              </section>
            )
          })}
        </div>
      )}

      {conflictPositions.length > 0 && (
        <div className="conflict-banner" role="alert">
          <div>
            <strong>
              有 {conflictPositions.length} 项持仓同时存在账单与手填记录，请显式确认采用口径
            </strong>
            <p>
              组合汇总已按当前生效来源只计一次；可在下方对应标的（或展开来源明细）中选择「采用手填」或「采用账单」。若对重叠项执行「清仓手填」或「删除手填」，组合会自动改为展示同来源账单持仓；如需单独移出账单，可点「移除账单」。
            </p>
          </div>
          <span className="pill warn">待确认 {conflictPositions.length} 项</span>
        </div>
      )}

      {costConflictPositions.length > 0 && (
        <div className="conflict-banner" role="alert">
          <div>
            <strong>
              有 {costConflictPositions.length} 笔手填持仓的原填总成本与持仓盈亏矛盾，已优先按持仓盈亏核算并保留原值
            </strong>
            <p>
              疑似将单位成本误填为总成本，或总成本与「市值 − 持仓盈亏」不一致。展开明细或点击对应标的的「编辑」可查看原值并一键换算修正。
            </p>
          </div>
          <span className="pill warn">成本冲突 {costConflictPositions.length} 笔</span>
        </div>
      )}

      <section className="card">
        <div className="section-heading wrap-heading">
          <div>
            <span className="eyebrow">MY PORTFOLIO · GROUPED BY ACTUAL ASSET</span>
            <h2>
              {viewMode === 'asset' ? '我的组合（按实际资产汇总）' : '我的组合（全部来源明细）'}
            </h2>
          </div>
          <div className="action-group">
            {onOpenInsights && (
              <button
                type="button"
                className="secondary"
                onClick={() => onOpenInsights()}
              >
                组合透视 →
              </button>
            )}
            <button
              type="button"
              className="secondary"
              disabled={verifyingQuotes}
              title={
                verifiableManualPositions.length > 0
                  ? `主动联网获取 ${verifiableManualPositions.length} 项股票/ETF 的参考行情（休市用最近交易日收盘参考）`
                  : '主动核验已标注市场与品种的股票/ETF 手填持仓参考行情'
              }
              onClick={() => void handleVerifyManualQuotes()}
            >
              {verifyingQuotes ? '正在核验行情…' : '核验股票/ETF行情'}
            </button>
            <button
              type="button"
              className="secondary"
              onClick={() => {
                setTradeImportTarget(null)
                setTradeImportOpen(true)
              }}
              title="支持 CSV / TSV / TXT / Excel (.xlsx/.xls) / JSON / PDF 多格式批量导入加减仓交易记录"
            >
              导入交易记录
            </button>
            <button
              type="button"
              className="secondary"
              onClick={() => {
                setDcaInitialTab('pending')
                setDcaOpen(true)
              }}
            >
              定投计划{dcaPendingCount > 0 ? ` (${dcaPendingCount}待确认)` : ''}
            </button>
            <button
              type="button"
              className="secondary"
              onClick={() => {
                setDcaInitialTab('in_transit')
                setDcaOpen(true)
              }}
              title="查看并确认全部在途申购与赎回待到账记录（含全量赎回后无持仓的标的）"
            >
              在途到账{inTransitCount > 0 ? ` (${inTransitCount})` : ''}
            </button>
            <button
              type="button"
              className="secondary"
              onClick={toggleExternalLinks}
              title="可逆开关：默认隐藏外部行情跳转与绑定入口，保留所有已绑定链接数据，随时可恢复显示"
            >
              {showExternalLinks ? '隐藏外链入口' : '显示外链入口'}
            </button>
            <div className="choice-segmented view-toggle" role="group" aria-label="组合视图切换">
              <button
                type="button"
                className={viewMode === 'asset' ? 'choice-active' : ''}
                onClick={() => setViewMode('asset')}
              >
                按资产汇总
              </button>
              <button
                type="button"
                className={viewMode === 'source' ? 'choice-active' : ''}
                onClick={() => setViewMode('source')}
              >
                按来源明细 ({positions.length})
              </button>
            </div>
            {unnamed.length > 0 && (
              <button type="button" className="secondary" disabled={naming} onClick={identifyHoldings}
                title="先查本地，未命中时联网查询公开代码。只保存唯一匹配，不覆盖已有档案。">
                {naming ? '识别中…' : '识别并补齐名称（' + unnamed.length + '）'}
              </button>
            )}
            <button
              type="button"
              className="secondary"
              onClick={() => setBatchOpen(true)}
            >
              Excel 多行粘贴 / 批量更新
            </button>
            <button
              type="button"
              className="primary"
              onClick={() => openAddModal()}
            >
              ＋ 新增手动仓位
            </button>
          </div>
        </div>

        <p className="muted portfolio-hint">
          {unnamed.length > 0 && "补齐名称时优先查本地，缺失时联网查询公开代码，仅保存唯一匹配。"}已确认同一标的跨来源自动合并；不同币种、不同市场、不同基金份额及股票/代币不自动合并。可展开明细编辑、核对证据与历史快照。
        </p>

        {assets.length > 0 || cashGroups.length > 0 ? (
          viewMode === 'asset' ? (
            <div className="table-scroll">
              <table className="position-grid">
                <thead>
                  <tr>
                    <th>资产</th>
                    <th>口径</th>
                    <th>当前市值 / 估值时间</th>
                    <th>收益 / 收益率</th>
                    <th>成本 / 数量</th>
                    <th>行情链接</th>
                    <th>操作</th>
                  </tr>
                </thead>
                <tbody>
                  {assets.map((asset) => {
                    const singleRow = asset.row_count === 1 ? asset.rows[0] : null
                    const singleManual =
                      singleRow && singleRow.manual_id
                        ? manualItems.find((m) => m.id === singleRow.manual_id)
                        : undefined
                    const expanded = isAssetExpanded(asset)
                    const aggregateLink =
                      asset.row_count > 1
                        ? resolveMarketLink({
                            symbol: asset.symbol,
                            asset_type: asset.asset_type,
                            market: asset.market,
                            market_symbol: asset.market_symbol,
                            market_url: asset.market_url,
                            platform: null,
                            currency: asset.currency,
                          })
                        : null

                    return (
                      <Fragment key={asset.key}>
                        <tr
                          ref={(el) => {
                            assetRowRefs.current[asset.key] = el
                          }}
                          className={`${asset.needs_choice ? 'row-conflict' : ''} ${
                            asset.row_count > 1 ? 'row-aggregated' : ''
                          } ${focusAssetKey === asset.key ? 'row-focused' : ''}`.trim()}
                          onClick={focusAssetKey === asset.key ? () => onClearFocus?.() : undefined}
                        >
                          <td>
                            <div className="asset-cell">
                              <button
                                type="button"
                                className="expand-btn"
                                aria-expanded={expanded}
                                aria-label={`${expanded ? '收起' : '展开'} ${asset.symbol} 来源与证据明细`}
                                onClick={() => toggleAssetExpanded(asset)}
                              >
                                {expanded ? '▾' : '▸'}
                              </button>
                              <span className="asset-symbol">{asset.symbol.slice(0, 1)}</span>
                                <div>
                                  <div className="asset-title-line">
                                    {(() => {
                                      const disp = resolveAssetDisplay(asset.symbol, asset.key, profilesByKey)
                                      return (
                                        <>
                                          <b>{disp.symbol}</b>
                                          {disp.officialName && disp.officialName !== disp.symbol && (
                                            <span className="official-name">{disp.officialName}</span>
                                          )}
                                        </>
                                      )
                                    })()}
                                    <span className="currency-tag">{asset.currency}</span>
                                    {asset.row_count > 1 && (
                                      <span className="pill green">{asset.row_count} 项明细已合并</span>
                                    )}
                                    {asset.has_cost_conflict && (
                                      <span className="pill warn">成本冲突</span>
                                    )}
                                    {asset.has_quote_reconciliation_issue && (
                                      <span className="pill warn">行情偏差较大</span>
                                    )}
                                  </div>
                                  <small>
                                    {ASSET_TYPE_LABELS[asset.asset_type] ?? asset.asset_type}
                                    {asset.market ? ` · ${asset.market}` : ''}
                                    {asset.market_symbol && asset.market_symbol !== asset.symbol
                                      ? ` (${asset.market_symbol})`
                                      : ''}
                                    {!asset.confirmed ? ' · 未确认标的（独立展示）' : ''}
                                  </small>
                                  {profilesByKey?.[asset.key]?.tags && profilesByKey[asset.key].tags.length > 0 && (
                                    <div className="inline-tag-strip">
                                      {profilesByKey[asset.key].tags.map((tag) => (
                                        <span className="pill" key={tag}>
                                          #{tag}
                                        </span>
                                      ))}
                                    </div>
                                  )}
                                </div>
                            </div>
                          </td>
                          <td>
                            {singleRow ? (
                              renderSourceChoiceControl(singleRow, singleManual)
                            ) : (
                              <div className="source-cell">
                                <span
                                  className={`pill ${
                                    asset.needs_choice
                                      ? 'warn'
                                      : asset.has_manual && !asset.has_ledger
                                        ? 'green'
                                        : ''
                                  }`}
                                >
                                  {asset.needs_choice
                                    ? `含 ${asset.needs_choice_count} 项待确认`
                                    : asset.has_manual && asset.has_ledger
                                      ? '账单 + 手填'
                                      : asset.has_manual
                                        ? '手填汇总'
                                        : '账单汇总'}
                                </span>
                                {asset.needs_choice && (
                                  <button
                                    type="button"
                                    className="text-button"
                                    onClick={() => toggleAssetExpanded(asset)}
                                  >
                                    {expanded ? '收起确认项' : '展开确认来源'}
                                  </button>
                                )}
                              </div>
                            )}
                          </td>
                          <td>
                            <b>
                              {asset.value != null
                                ? `${formatFlexibleNumber(asset.value, 4)} ${asset.currency}`
                                : '—'}
                            </b>
                            {(() => {
                              const wb = formatWeightBadge(asset.known_value ?? asset.value, asset.currency)
                              return wb ? <small className="weight-inline-meta">{wb}</small> : null
                            })()}
                            {!asset.value_complete && (
                              <small className="conflict-tag">
                                {asset.known_value != null
                                  ? `已定价 ${formatFlexibleNumber(asset.known_value, 4)}（含缺价行）`
                                  : '含缺价行'}
                              </small>
                            )}
                            <small>
                              {asset.mixed_as_of ? '最新估值' : '估值时间'} {formatDateTime(asset.as_of)}
                              {asset.mixed_as_of ? ' · 含多时点' : ''}
                            </small>
                          </td>
                          <td className={pnlClass(asset.profit)}>
                            {asset.profit != null ? formatSigned(asset.profit, 2) : '—'}
                            {asset.return != null && <small>{formatPct(asset.return)}</small>}
                            <small className="profit-kind-label">
                              {asset.profit == null && asset.row_count > 1 && asset.profit_kind === 'unspecified'
                                ? '口径未统一，未合并'
                                : AGGREGATED_PROFIT_KIND_LABELS[asset.profit_kind] ?? asset.profit_kind}
                            </small>
                          </td>
                          <td>
                            <div>
                              总成本：{formatFlexibleNumber(asset.cost, 4)}
                              {asset.cost != null && asset.cost_is_estimated && <span className="est-tag">推算</span>}
                            </div>
                            {asset.avg_cost != null && (
                              <small>
                                均价：{formatFlexibleNumber(asset.avg_cost, 4)}
                                {asset.avg_cost_is_estimated ? '（估算）' : ''}
                              </small>
                            )}
                            <small>
                              数量：{asset.quantity != null ? `${asset.quantity_is_estimated ? '约 ' : ''}${formatFlexibleNumber(asset.quantity, 8)}` : '—'}
                              {asset.quantity != null && asset.quantity_is_estimated && <span className="est-tag">行情估算</span>}
                            </small>
                          </td>
                          <td>
                            <div className="link-actions compact">
                              {canOpenInAppChart(asset) && (
                                <button
                                  type="button"
                                  className="text-button"
                                  onClick={() => setChartAsset({ key: asset.key, name: asset.symbol })}
                                >
                                  站内行情
                                </button>
                              )}
                              {showExternalLinks && (singleRow ? (
                                <HoldingLinkControl
                                  accountId={singleRow.account_id}
                                  symbol={singleRow.symbol}
                                  meta={{
                                    symbol: singleRow.symbol,
                                    asset_type: singleRow.asset_type,
                                    market: singleRow.market,
                                    market_symbol: singleRow.market_symbol,
                                    market_url: singleRow.market_url,
                                    platform: singleRow.platform,
                                    currency: singleRow.currency,
                                  }}
                                  onUpdated={onReload}
                                />
                              ) : (
                                <>
                                  {aggregateLink?.url && (
                                    <a
                                      className="text-button market-link"
                                      href={aggregateLink.url}
                                      target="_blank"
                                      rel="noopener noreferrer"
                                      title={`${aggregateLink.label ?? '行情链接'}：${aggregateLink.url}`}
                                    >
                                      查看行情 ↗
                                    </a>
                                  )}
                                  <small className="muted">展开可按来源绑定</small>
                                </>
                              ))}
                              {!canOpenInAppChart(asset) && !showExternalLinks && <span className="muted">—</span>}
                            </div>
                          </td>
                          <td>
                            {asset.row_count > 1 ? (
                              <div className="row-actions">
                                <button
                                  type="button"
                                  className="secondary compact-btn"
                                  onClick={() => toggleAssetExpanded(asset)}
                                >
                                  {expanded ? '收起明细' : `明细 (${asset.row_count})`}
                                </button>
                                <button
                                  type="button"
                                  className="text-button"
                                  onClick={() =>
                                    setProfileDrawerTarget({
                                      profile: profilesByKey?.[asset.key] ?? null,
                                      asset,
                                    })
                                  }
                                >
                                  {profilesByKey?.[asset.key] ? '档案' : '命名'}
                                </button>
                              </div>
                            ) : singleRow ? (
                              <div className="row-actions">
                                {renderRowActions(singleRow, singleManual)}
                                <button
                                  type="button"
                                  className="text-button"
                                  onClick={() =>
                                    setActionTarget({
                                      accountId: singleRow.account_id,
                                      assetKey: asset.key,
                                      symbol: singleRow.symbol,
                                      displayName: profilesByKey?.[asset.key]?.display_name || singleRow.symbol,
                                      currency: singleRow.currency,
                                      assetType: singleRow.asset_type,
                                      market: singleRow.market,
                                      marketSymbol: singleRow.market_symbol,
                                      currentQuantity: singleRow.quantity,
                                      currentCost: singleRow.cost,
                                    })
                                  }
                                >
                                  加/减仓
                                </button>
                                <button
                                  type="button"
                                  className="text-button"
                                  onClick={() =>
                                    setProfileDrawerTarget({
                                      profile: profilesByKey?.[asset.key] ?? null,
                                      asset,
                                    })
                                  }
                                >
                                  {profilesByKey?.[asset.key] ? '档案' : '命名'}
                                </button>
                                <button
                                  type="button"
                                  className="text-button"
                                  onClick={() => toggleAssetExpanded(asset)}
                                >
                                  {expanded ? '收起明细' : '明细'}
                                </button>
                              </div>
                            ) : null}
                          </td>
                        </tr>
                        {expanded &&
                          asset.rows.map((subRow) =>
                            renderUnderlyingRow(subRow, true, asset.symbol),
                          )}
                      </Fragment>
                    )
                  })}
                  {cashGroups.map((g) => renderCashPositionRow(g))}
                </tbody>
              </table>
            </div>
          ) : (
            <div className="table-scroll">
              <table className="position-grid">
                <thead>
                  <tr>
                    <th>资产 / 来源</th>
                    <th>来源与口径选择</th>
                    <th>当前市值 / 估值时间</th>
                    <th>收益 / 收益率</th>
                    <th>成本 / 数量</th>
                    <th>行情链接</th>
                    <th>操作</th>
                  </tr>
                </thead>
                <tbody>
                  {positions.map((pos) => renderUnderlyingRow(pos, false))}
                  {cashGroups.map((g) => renderCashPositionRow(g))}
                </tbody>
              </table>
            </div>
          )
        ) : (
          <div className="empty">
            <h3>
              {archivedItems.length > 0 || excludedLedgerItems.length > 0
                ? '当前组合暂无生效持仓'
                : '组合尚未录入持仓'}
            </h3>
            <p>
              {archivedItems.length > 0 || excludedLedgerItems.length > 0
                ? '可在下方「已清仓手动仓位」或「已移除的账单持仓」中恢复，也可点击上方新增手动仓位或上传账单。'
                : '可直接点击上方「新增手动仓位」或「Excel 多行粘贴」（无需选择券商或创建账户），也可前往导入中心上传平台账单。'}
            </p>
          </div>
        )}
      </section>

      {archivedItems.length > 0 && (
        <section className="card">
          <div className="section-heading">
            <div>
              <span className="eyebrow">CLEARED MANUAL HOLDINGS</span>
              <h2>
                已清仓手动仓位 <span className="count">{archivedItems.length}</span>
              </h2>
            </div>
            <button
              type="button"
              className="secondary"
              onClick={() => setShowArchived((v) => !v)}
            >
              {showArchived ? '收起已清仓' : `展开查看 (${archivedItems.length})`}
            </button>
          </div>
          {showArchived && (
            <div className="table-scroll">
              <table>
                <thead>
                  <tr>
                    <th>资产 / 来源</th>
                    <th>最后市值</th>
                    <th>收益 / 口径</th>
                    <th>估值时间 / 备注</th>
                    <th>操作</th>
                  </tr>
                </thead>
                <tbody>
                  {archivedItems.map((item) => {
                    const restoreBusy = actionBusyKey === `restore:${item.id}`
                    return (
                      <tr key={item.id} className="row-archived">
                        <td>
                          <b>{item.symbol}</b>
                          <small>
                            {sourceDisplayLabel(item)} · {item.currency}
                          </small>
                          <small>
                            {ASSET_TYPE_LABELS[item.asset_type] ?? item.asset_type}
                            {item.market ? ` · ${item.market}` : ''}
                            {item.market_symbol && item.market_symbol !== item.symbol
                              ? ` (${item.market_symbol})`
                              : ''}
                          </small>
                        </td>
                        <td>
                          {formatFlexibleNumber(item.value, 4)} {item.currency}
                        </td>
                        <td className={pnlClass(item.profit)}>
                          {item.profit != null ? formatSigned(item.profit, 2) : '—'}
                          <small>{PROFIT_KIND_LABELS[item.profit_kind]}</small>
                        </td>
                        <td>
                          {formatDateTime(item.as_of)}
                          {item.note && <small>{item.note}</small>}
                        </td>
                        <td>
                          <div className="row-actions">
                            <button
                              type="button"
                              className="text-button"
                              onClick={() =>
                                void openHistory({
                                  accountId: item.account_id,
                                  sourceLabel: sourceDisplayLabel(item),
                                  currency: item.currency,
                                  symbol: item.symbol,
                                })
                              }
                            >
                              历史
                            </button>
                            <button
                              type="button"
                              className="secondary compact-btn"
                              disabled={restoreBusy}
                              onClick={() => {
                                const hasConflict = ledgerKeys.has(
                                  `${item.account_id}:${normalizeSymbolKey(item.symbol)}`,
                                )
                                if (hasConflict) {
                                  openEditManualModal(item)
                                } else {
                                  void mutateManualItem(
                                    item,
                                    { archived: false },
                                    `restore:${item.id}`,
                                    `已恢复手动仓位 ${item.symbol}`,
                                  )
                                }
                              }}
                            >
                              {restoreBusy ? '恢复中…' : '恢复'}
                            </button>
                            <button
                              type="button"
                              className="danger-action-btn"
                              onClick={() => openDeleteConfirm(item)}
                            >
                              删除
                            </button>
                          </div>
                        </td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </div>
          )}
        </section>
      )}

      {excludedLedgerItems.length > 0 && (
        <section className="card">
          <div className="section-heading">
            <div>
              <span className="eyebrow">REMOVED LEDGER HOLDINGS</span>
              <h2>
                已移除的账单持仓 <span className="count">{excludedLedgerItems.length}</span>
              </h2>
            </div>
            <button
              type="button"
              className="secondary"
              onClick={() => setShowExcludedLedger((v) => !v)}
            >
              {showExcludedLedger ? '收起已移除' : `展开查看 (${excludedLedgerItems.length})`}
            </button>
          </div>
          <p className="muted portfolio-hint">
            以下账单持仓仅从「我的组合」「资产总览生效汇总」与「组合透视」中排除；原始交易流水、账本现金、冻结报告与「账本复盘」均保持不变，可随时恢复。
          </p>
          {showExcludedLedger && (
            <div className="table-scroll">
              <table>
                <thead>
                  <tr>
                    <th>资产 / 来源</th>
                    <th>账单市值 / 估值时间</th>
                    <th>浮动盈亏 / 成本数量</th>
                    <th>移除时间</th>
                    <th>操作</th>
                  </tr>
                </thead>
                <tbody>
                  {excludedLedgerItems.map((item) => {
                    const busyKey = `restore-ledger:${item.account_id}:${item.symbol}`
                    const restoring = actionBusyKey === busyKey
                    return (
                      <tr key={`${item.account_id}:${item.symbol}`} className="row-archived">
                        <td>
                          <b>{item.symbol}</b>
                          <small>
                            {sourceDisplayLabel(item)} · {item.currency}
                            {item.has_manual_override ? ' · 同源存在手填仓位' : ''}
                          </small>
                        </td>
                        <td>
                          <b>
                            {item.value != null
                              ? `${formatFlexibleNumber(item.value, 4)} ${item.currency}`
                              : '缺价'}
                          </b>
                          <small>估值时间 {formatDateTime(item.as_of)}</small>
                        </td>
                        <td className={pnlClass(item.profit)}>
                          {item.profit != null ? formatSigned(item.profit, 2) : '—'}
                          <small>
                            成本 {formatFlexibleNumber(item.cost, 4)} · 数量 {formatFlexibleNumber(item.quantity, 8)}
                          </small>
                        </td>
                        <td>{formatDateTime(item.excluded_at)}</td>
                        <td>
                          <div className="row-actions">
                            <button
                              type="button"
                              className="secondary compact-btn"
                              disabled={restoring}
                              onClick={() => void restoreExcludedLedger(item)}
                            >
                              {restoring ? '恢复中…' : '恢复到组合'}
                            </button>
                          </div>
                        </td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </div>
          )}
        </section>
      )}

      {editorOpen && (
        <div className="modal-backdrop">
          <section
            className="modal modal-md"
            role="dialog"
            aria-modal="true"
            aria-label={editorTitle}
          >
            <div className="modal-header">
              <div>
                <span className="eyebrow">MANUAL HOLDING</span>
                <h2>{editorTitle}</h2>
              </div>
              <button
                type="button"
                className="close"
                aria-label="关闭手动仓位表单"
                disabled={editorBusy}
                onClick={() => setEditorOpen(false)}
              >
                ×
              </button>
            </div>
            <div className="modal-body">
              {pendingBindAfterSave && (
                <div className="conflict-banner compact-conflict" role="alert">
                  <div>
                    <strong>持仓 {pendingBindAfterSave.symbol} 已保存，但研究档案绑定失败</strong>
                    <p>
                      {bindError || '档案绑定暂未完成。'}点击下方「重试绑定档案」仅重试档案绑定，绝不会重复提交持仓。
                    </p>
                    <div className="action-group" style={{ marginTop: 8 }}>
                      <button
                        type="button"
                        className="primary compact-btn"
                        disabled={bindBusy}
                        onClick={() => void handleRetryProfileBind()}
                      >
                        {bindBusy ? '重试绑定中…' : '重试绑定档案'}
                      </button>
                      <button
                        type="button"
                        className="secondary compact-btn"
                        disabled={bindBusy}
                        onClick={() => {
                          setPendingBindAfterSave(null)
                          setEditorOpen(false)
                          onNotice(`手动仓位 ${pendingBindAfterSave.symbol} 已保存（档案可稍后在「消息观察」补充）。`)
                        }}
                      >
                        暂不绑定并关闭
                      </button>
                    </div>
                  </div>
                </div>
              )}

              {editorError && (
                <div className="error modal-error" role="alert">
                  <strong>{editorError}</strong>
                  {editorIssues.length > 0 && (
                    <ul className="issue-list">
                      {editorIssues.map((it, idx) => (
                        <li key={`${it.field}-${idx}`}>
                          {it.row != null ? `第 ${it.row} 行 · ` : ''}
                          {it.field ? `${fieldLabel(it.field)}：` : ''}
                          {it.message}
                        </li>
                      ))}
                    </ul>
                  )}
                </div>
              )}

              {editorPreviewMsg && (
                <div className="preview-result" role="status">
                  <b>{editorPreviewMsg}</b>
                </div>
              )}

              {matchedExistingInEditor && (
                <div className="info-note">
                  {matchedExistingInEditor.archived
                    ? `检测到同来源同标的的已清仓仓位，保存后将直接恢复并更新。`
                    : `保存后将更新同来源同标的的当前手填仓位，并保留历史记录。`}
                </div>
              )}

              {editorHasLedgerConflict && (
                <div className="conflict-banner compact-conflict">
                  <div>
                    <strong>检测到账单中已存在同来源同标的持仓</strong>
                    <p>必须显式选择采用「使用手填」或「使用账单」后才可保存。</p>
                  </div>
                </div>
              )}

              <form
                id="single-manual-holding-form"
                className="settings-form manual-form-grid"
                onSubmit={(e) => {
                  e.preventDefault()
                  void handleEditorSave()
                }}
              >
                <label>
                  <span className="label-row">
                    <span>来源账户（可选）</span>
                    <button
                      type="button"
                      className="text-button"
                      onClick={() => setShowNewAccount((v) => !v)}
                    >
                      {showNewAccount ? '收起添加' : '＋ 添加来源账户'}
                    </button>
                  </span>
                  <select
                    className={editorHasFieldError('account_id') ? 'field-error' : ''}
                    value={draft.account_id}
                    onChange={(e) => updateDraft({ account_id: e.target.value })}
                  >
                    <option value="">未指定来源（不绑定券商/平台）</option>
                    {accounts.map((a) => (
                      <option key={a.id} value={a.id}>
                        {a.name} · {platformLabel(a.platform)} · {a.currency}
                      </option>
                    ))}
                  </select>
                </label>

                <label>
                  计价币种 *{selectedEditorAccount ? '（跟随所选来源）' : '（原币种独立汇总）'}
                  <select
                    className={editorHasFieldError('currency') ? 'field-error' : ''}
                    value={selectedEditorAccount ? selectedEditorAccount.currency : draft.currency}
                    disabled={Boolean(selectedEditorAccount)}
                    onChange={(e) => updateDraft({ currency: e.target.value })}
                    required
                  >
                    {currencyChoices.map((c) => (
                      <option key={c} value={c}>
                        {c}
                      </option>
                    ))}
                  </select>
                </label>

                {showNewAccount && (
                  <div className="inline-account-box span-2">
                    <strong>添加来源账户（可选）</strong>
                    <div className="inline-account-grid">
                      <label>
                        账户名称
                        <input
                          placeholder="例如：支付宝基金"
                          value={newAccName}
                          onChange={(e) => setNewAccName(e.target.value)}
                        />
                      </label>
                      <label>
                        平台
                        <select
                          value={newAccPlatform}
                          onChange={(e) => {
                            const p = e.target.value
                            setNewAccPlatform(p)
                            if (p === 'Alipay') setNewAccCurrency('CNY')
                            else if (p === 'OKX') setNewAccCurrency('USDT')
                            else if (p === 'moomoo') setNewAccCurrency('USD')
                          }}
                        >
                          <option value="Alipay">支付宝 (Alipay)</option>
                          <option value="moomoo">moomoo</option>
                          <option value="OKX">OKX</option>
                          <option value="Other">其他 (Other)</option>
                        </select>
                      </label>
                      <label>
                        币种
                        <select
                          value={newAccCurrency}
                          onChange={(e) => setNewAccCurrency(e.target.value)}
                        >
                          {COMMON_CURRENCIES.map((c) => (
                            <option key={c} value={c}>
                              {c}
                            </option>
                          ))}
                        </select>
                      </label>
                      <button
                        type="button"
                        className="primary"
                        disabled={creatingAcc}
                        onClick={() => void handleCreateAccountInEditor()}
                      >
                        {creatingAcc ? '创建中…' : '创建并选中'}
                      </button>
                    </div>
                  </div>
                )}

                <label>
                  标的代码 *（保留基金前导零，如 000001）
                  <input
                    type="text"
                    className={editorHasFieldError('symbol') ? 'field-error' : ''}
                    placeholder="如 000001 / AAPL / SOL"
                    value={draft.symbol}
                    disabled={Boolean(pendingBindAfterSave)}
                    onChange={(e) => updateDraft({ symbol: e.target.value })}
                    required
                  />
                </label>

                <InstrumentPicker
                  key={draft.uid}
                  symbol={draft.symbol}
                  currency={selectedEditorAccount ? selectedEditorAccount.currency : draft.currency}
                  assetType={draft.asset_type}
                  market={draft.market}
                  marketSymbol={draft.market_symbol}
                  accountId={draft.account_id}
                  identityChangeSeq={pickerIdentitySeq}
                  profileDraft={profileDraft}
                  onChangeProfileDraft={(next) => {
                    profileDraftPreloadedRef.current = false
                    setProfileDraft(next)
                  }}
                  onApplyCandidate={handleApplyPickerCandidate}
                  disabled={editorBusy || Boolean(pendingBindAfterSave)}
                />

                {mergeImpactPreview && (
                  <div className="conflict-banner compact-conflict span-2" role="region" aria-label="合并影响预览">
                    <div>
                      <strong>更改品种、市场或行情代码将改变聚合键（请预览影响后确认）</strong>
                      <p>
                        原聚合键：<code className="mono">{mergeImpactPreview.oldKey}</code> → 新聚合键：
                        <code className="mono">{mergeImpactPreview.newKey}</code>。
                        {mergeImpactPreview.willMergeWithExisting
                          ? ` 保存后将与当前已有的 ${mergeImpactPreview.existingMergeRowCount} 笔持仓合并为同一资产。`
                          : ' 保存后将作为独立聚合键展示。'}
                        {mergeImpactPreview.oldProfileName
                          ? ` 原已绑定的研究档案「${mergeImpactPreview.oldProfileName}」会保留并标为“当前无匹配”，可在「消息观察」预览后换绑至新键。`
                          : ''}
                      </p>
                      <label className="merge-confirm-check">
                        <input
                          type="checkbox"
                          checked={mergeImpactConfirmed}
                          onChange={(e) => setMergeImpactConfirmed(e.target.checked)}
                        />
                        <span>我已核对上述合并/换键影响，确认保存持仓变更</span>
                      </label>
                    </div>
                  </div>
                )}

                <label>
                  当前市值 *（十进制金额）
                  <input
                    type="text"
                    inputMode="decimal"
                    className={editorHasFieldError('value') ? 'field-error' : ''}
                    placeholder="例如 12500.50"
                    value={draft.value}
                    onChange={(e) => updateDraft({ value: e.target.value })}
                    required
                  />
                </label>

                <label>
                  估值时间 *（本机时区，默认当前）
                  <input
                    type="datetime-local"
                    className={editorHasFieldError('as_of') ? 'field-error' : ''}
                    value={draft.as_of_local}
                    onChange={(e) => updateDraft({ as_of_local: e.target.value })}
                    required
                  />
                </label>

                <label>
                  资产类型（确认类型与市场后支持跨来源合并）
                  <select
                    value={draft.asset_type}
                    onChange={(e) => updateDraft({ asset_type: e.target.value as AssetType })}
                  >
                    {(['other', 'stock', 'etf', 'fund', 'crypto'] as AssetType[]).map((t) => (
                      <option key={t} value={t}>
                        {ASSET_TYPE_LABELS[t]}
                      </option>
                    ))}
                  </select>
                </label>

                <label>
                  收益（可空，0 与空值含义不同）
                  <input
                    type="text"
                    inputMode="decimal"
                    className={editorHasFieldError('profit') ? 'field-error' : ''}
                    placeholder="可留空，如 +320.50 或 -120"
                    value={draft.profit}
                    onChange={(e) => updateDraft({ profit: e.target.value })}
                  />
                </label>

                <label>
                  收益口径
                  <select
                    className={editorHasFieldError('profit_kind') ? 'field-error' : ''}
                    value={draft.profit_kind}
                    onChange={(e) => updateDraft({ profit_kind: e.target.value as ProfitKind })}
                  >
                    {(Object.keys(PROFIT_KIND_LABELS) as ProfitKind[]).map((k) => (
                      <option key={k} value={k}>
                        {PROFIT_KIND_LABELS[k]}
                      </option>
                    ))}
                  </select>
                </label>

                <label>
                  <span className="label-row">
                    <span>
                      {(draft.cost_mode ?? 'total') === 'unit'
                        ? '单位成本 / 均价（按数量换算总成本）'
                        : '总成本（可空；留空时若有持仓盈亏会自动反推）'}
                    </span>
                    <span className="choice-segmented mini-segmented" role="group" aria-label="成本录入方式">
                      <button
                        type="button"
                        className={(draft.cost_mode ?? 'total') === 'total' ? 'choice-active' : ''}
                        onClick={() => updateDraft({ cost_mode: 'total' })}
                      >
                        总成本
                      </button>
                      <button
                        type="button"
                        className={draft.cost_mode === 'unit' ? 'choice-active' : ''}
                        onClick={() => updateDraft({ cost_mode: 'unit' })}
                      >
                        单位成本
                      </button>
                    </span>
                  </span>
                  <input
                    type="text"
                    inputMode="decimal"
                    className={editorHasFieldError('cost') || editorCostAnalysis.conflict ? 'field-error' : ''}
                    placeholder={(draft.cost_mode ?? 'total') === 'unit' ? '每股/每份均价，如 200.00' : '总成本金额（非单价），可留空'}
                    value={draft.cost}
                    onChange={(e) => updateDraft({ cost: e.target.value })}
                  />
                </label>

                <label>
                  持有数量 / 份额（{draft.cost_mode === 'unit' ? '单位成本换算需填' : '可空；缺数量时可用参考行情估算'}）
                  <input
                    type="text"
                    inputMode="decimal"
                    className={editorHasFieldError('quantity') || editorCostAnalysis.unitCostNeedsQuantity ? 'field-error' : ''}
                    placeholder="可留空"
                    value={draft.quantity}
                    onChange={(e) => updateDraft({ quantity: e.target.value })}
                  />
                </label>

                {(editorCostAnalysis.unitCostNeedsQuantity ||
                  editorCostAnalysis.conflict ||
                  editorCostAnalysis.effectiveTotalCost ||
                  editorCostAnalysis.derivedCostFromHoldingProfit ||
                  editorCostAnalysis.impliedMarketPrice) && (
                  <div
                    className={`span-2 ${
                      editorCostAnalysis.conflict || editorCostAnalysis.unitCostNeedsQuantity
                        ? 'conflict-banner compact-conflict'
                        : 'calc-preview-box'
                    }`}
                  >
                    <div>
                      {editorCostAnalysis.unitCostNeedsQuantity && (
                        <>
                          <strong>按单位成本录入时请先填写持有数量</strong>
                          <p>系统将按「单位成本 × 数量」换算并保存为总成本。</p>
                        </>
                      )}
                      {editorCostAnalysis.conflict && (
                        <>
                          <strong>检测到总成本与持仓盈亏矛盾，保存将被阻止</strong>
                          <p>{editorCostAnalysis.conflict.message}</p>
                          <div className="action-group quick-fix-row">
                            {editorCostAnalysis.conflict.kind === 'unit_cost_suspected' &&
                              editorCostAnalysis.conflict.convertedTotalFromUnit && (
                                <button
                                  type="button"
                                  className="secondary compact-btn"
                                  onClick={() =>
                                    updateDraft({
                                      cost_mode: 'unit',
                                    })
                                  }
                                >
                                  改按单位成本换算（总成本 ≈ {formatFlexibleNumber(editorCostAnalysis.conflict.convertedTotalFromUnit, 4)}）
                                </button>
                              )}
                            {editorCostAnalysis.conflict.impliedCost && (
                              <button
                                type="button"
                                className="secondary compact-btn"
                                onClick={() =>
                                  updateDraft({
                                    cost_mode: 'total',
                                    cost: trimDecimalForInput(editorCostAnalysis.conflict?.impliedCost ?? null),
                                  })
                                }
                              >
                                采用盈亏反推总成本（{formatFlexibleNumber(editorCostAnalysis.conflict.impliedCost, 4)}）
                              </button>
                            )}
                            <button
                              type="button"
                              className="secondary compact-btn"
                              onClick={() => updateDraft({ cost_mode: 'total', cost: '' })}
                            >
                              清空总成本（仅按持仓盈亏核算）
                            </button>
                          </div>
                        </>
                      )}
                      {!editorCostAnalysis.conflict && !editorCostAnalysis.unitCostNeedsQuantity && (
                        <div className="calc-preview-line">
                          {draft.cost_mode === 'unit' && editorCostAnalysis.effectiveTotalCost && (
                            <span>换算总成本：<b>{formatFlexibleNumber(editorCostAnalysis.effectiveTotalCost, 4)}</b></span>
                          )}
                          {!draft.cost.trim() && editorCostAnalysis.derivedCostFromHoldingProfit && (
                            <span>由市值与持仓盈亏反推总成本：<b>{formatFlexibleNumber(editorCostAnalysis.derivedCostFromHoldingProfit, 4)}</b></span>
                          )}
                          {editorCostAnalysis.impliedAvgCost && (
                            <span>持仓均价：<b>{formatFlexibleNumber(editorCostAnalysis.impliedAvgCost, 4)}</b></span>
                          )}
                          {editorCostAnalysis.impliedMarketPrice && (
                            <span>隐含现价（市值÷数量）：<b>{formatFlexibleNumber(editorCostAnalysis.impliedMarketPrice, 4)}</b></span>
                          )}
                        </div>
                      )}
                    </div>
                  </div>
                )}

                <label>
                  交易市场（用于确认标的合并与默认行情链接）
                  <select
                    value={draft.market}
                    onChange={(e) => updateDraft({ market: e.target.value })}
                  >
                    {MARKET_OPTIONS.map((m) => (
                      <option key={m.value} value={m.value}>
                        {m.label}
                      </option>
                    ))}
                    {draft.market && !MARKET_OPTIONS.some((m) => m.value === draft.market) && (
                      <option value={draft.market}>{draft.market}</option>
                    )}
                  </select>
                </label>

                <label>
                  行情代码（可选，默认同标的代码）
                  <input
                    type="text"
                    placeholder="如 0700.HK / BTC-USDT"
                    value={draft.market_symbol}
                    onChange={(e) => updateDraft({ market_symbol: e.target.value })}
                  />
                </label>

                {(editorHasLedgerConflict || draft.source_choice !== null) && (
                  <label className="span-2">
                    与账单冲突时的来源选择
                    <select
                      className={
                        editorHasFieldError('source_choice') ||
                        (editorHasLedgerConflict && draft.source_choice == null)
                          ? 'field-error'
                          : ''
                      }
                      value={draft.source_choice ?? ''}
                      onChange={(e) =>
                        updateDraft({
                          source_choice: (e.target.value || null) as HoldingSource | null,
                        })
                      }
                    >
                      <option value="">待确认（存在账单冲突时需显式选择手填或账单）</option>
                      <option value="manual">使用手填（以本次手动仓位为准）</option>
                      <option value="ledger">使用账单（保留手填记录但以账单为准）</option>
                    </select>
                  </label>
                )}

                <label className="span-2">
                  备注（可选）
                  <input
                    type="text"
                    placeholder="例如：定投截图更新"
                    value={draft.note}
                    onChange={(e) => updateDraft({ note: e.target.value })}
                  />
                </label>
              </form>
            </div>
            <div className="modal-footer">
              <span className="muted">金额按十进制字符串提交；重试自动复用同一请求 ID</span>
              <div>
                <button
                  type="button"
                  className="secondary"
                  disabled={editorBusy}
                  onClick={() => setEditorOpen(false)}
                >
                  取消
                </button>
                <button
                  type="button"
                  className="secondary"
                  disabled={editorBusy || bindBusy || Boolean(pendingBindAfterSave)}
                  onClick={() => void handleEditorPreview()}
                >
                  预检（只读）
                </button>
                <button
                  type="submit"
                  form="single-manual-holding-form"
                  className="primary"
                  disabled={editorBusy || bindBusy}
                >
                  {pendingBindAfterSave
                    ? bindBusy
                      ? '重试绑定中…'
                      : '重试绑定档案'
                    : editorBusy
                      ? '保存中…'
                      : editorRetryable
                        ? '重试保存'
                        : '保存手动仓位'}
                </button>
              </div>
            </div>
          </section>
        </div>
      )}

      {batchOpen && (
        <ManualBatchModal
          accounts={accounts}
          manualItems={manualItems}
          ledgerKeys={ledgerKeys}
          profilesByKey={profilesByKey}
          onClose={() => setBatchOpen(false)}
          onAccountCreated={async () => {
            await onReload()
          }}
          onCommitted={async (msg) => {
            setBatchOpen(false)
            await onReload()
            onNotice(msg)
          }}
        />
      )}

      {profileDrawerTarget && (
        <ResearchProfileDrawer
          profile={profileDrawerTarget.profile}
          asset={profileDrawerTarget.asset}
          liveAssets={assets}
          onClose={() => setProfileDrawerTarget(null)}
          onChanged={async (msg) => {
            await onReload()
            onNotice(msg)
          }}
        />
      )}

      {historyTarget && (
        <div className="modal-backdrop" onClick={() => setHistoryTarget(null)}>
          <section
            className="modal modal-md"
            role="dialog"
            aria-modal="true"
            aria-label={`${historyTarget.symbol} 手动仓位历史`}
            onClick={(e) => e.stopPropagation()}
          >
            <div className="modal-header">
              <div>
                <span className="eyebrow">MANUAL HOLDING HISTORY</span>
                <h2>{historyTarget.symbol} 历史快照</h2>
              </div>
              <button
                type="button"
                className="close"
                aria-label="关闭历史弹窗"
                onClick={() => setHistoryTarget(null)}
              >
                ×
              </button>
            </div>
            <div className="modal-body">
              <p className="muted">
                来源：{historyTarget.sourceLabel} · {historyTarget.currency}（最新记录在前）
              </p>
              {historyError && (
                <div className="error modal-error" role="alert">
                  {historyError}
                </div>
              )}
              {historyLoading ? (
                <div className="loading">正在读取历史记录…</div>
              ) : historyItems.length > 0 ? (
                <div className="table-scroll">
                  <table>
                    <thead>
                      <tr>
                        <th>状态</th>
                        <th>估值时间 / 保存时间</th>
                        <th>当前市值</th>
                        <th>收益 / 口径</th>
                        <th>成本 / 数量</th>
                        <th>来源选择</th>
                        <th>备注</th>
                      </tr>
                    </thead>
                    <tbody>
                      {historyItems.map((item, idx) => (
                        <tr key={item.id}>
                          <td>
                            <span className={`pill ${item.archived ? 'warn' : idx === 0 ? 'green' : ''}`}>
                              {idx === 0 ? (item.archived ? '最新·已清仓' : '当前最新') : item.archived ? '已清仓' : '历史'}
                            </span>
                          </td>
                          <td>
                            <div>{formatDateTime(item.as_of)}</div>
                            <small>写入 {formatDateTime(item.created_at)}</small>
                          </td>
                          <td>
                            <b>
                              {formatFlexibleNumber(item.value, 4)} {item.currency}
                            </b>
                          </td>
                          <td className={pnlClass(item.profit)}>
                            {item.profit != null ? formatSigned(item.profit, 2) : '—'}
                            <small>{PROFIT_KIND_LABELS[item.profit_kind]}</small>
                          </td>
                          <td>
                            <div>成本：{formatFlexibleNumber(item.cost, 4)}</div>
                            <small>数量：{formatFlexibleNumber(item.quantity, 8)}</small>
                          </td>
                          <td>
                            {item.source_choice === 'manual'
                              ? '使用手填'
                              : item.source_choice === 'ledger'
                                ? '使用账单'
                                : '—'}
                          </td>
                          <td>{item.note || '—'}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              ) : (
                <div className="empty">
                  <h3>暂无历史快照</h3>
                </div>
              )}
            </div>
            <div className="modal-footer">
              <span className="muted">共 {historyItems.length} 条记录</span>
              <div>
                <button
                  type="button"
                  className="secondary"
                  onClick={() => setHistoryTarget(null)}
                >
                  关闭
                </button>
              </div>
            </div>
          </section>
        </div>
      )}

      {deleteTarget && (
        <div className="modal-backdrop" onClick={() => !deleteBusy && setDeleteTarget(null)}>
          <section
            className="modal modal-sm"
            role="dialog"
            aria-modal="true"
            aria-label={`确认删除手动仓位 ${deleteTarget.item.symbol}`}
            onClick={(e) => e.stopPropagation()}
          >
            <div className="modal-header">
              <div>
                <span className="eyebrow">PERMANENT DELETE</span>
                <h2>确认永久删除手动仓位</h2>
              </div>
              <button
                type="button"
                className="close"
                aria-label="关闭删除确认"
                disabled={deleteBusy}
                onClick={() => setDeleteTarget(null)}
              >
                ×
              </button>
            </div>
            <div className="modal-body">
              <div className="confirm-danger-box" role="alert">
                <strong>此操作将永久删除该手动仓位的全部历史记录，且无法恢复。</strong>
                <p>
                  如仅想将其移出当前组合但保留历史记录以便日后恢复，请取消并使用「清仓」。
                </p>
              </div>

              <dl className="confirm-kv">
                <div>
                  <dt>标的代码</dt>
                  <dd>
                    <b>{deleteTarget.item.symbol}</b>
                  </dd>
                </div>
                <div>
                  <dt>计价币种</dt>
                  <dd>{deleteTarget.item.currency}</dd>
                </div>
                <div>
                  <dt>来源</dt>
                  <dd>{deleteTarget.sourceLabel}</dd>
                </div>
                <div>
                  <dt>品种</dt>
                  <dd>{ASSET_TYPE_LABELS[deleteTarget.item.asset_type] ?? deleteTarget.item.asset_type}</dd>
                </div>
                {deleteTarget.item.market && (
                  <div>
                    <dt>市场</dt>
                    <dd>{deleteTarget.item.market}</dd>
                  </div>
                )}
                {deleteTarget.item.market_symbol && (
                  <div>
                    <dt>行情代码</dt>
                    <dd>{deleteTarget.item.market_symbol}</dd>
                  </div>
                )}
                <div>
                  <dt>{deleteTarget.item.archived ? '最后手填市值' : '手填市值'}</dt>
                  <dd>
                    <b>
                      {formatFlexibleNumber(deleteTarget.item.value, 4)} {deleteTarget.item.currency}
                    </b>
                  </dd>
                </div>
                <div>
                  <dt>估值时间</dt>
                  <dd>{formatDateTime(deleteTarget.item.as_of)}</dd>
                </div>
                <div>
                  <dt>当前状态</dt>
                  <dd>{deleteTarget.item.archived ? '已清仓' : '生效中'}</dd>
                </div>
              </dl>

              {deleteTarget.hasLedgerOverlap && (
                <div className="conflict-banner compact-conflict">
                  <div>
                    <strong>该来源下仍存在同标的的账单持仓</strong>
                    <p>
                      {deleteTarget.item.archived
                        ? '删除已清仓的手填记录不会修改或删除交易账本；同来源账单持仓继续保持展示。'
                        : '删除手填记录不会修改或删除交易账本；删除后组合将自动回退按账单持仓继续展示。如需一并移出组合，可另对账单持仓执行「从组合移除」。'}
                    </p>
                  </div>
                </div>
              )}

              <p className="muted">
                保护范围：仅删除当前来源与币种下的这笔手填仓位；同代码其他币种/其他来源、同批次其他标的及交易账本记录均不受影响。
              </p>

              {deleteError && (
                <div className="error modal-error" role="alert">
                  {deleteError}
                </div>
              )}
            </div>
            <div className="modal-footer">
              <span className="muted">删除后无法撤销，请核对以上信息</span>
              <div>
                <button
                  type="button"
                  className="secondary"
                  disabled={deleteBusy}
                  onClick={() => setDeleteTarget(null)}
                >
                  取消
                </button>
                <button
                  type="button"
                  className="danger-solid-btn"
                  disabled={deleteBusy}
                  onClick={() => void confirmDeleteManual()}
                >
                  {deleteBusy ? '删除中…' : '确认永久删除'}
                </button>
              </div>
            </div>
          </section>
        </div>
      )}

      {excludeLedgerTarget && (
        <div className="modal-backdrop" onClick={() => !excludeBusy && setExcludeLedgerTarget(null)}>
          <section
            className="modal modal-sm"
            role="dialog"
            aria-modal="true"
            aria-label={`确认从组合移除账单持仓 ${excludeLedgerTarget.symbol}`}
            onClick={(e) => e.stopPropagation()}
          >
            <div className="modal-header">
              <div>
                <span className="eyebrow">REMOVE FROM PORTFOLIO</span>
                <h2>确认从组合移除账单持仓</h2>
              </div>
              <button
                type="button"
                className="close"
                aria-label="关闭移除确认"
                disabled={excludeBusy}
                onClick={() => setExcludeLedgerTarget(null)}
              >
                ×
              </button>
            </div>
            <div className="modal-body">
              <dl className="confirm-kv">
                <div>
                  <dt>标的代码</dt>
                  <dd>
                    <b>{excludeLedgerTarget.symbol}</b>
                  </dd>
                </div>
                <div>
                  <dt>计价币种</dt>
                  <dd>{excludeLedgerTarget.currency}</dd>
                </div>
                <div>
                  <dt>账单来源</dt>
                  <dd>{excludeLedgerTarget.sourceLabel}</dd>
                </div>
              </dl>

              <div className="info-note">
                仅将此来源标的从「我的组合」「资产总览生效汇总」与「组合透视」中排除。原始交易流水、账本现金、冻结报告与「账本复盘」均不受影响，随时可在下方「已移除的账单持仓」中一键恢复。
              </div>

              {excludeLedgerTarget.hasManualOverlap && (
                <div className="conflict-banner compact-conflict">
                  <div>
                    <strong>同来源存在手填覆盖仓位</strong>
                    <p>
                      移除账单持仓不会删除手填记录；移除后组合将保留手填仓位并解除来源冲突。
                    </p>
                  </div>
                </div>
              )}

              {excludeError && (
                <div className="error modal-error" role="alert">
                  {excludeError}
                </div>
              )}
            </div>
            <div className="modal-footer">
              <span className="muted">移除后可随时恢复，不影响账本记录</span>
              <div>
                <button
                  type="button"
                  className="secondary"
                  disabled={excludeBusy}
                  onClick={() => setExcludeLedgerTarget(null)}
                >
                  取消
                </button>
                <button
                  type="button"
                  className="danger-solid-btn"
                  disabled={excludeBusy}
                  onClick={() => void confirmExcludeLedger()}
                >
                  {excludeBusy ? '移除中…' : '确认从组合移除'}
                </button>
              </div>
            </div>
          </section>
        </div>
      )}

      {refQuoteTarget && (
        <div className="modal-backdrop" onClick={() => !refQuoteBusy && setRefQuoteTarget(null)}>
          <section
            className="modal modal-sm"
            role="dialog"
            aria-modal="true"
            aria-label={`手动输入参考价 ${refQuoteTarget.symbol}`}
            onClick={(e) => e.stopPropagation()}
          >
            <div className="modal-header">
              <div>
                <span className="eyebrow">MANUAL REFERENCE PRICE</span>
                <h2>手动输入参考价 · {refQuoteTarget.symbol}</h2>
              </div>
              <button
                type="button"
                className="close"
                aria-label="关闭参考价弹框"
                disabled={refQuoteBusy}
                onClick={() => setRefQuoteTarget(null)}
              >
                ×
              </button>
            </div>
            <div className="modal-body">
              <dl className="confirm-kv">
                <div>
                  <dt>标的 / 币种</dt>
                  <dd>
                    <b>{refQuoteTarget.symbol}</b> · {refQuoteTarget.currency}
                  </dd>
                </div>
                <div>
                  <dt>来源</dt>
                  <dd>{refQuoteTarget.sourceLabel}</dd>
                </div>
                <div>
                  <dt>品种 / 市场</dt>
                  <dd>
                    {ASSET_TYPE_LABELS[refQuoteTarget.assetType] ?? refQuoteTarget.assetType}
                    {refQuoteTarget.market ? ` · ${refQuoteTarget.market}` : ''}
                    {refQuoteTarget.marketSymbol && refQuoteTarget.marketSymbol !== refQuoteTarget.symbol
                      ? ` (${refQuoteTarget.marketSymbol})`
                      : ''}
                  </dd>
                </div>
              </dl>

              {refQuoteTarget.existingError && (
                <div className="conflict-banner compact-conflict">
                  <div>
                    <strong>自动行情核验暂未成功</strong>
                    <p>{refQuoteTarget.existingError}。可在此手动填写最近收盘价或最新参考单价兜底。</p>
                  </div>
                </div>
              )}

              <div className="info-note">
                参考价仅用于缺数量估算（市值 ÷ 参考价）与已填数量市值对账，不会改写您的原始手填持仓或历史记录。
              </div>

              <form
                id="manual-ref-quote-form"
                className="settings-form manual-form-grid"
                onSubmit={(e) => {
                  e.preventDefault()
                  void handleSaveRefQuote()
                }}
              >
                <label className="span-2">
                  参考单价 *（{refQuoteTarget.currency}）
                  <input
                    type="text"
                    inputMode="decimal"
                    placeholder={`例如 215.50（${refQuoteTarget.currency}）`}
                    value={refPriceInput}
                    onChange={(e) => setRefPriceInput(e.target.value)}
                    required
                  />
                </label>
                <label className="span-2">
                  价格时间 *（休市期请填最近交易日收盘或当前时间）
                  <input
                    type="datetime-local"
                    value={refAsOfLocal}
                    onChange={(e) => setRefAsOfLocal(e.target.value)}
                    required
                  />
                </label>
                <label className="span-2">
                  来源说明
                  <input
                    type="text"
                    placeholder="例如：券商收盘价截图 / Yahoo 网页"
                    value={refSourceInput}
                    onChange={(e) => setRefSourceInput(e.target.value)}
                  />
                </label>
              </form>

              {refQuoteError && (
                <div className="error modal-error" role="alert">
                  {refQuoteError}
                </div>
              )}
            </div>
            <div className="modal-footer">
              <span className="muted">同标的同币种确认资产共享最新参考价</span>
              <div>
                <button
                  type="button"
                  className="secondary"
                  disabled={refQuoteBusy}
                  onClick={() => setRefQuoteTarget(null)}
                >
                  取消
                </button>
                <button
                  type="submit"
                  form="manual-ref-quote-form"
                  className="primary"
                  disabled={refQuoteBusy}
                >
                  {refQuoteBusy ? '保存中…' : '保存参考价'}
                </button>
              </div>
            </div>
          </section>
        </div>
      )}
      {chartAsset && (
        <Suspense fallback={null}>
          <LiveMarketDrawer
            assetKey={chartAsset.key}
            displayName={chartAsset.name}
            onClose={() => setChartAsset(null)}
          />
        </Suspense>
      )}
      {actionTarget && (
        <PositionActionModal
          target={actionTarget}
          onClose={() => setActionTarget(null)}
          onOpenImport={() => {
            const t = actionTarget
            setActionTarget(null)
            setTradeImportTarget(t)
            setTradeImportOpen(true)
          }}
          onSaved={async (msg) => {
            await onReload()
            refreshPendingQueues()
            onNotice(msg)
          }}
        />
      )}
      {tradeImportOpen && (
        <TradeImportModal
          target={tradeImportTarget}
          defaultCurrency={displayCurrency || 'CNY'}
          onClose={() => {
            setTradeImportOpen(false)
            setTradeImportTarget(null)
          }}
          onImported={async (msg) => {
            await onReload()
            onNotice(msg)
          }}
        />
      )}
      {dcaOpen && (
        <DcaPlanDrawer
          assets={holdingView.assets}
          initialTab={dcaInitialTab}
          onClose={() => setDcaOpen(false)}
          onChanged={async () => {
            await onReload()
            refreshPendingQueues()
          }}
          onNotice={onNotice}
          onError={onError}
        />
      )}
    </>
  )
}
