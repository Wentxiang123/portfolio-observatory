import { useEffect, useMemo, useRef, useState } from 'react'
import { api, parseApiError, type ApiIssue } from './api'
import {
  ASSET_TYPE_LABELS,
  COMMON_CURRENCIES,
  IdempotentRequestState,
  MARKET_OPTIONS,
  PROFIT_KIND_LABELS,
  analyzeManualCostDraft,
  buildManualInputFromDraft,
  fieldLabel,
  findActiveSourceFreeMatches,
  findMatchingManualItem,
  formatFlexibleNumber,
  isShortUnclassifiedDraft,
  isUnassignedAccountId,
  normalizeSymbolKey,
  parseExcelPaste,
  platformLabel,
  toDatetimeLocalValue,
  trimDecimalForInput,
  type Account,
  type AssetType,
  type BatchDraftRow,
  type HoldingSource,
  type HoldingView,
  type ManualBatchResult,
  type ManualHoldingInput,
  type ManualItem,
  type ManualPreviewResult,
  type ProfitKind,
} from './holdings'
import {
  findAuthoritativeAssetKey,
  resolveInstrumentsApi,
  upsertProfilesApi,
  type PendingProfileDraft,
  type ProfileUpsertRow,
  type ResearchProfile,
  type ResolveCandidate,
  type ResolveRowResult,
} from './researchProfiles'

type ManualBatchModalProps = {
  accounts: Account[]
  manualItems: ManualItem[]
  ledgerKeys: Set<string>
  profilesByKey?: Record<string, ResearchProfile>
  onClose: () => void
  onCommitted: (message: string) => Promise<void>
  onAccountCreated: (account: Account) => Promise<void>
}

function emptyRow(accountId: string, currency: string, asOfLocal: string): BatchDraftRow {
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
    as_of_local: asOfLocal,
    source_choice: null,
  }
}

function buildRowIdentitySignature(row: BatchDraftRow, accounts: Account[]): string {
  const matchedAcc = accounts.find((a) => a.id === row.account_id)
  const effCurrency = (matchedAcc?.currency ?? row.currency).trim().toUpperCase()
  return JSON.stringify([
    row.symbol.trim(),
    effCurrency,
    row.asset_type,
    row.market.trim().toUpperCase(),
    row.market_symbol.trim(),
    row.account_id.trim(),
  ])
}

export function ManualBatchModal({
  accounts,
  manualItems,
  ledgerKeys,
  profilesByKey,
  onClose,
  onCommitted,
  onAccountCreated,
}: ManualBatchModalProps) {
  const [defaultAccountId, setDefaultAccountId] = useState('')
  const [defaultCurrency, setDefaultCurrency] = useState('CNY')
  const [defaultAsOf, setDefaultAsOf] = useState(() => toDatetimeLocalValue())
  const [pasteText, setPasteText] = useState('')
  const [rows, setRows] = useState<BatchDraftRow[]>([])
  const [busy, setBusy] = useState(false)
  const [errorMsg, setErrorMsg] = useState('')
  const [issues, setIssues] = useState<ApiIssue[]>([])
  const [previewInfo, setPreviewInfo] = useState<{ saved: number } | null>(null)
  const [previewedItems, setPreviewedItems] = useState<ManualHoldingInput[] | null>(null)
  const [lastSubmitFailed, setLastSubmitFailed] = useState(false)

  // P0b batch instrument resolution & post-save profile binding retry state
  const [allowResolveNet, setAllowResolveNet] = useState(false)
  const [resolvingBatch, setResolvingBatch] = useState(false)
  const [resolveSummary, setResolveSummary] = useState('')
  const [resolveByUid, setResolveByUid] = useState<Record<string, ResolveRowResult>>({})
  const [selectedCandByUid, setSelectedCandByUid] = useState<Record<string, string>>({})
  const [profileDraftByUid, setProfileDraftByUid] = useState<Record<string, PendingProfileDraft>>({})
  const [pendingBindRetry, setPendingBindRetry] = useState<{
    savedHoldingsCount: number
    boundCount: number
    failedRows: { row: ProfileUpsertRow; error: string }[]
  } | null>(null)
  const [retryingBind, setRetryingBind] = useState(false)

  // Optional inline account creation (never required)
  const [showNewAccount, setShowNewAccount] = useState(false)
  const [newAccName, setNewAccName] = useState('')
  const [newAccPlatform, setNewAccPlatform] = useState('Alipay')
  const [newAccCurrency, setNewAccCurrency] = useState('CNY')
  const [creatingAcc, setCreatingAcc] = useState(false)

  const idempotencyRef = useRef(new IdempotentRequestState())
  const rowsRef = useRef<BatchDraftRow[]>(rows)
  const candidateMarketSymbolByUidRef = useRef<Record<string, string>>({})
  const rowIdentityVersionByUidRef = useRef<Record<string, number>>({})
  const batchResolveSeqRef = useRef(0)
  const activeResolveRef = useRef<{
    seq: number
    sentVersionByUid: Map<string, number>
    sentSigByUid: Map<string, string>
  } | null>(null)

  useEffect(() => {
    return () => {
      batchResolveSeqRef.current += 1
      activeResolveRef.current = null
    }
  }, [])

  function commitRows(updater: (prev: BatchDraftRow[]) => BatchDraftRow[]): BatchDraftRow[] {
    const next = updater(rowsRef.current)
    rowsRef.current = next
    setRows(next)
    return next
  }

  function clearAllResolveState() {
    batchResolveSeqRef.current += 1
    activeResolveRef.current = null
    setResolvingBatch(false)
    setResolveSummary('')
    setResolveByUid({})
    setSelectedCandByUid({})
    setProfileDraftByUid({})
    candidateMarketSymbolByUidRef.current = {}
    rowIdentityVersionByUidRef.current = {}
  }

  function cancelActiveResolveIfAllStale(currentRows: BatchDraftRow[]) {
    const active = activeResolveRef.current
    if (!active || active.seq !== batchResolveSeqRef.current) return
    const rowMap = new Map(currentRows.map((r) => [r.uid, r]))
    let anyStillFresh = false
    for (const [uid, sentVer] of active.sentVersionByUid.entries()) {
      const curRow = rowMap.get(uid)
      if (!curRow) continue
      const curVer = rowIdentityVersionByUidRef.current[uid] ?? 0
      if (curVer !== sentVer) continue
      if (buildRowIdentitySignature(curRow, accounts) !== active.sentSigByUid.get(uid)) continue
      anyStillFresh = true
      break
    }
    if (!anyStillFresh) {
      batchResolveSeqRef.current += 1
      activeResolveRef.current = null
      setResolvingBatch(false)
    }
  }

  const currencyChoices = useMemo(() => {
    const set = new Set<string>(COMMON_CURRENCIES)
    for (const a of accounts) set.add(a.currency)
    for (const m of manualItems) if (m.currency) set.add(m.currency)
    for (const r of rows) if (r.currency) set.add(r.currency)
    return [...set]
  }, [accounts, manualItems, rows])

  const selectedDefaultAccount = useMemo(
    () => accounts.find((a) => a.id === defaultAccountId) ?? null,
    [accounts, defaultAccountId],
  )

  const effectiveDefaultCurrency = selectedDefaultAccount?.currency ?? defaultCurrency

  const issuesByRow = useMemo(() => {
    const map = new Map<number, ApiIssue[]>()
    for (const issue of issues) {
      if (issue.row != null) {
        const list = map.get(issue.row) ?? []
        list.push(issue)
        map.set(issue.row, list)
      }
    }
    return map
  }, [issues])

  const topLevelIssues = useMemo(() => issues.filter((i) => i.row == null), [issues])

  function invalidatePreview() {
    setPreviewInfo(null)
    setPreviewedItems(null)
    setLastSubmitFailed(false)
    setErrorMsg('')
    setIssues([])
  }

  function applyParsedRows(parsed: BatchDraftRow[], append: boolean) {
    const enriched = parsed.map((row) => {
      let existing = findMatchingManualItem(manualItems, row.account_id, row.symbol, row.currency, {
        source_free_account_id: row.source_free_account_id,
        asset_type: row.asset_type,
        market: row.market,
        market_symbol: row.market_symbol,
      })
      if (!existing && isShortUnclassifiedDraft(row)) {
        const activeMatches = findActiveSourceFreeMatches(manualItems, row.currency, row.symbol)
        if (activeMatches.length === 1) {
          existing = activeMatches[0]
        }
      }
      if (!existing) return row
      const existingType: AssetType =
        existing.asset_type === 'stock' ||
        existing.asset_type === 'etf' ||
        existing.asset_type === 'fund' ||
        existing.asset_type === 'crypto' ||
        existing.asset_type === 'other'
          ? existing.asset_type
          : 'other'
      const isSourceFree = existing.has_source === false || isUnassignedAccountId(existing.account_id)
      return {
        ...row,
        source_free_account_id: isSourceFree && !row.account_id ? existing.account_id : row.source_free_account_id,
        asset_type: row.asset_type === 'other' ? existingType : row.asset_type,
        market: row.market || existing.market || '',
        market_symbol: row.market_symbol || existing.market_symbol || '',
        source_choice: row.source_choice ?? existing.source_choice,
        profit_kind: row.profit_kind === 'unspecified' ? existing.profit_kind : row.profit_kind,
      }
    })
    if (!append) {
      clearAllResolveState()
    }
    commitRows((prev) => (append ? [...prev, ...enriched] : enriched))
    invalidatePreview()
  }

  function handleParsePaste(append = false) {
    if (!pasteText.trim()) {
      setErrorMsg('请先粘贴至少一行 Excel 或 CSV 数据。')
      return
    }
    const parsed = parseExcelPaste(pasteText, {
      accountId: defaultAccountId,
      currency: effectiveDefaultCurrency,
      asOfLocal: defaultAsOf,
      accounts,
    })
    if (!parsed.length) {
      setErrorMsg('未能解析出有效数据行，请检查粘贴格式。')
      return
    }
    applyParsedRows(parsed, append)
  }

  function handleLoadExistingActive() {
    const active = manualItems.filter((m) => !m.archived)
    if (!active.length) {
      setErrorMsg('当前没有可载入的在用手填仓位。')
      return
    }
    const nowLocal = toDatetimeLocalValue()
    setDefaultAsOf(nowLocal)
    const loaded: BatchDraftRow[] = active.map((item) => {
      const assetType: AssetType =
        item.asset_type === 'stock' ||
        item.asset_type === 'etf' ||
        item.asset_type === 'fund' ||
        item.asset_type === 'crypto' ||
        item.asset_type === 'other'
          ? item.asset_type
          : 'other'
      const isSourceFree = item.has_source === false || isUnassignedAccountId(item.account_id)
      return {
        uid: crypto.randomUUID(),
        account_id: isSourceFree ? '' : item.account_id,
        source_free_account_id: isSourceFree ? item.account_id : undefined,
        currency: item.currency,
        symbol: item.symbol,
        value: trimDecimalForInput(item.value),
        profit: trimDecimalForInput(item.profit),
        profit_kind: item.profit_kind ?? 'unspecified',
        cost: trimDecimalForInput(item.cost),
        quantity: trimDecimalForInput(item.quantity),
        asset_type: assetType,
        market: item.market ?? '',
        market_symbol: item.market_symbol ?? '',
        note: item.note ?? '',
        as_of_local: nowLocal,
        source_choice: item.source_choice,
      }
    })
    clearAllResolveState()
    commitRows(() => loaded)
    invalidatePreview()
  }

  function updateRow(uid: string, patch: Partial<BatchDraftRow>) {
    const prevRow = rowsRef.current.find((r) => r.uid === uid)
    if (!prevRow) return

    const nextRow: BatchDraftRow = { ...prevRow, ...patch }
    if (patch.account_id !== undefined) {
      nextRow.unmatched_account = undefined
      if (patch.account_id !== prevRow.account_id) {
        nextRow.source_free_account_id = undefined
      }
      const matchedAcc = accounts.find((a) => a.id === patch.account_id)
      if (matchedAcc) {
        nextRow.currency = matchedAcc.currency
      }
    }
    if (patch.currency !== undefined && patch.currency !== prevRow.currency) {
      nextRow.source_free_account_id = undefined
    }
    if (patch.symbol !== undefined && normalizeSymbolKey(patch.symbol) !== normalizeSymbolKey(prevRow.symbol)) {
      nextRow.source_free_account_id = undefined
    }

    const symbolChanged = patch.symbol !== undefined && nextRow.symbol.trim() !== prevRow.symbol.trim()
    const assetTypeChanged = patch.asset_type !== undefined && nextRow.asset_type !== prevRow.asset_type
    const marketChanged =
      patch.market !== undefined && nextRow.market.trim().toUpperCase() !== prevRow.market.trim().toUpperCase()
    const currencyChanged =
      (patch.currency !== undefined || patch.account_id !== undefined) &&
      nextRow.currency.trim().toUpperCase() !== prevRow.currency.trim().toUpperCase()
    const accountChanged = patch.account_id !== undefined && nextRow.account_id !== prevRow.account_id
    const marketSymbolChanged =
      patch.market_symbol !== undefined && nextRow.market_symbol.trim() !== prevRow.market_symbol.trim()

    const identityChanged =
      symbolChanged ||
      assetTypeChanged ||
      marketChanged ||
      currencyChanged ||
      accountChanged ||
      marketSymbolChanged

    if (identityChanged) {
      const candMktSym = candidateMarketSymbolByUidRef.current[uid]
      if (patch.market_symbol !== undefined) {
        delete candidateMarketSymbolByUidRef.current[uid]
      } else if (candMktSym && prevRow.market_symbol.trim() === candMktSym) {
        nextRow.market_symbol = ''
        delete candidateMarketSymbolByUidRef.current[uid]
      }
    }

    const nextRows = commitRows((prev) => prev.map((r) => (r.uid === uid ? nextRow : r)))

    if (identityChanged) {
      rowIdentityVersionByUidRef.current[uid] = (rowIdentityVersionByUidRef.current[uid] ?? 0) + 1
      setResolveSummary('')
      setResolveByUid((prev) => {
        if (!(uid in prev)) return prev
        const next = { ...prev }
        delete next[uid]
        return next
      })
      setSelectedCandByUid((prev) => {
        if (!(uid in prev)) return prev
        const next = { ...prev }
        delete next[uid]
        return next
      })
      setProfileDraftByUid((prev) => {
        const existing = prev[uid]
        if (!existing) return prev
        const next = { ...prev }
        if (!existing.manual_name) {
          delete next[uid]
          return next
        }
        const matchedAcc = accounts.find((a) => a.id === nextRow.account_id)
        const cleanSym = nextRow.symbol.trim()
        const cleanMktSym = nextRow.market_symbol.trim()
        next[uid] = {
          ...existing,
          asset_type: nextRow.asset_type,
          market: nextRow.market,
          currency: matchedAcc?.currency ?? nextRow.currency,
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
        return next
      })
      cancelActiveResolveIfAllStale(nextRows)
    }

    invalidatePreview()
  }

  function removeRow(uid: string) {
    const nextRows = commitRows((prev) => prev.filter((r) => r.uid !== uid))
    delete candidateMarketSymbolByUidRef.current[uid]
    delete rowIdentityVersionByUidRef.current[uid]
    setResolveByUid((prev) => {
      const next = { ...prev }
      delete next[uid]
      return next
    })
    setSelectedCandByUid((prev) => {
      const next = { ...prev }
      delete next[uid]
      return next
    })
    setProfileDraftByUid((prev) => {
      const next = { ...prev }
      delete next[uid]
      return next
    })
    cancelActiveResolveIfAllStale(nextRows)
    invalidatePreview()
  }

  function applyBatchCandidate(rowUid: string, cand: ResolveCandidate) {
    const currentRow = rowsRef.current.find((r) => r.uid === rowUid)
    if (!currentRow) return
    const candidateMarketSym = (cand.provider_symbol || cand.canonical_code || '').trim()
    if (candidateMarketSym) {
      candidateMarketSymbolByUidRef.current[rowUid] = candidateMarketSym
    } else {
      delete candidateMarketSymbolByUidRef.current[rowUid]
    }
    const currentAcc = accounts.find((a) => a.id === currentRow.account_id)
    const nextCurrency = currentAcc ? currentAcc.currency : cand.currency || currentRow.currency

    setSelectedCandByUid((prev) => ({ ...prev, [rowUid]: cand.candidate_id }))
    commitRows((prev) =>
      prev.map((r) => {
        if (r.uid !== rowUid) return r
        const matchedAcc = accounts.find((a) => a.id === r.account_id)
        const effCur = matchedAcc ? matchedAcc.currency : cand.currency || r.currency
        return {
          ...r,
          source_free_account_id: effCur !== r.currency ? undefined : r.source_free_account_id,
          asset_type: cand.asset_type,
          market: cand.market,
          market_symbol: candidateMarketSym,
          currency: effCur,
        }
      }),
    )
    setProfileDraftByUid((prev) => {
      const existing = prev[rowUid]
      const keepManual = Boolean(existing?.manual_name && existing.display_name.trim())
      return {
        ...prev,
        [rowUid]: {
          display_name: keepManual ? existing!.display_name : cand.display_name,
          asset_type: cand.asset_type,
          market: cand.market,
          currency: nextCurrency,
          raw_symbol: cand.raw_symbol || currentRow.symbol.trim(),
          canonical_code: cand.canonical_code,
          provider_symbol: cand.provider_symbol,
          exchange: cand.exchange,
          external_ids: cand.external_ids ?? {},
          source: keepManual ? 'manual' : cand.source,
          manual_name: keepManual,
          existing_profile_id: cand.existing_profile_id ?? null,
          expected_version: null,
        },
      }
    })
    invalidatePreview()
  }

  function updateRowManualName(row: BatchDraftRow, nextName: string) {
    if (!nextName.trim()) {
      setSelectedCandByUid((prev) => {
        if (!(row.uid in prev)) return prev
        const next = { ...prev }
        delete next[row.uid]
        return next
      })
      setProfileDraftByUid((prev) => {
        const next = { ...prev }
        delete next[row.uid]
        return next
      })
      return
    }
    setProfileDraftByUid((prev) => {
      const cur = prev[row.uid]
      const matchedAcc = accounts.find((a) => a.id === row.account_id)
      return {
        ...prev,
        [row.uid]: {
          display_name: nextName,
          asset_type: cur?.asset_type ?? row.asset_type,
          market: cur?.market ?? row.market,
          currency: matchedAcc?.currency ?? cur?.currency ?? row.currency,
          raw_symbol: row.symbol.trim(),
          canonical_code: cur?.canonical_code ?? (row.market_symbol.trim() || row.symbol.trim()),
          provider_symbol: cur?.provider_symbol ?? (row.market_symbol.trim() || row.symbol.trim()),
          exchange: cur?.exchange ?? '',
          external_ids: cur?.external_ids ?? {},
          source: 'manual',
          manual_name: true,
          existing_profile_id: cur?.existing_profile_id ?? null,
          expected_version: cur?.expected_version ?? null,
        },
      }
    })
  }

  async function handleBatchResolve(useNetwork: boolean) {
    const validRows = rowsRef.current.filter((r) => r.symbol.trim())
    if (!validRows.length) {
      setErrorMsg('请先填写至少一行标的代码再批量识别。')
      return
    }
    const reqSeq = ++batchResolveSeqRef.current
    const sentVersionByUid = new Map<string, number>()
    const sentSigByUid = new Map<string, string>()
    for (const r of validRows) {
      sentVersionByUid.set(r.uid, rowIdentityVersionByUidRef.current[r.uid] ?? 0)
      sentSigByUid.set(r.uid, buildRowIdentitySignature(r, accounts))
    }
    activeResolveRef.current = { seq: reqSeq, sentVersionByUid, sentSigByUid }

    setResolvingBatch(true)
    setErrorMsg('')
    setResolveSummary('')
    try {
      const resp = await resolveInstrumentsApi(
        validRows.map((r) => {
          const matchedAcc = accounts.find((a) => a.id === r.account_id)
          return {
            client_row_id: r.uid,
            symbol: r.symbol.trim(),
            currency: (matchedAcc?.currency ?? r.currency) || null,
            asset_type: r.asset_type === 'other' ? null : r.asset_type,
            market: r.market || null,
            market_symbol: r.market_symbol || null,
          }
        }),
        useNetwork,
      )
      if (reqSeq !== batchResolveSeqRef.current) {
        return
      }

      const currentRowMap = new Map(rowsRef.current.map((r) => [r.uid, r]))
      const freshItems: ResolveRowResult[] = []
      for (const item of resp.results) {
        const curRow = currentRowMap.get(item.client_row_id)
        if (!curRow) continue
        const sentVer = sentVersionByUid.get(item.client_row_id)
        const curVer = rowIdentityVersionByUidRef.current[item.client_row_id] ?? 0
        if (sentVer === undefined || curVer !== sentVer) continue
        if (buildRowIdentitySignature(curRow, accounts) !== sentSigByUid.get(item.client_row_id)) {
          continue
        }
        freshItems.push(item)
      }

      if (freshItems.length === 0) {
        return
      }

      let matchedCount = 0
      let ambigCount = 0
      let noMatchCount = 0
      let errCount = 0
      const autoApply: { uid: string; cand: ResolveCandidate }[] = []
      const clearSelectedUids: string[] = []

      for (const item of freshItems) {
        if (item.status === 'matched') {
          matchedCount += 1
          if (item.auto_prefill && item.candidates.length === 1) {
            autoApply.push({ uid: item.client_row_id, cand: item.candidates[0] })
          } else {
            clearSelectedUids.push(item.client_row_id)
          }
        } else if (item.status === 'ambiguous') {
          ambigCount += 1
          clearSelectedUids.push(item.client_row_id)
        } else if (item.status === 'error') {
          errCount += 1
          clearSelectedUids.push(item.client_row_id)
        } else {
          noMatchCount += 1
          clearSelectedUids.push(item.client_row_id)
        }
      }

      setResolveByUid((prev) => {
        const next = { ...prev }
        for (const item of freshItems) {
          next[item.client_row_id] = item
        }
        return next
      })
      if (clearSelectedUids.length > 0) {
        setSelectedCandByUid((prev) => {
          const next = { ...prev }
          for (const uid of clearSelectedUids) {
            delete next[uid]
          }
          return next
        })
      }
      for (const entry of autoApply) {
        applyBatchCandidate(entry.uid, entry.cand)
      }
      setResolveSummary(
        `${useNetwork ? '批量联网识别' : '批量本地识别'}完成：唯一预填 ${matchedCount} 行，多候选/冲突 ${ambigCount} 行，未识别 ${noMatchCount} 行${errCount > 0 ? `，外部超时/失败 ${errCount} 行` : ''}${resp.deduplicated_count > 0 ? `（相同输入已去重 ${resp.deduplicated_count} 次）` : ''}。`,
      )
    } catch (err) {
      if (reqSeq !== batchResolveSeqRef.current) {
        return
      }
      setErrorMsg(parseApiError(err).message)
    } finally {
      if (reqSeq === batchResolveSeqRef.current) {
        activeResolveRef.current = null
        setResolvingBatch(false)
      }
    }
  }

  function applyDefaultTimeToAll() {
    commitRows((prev) => prev.map((r) => ({ ...r, as_of_local: defaultAsOf })))
    invalidatePreview()
  }

  function buildPayloadItems() {
    return rows.map((row) => buildManualInputFromDraft(row, manualItems, { archived: false }))
  }

  async function handleCreateAccount() {
    if (!newAccName.trim() || !newAccPlatform.trim() || !newAccCurrency.trim()) {
      setErrorMsg('请填写新来源账户的名称、平台与币种。')
      return
    }
    setCreatingAcc(true)
    setErrorMsg('')
    try {
      const created = await api<Account>('/accounts', {
        name: newAccName.trim(),
        platform: newAccPlatform.trim(),
        currency: newAccCurrency.trim().toUpperCase(),
      })
      await onAccountCreated(created)
      setDefaultAccountId(created.id)
      setDefaultCurrency(created.currency)
      setNewAccName('')
      setShowNewAccount(false)
    } catch (err) {
      const parsed = parseApiError(err)
      setErrorMsg(parsed.message)
    } finally {
      setCreatingAcc(false)
    }
  }

  function ambiguousMatchesForRow(row: BatchDraftRow): ManualItem[] {
    if (!isShortUnclassifiedDraft(row)) return []
    const active = findActiveSourceFreeMatches(manualItems, row.currency, row.symbol)
    return active.length > 1 ? active : []
  }

  async function handlePreview() {
    if (!rows.length) {
      setErrorMsg('请先解析粘贴内容或添加至少一行数据。')
      return
    }
    const clientIssues: ApiIssue[] = []
    rows.forEach((row, idx) => {
      const matches = ambiguousMatchesForRow(row)
      if (matches.length > 1) {
        clientIssues.push({
          row: idx + 1,
          field: 'symbol',
          message: `该币种与代码下已有 ${matches.length} 条未指定来源仓位，请补充资产类型/市场/行情代码，或点击「载入现有手填仓位」后再更新。`,
        })
      }
      const analysis = analyzeManualCostDraft({
        value: row.value,
        cost: row.cost,
        cost_mode: row.cost_mode ?? 'total',
        quantity: row.quantity,
        profit: row.profit,
        profit_kind: row.profit_kind,
      })
      if (analysis.unitCostNeedsQuantity) {
        clientIssues.push({
          row: idx + 1,
          field: 'quantity',
          message: '按单位成本录入时请填写大于 0 的持有数量，以便换算为总成本。',
        })
      }
      if (analysis.conflict) {
        clientIssues.push({
          row: idx + 1,
          field: analysis.conflict.kind === 'negative_implied_cost' ? 'profit' : 'cost',
          message: analysis.conflict.message,
        })
      }
    })
    if (clientIssues.length > 0) {
      setPreviewInfo(null)
      setPreviewedItems(null)
      setErrorMsg('存在需核对或矛盾的行，请先修正标记的行后再预检。')
      setIssues(clientIssues)
      return
    }
    setBusy(true)
    setErrorMsg('')
    setIssues([])
    setPreviewInfo(null)
    setPreviewedItems(null)
    setLastSubmitFailed(false)
    try {
      const items = buildPayloadItems()
      const res = await api<ManualPreviewResult>('/manual-holdings/preview', { items })
      setPreviewInfo(res)
      setPreviewedItems(items)
    } catch (err) {
      const parsed = parseApiError(err)
      setErrorMsg(parsed.message)
      setIssues(parsed.issues)
    } finally {
      setBusy(false)
    }
  }

  async function handleRetryFailedBindings() {
    if (!pendingBindRetry || pendingBindRetry.failedRows.length === 0) return
    setRetryingBind(true)
    setErrorMsg('')
    try {
      const rowsToBind = pendingBindRetry.failedRows.map((f) => f.row)
      const resp = await upsertProfilesApi(rowsToBind)
      const stillFailed = resp.results
        .filter((r) => !r.ok)
        .map((r) => ({
          row: rowsToBind.find((x) => x.client_row_id === r.client_row_id)!,
          error: r.error || '档案绑定失败',
        }))
        .filter((x) => Boolean(x.row))
      const totalBound = pendingBindRetry.boundCount + resp.saved
      if (stillFailed.length === 0) {
        setPendingBindRetry(null)
        await onCommitted(
          `批量提交成功：已保存 ${pendingBindRetry.savedHoldingsCount} 条手动仓位，并完成 ${totalBound} 条研究档案绑定。`,
        )
        return
      }
      setPendingBindRetry({
        savedHoldingsCount: pendingBindRetry.savedHoldingsCount,
        boundCount: totalBound,
        failedRows: stillFailed,
      })
      setErrorMsg(`仍有 ${stillFailed.length} 条研究档案绑定失败，请核对后继续重试绑定（不会重复提交持仓）。`)
    } catch (err) {
      setErrorMsg(parseApiError(err).message)
    } finally {
      setRetryingBind(false)
    }
  }

  async function handleCommit() {
    if (!previewInfo || !previewedItems || previewedItems.length === 0) return
    setBusy(true)
    setErrorMsg('')
    setIssues([])
    let savedCount = 0
    try {
      const requestId = idempotencyRef.current.getRequestId(previewedItems)
      const res = await api<ManualBatchResult>('/manual-holdings/batch', {
        request_id: requestId,
        items: previewedItems,
      })
      savedCount = res.saved
      idempotencyRef.current.reset()
      setLastSubmitFailed(false)
    } catch (err) {
      const parsed = parseApiError(err)
      setErrorMsg(parsed.message)
      setIssues(parsed.issues)
      setLastSubmitFailed(true)
      if (parsed.status === 409 || parsed.status === 422) {
        setPreviewInfo(null)
        setPreviewedItems(null)
      }
      setBusy(false)
      return
    }

    // Holdings are committed. Now resolve authoritative asset keys and bind any drafted profiles.
    const rowsWithDrafts = rows
      .map((row, idx) => ({ row, item: previewedItems[idx], draft: profileDraftByUid[row.uid] }))
      .filter((entry) => Boolean(entry.item && entry.draft && entry.draft.display_name.trim()))

    if (rowsWithDrafts.length > 0) {
      try {
        const freshDash = await api<{ holding_view?: HoldingView }>('/dashboard/all')
        const upsertRows: ProfileUpsertRow[] = []
        const seenKeys = new Set<string>()
        for (const entry of rowsWithDrafts) {
          const matchedAcc = accounts.find((a) => a.id === entry.row.account_id)
          const effCur = matchedAcc?.currency ?? entry.row.currency
          const found = findAuthoritativeAssetKey(freshDash.holding_view, {
            accountId: entry.item.account_id,
            currency: effCur,
            symbol: entry.item.symbol,
            assetType: entry.item.asset_type ?? 'other',
            market: entry.item.market ?? '',
            marketSymbol: entry.item.market_symbol ?? '',
          })
          if (!found || seenKeys.has(found.assetKey)) continue
          seenKeys.add(found.assetKey)
          const existingProf = profilesByKey?.[found.assetKey] ?? null
          const d = entry.draft!
          upsertRows.push({
            client_row_id: entry.row.uid,
            asset_key: found.assetKey,
            display_name: d.display_name.trim(),
            asset_type: d.asset_type,
            market: d.market || entry.item.market || '',
            currency: d.currency || effCur,
            raw_symbol: d.raw_symbol || entry.item.symbol,
            canonical_code: d.canonical_code,
            provider_symbol: d.provider_symbol,
            exchange: d.exchange,
            external_ids: d.external_ids,
            source: d.manual_name ? 'manual' : d.source,
            manual_name: d.manual_name,
            profile_id: existingProf?.id ?? d.existing_profile_id ?? null,
            expected_version: existingProf?.version ?? d.expected_version ?? null,
          })
        }

        if (upsertRows.length > 0) {
          try {
            const bindResp = await upsertProfilesApi(upsertRows)
            const failedList = bindResp.results
              .filter((r) => !r.ok)
              .map((r) => ({
                row: upsertRows.find((x) => x.client_row_id === r.client_row_id)!,
                error: r.error || '档案绑定失败',
              }))
              .filter((x) => Boolean(x.row))
            if (failedList.length > 0) {
              setPendingBindRetry({
                savedHoldingsCount: savedCount,
                boundCount: bindResp.saved,
                failedRows: failedList,
              })
              setBusy(false)
              return
            }
            await onCommitted(
              `批量提交成功：已保存 ${savedCount} 条手动仓位，并绑定 ${bindResp.saved} 条研究档案。`,
            )
            setBusy(false)
            return
          } catch (bindErr) {
            const parsed = parseApiError(bindErr)
            setPendingBindRetry({
              savedHoldingsCount: savedCount,
              boundCount: 0,
              failedRows: upsertRows.map((row) => ({ row, error: parsed.message })),
            })
            setErrorMsg(parsed.message)
            setBusy(false)
            return
          }
        }
      } catch {
        await onCommitted(`批量提交成功：已保存 ${savedCount} 条手动仓位（研究档案可稍后在「消息观察」补充）。`)
        setBusy(false)
        return
      }
    }

    try {
      await onCommitted(`批量提交成功：已保存 ${savedCount} 条手动仓位。`)
    } finally {
      setBusy(false)
    }
  }

  function rowHasFieldError(rowNum: number, fieldName: string): boolean {
    const list = issuesByRow.get(rowNum)
    if (!list) return false
    return list.some((i) => i.field === fieldName)
  }

  return (
    <div className="modal-backdrop">
      <section
        className="modal modal-wide"
        role="dialog"
        aria-modal="true"
        aria-label="批量粘贴与更新手动仓位"
      >
        <div className="modal-header">
          <div>
            <span className="eyebrow">BATCH PASTE &amp; UPDATE</span>
            <h2>多行 Excel 粘贴 / 批量更新手动仓位</h2>
          </div>
          <button
            type="button"
            className="close"
            aria-label="关闭批量弹窗"
            disabled={busy}
            onClick={onClose}
          >
            ×
          </button>
        </div>

        <div className="modal-body">
          <div className="batch-toolbar batch-toolbar-4">
            <label>
              默认来源（可选，可留空）
              <select
                value={defaultAccountId}
                onChange={(e) => {
                  const id = e.target.value
                  setDefaultAccountId(id)
                  const acc = accounts.find((a) => a.id === id)
                  if (acc) setDefaultCurrency(acc.currency)
                }}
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
              默认计价币种 *
              <select
                value={effectiveDefaultCurrency}
                disabled={Boolean(selectedDefaultAccount)}
                onChange={(e) => setDefaultCurrency(e.target.value)}
              >
                {currencyChoices.map((c) => (
                  <option key={c} value={c}>
                    {c}
                  </option>
                ))}
              </select>
            </label>
            <label>
              默认估值时间（本机时区）
              <input
                type="datetime-local"
                value={defaultAsOf}
                onChange={(e) => setDefaultAsOf(e.target.value)}
              />
            </label>
            <div className="batch-toolbar-actions">
              <button
                type="button"
                className="secondary"
                onClick={() => setShowNewAccount((v) => !v)}
              >
                {showNewAccount ? '收起添加来源' : '＋ 添加来源账户'}
              </button>
              <button
                type="button"
                className="secondary"
                disabled={!manualItems.some((m) => !m.archived)}
                onClick={handleLoadExistingActive}
              >
                载入现有手填仓位
              </button>
            </div>
          </div>

          {showNewAccount && (
            <div className="inline-account-box">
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
                  onClick={() => void handleCreateAccount()}
                >
                  {creatingAcc ? '创建中…' : '创建并设为默认'}
                </button>
              </div>
            </div>
          )}

          <div className="paste-panel">
            <label>
              从 Excel / WPS / 表格直接粘贴多行（制表符或逗号分隔；来源列可选，不同币种可用「币种」列区分，基金 6 位前导零如 000001 原样保留）
              <textarea
                rows={4}
                value={pasteText}
                onChange={(e) => setPasteText(e.target.value)}
                onPaste={(e) => {
                  const pasted = e.clipboardData.getData('text')
                  if (pasted && pasted.includes('\t')) {
                    const parsed = parseExcelPaste(pasted, {
                      accountId: defaultAccountId,
                      currency: effectiveDefaultCurrency,
                      asOfLocal: defaultAsOf,
                      accounts,
                    })
                    if (parsed.length > 0 && rows.length === 0) {
                      applyParsedRows(parsed, false)
                    }
                  }
                }}
                placeholder={`支持首行表头自动识别（含「币种」「来源」等可选列），或按列顺序：\n代码\t币种\t当前市值\t收益\t成本\t数量\t收益口径\t资产类型\t市场\t行情代码\t备注\n000001\tCNY\t12500.50\t320.10\t12180.40\t\tholding\tfund\tFUND_CN\t000001\t定投记录`}
              />
            </label>
            <div className="paste-actions">
              <button
                type="button"
                className="secondary"
                onClick={() => handleParsePaste(false)}
              >
                解析并替换预览表
              </button>
              <button
                type="button"
                className="secondary"
                onClick={() => handleParsePaste(true)}
              >
                追加到预览表
              </button>
              <button
                type="button"
                className="secondary"
                onClick={() => {
                  commitRows((prev) => [
                    ...prev,
                    emptyRow(defaultAccountId, effectiveDefaultCurrency, defaultAsOf),
                  ])
                  invalidatePreview()
                }}
              >
                ＋ 添加空白行
              </button>
              {rows.length > 0 && (
                <>
                  <button
                    type="button"
                    className="secondary"
                    disabled={busy || resolvingBatch || Boolean(pendingBindRetry)}
                    onClick={() => void handleBatchResolve(false)}
                  >
                    {resolvingBatch && !allowResolveNet ? '识别中…' : `批量本地识别 (${rows.length} 行)`}
                  </button>
                  <label className="picker-net-toggle">
                    <input
                      type="checkbox"
                      checked={allowResolveNet}
                      disabled={busy || resolvingBatch || Boolean(pendingBindRetry)}
                      onChange={(e) => setAllowResolveNet(e.target.checked)}
                    />
                    <span>允许联网识别</span>
                  </label>
                  {allowResolveNet && (
                    <button
                      type="button"
                      className="secondary"
                      disabled={busy || resolvingBatch || Boolean(pendingBindRetry)}
                      onClick={() => void handleBatchResolve(true)}
                    >
                      {resolvingBatch ? '联网识别中…' : '批量联网识别'}
                    </button>
                  )}
                  <button
                    type="button"
                    className="text-button"
                    onClick={applyDefaultTimeToAll}
                  >
                    将默认估值时间应用到全部 {rows.length} 行
                  </button>
                </>
              )}
            </div>
            {allowResolveNet && (
              <p className="picker-privacy-note" style={{ marginTop: 8 }}>
                批量联网识别仅发送公开代码及必要市场参数（自动按相同输入去重），不会发送仓位金额、数量、成本、盈亏、账户或笔记；外部公开数据源可能看到查询的代码、IP 与时间。
              </p>
            )}
            {resolveSummary && (
              <div className="info-note" style={{ marginTop: 8, marginBottom: 0 }}>
                {resolveSummary}
              </div>
            )}
          </div>

          {pendingBindRetry && (
            <div className="conflict-banner compact-conflict" role="alert">
              <div>
                <strong>
                  已成功保存 {pendingBindRetry.savedHoldingsCount} 条手动仓位，但有{' '}
                  {pendingBindRetry.failedRows.length} 条研究档案绑定失败
                </strong>
                <p>
                  持仓已落库且不会重复提交；点击下方按钮仅重试失败的研究档案绑定。
                </p>
                <ul className="issue-list">
                  {pendingBindRetry.failedRows.map((item) => (
                    <li key={item.row.client_row_id}>
                      {item.row.raw_symbol || item.row.asset_key}（{item.row.display_name}）：{item.error}
                    </li>
                  ))}
                </ul>
                <div className="action-group" style={{ marginTop: 8 }}>
                  <button
                    type="button"
                    className="primary compact-btn"
                    disabled={retryingBind}
                    onClick={() => void handleRetryFailedBindings()}
                  >
                    {retryingBind ? '重试绑定中…' : '仅重试失败的档案绑定'}
                  </button>
                  <button
                    type="button"
                    className="secondary compact-btn"
                    disabled={retryingBind}
                    onClick={() =>
                      void onCommitted(
                        `已保存 ${pendingBindRetry.savedHoldingsCount} 条手动仓位（已绑定 ${pendingBindRetry.boundCount} 条档案，剩余可稍后在「消息观察」补充）。`,
                      )
                    }
                  >
                    暂跳过并关闭
                  </button>
                </div>
              </div>
            </div>
          )}

          {errorMsg && (
            <div className="error modal-error" role="alert">
              <strong>{errorMsg}</strong>
              {(issues.length > 0 || topLevelIssues.length > 0) && (
                <ul className="issue-list">
                  {issues.map((issue, i) => (
                    <li key={`${issue.row ?? 'top'}-${issue.field}-${i}`}>
                      {issue.row != null ? `第 ${issue.row} 行` : '整批校验'}
                      {issue.field ? ` · ${fieldLabel(issue.field)}` : ''}：{issue.message}
                    </li>
                  ))}
                </ul>
              )}
            </div>
          )}

          {previewInfo && (
            <div className="preview-result" role="status">
              <b>预检通过（仅只读校验，尚未写入数据库）</b>
              <p>
                共 {previewInfo.saved} 条记录全部通过校验。确认每一行的币种、来源（可留空）、代码与市值无误后，请点击下方「确认整批提交」。
              </p>
            </div>
          )}

          {rows.length > 0 && (
            <div className="table-scroll review-table batch-table">
              <table>
                <thead>
                  <tr>
                    <th>#</th>
                    <th>状态</th>
                    <th>来源（可选）</th>
                    <th>币种 *</th>
                    <th>标的代码 *</th>
                    <th>识别 / 正式名称</th>
                    <th>当前市值 *</th>
                    <th>收益</th>
                    <th>收益口径</th>
                    <th>成本（总/单价）</th>
                    <th>数量</th>
                    <th>类型</th>
                    <th>市场 / 行情代码</th>
                    <th>来源选择</th>
                    <th>估值时间 *</th>
                    <th>备注</th>
                    <th />
                  </tr>
                </thead>
                <tbody>
                  {rows.map((row, idx) => {
                    const rowNum = idx + 1
                    const rowIssues = issuesByRow.get(rowNum) ?? []
                    const matchedAcc = accounts.find((a) => a.id === row.account_id) ?? null
                    const existing = findMatchingManualItem(
                      manualItems,
                      row.account_id,
                      row.symbol,
                      row.currency,
                      {
                        source_free_account_id: row.source_free_account_id,
                        asset_type: row.asset_type,
                        market: row.market,
                        market_symbol: row.market_symbol,
                      },
                    )
                    const conflictKey = `${row.account_id}:${normalizeSymbolKey(row.symbol)}`
                    const hasConflict = Boolean(row.account_id && row.symbol.trim() && ledgerKeys.has(conflictKey))
                    const ambiguousMatches = ambiguousMatchesForRow(row)
                    const costAnalysis = analyzeManualCostDraft({
                      value: row.value,
                      cost: row.cost,
                      cost_mode: row.cost_mode ?? 'total',
                      quantity: row.quantity,
                      profit: row.profit,
                      profit_kind: row.profit_kind,
                    })
                    const rowHasClientWarn = Boolean(costAnalysis.conflict || costAnalysis.unitCostNeedsQuantity)
                    return (
                      <tr
                        key={row.uid}
                        className={rowIssues.length > 0 || ambiguousMatches.length > 1 || rowHasClientWarn ? 'row-error' : ''}
                      >
                        <td>
                          <strong>{rowNum}</strong>
                        </td>
                        <td>
                          {ambiguousMatches.length > 1 ? (
                            <span className="pill warn">待区分标的</span>
                          ) : existing ? (
                            <span className={`pill ${existing.archived ? 'warn' : 'green'}`}>
                              {existing.archived ? '恢复清仓' : '更新已有'}
                            </span>
                          ) : (
                            <span className="pill">新增</span>
                          )}
                          {ambiguousMatches.length > 1 && (
                            <small className="row-issue-note">
                              已有 {ambiguousMatches.length} 条同代码未指定来源仓位，请补充类型/市场/行情代码，或点「载入现有手填仓位」
                            </small>
                          )}
                          {row.unmatched_account && (
                            <small className="conflict-tag">
                              未匹配来源「{row.unmatched_account}」，已设为未指定
                            </small>
                          )}
                          {hasConflict && (
                            <small className="conflict-tag">
                              与账单冲突{row.source_choice == null ? '·待选' : ''}
                            </small>
                          )}
                          {costAnalysis.conflict && (
                            <small className="row-issue-note">
                              {costAnalysis.conflict.message}
                            </small>
                          )}
                          {rowIssues.length > 0 && (
                            <small className="row-issue-note">
                              {rowIssues.map((it) => `${fieldLabel(it.field)}: ${it.message}`).join('；')}
                            </small>
                          )}
                        </td>
                        <td>
                          <select
                            aria-label={`第${rowNum}行来源`}
                            className={rowHasFieldError(rowNum, 'account_id') ? 'field-error' : ''}
                            value={row.account_id}
                            onChange={(e) => updateRow(row.uid, { account_id: e.target.value })}
                          >
                            <option value="">未指定来源</option>
                            {accounts.map((a) => (
                              <option key={a.id} value={a.id}>
                                {a.name} ({platformLabel(a.platform)}·{a.currency})
                              </option>
                            ))}
                          </select>
                        </td>
                        <td>
                          <select
                            aria-label={`第${rowNum}行币种`}
                            className={rowHasFieldError(rowNum, 'currency') || !row.currency ? 'field-error' : ''}
                            value={matchedAcc ? matchedAcc.currency : row.currency}
                            disabled={Boolean(matchedAcc)}
                            onChange={(e) => updateRow(row.uid, { currency: e.target.value })}
                          >
                            {currencyChoices.map((c) => (
                              <option key={c} value={c}>
                                {c}
                              </option>
                            ))}
                          </select>
                        </td>
                        <td>
                          <input
                            aria-label={`第${rowNum}行代码`}
                            className={rowHasFieldError(rowNum, 'symbol') ? 'field-error' : ''}
                            value={row.symbol}
                            placeholder="如 000001"
                            onChange={(e) => updateRow(row.uid, { symbol: e.target.value })}
                          />
                        </td>
                        <td>
                          <div className="mini-stack batch-resolve-cell">
                            <input
                              aria-label={`第${rowNum}行正式名称`}
                              value={profileDraftByUid[row.uid]?.display_name ?? ''}
                              placeholder="正式名称(可手填/留空)"
                              onChange={(e) => updateRowManualName(row, e.target.value)}
                            />
                            {resolveByUid[row.uid] && (
                              <>
                                <span
                                  className={`pill ${
                                    resolveByUid[row.uid].status === 'matched'
                                      ? 'green'
                                      : resolveByUid[row.uid].status === 'ambiguous' ||
                                          resolveByUid[row.uid].status === 'error'
                                        ? 'warn'
                                        : ''
                                  }`}
                                >
                                  {resolveByUid[row.uid].status === 'matched'
                                    ? '已预填'
                                    : resolveByUid[row.uid].status === 'ambiguous'
                                      ? `多候选(${resolveByUid[row.uid].candidates.length})`
                                      : resolveByUid[row.uid].status === 'error'
                                        ? '外部失败'
                                        : '未识别'}
                                </span>
                                {resolveByUid[row.uid].candidates.length > 0 && (
                                  <select
                                    aria-label={`第${rowNum}行选择候选`}
                                    value={selectedCandByUid[row.uid] ?? ''}
                                    onChange={(e) => {
                                      const candId = e.target.value
                                      if (!candId) {
                                        setSelectedCandByUid((prev) => {
                                          const next = { ...prev }
                                          delete next[row.uid]
                                          return next
                                        })
                                        setProfileDraftByUid((prev) => {
                                          const existing = prev[row.uid]
                                          if (!existing || existing.manual_name) return prev
                                          const next = { ...prev }
                                          delete next[row.uid]
                                          return next
                                        })
                                        return
                                      }
                                      const picked = resolveByUid[row.uid].candidates.find(
                                        (c) => c.candidate_id === candId,
                                      )
                                      if (picked) applyBatchCandidate(row.uid, picked)
                                    }}
                                  >
                                    <option value="">选择候选…</option>
                                    {resolveByUid[row.uid].candidates.map((cand) => (
                                      <option key={cand.candidate_id} value={cand.candidate_id}>
                                        {cand.display_name} ({ASSET_TYPE_LABELS[cand.asset_type] ?? cand.asset_type} · {cand.market || cand.currency})
                                      </option>
                                    ))}
                                  </select>
                                )}
                                {resolveByUid[row.uid].scope_notice && (
                                  <small>{resolveByUid[row.uid].scope_notice}</small>
                                )}
                                {resolveByUid[row.uid].error && (
                                  <small className="conflict-tag">{resolveByUid[row.uid].error}</small>
                                )}
                              </>
                            )}
                          </div>
                        </td>
                        <td>
                          <input
                            aria-label={`第${rowNum}行当前市值`}
                            className={rowHasFieldError(rowNum, 'value') ? 'field-error' : ''}
                            value={row.value}
                            placeholder="必填"
                            onChange={(e) => updateRow(row.uid, { value: e.target.value })}
                          />
                        </td>
                        <td>
                          <input
                            aria-label={`第${rowNum}行收益`}
                            className={rowHasFieldError(rowNum, 'profit') ? 'field-error' : ''}
                            value={row.profit}
                            placeholder="可空"
                            onChange={(e) => updateRow(row.uid, { profit: e.target.value })}
                          />
                        </td>
                        <td>
                          <select
                            aria-label={`第${rowNum}行收益口径`}
                            className={rowHasFieldError(rowNum, 'profit_kind') ? 'field-error' : ''}
                            value={row.profit_kind}
                            onChange={(e) =>
                              updateRow(row.uid, { profit_kind: e.target.value as ProfitKind })
                            }
                          >
                            {(Object.keys(PROFIT_KIND_LABELS) as ProfitKind[]).map((k) => (
                              <option key={k} value={k}>
                                {PROFIT_KIND_LABELS[k]}
                              </option>
                            ))}
                          </select>
                        </td>
                        <td>
                          <div className="mini-stack">
                            <select
                              aria-label={`第${rowNum}行成本方式`}
                              value={row.cost_mode ?? 'total'}
                              onChange={(e) =>
                                updateRow(row.uid, {
                                  cost_mode: e.target.value as 'total' | 'unit',
                                })
                              }
                            >
                              <option value="total">总成本</option>
                              <option value="unit">单位成本</option>
                            </select>
                            <input
                              aria-label={`第${rowNum}行成本`}
                              className={rowHasFieldError(rowNum, 'cost') || costAnalysis.conflict ? 'field-error' : ''}
                              value={row.cost}
                              placeholder={(row.cost_mode ?? 'total') === 'unit' ? '单价/均价' : '总成本'}
                              onChange={(e) => updateRow(row.uid, { cost: e.target.value })}
                            />
                            {row.cost_mode === 'unit' && costAnalysis.effectiveTotalCost && (
                              <small>≈总成本 {formatFlexibleNumber(costAnalysis.effectiveTotalCost, 4)}</small>
                            )}
                            {costAnalysis.conflict?.kind === 'unit_cost_suspected' && (
                              <button
                                type="button"
                                className="text-button"
                                onClick={() => updateRow(row.uid, { cost_mode: 'unit' })}
                              >
                                切为单位成本
                              </button>
                            )}
                          </div>
                        </td>
                        <td>
                          <input
                            aria-label={`第${rowNum}行数量`}
                            className={rowHasFieldError(rowNum, 'quantity') ? 'field-error' : ''}
                            value={row.quantity}
                            placeholder="可空"
                            onChange={(e) => updateRow(row.uid, { quantity: e.target.value })}
                          />
                        </td>
                        <td>
                          <select
                            aria-label={`第${rowNum}行资产类型`}
                            value={row.asset_type}
                            onChange={(e) =>
                              updateRow(row.uid, { asset_type: e.target.value as AssetType })
                            }
                          >
                            {(['other', 'stock', 'etf', 'fund', 'crypto'] as AssetType[]).map((t) => (
                              <option key={t} value={t}>
                                {ASSET_TYPE_LABELS[t]}
                              </option>
                            ))}
                          </select>
                        </td>
                        <td>
                          <div className="mini-stack">
                            <select
                              aria-label={`第${rowNum}行市场`}
                              value={row.market}
                              onChange={(e) => updateRow(row.uid, { market: e.target.value })}
                            >
                              {MARKET_OPTIONS.map((m) => (
                                <option key={m.value} value={m.value}>
                                  {m.label}
                                </option>
                              ))}
                              {row.market && !MARKET_OPTIONS.some((m) => m.value === row.market) && (
                                <option value={row.market}>{row.market}</option>
                              )}
                            </select>
                            <input
                              aria-label={`第${rowNum}行行情代码`}
                              value={row.market_symbol}
                              placeholder="行情代码(可空)"
                              onChange={(e) =>
                                updateRow(row.uid, { market_symbol: e.target.value })
                              }
                            />
                          </div>
                        </td>
                        <td>
                          <select
                            aria-label={`第${rowNum}行来源选择`}
                            className={
                              rowHasFieldError(rowNum, 'source_choice') ||
                              (hasConflict && row.source_choice == null)
                                ? 'field-error'
                                : ''
                            }
                            value={row.source_choice ?? ''}
                            onChange={(e) =>
                              updateRow(row.uid, {
                                source_choice: (e.target.value || null) as HoldingSource | null,
                              })
                            }
                          >
                            <option value="">{hasConflict ? '待确认（需选）' : '待确认'}</option>
                            <option value="manual">使用手填</option>
                            <option value="ledger">使用账单</option>
                          </select>
                        </td>
                        <td>
                          <input
                            type="datetime-local"
                            aria-label={`第${rowNum}行估值时间`}
                            className={rowHasFieldError(rowNum, 'as_of') ? 'field-error' : ''}
                            value={row.as_of_local}
                            onChange={(e) => updateRow(row.uid, { as_of_local: e.target.value })}
                          />
                        </td>
                        <td>
                          <input
                            aria-label={`第${rowNum}行备注`}
                            value={row.note}
                            placeholder="备注"
                            onChange={(e) => updateRow(row.uid, { note: e.target.value })}
                          />
                        </td>
                        <td>
                          <button
                            type="button"
                            className="text-button"
                            aria-label={`删除第${rowNum}行`}
                            onClick={() => removeRow(row.uid)}
                          >
                            ×
                          </button>
                        </td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </div>
          )}
        </div>

        <div className="modal-footer">
          <span className="muted">
            流程：粘贴 / 载入 → 预检核对 → 确认整批提交（整批同时成功或同时回退）
          </span>
          <div>
            <button
              type="button"
              className="secondary"
              disabled={busy}
              onClick={onClose}
            >
              关闭
            </button>
            <button
              type="button"
              className="secondary"
              disabled={busy || rows.length === 0 || Boolean(pendingBindRetry)}
              onClick={() => void handlePreview()}
            >
              {busy && !previewInfo ? '预检中…' : `预检（只读 · ${rows.length} 行）`}
            </button>
            <button
              type="button"
              className="primary"
              disabled={busy || !previewInfo || !previewedItems || rows.length === 0 || Boolean(pendingBindRetry)}
              onClick={() => void handleCommit()}
            >
              {busy && previewInfo
                ? '提交中…'
                : lastSubmitFailed
                  ? '重试整批提交'
                  : '确认整批提交'}
            </button>
          </div>
        </div>
      </section>
    </div>
  )
}
