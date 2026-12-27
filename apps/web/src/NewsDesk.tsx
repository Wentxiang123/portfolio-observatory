import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { api, parseApiError } from './api'
import {
  DISPLAY_CATEGORY_LABELS,
  PROFIT_KIND_LABELS,
  formatDateTime,
  formatFlexibleNumber,
  formatPct,
  formatSigned,
  parseExactDecimal,
  pnlClass,
  sourceDisplayLabel,
  type CurrencyInsight,
  type HoldingView,
  type InsightAsset,
  type PortfolioAsset,
  type PortfolioInsights,
  type ViewPosition,
} from './holdings'
import {
  DEFAULT_CONCENTRATION_THRESHOLDS,
  buildCurrencyAlerts,
  buildInsightsKeySignature,
  formatNewsDateRange,
  hasOverviewKeyMismatch,
  isRenderableExternalHttpsUrl,
  pickDefaultNewsCurrency,
  refreshStatusMeta,
  type AssetResearchInfo,
  type ConcentrationThresholds,
  type LegacyHistoricalExcerpt,
  type NewsAlertTarget,
  type NewsOverview,
  type ResearchEntry,
  type ResearchReportItem,
  type ResearchReportsPage,
} from './newsDeskModel'
import {
  bodyStatusMeta,
  buildNewsEventsQueryString,
  coverageStatusMeta,
  eventStatusMeta,
  formatEvidenceLocator,
  formatExposureRatioPct,
  formatMacroIndicatorValue,
  isSafeEvidenceHttpsUrl,
  macroStatusMeta,
  verificationStatusMeta,
  type CnFundOverviewResponse,
  type CryptoContextResponse,
  type MacroCalendarResponse,
  type MacroIndicatorsResponse,
  type NewsEventView,
  type NewsEventsPageResponse,
  type ResearchEventDetailResponse,
  type ResearchEventSummary,
} from './newsEventsModel'
import { ResearchProfileDrawer } from './ResearchProfileDrawer'
import {
  fetchCnFundsOverviewApi,
  fetchCryptoContextApi,
  fetchEvidenceBodyApi,
  fetchMacroCalendarApi,
  fetchMacroIndicatorsApi,
  fetchResearchJobApi,
  refreshCnFundApi,
  refreshMacroIndicatorsApi,
  resolveAssetDisplay,
  syncMacroCalendarApi,
  triggerProfileSecRefreshApi,
  type ResearchProfile,
} from './researchProfiles'

type NewsDeskProps = {
  holdingView: HoldingView | undefined
  insights: PortfolioInsights | undefined
  profilesByKey?: Record<string, ResearchProfile>
  ledgerVersion?: number
  preferredCurrency?: string
  onSelectCurrency?: (currency: string) => void
  onReloadDashboard: () => Promise<void>
  onOpenPositions: (focusAssetKey?: string) => void
  onOpenInsights: (currency?: string) => void
  onOpenUpload: () => void
}

type NewsTab = 'watchlist' | 'events' | 'sources' | 'archives'

const EMPTY_CURRENCIES: CurrencyInsight[] = []

function categoryLabel(cat: string): string {
  return DISPLAY_CATEGORY_LABELS[cat] ?? cat
}

function tierBadgeClass(tier: string): string {
  if (tier === 'regulatory' || tier === 'bookmark') return 'pill green'
  if (tier === 'issuer') return 'pill'
  if (tier === 'market_link') return 'pill'
  return 'pill'
}

function referenceQuoteBadge(row: ViewPosition): { label: string; tone: '' | 'green' | 'warn' } | null {
  if (row.source !== 'manual') return null
  const rq = row.reference_quote
  if (!rq) {
    return { label: '参考价未核验', tone: '' }
  }
  if (rq.error) {
    return { label: '参考价核验失败', tone: 'warn' }
  }
  if (rq.stale) {
    return { label: '参考价已过期', tone: 'warn' }
  }
  return { label: '参考价有效', tone: 'green' }
}

export function NewsDesk({
  holdingView,
  insights,
  profilesByKey,
  ledgerVersion,
  preferredCurrency,
  onSelectCurrency,
  onReloadDashboard,
  onOpenPositions,
  onOpenInsights,
  onOpenUpload,
}: NewsDeskProps) {
  const currencies = insights?.currencies ?? EMPTY_CURRENCIES
  const hasUnifiedView = Boolean(insights && holdingView)

  const [activeTab, setActiveTab] = useState<NewsTab>('watchlist')
  const [selectedCurrency, setSelectedCurrency] = useState('')
  const [selectedTag, setSelectedTag] = useState('')
  const [expandedAssetKey, setExpandedAssetKey] = useState<string | null>(null)
  const [drawerState, setDrawerState] = useState<{
    profile: ResearchProfile | null
    asset: PortfolioAsset | null
    initialTab: 'profile' | 'preferences' | 'rebind'
  } | null>(null)
  const [profileNotice, setProfileNotice] = useState('')

  // Adjustable UI concentration alert thresholds (default 30% / 50%)
  const [thresholds, setThresholds] = useState<ConcentrationThresholds>({
    warnPct: DEFAULT_CONCENTRATION_THRESHOLDS.warnPct,
    highPct: DEFAULT_CONCENTRATION_THRESHOLDS.highPct,
  })
  const [warnDraft, setWarnDraft] = useState(String(DEFAULT_CONCENTRATION_THRESHOLDS.warnPct))
  const [highDraft, setHighDraft] = useState(String(DEFAULT_CONCENTRATION_THRESHOLDS.highPct))
  const [thresholdError, setThresholdError] = useState('')
  const [showThresholdEditor, setShowThresholdEditor] = useState(false)

  // Research overview state (local-only GET /api/news/overview)
  const [overview, setOverview] = useState<NewsOverview | null>(null)
  const [overviewLoading, setOverviewLoading] = useState(false)
  const [overviewError, setOverviewError] = useState('')
  const [reloadingAll, setReloadingAll] = useState(false)

  // Personal reports archive state (local-only GET /api/research/reports)
  const [reportItems, setReportItems] = useState<ResearchReportItem[]>([])
  const [reportTotal, setReportTotal] = useState(0)
  const [reportHasMore, setReportHasMore] = useState(false)
  const [reportNextCursor, setReportNextCursor] = useState<string | null>(null)
  const [legacyExcerpts, setLegacyExcerpts] = useState<LegacyHistoricalExcerpt[]>([])
  const [reportsLoading, setReportsLoading] = useState(false)
  const [reportsLoadingMore, setReportsLoadingMore] = useState(false)
  const [reportsError, setReportsError] = useState('')
  const [reportsLoadedOnce, setReportsLoadedOnce] = useState(false)

  // N1 Read-only events list & detail state (zero external network calls)
  const [eventView, setEventView] = useState<NewsEventView>('mainstream')
  const [eventMatchedOnly, setEventMatchedOnly] = useState(false)
  const [eventsPage, setEventsPage] = useState<NewsEventsPageResponse | null>(null)
  const [eventItems, setEventItems] = useState<ResearchEventSummary[]>([])
  const [eventsLoading, setEventsLoading] = useState(false)
  const [eventsLoadingMore, setEventsLoadingMore] = useState(false)
  const [eventsError, setEventsError] = useState('')
  const [selectedEventId, setSelectedEventId] = useState<string | null>(null)
  const [eventDetail, setEventDetail] = useState<ResearchEventDetailResponse | null>(null)
  const [eventDetailLoading, setEventDetailLoading] = useState(false)
  const [eventDetailError, setEventDetailError] = useState('')

  // N2 Explicit SEC refresh & on-demand safe body fetch states (never auto-triggered!)
  const [secRefreshProfileId, setSecRefreshProfileId] = useState('')
  const [secRefreshing, setSecRefreshing] = useState(false)
  const [secRefreshNotice, setSecRefreshNotice] = useState('')
  const [secRefreshError, setSecRefreshError] = useState('')
  const [bodyLoadingId, setBodyLoadingId] = useState<string | null>(null)
  const [bodyFetchError, setBodyFetchError] = useState('')

  // N4 Cost-ordered source expansion states (all local read-only on load!)
  const [macroIndicators, setMacroIndicators] = useState<MacroIndicatorsResponse | null>(null)
  const [macroCalendar, setMacroCalendar] = useState<MacroCalendarResponse | null>(null)
  const [cnFundsOverview, setCnFundsOverview] = useState<CnFundOverviewResponse | null>(null)
  const [cryptoContext, setCryptoContext] = useState<CryptoContextResponse | null>(null)
  const [macroSeriesFilter, setMacroSeriesFilter] = useState<string>('')
  const [sourcesLoading, setSourcesLoading] = useState(false)
  const [sourcesError, setSourcesError] = useState('')
  const [sourcesNotice, setSourcesNotice] = useState('')
  const [macroRefreshing, setMacroRefreshing] = useState(false)
  const [calendarSyncing, setCalendarSyncing] = useState(false)
  const [cnFundRefreshingCode, setCnFundRefreshingCode] = useState<string | null>(null)

  // Clipboard copy feedback
  const [copiedId, setCopiedId] = useState('')

  // Concurrency guards & owner-change detection
  const overviewSeqRef = useRef(0)
  const reportsSeqRef = useRef(0)
  const eventsSeqRef = useRef(0)
  const eventDetailSeqRef = useRef(0)
  const ownerFpRef = useRef<string | null>(null)
  const mismatchReloadedRef = useRef<string | null>(null)
  const copyTimerRef = useRef<number | null>(null)
  const secPollCancelledRef = useRef(false)

  const insightsKeySig = useMemo(() => buildInsightsKeySignature(insights), [insights])

  const resetForOwnerSwitch = useCallback(() => {
    setSelectedCurrency('')
    setSelectedTag('')
    setExpandedAssetKey(null)
    setDrawerState(null)
    setProfileNotice('')
    setOverview(null)
    setOverviewError('')
    setReportItems([])
    setReportTotal(0)
    setReportHasMore(false)
    setReportNextCursor(null)
    setLegacyExcerpts([])
    setReportsError('')
    setReportsLoadedOnce(false)
    setEventsPage(null)
    setEventItems([])
    setEventsError('')
    setSelectedEventId(null)
    setEventDetail(null)
    setEventDetailError('')
    setSecRefreshProfileId('')
    setSecRefreshing(false)
    setSecRefreshNotice('')
    setSecRefreshError('')
    setBodyLoadingId(null)
    setBodyFetchError('')
    setMacroIndicators(null)
    setMacroCalendar(null)
    setCnFundsOverview(null)
    setCryptoContext(null)
    setSourcesError('')
    setSourcesNotice('')
    setThresholds({
      warnPct: DEFAULT_CONCENTRATION_THRESHOLDS.warnPct,
      highPct: DEFAULT_CONCENTRATION_THRESHOLDS.highPct,
    })
    setWarnDraft(String(DEFAULT_CONCENTRATION_THRESHOLDS.warnPct))
    setHighDraft(String(DEFAULT_CONCENTRATION_THRESHOLDS.highPct))
    setThresholdError('')
    setShowThresholdEditor(false)
    mismatchReloadedRef.current = null
  }, [])

  const applyOwnerFingerprint = useCallback(
    (nextFp: string | undefined): boolean => {
      if (!nextFp) return false
      const changed = ownerFpRef.current !== null && ownerFpRef.current !== nextFp
      if (changed) {
        resetForOwnerSwitch()
      }
      ownerFpRef.current = nextFp
      return changed
    },
    [resetForOwnerSwitch],
  )

  const fetchReports = useCallback(
    async (cursor?: string | null) => {
      const seq = ++reportsSeqRef.current
      const append = Boolean(cursor)
      if (append) {
        setReportsLoadingMore(true)
      } else {
        setReportsLoading(true)
      }
      setReportsError('')
      try {
        const qs = new URLSearchParams({ limit: '30' })
        if (cursor) qs.set('cursor', cursor)
        const page = await api<ResearchReportsPage>(`/research/reports?${qs.toString()}`)
        if (seq !== reportsSeqRef.current) return
        applyOwnerFingerprint(page.owner_fingerprint)
        setReportItems((prev) => {
          if (!append) return page.items
          const seen = new Set(prev.map((item) => item.id))
          const extra = page.items.filter((item) => !seen.has(item.id))
          return [...prev, ...extra]
        })
        setReportTotal(page.total)
        setReportHasMore(page.has_more)
        setReportNextCursor(page.next_cursor)
        setLegacyExcerpts(page.legacy_excerpts ?? [])
        setReportsLoadedOnce(true)
      } catch (err) {
        if (seq !== reportsSeqRef.current) return
        setReportsError(parseApiError(err).message)
      } finally {
        if (seq === reportsSeqRef.current) {
          setReportsLoading(false)
          setReportsLoadingMore(false)
        }
      }
    },
    [applyOwnerFingerprint],
  )

  const fetchOverview = useCallback(async () => {
    const seq = ++overviewSeqRef.current
    setOverviewLoading(true)
    setOverviewError('')
    try {
      const data = await api<NewsOverview>('/news/overview')
      if (seq !== overviewSeqRef.current) return
      const ownerChanged = applyOwnerFingerprint(data.owner_fingerprint)
      setOverview(data)
      setOverviewError('')
      if (ownerChanged) {
        void fetchReports(null)
      }
    } catch (err) {
      if (seq !== overviewSeqRef.current) return
      setOverviewError(parseApiError(err).message)
    } finally {
      if (seq === overviewSeqRef.current) {
        setOverviewLoading(false)
      }
    }
  }, [applyOwnerFingerprint, fetchReports])

  const fetchEvents = useCallback(
    async (cursor?: string | null) => {
      const seq = ++eventsSeqRef.current
      const append = Boolean(cursor)
      if (append) {
        setEventsLoadingMore(true)
      } else {
        setEventsLoading(true)
      }
      setEventsError('')
      try {
        const qs = buildNewsEventsQueryString({
          view: eventView,
          currency: selectedCurrency || undefined,
          matchedOnly: eventMatchedOnly,
          limit: 20,
          cursor,
        })
        const page = await api<NewsEventsPageResponse>(`/news/events?${qs}`)
        if (seq !== eventsSeqRef.current) return
        applyOwnerFingerprint(page.owner_fingerprint)
        setEventsPage(page)
        setEventItems((prev) => {
          if (!append) return page.items
          const seen = new Set(prev.map((item) => item.id))
          const extra = page.items.filter((item) => !seen.has(item.id))
          return [...prev, ...extra]
        })
      } catch (err) {
        if (seq !== eventsSeqRef.current) return
        setEventsError(parseApiError(err).message)
      } finally {
        if (seq === eventsSeqRef.current) {
          setEventsLoading(false)
          setEventsLoadingMore(false)
        }
      }
    },
    [applyOwnerFingerprint, eventMatchedOnly, eventView, selectedCurrency],
  )

  const openEventDetail = useCallback(
    async (eventId: string) => {
      if (selectedEventId === eventId && eventDetail?.event.id === eventId) {
        setSelectedEventId(null)
        setEventDetail(null)
        setEventDetailError('')
        return
      }
      const seq = ++eventDetailSeqRef.current
      setSelectedEventId(eventId)
      setEventDetail(null)
      setEventDetailLoading(true)
      setEventDetailError('')
      try {
        const curQs = selectedCurrency ? `?currency=${encodeURIComponent(selectedCurrency)}` : ''
        const detail = await api<ResearchEventDetailResponse>(
          `/news/events/${encodeURIComponent(eventId)}${curQs}`,
        )
        if (seq !== eventDetailSeqRef.current) return
        applyOwnerFingerprint(detail.owner_fingerprint)
        setEventDetail(detail)
      } catch (err) {
        if (seq !== eventDetailSeqRef.current) return
        setEventDetailError(parseApiError(err).message)
      } finally {
        if (seq === eventDetailSeqRef.current) {
          setEventDetailLoading(false)
        }
      }
    },
    [applyOwnerFingerprint, eventDetail?.event.id, selectedCurrency, selectedEventId],
  )

  const fetchN4Sources = useCallback(
    async (seriesOverride?: string) => {
      setSourcesLoading(true)
      setSourcesError('')
      try {
        const effSeries = seriesOverride !== undefined ? seriesOverride : macroSeriesFilter
        const [ind, cal, cn, cry] = await Promise.all([
          fetchMacroIndicatorsApi(),
          fetchMacroCalendarApi(effSeries || undefined),
          fetchCnFundsOverviewApi(),
          fetchCryptoContextApi(),
        ])
        applyOwnerFingerprint(ind.owner_fingerprint)
        setMacroIndicators(ind)
        setMacroCalendar(cal)
        setCnFundsOverview(cn)
        setCryptoContext(cry)
      } catch (err) {
        setSourcesError(parseApiError(err).message)
      } finally {
        setSourcesLoading(false)
      }
    },
    [applyOwnerFingerprint, macroSeriesFilter],
  )

  const handleRefreshMacroIndicators = useCallback(async () => {
    setMacroRefreshing(true)
    setSourcesError('')
    setSourcesNotice('')
    try {
      const res = await refreshMacroIndicatorsApi()
      setMacroIndicators(res.snapshot)
      const warnText = res.warnings.length > 0 ? `（提示：${res.warnings.join('；')}）` : ''
      setSourcesNotice(`宏观指标日线缓存已更新${warnText}`)
      const cry = await fetchCryptoContextApi()
      setCryptoContext(cry)
    } catch (err) {
      setSourcesError(parseApiError(err).message)
    } finally {
      setMacroRefreshing(false)
    }
  }, [])

  const handleSyncMacroCalendar = useCallback(async () => {
    setCalendarSyncing(true)
    setSourcesError('')
    setSourcesNotice('')
    try {
      const res = await syncMacroCalendarApi()
      setSourcesNotice(
        `已从本地 data/macro_calendar.json 同步 ${res.synced_events} 条宏观日程（新增 ${res.created_events}、更新 ${res.updated_events}，零外网请求）。`,
      )
    } catch (err) {
      setSourcesError(parseApiError(err).message)
    } finally {
      setCalendarSyncing(false)
    }
  }, [])

  const handleRefreshCnFund = useCallback(async (fundCode: string) => {
    setCnFundRefreshingCode(fundCode)
    setSourcesError('')
    setSourcesNotice('')
    try {
      const res = await refreshCnFundApi(fundCode)
      const pagesTxt = res.pages_fetched ? `（翻页 ${res.pages_fetched} 页）` : ''
      if (res.ok) {
        const warnTxt = res.warnings.length > 0 ? `；提示：${res.warnings.join('；')}` : ''
        setSourcesNotice(
          `基金 ${fundCode} 白名单披露刷新完成${pagesTxt}：新增 ${res.ingested_items} 条、去重 ${res.deduplicated_items} 条，已到达覆盖边界并更新水位${warnTxt}。`,
        )
      } else if (res.partial_coverage) {
        setSourcesError(
          res.error_message ||
            `基金 ${fundCode} 仅部分覆盖${pagesTxt}（新增 ${res.ingested_items} 条），未到达 90 天边界，已保留旧成功水位。`,
        )
      } else {
        setSourcesError(res.error_message || `基金 ${fundCode} 刷新失败，请通过证监会官网人工核验。`)
      }
      const updated = await fetchCnFundsOverviewApi()
      setCnFundsOverview(updated)
    } catch (err) {
      setSourcesError(parseApiError(err).message)
    } finally {
      setCnFundRefreshingCode(null)
    }
  }, [])

  // Load N4 local read-only sources when switching to `sources` tab (zero external network calls)
  useEffect(() => {
    if (activeTab !== 'sources') return
    void ledgerVersion
    let cancelled = false
    const timer = window.setTimeout(() => {
      if (!cancelled) void fetchN4Sources()
    }, 0)
    return () => {
      cancelled = true
      window.clearTimeout(timer)
    }
  }, [activeTab, fetchN4Sources, ledgerVersion])

  // Load N1 events when switching to events tab or changing filters/ledger version
  useEffect(() => {
    if (activeTab !== 'events') return
    void ledgerVersion
    let cancelled = false
    const timer = window.setTimeout(() => {
      if (!cancelled) void fetchEvents(null)
    }, 0)
    return () => {
      cancelled = true
      window.clearTimeout(timer)
    }
  }, [activeTab, fetchEvents, ledgerVersion])

  // Load research overview on mount and whenever dashboard holdings/ledger version changes.
  useEffect(() => {
    void ledgerVersion
    void insightsKeySig
    let cancelled = false
    const timer = window.setTimeout(() => {
      if (!cancelled) void fetchOverview()
    }, 0)
    return () => {
      cancelled = true
      window.clearTimeout(timer)
    }
  }, [fetchOverview, ledgerVersion, insightsKeySig])

  // Load personal report archive on mount (and when ledger version changes if already loaded).
  useEffect(() => {
    void ledgerVersion
    let cancelled = false
    const timer = window.setTimeout(() => {
      if (!cancelled) void fetchReports(null)
    }, 0)
    return () => {
      cancelled = true
      window.clearTimeout(timer)
    }
  }, [fetchReports, ledgerVersion])

  // Clear copy feedback timer & cancel any active SEC job polling on unmount.
  useEffect(() => {
    secPollCancelledRef.current = false
    return () => {
      secPollCancelledRef.current = true
      if (copyTimerRef.current != null) {
        window.clearTimeout(copyTimerRef.current)
      }
    }
  }, [])

  // Detect key mismatch between dashboard/all and /api/news/overview and reload ONCE.
  useEffect(() => {
    if (!insights || !overview || overviewLoading) return
    if (!hasOverviewKeyMismatch(insights, overview)) {
      mismatchReloadedRef.current = null
      return
    }
    const token = `${ledgerVersion ?? ''}:${insightsKeySig}`
    if (mismatchReloadedRef.current === token) return
    mismatchReloadedRef.current = token
    void (async () => {
      try {
        await onReloadDashboard()
      } catch {
        // Reload error is surfaced by parent dashboard toast; still re-fetch overview once.
      }
      await fetchOverview()
    })()
  }, [insights, overview, overviewLoading, ledgerVersion, insightsKeySig, onReloadDashboard, fetchOverview])

  const defaultCurrency = useMemo(
    () => pickDefaultNewsCurrency(currencies, preferredCurrency),
    [currencies, preferredCurrency],
  )

  const activeCurrency = useMemo(() => {
    if (!currencies.length) return null
    if (selectedCurrency) {
      const chosen = currencies.find((c) => c.currency === selectedCurrency)
      if (chosen) return chosen
    }
    return currencies.find((c) => c.currency === defaultCurrency) ?? currencies[0]
  }, [currencies, selectedCurrency, defaultCurrency])

  const holdingAssetsByKey = useMemo(() => {
    const map = new Map<string, PortfolioAsset>()
    for (const asset of holdingView?.assets ?? []) {
      map.set(asset.key, asset)
    }
    return map
  }, [holdingView])

  const positionsByInstrumentKey = useMemo(() => {
    const map = new Map<string, ViewPosition[]>()
    for (const pos of holdingView?.positions ?? []) {
      if (!pos.instrument_key) continue
      const list = map.get(pos.instrument_key)
      if (list) {
        list.push(pos)
      } else {
        map.set(pos.instrument_key, [pos])
      }
    }
    return map
  }, [holdingView])

  const activeOverviewCurrency = useMemo(() => {
    if (!activeCurrency || !overview) return null
    return overview.currencies.find((c) => c.currency === activeCurrency.currency) ?? null
  }, [activeCurrency, overview])

  const effectiveProfilesByKey = useMemo(
    () => ({ ...(profilesByKey ?? {}), ...(overview?.profiles_by_key ?? {}) }),
    [profilesByKey, overview?.profiles_by_key],
  )

  const secConfirmedProfiles = useMemo(() => {
    const byId = new Map<string, ResearchProfile>()
    for (const p of Object.values(effectiveProfilesByKey)) {
      if (p?.id && p.sec_binding?.confirmed && p.sec_binding?.cik) {
        byId.set(p.id, p)
      }
    }
    for (const p of overview?.unmatched_profiles ?? []) {
      if (p?.id && p.sec_binding?.confirmed && p.sec_binding?.cik) {
        byId.set(p.id, p)
      }
    }
    return Array.from(byId.values())
  }, [effectiveProfilesByKey, overview?.unmatched_profiles])

  const selectedSecProfile = useMemo(() => {
    if (!secConfirmedProfiles.length) return null
    if (secRefreshProfileId) {
      const hit = secConfirmedProfiles.find((p) => p.id === secRefreshProfileId)
      if (hit) return hit
    }
    return secConfirmedProfiles[0]
  }, [secConfirmedProfiles, secRefreshProfileId])

  const handleTriggerSecRefresh = useCallback(async () => {
    if (!selectedSecProfile || secRefreshing) return
    setSecRefreshing(true)
    setSecRefreshError('')
    setSecRefreshNotice(
      `已提交「${selectedSecProfile.display_name}」（CIK ${selectedSecProfile.sec_binding?.cik}）的 SEC 公告刷新任务…`,
    )
    try {
      const job = await triggerProfileSecRefreshApi(selectedSecProfile.id, {
        lookback_days: 90,
        overlap_days: 7,
        force: true,
      })
      let latest = job
      for (let i = 0; i < 40; i += 1) {
        if (secPollCancelledRef.current) return
        if (
          latest.status === 'succeeded' ||
          latest.status === 'partial' ||
          latest.status === 'failed' ||
          latest.status === 'cancelled'
        ) {
          break
        }
        await new Promise((resolve) => window.setTimeout(resolve, 600))
        if (secPollCancelledRef.current) return
        latest = await fetchResearchJobApi(job.id)
      }
      if (secPollCancelledRef.current) return
      if (latest.status === 'succeeded') {
        const s = latest.result_summary ?? {}
        const ingested = Number(s.ingested_items ?? 0)
        const dedup = Number(s.deduplicated_items ?? 0)
        setSecRefreshNotice(
          `SEC 刷新完成（${selectedSecProfile.display_name}）：新增 ${ingested} 条、去重 ${dedup} 条申报索引（覆盖窗口 ${String(s.window_from ?? '')} ~ ${String(s.window_to ?? '')}）。`,
        )
        await fetchEvents(null)
      } else if (latest.status === 'queued' || latest.status === 'running') {
        setSecRefreshNotice(
          latest.error_message ||
            'SEC 刷新任务仍在后台排队或等待限流退避（未推进旧成功水位），稍后可点击「刷新列表」查看结果。',
        )
      } else {
        setSecRefreshError(latest.error_message || `SEC 刷新未完成（状态：${latest.status}），已保留旧成功水位。`)
        await fetchEvents(null)
      }
    } catch (err) {
      if (!secPollCancelledRef.current) {
        setSecRefreshError(parseApiError(err).message)
      }
    } finally {
      if (!secPollCancelledRef.current) {
        setSecRefreshing(false)
      }
    }
  }, [fetchEvents, secRefreshing, selectedSecProfile])

  const handleFetchEvidenceBody = useCallback(async (itemId: string, force = false) => {
    setBodyLoadingId(itemId)
    setBodyFetchError('')
    try {
      const res = await fetchEvidenceBodyApi(itemId, force)
      setEventDetail((prev) => {
        if (!prev) return prev
        return {
          ...prev,
          evidences: prev.evidences.map((item) =>
            item.id === itemId
              ? {
                  ...item,
                  body_status: res.body_status,
                  body_excerpt: res.body_excerpt,
                  body_fetched_at: res.body_fetched_at,
                  body_truncated: res.body_truncated,
                  body_issues: res.body_issues,
                }
              : item,
          ),
        }
      })
    } catch (err) {
      setBodyFetchError(parseApiError(err).message)
    } finally {
      setBodyLoadingId(null)
    }
  }, [])

  const currencyTags = useMemo(() => {
    if (!activeCurrency) return []
    const set = new Set<string>()
    for (const asset of activeCurrency.assets) {
      const prof = effectiveProfilesByKey[asset.key]
      for (const tag of prof?.tags ?? []) {
        if (tag) set.add(tag)
      }
    }
    return [...set].sort()
  }, [activeCurrency, effectiveProfilesByKey])

  const effectiveSelectedTag = selectedTag && currencyTags.includes(selectedTag) ? selectedTag : ''

  const displayedWatchlistAssets = useMemo(() => {
    if (!activeCurrency) return []
    if (!effectiveSelectedTag) return activeCurrency.assets
    return activeCurrency.assets.filter((asset) =>
      (effectiveProfilesByKey[asset.key]?.tags ?? []).includes(effectiveSelectedTag),
    )
  }, [activeCurrency, effectiveSelectedTag, effectiveProfilesByKey])

  const unmatchedProfiles = overview?.unmatched_profiles ?? []

  const activeAlerts = useMemo(() => {
    if (!activeCurrency) return []
    return buildCurrencyAlerts(activeCurrency, thresholds, effectiveProfilesByKey)
  }, [activeCurrency, thresholds, effectiveProfilesByKey])

  const missingEntryAssets = useMemo(() => {
    if (!activeCurrency || !overview) return []
    return activeCurrency.assets.filter((asset) => {
      const info = overview.assets_by_key[asset.key]
      return info ? !info.has_research_entry : false
    })
  }, [activeCurrency, overview])

  function handleSelectCurrency(cur: string) {
    setSelectedCurrency(cur)
    setSelectedTag('')
    setExpandedAssetKey(null)
    onSelectCurrency?.(cur)
    // Preserve activeTab when switching currencies.
  }

  function handleAlertNavigate(target: NewsAlertTarget) {
    if (target.kind === 'positions') {
      onOpenPositions(target.assetKey)
    } else {
      onOpenInsights(target.currency)
    }
  }

  async function handleRefreshLocal() {
    setReloadingAll(true)
    try {
      await Promise.all([
        onReloadDashboard(),
        fetchOverview(),
        fetchReports(null),
        ...(activeTab === 'events' ? [fetchEvents(null)] : []),
      ])
    } finally {
      setReloadingAll(false)
    }
  }

  async function handleCopyCode(copyKey: string, code: string) {
    try {
      await navigator.clipboard.writeText(code)
      setCopiedId(copyKey)
      if (copyTimerRef.current != null) window.clearTimeout(copyTimerRef.current)
      copyTimerRef.current = window.setTimeout(() => setCopiedId(''), 1800)
    } catch {
      // Clipboard API may be unavailable in restricted contexts; code remains selectable inline.
    }
  }

  function applyThresholds(e: React.FormEvent) {
    e.preventDefault()
    const w = Number(warnDraft.trim())
    const h = Number(highDraft.trim())
    if (!Number.isFinite(w) || !Number.isFinite(h) || w <= 0 || h <= 0 || w >= 100 || h > 100) {
      setThresholdError('请输入 1 至 100 之间的有效百分比。')
      return
    }
    if (w >= h) {
      setThresholdError('提示阈值须小于高警示阈值（例如 30% 与 50%）。')
      return
    }
    setThresholds({ warnPct: w, highPct: h })
    setThresholdError('')
    setShowThresholdEditor(false)
  }

  function resetThresholds() {
    setThresholds({
      warnPct: DEFAULT_CONCENTRATION_THRESHOLDS.warnPct,
      highPct: DEFAULT_CONCENTRATION_THRESHOLDS.highPct,
    })
    setWarnDraft(String(DEFAULT_CONCENTRATION_THRESHOLDS.warnPct))
    setHighDraft(String(DEFAULT_CONCENTRATION_THRESHOLDS.highPct))
    setThresholdError('')
  }

  function renderResearchEntryItem(entry: ResearchEntry, keyPrefix: string, idx: number) {
    const canOpen = isRenderableExternalHttpsUrl(entry.url)
    const copyId = `${keyPrefix}:${idx}`
    return (
      <div className="news-entry-card" key={`${keyPrefix}:${entry.url}:${idx}`}>
        <div className="news-entry-head">
          <div className="news-entry-title-group">
            <strong>{entry.institution}</strong>
            <span className={tierBadgeClass(entry.entry_tier)}>{entry.tier_label}</span>
            <span className="pill">{entry.entry_level_label}</span>
            <span className="pill">{entry.access_mode_label} · 不计为已抓取</span>
          </div>
          {canOpen ? (
            <a
              className="secondary compact-btn news-ext-link"
              href={entry.url}
              target="_blank"
              rel="noopener noreferrer"
            >
              打开核验 ↗
            </a>
          ) : (
            <span className="pill warn">链接未通过安全校验</span>
          )}
        </div>
        <p className="news-entry-scope">{entry.scope}</p>
        {entry.copy_code && (
          <div className="news-copy-bar">
            <span className="news-copy-label">
              检索代码：<code className="mono news-code-chip">{entry.copy_code}</code>
            </span>
            <button
              type="button"
              className="link-edit-btn"
              onClick={() => void handleCopyCode(copyId, entry.copy_code!)}
            >
              {copiedId === copyId ? '已复制' : '复制代码'}
            </button>
          </div>
        )}
        {entry.search_hint && <small className="news-search-hint">检索提示：{entry.search_hint}</small>}
        {entry.provenance.length > 0 && (
          <small className="news-provenance">归属：{entry.provenance.join(' · ')}</small>
        )}
      </div>
    )
  }

  function renderExpandedAssetDetail(asset: InsightAsset, research: AssetResearchInfo | undefined) {
    const hvAsset = holdingAssetsByKey.get(asset.key)
    const sourceRows = positionsByInstrumentKey.get(asset.key) ?? asset.rows
    const refLinks = research?.research_entries ?? []
    const mktLinks = research?.market_links ?? []
    const boundProfile = effectiveProfilesByKey[asset.key] ?? research?.profile ?? null
    const curUnit = asset.currency

    return (
      <div className="news-detail-drawer">
        {/* Research Profile, Tags & Bookmarks Action Bar */}
        <div className="news-profile-bar">
          <div className="news-profile-bar-info">
            {boundProfile ? (
              <>
                <strong>档案：{boundProfile.display_name}</strong>
                <span className="pill green">v{boundProfile.version}</span>
                {boundProfile.manual_locks?.display_name && <span className="pill">手动名称锁定</span>}
                {boundProfile.pending_suggestions?.display_name && (
                  <span className="pill warn">有外部名称建议</span>
                )}
                {boundProfile.tags.map((tag) => (
                  <span className="pill" key={tag}>
                    #{tag}
                  </span>
                ))}
              </>
            ) : (
              <span className="muted">尚未绑定研究档案（可补充正式名称、标签与个人 HTTPS 书签）</span>
            )}
          </div>
          <div className="action-group">
            <button
              type="button"
              className="secondary compact-btn"
              onClick={() =>
                setDrawerState({
                  profile: boundProfile,
                  asset: hvAsset ?? null,
                  initialTab: 'profile',
                })
              }
            >
              {boundProfile ? '编辑档案 / 名称' : '新建研究档案'}
            </button>
            {boundProfile && (
              <>
                <button
                  type="button"
                  className="secondary compact-btn"
                  onClick={() =>
                    setDrawerState({
                      profile: boundProfile,
                      asset: hvAsset ?? null,
                      initialTab: 'preferences',
                    })
                  }
                >
                  标签 ({boundProfile.tags.length}) 与书签 ({boundProfile.bookmarks.length})
                </button>
                <button
                  type="button"
                  className="text-button"
                  onClick={() =>
                    setDrawerState({
                      profile: boundProfile,
                      asset: hvAsset ?? null,
                      initialTab: 'rebind',
                    })
                  }
                >
                  换绑资产键
                </button>
              </>
            )}
          </div>
        </div>

        <div className="news-detail-grid">
          {/* Left column: Sources & holding provenance */}
          <div className="news-detail-col">
            <div className="news-detail-col-head">
              <strong>来源明细（{sourceRows.length} 笔）</strong>
              <button
                type="button"
                className="text-button"
                onClick={() => onOpenPositions(asset.key)}
              >
                前往「我的组合」定位 →
              </button>
            </div>
            <div className="insight-row-list">
              {sourceRows.map((row) => {
                const rqBadge = referenceQuoteBadge(row)
                const matchingInsightRow = asset.rows.find(
                  (r) => r.account_id === row.account_id && r.symbol === row.symbol && r.source === row.source,
                )
                return (
                  <div className="insight-subrow" key={`${row.account_id}:${row.symbol}:${row.source}`}>
                    <div className="insight-subrow-main">
                      <strong>{sourceDisplayLabel(row)}</strong>
                      <span className={`pill ${row.needs_choice ? 'warn' : row.source === 'manual' ? 'green' : ''}`}>
                        {row.needs_choice ? '冲突·待确认' : row.source === 'manual' ? '生效：手填' : '生效：账单'}
                      </span>
                      {row.symbol !== asset.symbol && <small>原始代码 {row.symbol}</small>}
                      {rqBadge && <span className={`pill ${rqBadge.tone}`}>{rqBadge.label}</span>}
                    </div>
                    <div className="insight-subrow-stats">
                      <span>
                        市值：{row.value != null ? `${formatFlexibleNumber(row.value, 4)} ${row.currency}` : '缺价'}
                      </span>
                      <span>估值时间：{formatDateTime(row.as_of)}</span>
                      {matchingInsightRow && (
                        <span className={matchingInsightRow.holding_pnl_included ? pnlClass(row.profit) : 'muted'}>
                          {matchingInsightRow.holding_pnl_included
                            ? `持有浮盈亏 ${formatSigned(row.profit, 2)}`
                            : `未纳入浮盈亏：${matchingInsightRow.holding_pnl_reason}`}
                        </span>
                      )}
                      {!matchingInsightRow && row.profit != null && (
                        <span>
                          收益：{formatSigned(row.profit, 2)}（{PROFIT_KIND_LABELS[row.profit_kind] ?? row.profit_kind}）
                        </span>
                      )}
                    </div>
                    {(row.reference_quote?.error || row.reference_quote?.stale || row.note) && (
                      <div className="insight-subrow-evidence">
                        {row.reference_quote?.error && (
                          <small className="conflict-tag">参考价核验失败：{row.reference_quote.error}</small>
                        )}
                        {!row.reference_quote?.error && row.reference_quote?.stale && (
                          <small className="conflict-tag">
                            {row.reference_quote.freshness || '参考价已过期，未用于估算与对账'}
                          </small>
                        )}
                        {row.note && <small>备注：{row.note}</small>}
                      </div>
                    )}
                  </div>
                )
              })}
            </div>
            <div className="news-meta-foot">
              <span>聚合键：<code className="mono">{asset.key}</code></span>
              {hvAsset?.has_quote_reconciliation_issue && (
                <span className="pill warn">存在行情对账偏差</span>
              )}
              <button
                type="button"
                className="text-button"
                onClick={() => onOpenInsights(curUnit)}
              >
                在「组合透视」查看 {curUnit} →
              </button>
            </div>
          </div>

          {/* Right column: Verified research entries, market links & gap reason */}
          <div className="news-detail-col">
            <div className="news-detail-col-head">
              <strong>研究与核验入口</strong>
              <span className={`pill ${refreshStatusMeta(research?.refresh_status, research?.refresh_status_label).tone}`}>
                {refreshStatusMeta(research?.refresh_status, research?.refresh_status_label).label}
              </span>
            </div>

            {overviewError && !research && (
              <div className="info-note">
                研究入口接口暂不可用，请点击上方「重试」刷新；本地持仓明细仍可正常核查。
              </div>
            )}

            {research && refLinks.length > 0 && (
              <div className="news-entry-list">
                {refLinks.map((entry, idx) => renderResearchEntryItem(entry, asset.key, idx))}
              </div>
            )}

            {research && refLinks.length === 0 && (
              <div className="news-gap-box">
                <strong>当前无公开研究入口</strong>
                <p>{research.gap_reason || '尚未配置该标的的已验证公开研究入口，禁止构造未经验证的直达外链。'}</p>
                <div className="action-group">
                  <button
                    type="button"
                    className="secondary compact-btn"
                    onClick={() => onOpenPositions(asset.key)}
                  >
                    前往「我的组合」补充分类 / 市场或行情链接 →
                  </button>
                </div>
              </div>
            )}

            {mktLinks.length > 0 && (
              <div className="news-market-links-section">
                <div className="news-sublabel">已有行情链接（不自动订阅）</div>
                <div className="news-entry-list">
                  {mktLinks.map((entry, idx) => renderResearchEntryItem(entry, `${asset.key}:mkt`, idx))}
                </div>
              </div>
            )}

            {research?.auto_fetch_boundary && (
              <p className="muted news-boundary-note">边界说明：{research.auto_fetch_boundary}</p>
            )}
          </div>
        </div>
      </div>
    )
  }

  function renderWatchlistTab() {
    if (!hasUnifiedView) {
      return (
        <section className="card">
          <div className="empty">
            <h3>组合数据暂不可用</h3>
            <p>
              当前未加载到统一持仓视图（portfolio_insights / holding_view），暂无法生成持仓观察清单。你仍可切换至「研究档案」浏览已保存的历史报告。
            </p>
            <div className="action-group empty-actions">
              <button
                type="button"
                className="primary"
                disabled={reloadingAll}
                onClick={() => void handleRefreshLocal()}
              >
                {reloadingAll ? '正在重试…' : '重试加载'}
              </button>
              <button type="button" className="secondary" onClick={() => setActiveTab('archives')}>
                查看研究档案
              </button>
            </div>
          </div>
        </section>
      )
    }

    if (!activeCurrency) {
      return (
        <section className="card">
          <div className="empty">
            <h3>暂无生效持仓</h3>
            <p>
              当前投资账户还没有生效的手动或账单持仓；你仍可前往「研究档案」查看历史报告，或在「我的组合」录入持仓后回来核查信源。
            </p>
            <div className="action-group empty-actions">
              <button type="button" className="primary" onClick={() => onOpenPositions()}>
                前往「我的组合」录入持仓
              </button>
              <button type="button" className="secondary" onClick={onOpenUpload}>
                前往导入中心上传账单
              </button>
              <button type="button" className="secondary" onClick={() => setActiveTab('archives')}>
                浏览研究档案
              </button>
            </div>
          </div>
        </section>
      )
    }

    const curUnit = activeCurrency.currency
    const denom = parseExactDecimal(activeCurrency.valued_market_value)
    const denomPositive = Boolean(denom && denom.unscaled > 0n)
    const coverage = activeOverviewCurrency?.coverage ?? {
      effective_asset_count: activeCurrency.total_asset_count,
      confirmed_identity_count: activeCurrency.assets.filter((a) => a.confirmed).length,
      with_research_link_count: 0,
      refreshable_count: 0,
    }

    return (
      <>
        {/* Research overview failure banner (non-blocking: holdings list remains fully usable) */}
        {overviewError && (
          <div className="conflict-banner news-error-banner" role="alert">
            <div>
              <strong>研究入口服务暂时不可用</strong>
              <p>
                {overviewError}。以下持仓观察清单、集中度与数据缺口仍基于已加载的组合数据正常展示。
              </p>
            </div>
            <button
              type="button"
              className="secondary compact-btn"
              disabled={overviewLoading}
              onClick={() => void fetchOverview()}
            >
              {overviewLoading ? '重试中…' : '重试研究入口'}
            </button>
          </div>
        )}

        {/* Per-currency coverage summary (N / M / L / F) */}
        <section className="card news-coverage-card">
          <div className="section-heading wrap-heading">
            <div>
              <span className="eyebrow">COVERAGE SUMMARY · {curUnit}</span>
              <h2>信源覆盖概况</h2>
            </div>
            <span className="pill">
              同币种去重口径 · 现金 {formatFlexibleNumber(activeCurrency.cash, 4)} {curUnit} 不计入证券资产
            </span>
          </div>
          <div className="news-coverage-grid">
            <div className="news-coverage-stat">
              <span>有效资产</span>
              <strong>{coverage.effective_asset_count}</strong>
              <small>当前 {curUnit} 去重资产数</small>
            </div>
            <div className="news-coverage-stat">
              <span>已确认身份</span>
              <strong>{coverage.confirmed_identity_count}</strong>
              <small>已形成规范市场标识</small>
            </div>
            <div className="news-coverage-stat">
              <span>有研究链接</span>
              <strong>{overview ? coverage.with_research_link_count : '—'}</strong>
              <small>含已验证人工核验入口</small>
            </div>
            <div className="news-coverage-stat">
              <span>可主动刷新</span>
              <strong>{overview ? coverage.refreshable_count : '—'}</strong>
              <small>当前仅启用人工核验与个人书签</small>
            </div>
          </div>
          <p className="muted news-coverage-foot">
            以上四项均按当前去重资产数计算，后三个子集可能重叠；人工外链仅标为「人工核验」，不计为已抓取，也不使用公告条数代表覆盖率。
          </p>
        </section>

        {/* Same-currency alerts & adjustable concentration thresholds */}
        <section className="card">
          <div className="section-heading wrap-heading">
            <div>
              <span className="eyebrow">SAME-CURRENCY ALERTS · {curUnit}</span>
              <h2>同币种持仓提醒</h2>
            </div>
            <div className="action-group">
              <span className="pill">
                集中度阈值：{thresholds.warnPct}% / {thresholds.highPct}%
              </span>
              <button
                type="button"
                className="secondary compact-btn"
                onClick={() => setShowThresholdEditor((prev) => !prev)}
                aria-expanded={showThresholdEditor}
              >
                {showThresholdEditor ? '收起阈值设置' : '调整阈值'}
              </button>
            </div>
          </div>

          {showThresholdEditor && (
            <form className="news-threshold-form" onSubmit={applyThresholds}>
              <label>
                提示阈值（%）
                <input
                  type="number"
                  min="1"
                  max="99"
                  step="any"
                  value={warnDraft}
                  onChange={(e) => {
                    setWarnDraft(e.target.value)
                    setThresholdError('')
                  }}
                />
              </label>
              <label>
                高警示阈值（%）
                <input
                  type="number"
                  min="2"
                  max="100"
                  step="any"
                  value={highDraft}
                  onChange={(e) => {
                    setHighDraft(e.target.value)
                    setThresholdError('')
                  }}
                />
              </label>
              <div className="action-group news-threshold-actions">
                <button type="submit" className="primary compact-btn">
                  应用
                </button>
                <button type="button" className="secondary compact-btn" onClick={resetThresholds}>
                  恢复默认 (30% / 50%)
                </button>
              </div>
              {thresholdError && (
                <p className="error news-threshold-error" role="alert">
                  {thresholdError}
                </p>
              )}
            </form>
          )}

          {activeCurrency.total_asset_count === 0 ? (
            <div className="info-note" style={{ marginBottom: 0 }}>
              {curUnit} 当前仅有现金（{formatFlexibleNumber(activeCurrency.cash, 4)} {curUnit}），无非现金持仓，不产生证券研究入口或集中度比例。
            </div>
          ) : activeAlerts.length === 0 ? (
            <div className="info-note" style={{ marginBottom: 0 }}>
              当前 {curUnit} 持仓未触发集中度阈值或数据缺口提醒（含现金总仓位{' '}
              {formatFlexibleNumber(activeCurrency.total_with_cash, 4)} {curUnit}）。
            </div>
          ) : (
            <div className="news-alert-list">
              {activeAlerts.map((alert) => (
                <div
                  key={alert.id}
                  className={`news-alert-item news-alert-${alert.level}`}
                >
                  <div className="news-alert-body">
                    <span
                      className={`pill ${
                        alert.level === 'high' || alert.level === 'warn' ? 'warn' : ''
                      }`}
                    >
                      {alert.category}
                    </span>
                    <p>{alert.message}</p>
                  </div>
                  <button
                    type="button"
                    className="text-button news-alert-action"
                    onClick={() => handleAlertNavigate(alert.target)}
                  >
                    {alert.actionLabel} →
                  </button>
                </div>
              ))}
            </div>
          )}
        </section>

        {/* Holdings observation list in exact portfolio_insights.currencies[].assets order */}
        <section className="card">
          <div className="section-heading wrap-heading">
            <div>
              <span className="eyebrow">HOLDINGS WATCHLIST · {curUnit}</span>
              <h2>持仓观察清单</h2>
            </div>
            <div className="action-group">
              <span className="pill">
                分母：{denomPositive ? `${curUnit} 已估值持仓（不含现金）` : '分母非正，不显示比例'}
              </span>
              <button
                type="button"
                className="text-button"
                onClick={() => onOpenInsights(curUnit)}
              >
                前往组合透视 →
              </button>
            </div>
          </div>

          {activeCurrency.total_asset_count > 0 && currencyTags.length > 0 && (
            <div className="tag-filter-bar" role="group" aria-label="按研究档案标签筛选">
              <span className="muted">按标签筛选：</span>
              <button
                type="button"
                className={`preset-btn ${effectiveSelectedTag === '' ? 'active' : ''}`}
                onClick={() => setSelectedTag('')}
              >
                全部 ({activeCurrency.assets.length})
              </button>
              {currencyTags.map((tag) => {
                const count = activeCurrency.assets.filter((a) =>
                  (effectiveProfilesByKey[a.key]?.tags ?? []).includes(tag),
                ).length
                return (
                  <button
                    key={tag}
                    type="button"
                    className={`preset-btn ${effectiveSelectedTag === tag ? 'active' : ''}`}
                    onClick={() => setSelectedTag(effectiveSelectedTag === tag ? '' : tag)}
                  >
                    #{tag} ({count})
                  </button>
                )
              })}
            </div>
          )}

          {activeCurrency.total_asset_count === 0 ? (
            <div className="empty compact-empty">
              <h3>{curUnit} 当前仅有现金，暂无可观察持仓</h3>
              <p>只有现金不产生证券研究入口；录入持仓或导入交易记录后自动按资产键对齐展示。</p>
              <div className="action-group empty-actions">
                <button type="button" className="primary" onClick={() => onOpenPositions()}>
                  前往「我的组合」录入持仓
                </button>
              </div>
            </div>
          ) : (
            <div className="news-watchlist">
              <div className="news-watchlist-header" aria-hidden="true">
                <span>代码与名称</span>
                <span>品种和市场</span>
                <span>已知市值</span>
                <span>权重</span>
                <span>持有盈亏 / 覆盖</span>
                <span>信源状态</span>
              </div>

              {displayedWatchlistAssets.map((asset) => {
                const research = overview?.assets_by_key[asset.key]
                const disp = resolveAssetDisplay(asset.symbol, asset.key, effectiveProfilesByKey)
                const expanded = expandedAssetKey === asset.key
                const weightText = denomPositive && asset.weight != null ? formatPct(asset.weight) : '—'
                const showValuedPortionLabel =
                  !activeCurrency.complete_valuation && denomPositive && asset.weight != null
                const rStatus = refreshStatusMeta(research?.refresh_status, research?.refresh_status_label)

                return (
                  <article
                    key={asset.key}
                    className={`news-asset-row ${expanded ? 'expanded' : ''} ${
                      asset.needs_choice ? 'item-conflict' : ''
                    }`}
                  >
                    <button
                      type="button"
                      className="news-asset-trigger"
                      aria-expanded={expanded}
                      onClick={() => setExpandedAssetKey((prev) => (prev === asset.key ? null : asset.key))}
                    >
                      <div className="news-col news-col-symbol">
                        <span className="structure-chevron" aria-hidden="true">
                          {expanded ? '▾' : '▸'}
                        </span>
                        <div className="news-col-content">
                          <div className="news-symbol-line">
                            <b>{disp.symbol}</b>
                            {disp.officialName && disp.officialName !== disp.symbol && (
                              <span className="official-name">{disp.officialName}</span>
                            )}
                            {asset.partial_valuation && <span className="pill warn">仅已知部分</span>}
                            {asset.known_value == null && <span className="pill warn">缺价</span>}
                            {asset.needs_choice && <span className="pill warn">待确认来源</span>}
                            {asset.is_derivative && <span className="pill warn">衍生品</span>}
                            {asset.crypto_tag === 'stock_token' && <span className="pill">股票代币</span>}
                            {asset.row_count > 1 && <span className="pill green">{asset.row_count} 笔来源</span>}
                          </div>
                          {asset.market_symbol && asset.market_symbol !== asset.symbol && (
                            <small className="news-sub-meta">行情代码 {asset.market_symbol}</small>
                          )}
                          {disp.profile && disp.profile.tags.length > 0 && (
                            <div className="inline-tag-strip">
                              {disp.profile.tags.map((tag) => (
                                <span className="pill" key={tag}>
                                  #{tag}
                                </span>
                              ))}
                            </div>
                          )}
                        </div>
                      </div>

                      <div className="news-col news-col-market">
                        <span className="news-mobile-label">品种和市场</span>
                        <div>
                          <b>{categoryLabel(asset.display_category)}</b>
                          <small className="news-sub-meta">
                            {asset.market || '未指定市场'} · {asset.confirmed ? '已确认标识' : '待确认标识'}
                          </small>
                        </div>
                      </div>

                      <div className="news-col news-col-num">
                        <span className="news-mobile-label">已知市值</span>
                        <div>
                          <b>
                            {asset.known_value != null
                              ? `${formatFlexibleNumber(asset.known_value, 4)} ${curUnit}`
                              : '—'}
                          </b>
                          {asset.partial_valuation && (
                            <small className="news-sub-meta">仅已知部分（含 {asset.missing_value_rows} 笔缺价）</small>
                          )}
                          {asset.known_value == null && (
                            <small className="news-sub-meta">缺少估值价格</small>
                          )}
                        </div>
                      </div>

                      <div className="news-col news-col-num">
                        <span className="news-mobile-label">权重</span>
                        <div>
                          <b>{weightText}</b>
                          {showValuedPortionLabel && (
                            <small className="news-sub-meta">占已估值持仓 {weightText}</small>
                          )}
                        </div>
                      </div>

                      <div className="news-col news-col-num">
                        <span className="news-mobile-label">持有盈亏 / 覆盖</span>
                        <div>
                          <b className={asset.holding_pnl != null ? pnlClass(asset.holding_pnl) : ''}>
                            {asset.holding_pnl != null ? formatSigned(asset.holding_pnl, 2) : '—'}
                          </b>
                          <small className="news-sub-meta">
                            {asset.holding_pnl_status === 'full'
                              ? '持有盈亏全覆盖'
                              : asset.holding_pnl_status === 'partial'
                                ? `部分覆盖 ${formatPct(asset.holding_pnl_coverage)}（${asset.holding_pnl_included_rows}/${asset.row_count} 笔）`
                                : asset.holding_pnl_excluded_reasons[0] || '未覆盖'}
                          </small>
                        </div>
                      </div>

                      <div className="news-col news-col-source">
                        <span className="news-mobile-label">信源状态</span>
                        <div className="news-source-badges">
                          {overviewLoading && !research ? (
                            <span className="pill">读取信源中…</span>
                          ) : research ? (
                            <>
                              <span className={`pill ${research.has_research_entry ? 'green' : 'warn'}`}>
                                {research.has_research_entry
                                  ? `人工入口 ${research.research_entries.length} 个`
                                  : '无研究入口'}
                              </span>
                              <span className={`pill ${rStatus.tone}`}>{rStatus.label}</span>
                              {research.market_links.length > 0 && (
                                <span className="pill">含行情链接</span>
                              )}
                            </>
                          ) : (
                            <span className="pill warn">信源暂不可用</span>
                          )}
                        </div>
                      </div>
                    </button>

                    {expanded && renderExpandedAssetDetail(asset, research)}
                  </article>
                )
              })}
            </div>
          )}
          <div className="card-foot">
            按「组合透视」当前币种原序展示，权重沿用 known_value / total_with_cash（现金已计入仓位）。点击任意资产行展开来源明细、人工核验入口与缺口原因。
          </div>
        </section>

        {/* Dedicated missing-entry assets & gap reasons panel */}
        {activeCurrency.total_asset_count > 0 && overview && (
          <section className="card">
            <div className="section-heading wrap-heading">
              <div>
                <span className="eyebrow">COVERAGE GAPS · {curUnit}</span>
                <h2>无研究入口资产与缺口原因</h2>
              </div>
              <span className={`pill ${missingEntryAssets.length > 0 ? 'warn' : 'green'}`}>
                {missingEntryAssets.length > 0 ? `${missingEntryAssets.length} 项待补全` : '全部已有人工入口'}
              </span>
            </div>

            {missingEntryAssets.length === 0 ? (
              <p className="muted" style={{ margin: 0 }}>
                当前 {curUnit} 全部 {activeCurrency.total_asset_count} 项去重资产均已匹配到已验证的人工核验入口。
              </p>
            ) : (
              <div className="news-gap-list">
                {missingEntryAssets.map((asset) => {
                  const info = overview.assets_by_key[asset.key]
                  const disp = resolveAssetDisplay(asset.symbol, asset.key, effectiveProfilesByKey)
                  return (
                    <div className="news-gap-item" key={asset.key}>
                      <div className="news-gap-item-main">
                        <div className="news-symbol-line">
                          <b>{disp.symbol}</b>
                          {disp.officialName && disp.officialName !== disp.symbol && (
                            <span className="official-name">{disp.officialName}</span>
                          )}
                          <span className="pill">{categoryLabel(asset.display_category)}</span>
                          <span className="pill">{asset.market || '未指定市场'}</span>
                          {info && info.market_links.length > 0 && (
                            <span className="pill">已有行情链接（非公告源）</span>
                          )}
                        </div>
                        <p>{info?.gap_reason || '暂未配置该标的的公开披露模板，禁止构造未经验证的直达链接。'}</p>
                      </div>
                      <button
                        type="button"
                        className="secondary compact-btn"
                        onClick={() => onOpenPositions(asset.key)}
                      >
                        去「我的组合」补全 →
                      </button>
                    </div>
                  )
                })}
              </div>
            )}
          </section>
        )}

        {/* Unmatched research profiles preserved when their bound asset_key disappeared */}
        {unmatchedProfiles.length > 0 && (
          <section className="card">
            <div className="section-heading wrap-heading">
              <div>
                <span className="eyebrow">UNMATCHED RESEARCH PROFILES</span>
                <h2>当前无匹配的研究档案</h2>
              </div>
              <span className="pill warn">{unmatchedProfiles.length} 份已保留档案待换绑</span>
            </div>
            <p className="muted" style={{ marginTop: 0 }}>
              当持仓清仓、待分类转为正式标识或代码变化导致原绑定键消失时，研究档案、标签与个人书签完整保留；可预览影响后确认换绑至当前持仓。
            </p>
            <div className="news-gap-list">
              {unmatchedProfiles.map((prof) => (
                <div className="news-gap-item" key={prof.id}>
                  <div className="news-gap-item-main">
                    <div className="news-symbol-line">
                      <b>{prof.display_name}</b>
                      {prof.raw_symbol && <span className="pill">{prof.raw_symbol}</span>}
                      <span className="pill warn">{prof.binding_status_label}</span>
                      <span className="pill">v{prof.version}</span>
                      {prof.tags.length > 0 && <span className="pill">标签 {prof.tags.length}</span>}
                      {prof.bookmarks.length > 0 && <span className="pill">书签 {prof.bookmarks.length}</span>}
                    </div>
                    <p>
                      原绑定键：<code className="mono">{prof.active_binding?.asset_key ?? '未绑定'}</code>
                    </p>
                  </div>
                  <button
                    type="button"
                    className="secondary compact-btn"
                    onClick={() =>
                      setDrawerState({
                        profile: prof,
                        asset: null,
                        initialTab: 'rebind',
                      })
                    }
                  >
                    预览换绑 / 编辑
                  </button>
                </div>
              ))}
            </div>
          </section>
        )}
      </>
    )
  }

  function renderEventsTab() {
    const covMeta = coverageStatusMeta(eventsPage?.coverage_status, eventsPage?.coverage_status_label)
    return (
      <section className="card news-events-section" aria-label="研究事件观察">
        <div className="section-heading wrap-heading">
          <div>
            <span className="eyebrow">RESEARCH EVENTS · LOCAL READ-ONLY</span>
            <h2>事件列表与可追溯证据</h2>
          </div>
          <div className="action-group" style={{ flexWrap: 'wrap' }}>
            <div className="choice-segmented" role="group" aria-label="事件视图切换">
              <button
                type="button"
                className={eventView === 'mainstream' ? 'choice-active' : ''}
                onClick={() => {
                  setEventView('mainstream')
                  setSelectedEventId(null)
                  setEventDetail(null)
                }}
              >
                主流事件
              </button>
              <button
                type="button"
                className={eventView === 'scheduled' ? 'choice-active' : ''}
                onClick={() => {
                  setEventView('scheduled')
                  setSelectedEventId(null)
                  setEventDetail(null)
                }}
              >
                计划日程
              </button>
            </div>
            <button
              type="button"
              className={`preset-btn ${eventMatchedOnly ? 'active' : ''}`}
              onClick={() => setEventMatchedOnly((prev) => !prev)}
            >
              {eventMatchedOnly ? '仅看与我相关 ✓' : '仅看与我相关'}
            </button>
            <button
              type="button"
              className="secondary compact-btn"
              disabled={eventsLoading}
              onClick={() => void fetchEvents(null)}
            >
              {eventsLoading ? '加载中…' : '刷新列表'}
            </button>
          </div>
        </div>

        {/* Coverage status strip distinguishing all coverage states */}
        <div className="news-events-coverage-strip" role="status" aria-label="事件覆盖状态">
          <div className="action-group" style={{ flexWrap: 'wrap' }}>
            <span className={`pill ${covMeta.tone}`}>覆盖状态：{covMeta.label}</span>
            <span className="pill">自动联网抓取：已关闭（仅手动刷新）</span>
            {selectedCurrency && <span className="pill">当前币种筛选：{selectedCurrency}</span>}
          </div>
          <p className="muted" style={{ fontSize: 12, margin: '6px 0 0' }}>
            {eventsPage?.coverage_detail ||
              '当前页面仅读取本地已落库的公开证据与本人匹配记录，不发起外部网络请求，不以假消息填充空状态。'}
          </p>
          {eventsPage && eventsPage.profile_coverage.length > 0 && (
            <div className="news-profile-cov-list">
              {eventsPage.profile_coverage.slice(0, 6).map((pc) => {
                const pm = coverageStatusMeta(pc.coverage_status, pc.coverage_status_label)
                return (
                  <span
                    key={`${pc.profile_id}:${pc.source}`}
                    className={`pill ${pm.tone}`}
                    title={pc.failure_reason || pc.last_success_at || pm.label}
                  >
                    {pc.profile_name} · {pm.label}
                  </span>
                )
              })}
            </div>
          )}
        </div>

        {/* N2 Explicit SEC EDGAR manual refresh control (confirmed CIK profiles only) */}
        <div className="news-sec-refresh-bar" aria-label="SEC 公告手动刷新">
          {secConfirmedProfiles.length > 0 && selectedSecProfile ? (
            <div className="news-sec-refresh-row">
              <div className="action-group" style={{ flexWrap: 'wrap' }}>
                <label className="news-sec-select-label">
                  <span>已确认 SEC 主体：</span>
                  <select
                    value={selectedSecProfile.id}
                    disabled={secRefreshing}
                    onChange={(e) => setSecRefreshProfileId(e.target.value)}
                  >
                    {secConfirmedProfiles.map((p) => (
                      <option key={p.id} value={p.id}>
                        {p.display_name}（CIK {p.sec_binding?.cik} · {p.sec_binding?.entity_kind_label}）
                      </option>
                    ))}
                  </select>
                </label>
                <button
                  type="button"
                  className="primary compact-btn"
                  disabled={secRefreshing}
                  onClick={() => void handleTriggerSecRefresh()}
                >
                  {secRefreshing ? '正在刷新 SEC 申报…' : '手动刷新 SEC 公告（近 90 天）'}
                </button>
              </div>
              <small className="muted">
                覆盖 10-K / 10-Q / 8-K / 20-F / 6-K 及修订与撤回；先落索引与官方链接，未解析正文不推断业绩，失败不前移成功水位。
              </small>
            </div>
          ) : (
            <p className="muted" style={{ fontSize: 12, margin: 0 }}>
              尚未确认任何美股 / ETF 档案的 SEC CIK 主体。请在「持仓观察」中打开对应资产的「档案管理」→「SEC EDGAR 主体绑定」，完成 CIK 预览与人工确认后即可手动刷新 SEC 公告（系统不会按代码自动猜测）。
            </p>
          )}
          {secRefreshNotice && (
            <div className="preview-result" role="status" style={{ marginTop: 8 }}>
              {secRefreshNotice}
            </div>
          )}
          {secRefreshError && (
            <div className="toast error" role="alert" style={{ marginTop: 8 }}>
              {secRefreshError}
            </div>
          )}
        </div>

        {eventsError && (
          <div className="toast error" role="alert" style={{ marginTop: 12 }}>
            <span>{eventsError}</span>
            <button
              type="button"
              className="secondary compact-btn"
              style={{ marginLeft: 10 }}
              onClick={() => void fetchEvents(null)}
            >
              重试
            </button>
          </div>
        )}

        {eventsLoading && !eventsPage && (
          <div className="loading" style={{ marginTop: 12 }}>
            正在加载本地研究事件列表…
          </div>
        )}

        {!eventsLoading && eventItems.length === 0 && !eventsError && (
          <div className="empty compact-empty" style={{ marginTop: 12 }}>
            <h3>{eventView === 'scheduled' ? '暂无已落库的计划日程事件' : '暂无可展示的本地事件'}</h3>
            <p>
              当前覆盖状态为「{covMeta.label}」。N1 仅展示经质量校验入库的本地公开证据与本人匹配记录，不自动联网抓取，也不填充示例假新闻。
            </p>
          </div>
        )}

        {eventItems.length > 0 && (
          <div className="news-events-list" aria-label="研究事件列表">
            {eventItems.map((ev) => {
              const stMeta = eventStatusMeta(ev.status, ev.status_label)
              const isOpen = selectedEventId === ev.id
              const timeStr =
                eventView === 'scheduled'
                  ? ev.scheduled_at
                    ? `计划：${formatDateTime(ev.scheduled_at)}`
                    : '计划时间待定'
                  : ev.published_at || ev.occurred_at
                    ? `发布：${formatDateTime(ev.published_at || ev.occurred_at || '')}`
                    : ev.scheduled_at
                      ? `计划：${formatDateTime(ev.scheduled_at)}`
                      : ''
              return (
                <article key={ev.id} className={`news-event-card ${isOpen ? 'expanded' : ''}`}>
                  <div className="news-event-card-head">
                    <div className="news-event-meta-pills">
                      <span className={`pill ${stMeta.tone}`}>{stMeta.label}</span>
                      <span className="pill">{ev.event_type}</span>
                      {ev.currency && <span className="pill">{ev.currency}</span>}
                      {ev.revision_count > 0 && (
                        <span className="pill warn">已修订 {ev.revision_count} 次</span>
                      )}
                      <span className="pill">{ev.evidence_count} 条证据</span>
                    </div>
                    {timeStr && <small className="muted mono">{timeStr}</small>}
                  </div>

                  <div className="news-event-card-body">
                    <h3>{ev.title}</h3>
                    <p className="muted news-event-subject">
                      主体：<b>{ev.subject_name || ev.subject_key}</b>
                      {ev.subject_name && ev.subject_key && (
                        <span className="mono">（{ev.subject_key}）</span>
                      )}
                    </p>
                    {ev.summary && <p className="news-event-summary">{ev.summary}</p>}
                  </div>

                  {ev.matches.length > 0 && (
                    <div className="news-event-match-strip">
                      {ev.matches.map((m) => (
                        <span key={`${ev.id}:${m.profile_id}`} className="pill green">
                          {m.profile_name} · {m.match_path_label}
                          {m.in_current_holdings ? ' · 当前持仓' : ''}
                        </span>
                      ))}
                    </div>
                  )}

                  <div className="news-event-card-actions">
                    <button
                      type="button"
                      className="secondary compact-btn"
                      aria-expanded={isOpen}
                      onClick={() => void openEventDetail(ev.id)}
                    >
                      {isOpen ? '收起事件详情' : '查看事件详情与证据'}
                    </button>
                    {ev.latest_evidence_url && isSafeEvidenceHttpsUrl(ev.latest_evidence_url) && (
                      <a
                        className="text-button"
                        href={ev.latest_evidence_url}
                        target="_blank"
                        rel="noopener noreferrer"
                      >
                        打开最新原文 ↗
                      </a>
                    )}
                  </div>

                  {isOpen && (
                    <div className="news-event-detail-panel" role="region" aria-label="研究事件详情">
                      {eventDetailLoading && (
                        <div className="loading">正在加载可追溯证据链…</div>
                      )}
                      {eventDetailError && (
                        <div className="toast error" role="alert">
                          {eventDetailError}
                        </div>
                      )}
                      {eventDetail && eventDetail.event.id === ev.id && (
                        <>
                          {/* N3 Observation Window & Active Verification Summary */}
                          {(eventDetail.observation_window || eventDetail.verification_summary) && (
                            <div className="news-detail-block news-n3-context-strip" aria-label="观察窗口与核验状态">
                              <div className="action-group" style={{ flexWrap: 'wrap' }}>
                                {eventDetail.observation_window && (
                                  <span className="pill">{eventDetail.observation_window.label}</span>
                                )}
                                {eventDetail.verification_summary && (() => {
                                  const vs = eventDetail.verification_summary
                                  const vm = verificationStatusMeta(vs.status, vs.status_label)
                                  if (vs.historical_verified && vs.latest_refresh_failed) {
                                    return (
                                      <>
                                        <span className="pill green">历史证据已核验</span>
                                        <span className="pill warn">最新刷新失败</span>
                                      </>
                                    )
                                  }
                                  return <span className={`pill ${vm.tone}`}>{vm.label}</span>
                                })()}
                              </div>
                              {eventDetail.observation_window && (
                                <small className="muted">{eventDetail.observation_window.detail}</small>
                              )}
                              {eventDetail.verification_summary && (
                                <small className="muted">
                                  {eventDetail.verification_summary.detail}
                                  {eventDetail.verification_summary.last_success_at
                                    ? `（最后成功刷新：${formatDateTime(eventDetail.verification_summary.last_success_at)}）`
                                    : ''}
                                </small>
                              )}
                              {eventDetail.verification_summary?.historical_verified &&
                                eventDetail.verification_summary?.latest_refresh_failed &&
                                eventDetail.verification_summary.latest_failure_detail && (
                                  <small className="conflict-tag" role="status" style={{ display: 'block', marginTop: 4 }}>
                                    ⚠ {eventDetail.verification_summary.latest_failure_detail}
                                  </small>
                                )}
                            </div>
                          )}

                          {/* N3 Original vs Revised Value Records */}
                          {eventDetail.value_records && eventDetail.value_records.length > 0 && (
                            <div className="news-detail-block" aria-label="原值与修订值记录">
                              <strong>原值 / 修订值核对</strong>
                              <div className="table-scroll" style={{ marginTop: 6 }}>
                                <table>
                                  <thead>
                                    <tr>
                                      <th>指标</th>
                                      <th>首次发布原值</th>
                                      <th>修订值</th>
                                      <th>预期 / 前值</th>
                                      <th>来源</th>
                                    </tr>
                                  </thead>
                                  <tbody>
                                    {eventDetail.value_records.map((vr, i) => (
                                      <tr key={`${vr.label}-${i}`}>
                                        <td><b>{vr.label}</b></td>
                                        <td className="mono">{vr.original_value ?? '—'}{vr.unit ? ` ${vr.unit}` : ''}</td>
                                        <td className="mono">{vr.revised_value ?? '—'}{vr.revised_value && vr.unit ? ` ${vr.unit}` : ''}</td>
                                        <td className="mono">
                                          {vr.expected_value ?? '—'} / {vr.previous_value ?? '—'}
                                        </td>
                                        <td>{vr.source || '—'}</td>
                                      </tr>
                                    ))}
                                  </tbody>
                                </table>
                              </div>
                            </div>
                          )}

                          {/* N3 Deduplicated 3-Path Holding Exposure Projection */}
                          {eventDetail.exposure && (
                            <div className="news-detail-block news-exposure-box" aria-label="持仓关联与去重暴露">
                              <div className="action-group" style={{ flexWrap: 'wrap', justifyContent: 'space-between' }}>
                                <strong>持仓关联与去重暴露（{eventDetail.exposure.currency}）</strong>
                                <span
                                  className={`pill ${
                                    eventDetail.exposure.holdings_basis === 'current_holdings_fallback'
                                      ? 'warn'
                                      : 'green'
                                  }`}
                                >
                                  {eventDetail.exposure.holdings_basis_label}
                                </span>
                              </div>
                              <div className="news-exposure-metrics">
                                <div>
                                  <small className="muted">已知去重暴露</small>
                                  <b className="mono">
                                    {formatFlexibleNumber(eventDetail.exposure.known_exposure_value, 2)}{' '}
                                    {eventDetail.exposure.currency}（
                                    {formatExposureRatioPct(eventDetail.exposure.known_exposure_ratio)}）
                                  </b>
                                </div>
                                <div>
                                  <small className="muted">计算分母（{eventDetail.exposure.holdings_as_of}）</small>
                                  <b className="mono">
                                    {formatFlexibleNumber(eventDetail.exposure.denominator_value, 2)}{' '}
                                    {eventDetail.exposure.currency}
                                  </b>
                                </div>
                                <div>
                                  <small className="muted">未披露成分份额</small>
                                  <b className="mono">
                                    {formatFlexibleNumber(eventDetail.exposure.undisclosed_value, 2)}{' '}
                                    {eventDetail.exposure.currency}（
                                    {formatExposureRatioPct(eventDetail.exposure.undisclosed_ratio)}）
                                  </b>
                                </div>
                              </div>
                              {eventDetail.exposure.paths.length > 0 ? (
                                <div className="news-exposure-paths">
                                  {eventDetail.exposure.paths.map((p, idx) => (
                                    <div key={`${p.holding_key}:${p.path_type}:${idx}`} className="news-exposure-path-row">
                                      <div className="action-group" style={{ flexWrap: 'wrap' }}>
                                        <span className={`pill ${p.deduplicated ? '' : 'green'}`}>
                                          {p.path_type_label}
                                        </span>
                                        <b>{p.holding_symbol}</b>
                                        {p.holding_name && <small className="muted">{p.holding_name}</small>}
                                        <small className="mono">
                                          原始持仓 {formatFlexibleNumber(p.raw_holding_value, 2)} → 计入{' '}
                                          {formatFlexibleNumber(p.effective_value, 2)}（
                                          {formatExposureRatioPct(p.effective_ratio)}）
                                        </small>
                                      </div>
                                      {p.chain.length > 0 && (
                                        <small className="muted mono">路径：{p.chain.join(' → ')}</small>
                                      )}
                                      {p.deduplication_note && (
                                        <small className="muted">去重说明：{p.deduplication_note}</small>
                                      )}
                                      {p.channel_explanation && (
                                        <small className="muted">渠道说明：{p.channel_explanation}</small>
                                      )}
                                    </div>
                                  ))}
                                </div>
                              ) : (
                                <small className="muted">当前币种持仓未通过直接、穿透或标准暴露枚举命中该事件。</small>
                              )}
                              {eventDetail.exposure.warnings.length > 0 && (
                                <ul className="sec-preview-warnings" style={{ marginTop: 6 }}>
                                  {eventDetail.exposure.warnings.map((w, i) => (
                                    <li key={i}>⚠ {w}</li>
                                  ))}
                                </ul>
                              )}
                              <small className="muted" style={{ display: 'block', marginTop: 6 }}>
                                {eventDetail.exposure.correlation_disclaimer}
                              </small>
                            </div>
                          )}

                          {eventDetail.event.matches.length > 0 && (
                            <div className="news-detail-block">
                              <strong>本人档案匹配明细</strong>
                              <ul className="news-detail-match-list">
                                {eventDetail.event.matches.map((m) => (
                                  <li key={m.profile_id}>
                                    <b>{m.profile_name}</b>（{m.match_path_label} · 绑定版本 v{m.binding_version}）：
                                    {m.match_reason}
                                    {m.matched_asset_key && (
                                      <code className="mono"> [{m.matched_asset_key}]</code>
                                    )}
                                  </li>
                                ))}
                              </ul>
                            </div>
                          )}

                          <div className="news-detail-block" aria-label="可追溯证据链">
                            <strong>可追溯公开证据（{eventDetail.evidences.length} 条）</strong>
                            {eventDetail.evidences.length === 0 ? (
                              <p className="muted" style={{ fontSize: 12 }}>
                                暂无关联证据条目。
                              </p>
                            ) : (
                              <div className="news-evidence-list">
                                {eventDetail.evidences.map((item) => {
                                  const locText = formatEvidenceLocator(item.evidence_locator)
                                  const canOpenLink =
                                    item.url_safe && isSafeEvidenceHttpsUrl(item.canonical_url)
                                  const bMeta = bodyStatusMeta(item.body_status)
                                  const isBodyLoading = bodyLoadingId === item.id
                                  return (
                                    <div key={item.id} className="news-evidence-row">
                                      <div className="news-evidence-head">
                                        <div className="action-group" style={{ flexWrap: 'wrap' }}>
                                          <b>{item.source}</b>
                                          <code className="mono">{item.external_id}</code>
                                          <span className="pill">v{item.content_version}</span>
                                          <span className="pill">{item.correction_status_label}</span>
                                          <span className="pill">{item.relation_type_label}</span>
                                          <span
                                            className={`pill ${
                                              item.quality_status === 'passed' ? 'green' : 'warn'
                                            }`}
                                          >
                                            {item.quality_status_label}
                                          </span>
                                          {item.source === 'sec_edgar' && (
                                            <span className={`pill ${bMeta.tone}`}>{bMeta.label}</span>
                                          )}
                                          {item.supersedes_item_id && (
                                            <span className="pill warn">
                                              替代前序证据 {item.supersedes_item_id.slice(0, 8)}
                                            </span>
                                          )}
                                        </div>
                                        <small className="muted mono">
                                          发布 {formatDateTime(item.published_at)} · 解析器 {item.parser_version}
                                        </small>
                                      </div>
                                      <p className="news-evidence-title">{item.title}</p>
                                      {item.summary && <p className="muted news-evidence-summary">{item.summary}</p>}
                                      {locText && (
                                        <small className="muted mono">证据定位：{locText}</small>
                                      )}
                                      {item.body_status && item.body_status !== 'not_fetched' && (
                                        <div className="news-evidence-body-box" aria-label="纯文本安全正文摘要">
                                          <div className="action-group" style={{ flexWrap: 'wrap', justifyContent: 'space-between' }}>
                                            <strong style={{ fontSize: 12 }}>
                                              纯文本安全摘要（已剥离脚本与外部资源）
                                            </strong>
                                            {item.body_fetched_at && (
                                              <small className="muted mono">
                                                提取于 {formatDateTime(item.body_fetched_at)}
                                              </small>
                                            )}
                                          </div>
                                          {item.body_issues && item.body_issues.length > 0 && (
                                            <small className="conflict-tag" style={{ display: 'block', marginTop: 4 }}>
                                              ⚠ 正文异常提示：{item.body_issues.join('、')}（未推断业绩，请直接核验官方原文）
                                            </small>
                                          )}
                                          {item.body_excerpt ? (
                                            <div className="news-evidence-body-text">
                                              {item.body_excerpt}
                                            </div>
                                          ) : (
                                            <p className="muted" style={{ fontSize: 12, margin: '6px 0 0' }}>
                                              正文无可安全提取的文本内容，请直接打开官方链接核验。
                                            </p>
                                          )}
                                          {item.body_truncated && (
                                            <small className="muted">摘要已按安全长度上限截断，完整内容请查阅官方原文。</small>
                                          )}
                                        </div>
                                      )}
                                      {bodyFetchError && bodyLoadingId === null && item.can_fetch_body && (
                                        <small className="conflict-tag" role="alert">
                                          {bodyFetchError}
                                        </small>
                                      )}
                                      <div className="news-evidence-link-row">
                                        {canOpenLink && item.canonical_url ? (
                                          <a
                                            className="text-button"
                                            href={item.canonical_url}
                                            target="_blank"
                                            rel="noopener noreferrer"
                                          >
                                            核验原始公开链接 ↗
                                          </a>
                                        ) : (
                                          <span className="muted" style={{ fontSize: 12 }}>
                                            原文链接未通过公开 HTTPS 安全校验，已禁用跳转。
                                          </span>
                                        )}
                                        {item.can_fetch_body && (
                                          <button
                                            type="button"
                                            className="secondary compact-btn"
                                            disabled={isBodyLoading}
                                            onClick={() =>
                                              void handleFetchEvidenceBody(
                                                item.id,
                                                item.body_status === 'incomplete' ||
                                                  item.body_status === 'malformed',
                                              )
                                            }
                                          >
                                            {isBodyLoading
                                              ? '正在提取纯文本摘要…'
                                              : item.body_status === 'parsed'
                                                ? '已缓存安全正文摘要'
                                                : item.body_status === 'incomplete' ||
                                                    item.body_status === 'malformed'
                                                  ? '重新拉取安全正文摘要'
                                                  : '按需获取安全正文摘要'}
                                          </button>
                                        )}
                                      </div>
                                    </div>
                                  )
                                })}
                              </div>
                            )}
                          </div>
                        </>
                      )}
                    </div>
                  )}
                </article>
              )
            })}
          </div>
        )}

        {eventsPage?.has_more && eventsPage.next_cursor && (
          <div style={{ marginTop: 12 }}>
            <button
              type="button"
              className="secondary"
              disabled={eventsLoadingMore}
              onClick={() => void fetchEvents(eventsPage.next_cursor)}
            >
              {eventsLoadingMore ? '加载更多中…' : '加载更多事件'}
            </button>
          </div>
        )}
      </section>
    )
  }

  function renderSourcesTab() {
    return (
      <div className="n4-sources-stack" aria-label="扩展信源与宏观背景">
        {sourcesNotice && (
          <div className="toast success" role="status">
            <span>{sourcesNotice}</span>
            <button type="button" aria-label="关闭提示" onClick={() => setSourcesNotice('')}>
              ×
            </button>
          </div>
        )}
        {sourcesError && (
          <div className="toast error" role="alert">
            <span>{sourcesError}</span>
          </div>
        )}

        {/* 1. Macro Regime Indicators (^VIX, ^TNX, DX-Y.NYB) */}
        <section className="card" aria-label="宏观波动与利率指标">
          <div className="section-heading wrap-heading">
            <div>
              <span className="eyebrow">MACRO REGIME · LOCAL CACHE</span>
              <h2>宏观波动与利率分位（^VIX / ^TNX / DX-Y.NYB）</h2>
            </div>
            <div className="action-group" style={{ flexWrap: 'wrap' }}>
              <span className="pill">ETF 资金流：暂未开放</span>
              <button
                type="button"
                className="secondary compact-btn"
                disabled={macroRefreshing || sourcesLoading}
                onClick={() => void handleRefreshMacroIndicators()}
              >
                {macroRefreshing ? '刷新日线中…' : '手动刷新宏观指标'}
              </button>
            </div>
          </div>

          {sourcesLoading && !macroIndicators ? (
            <div className="loading">正在读取本地宏观日线缓存…</div>
          ) : (
            <>
              <div className="n4-indicator-grid">
                {(macroIndicators?.items ?? []).map((item) => (
                  <div key={item.symbol} className="n4-indicator-card">
                    <div className="action-group" style={{ flexWrap: 'wrap', justifyContent: 'space-between' }}>
                      <b>{item.name}</b>
                      <span className="pill">{item.unit_label}</span>
                    </div>
                    <div className="n4-indicator-value mono">
                      {formatMacroIndicatorValue(item.latest_value, item.unit)}
                    </div>
                    <div className="action-group" style={{ flexWrap: 'wrap' }}>
                      <span className={`pill ${item.is_stale || !item.available ? 'warn' : 'green'}`}>
                        {item.available
                          ? item.is_stale
                            ? `已过期 · 截至 ${item.as_of_date}`
                            : `截至 ${item.as_of_date}`
                          : '暂无缓存'}
                      </span>
                      <span className="pill">{item.frequency_label}</span>
                      {item.percentile != null && (
                        <span className="pill mono">
                          250日分位 {formatExposureRatioPct(item.percentile)}（n={item.sample_count}）
                        </span>
                      )}
                    </div>
                    <small className="muted">{item.unit_note}</small>
                    <small className="muted">{item.percentile_note}</small>
                  </div>
                ))}
              </div>
              <p className="muted" style={{ fontSize: 12, margin: '10px 0 0' }}>
                {macroIndicators?.disclaimer} {macroIndicators?.etf_flows_note}
              </p>
            </>
          )}
        </section>

        {/* 2. Independently Maintained Local Macro Calendar (FOMC / CPI / PCE / NFP) */}
        <section className="card" aria-label="本地维护宏观日程">
          <div className="section-heading wrap-heading">
            <div>
              <span className="eyebrow">MACRO CALENDAR · DATA/MACRO_CALENDAR.JSON</span>
              <h2>宏观日程（FOMC / CPI / PCE / 非农）</h2>
            </div>
            <div className="action-group" style={{ flexWrap: 'wrap' }}>
              {['', 'FOMC', 'CPI', 'PCE', 'NFP'].map((ser) => (
                <button
                  key={ser || 'ALL'}
                  type="button"
                  className={`preset-btn ${macroSeriesFilter === ser ? 'active' : ''}`}
                  onClick={() => {
                    setMacroSeriesFilter(ser)
                    void fetchN4Sources(ser)
                  }}
                >
                  {ser || '全部'}
                </button>
              ))}
              <button
                type="button"
                className="secondary compact-btn"
                disabled={calendarSyncing}
                onClick={() => void handleSyncMacroCalendar()}
              >
                {calendarSyncing ? '同步中…' : '本地同步到事件列表'}
              </button>
            </div>
          </div>
          {macroCalendar?.maintenance_note && (
            <p className="muted" style={{ fontSize: 12, marginTop: 0 }}>
              {macroCalendar.maintenance_note}
            </p>
          )}
          <div className="table-scroll">
            <table>
              <thead>
                <tr>
                  <th>指标 / 标题</th>
                  <th>状态</th>
                  <th>计划时间（含时区）</th>
                  <th>首次发布原值</th>
                  <th>修订值</th>
                  <th>前值 / 可追溯预期</th>
                  <th>来源核验</th>
                </tr>
              </thead>
              <tbody>
                {(macroCalendar?.items ?? []).map((ev) => {
                  const sm = macroStatusMeta(ev.status, ev.status_label)
                  return (
                    <tr key={ev.event_key}>
                      <td>
                        <b>{ev.series}</b> · {ev.title}
                        {ev.original_scheduled_at && (
                          <div>
                            <small className="muted">
                              原计划：{ev.original_scheduled_at}
                              {ev.reschedule_reason ? `（${ev.reschedule_reason}）` : ''}
                            </small>
                          </div>
                        )}
                        {ev.cancel_reason && (
                          <div>
                            <small className="conflict-tag">撤销原因：{ev.cancel_reason}</small>
                          </div>
                        )}
                        {ev.warnings && ev.warnings.length > 0 && (
                          <div>
                            <small className="conflict-tag">⚠ {ev.warnings.join('；')}</small>
                          </div>
                        )}
                      </td>
                      <td>
                        <span className={`pill ${sm.tone}`}>{sm.label}</span>
                      </td>
                      <td className="mono">
                        {ev.scheduled_at}
                        <div>
                          <small className="muted">{ev.timezone}</small>
                        </div>
                      </td>
                      <td className="mono">
                        {ev.first_release_value != null ? `${ev.first_release_value}${ev.unit}` : '—'}
                      </td>
                      <td className="mono">
                        {ev.revised_value != null ? `${ev.revised_value}${ev.unit}` : '—'}
                      </td>
                      <td className="mono">
                        {ev.previous_value != null ? `${ev.previous_value}${ev.unit}` : '—'} /{' '}
                        {ev.expected_value != null
                          ? `${ev.expected_value}${ev.unit}（${ev.expected_source}）`
                          : '无（留空）'}
                      </td>
                      <td>
                        {ev.source_url && isSafeEvidenceHttpsUrl(ev.source_url) ? (
                          <a href={ev.source_url} target="_blank" rel="noopener noreferrer" className="text-button">
                            {ev.source} ↗
                          </a>
                        ) : (
                          <span className="muted">{ev.source}</span>
                        )}
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        </section>

        {/* 3. CN Domestic Mutual Funds (Allowlisted Disclosures + A5 Look-Through) */}
        <section className="card" aria-label="国内基金披露与底层穿透">
          <div className="section-heading wrap-heading">
            <div>
              <span className="eyebrow">CN FUNDS · ALLOWLISTED DISCLOSURES & LOOK-THROUGH</span>
              <h2>国内公募基金披露与底层穿透关联</h2>
            </div>
            <div className="action-group" style={{ flexWrap: 'wrap' }}>
              {(cnFundsOverview?.allowlisted_categories ?? []).map((c) => (
                <span key={c.code} className="pill">
                  {c.label}
                </span>
              ))}
            </div>
          </div>
          <p className="muted" style={{ fontSize: 12, marginTop: 0 }}>
            {cnFundsOverview?.boundary_note}
          </p>
          {cnFundsOverview && cnFundsOverview.funds.length > 0 ? (
            <div className="n4-fund-list">
              {cnFundsOverview.funds.map((f) => (
                <div key={f.asset_key} className="n4-fund-card">
                  <div className="action-group" style={{ flexWrap: 'wrap', justifyContent: 'space-between' }}>
                    <div>
                      <b>
                        {f.fund_code} · {f.display_name}
                      </b>
                      {f.known_value && (
                        <small className="muted mono" style={{ marginLeft: 8 }}>
                          当前市值 {formatFlexibleNumber(f.known_value, 2)} CNY
                        </small>
                      )}
                    </div>
                    <div className="action-group" style={{ flexWrap: 'wrap' }}>
                      <a
                        className="text-button"
                        href={f.manual_csrc_url}
                        target="_blank"
                        rel="noopener noreferrer"
                      >
                        证监会电子披露 ↗
                      </a>
                      <button
                        type="button"
                        className="secondary compact-btn"
                        disabled={cnFundRefreshingCode === f.fund_code}
                        onClick={() => void handleRefreshCnFund(f.fund_code)}
                      >
                        {cnFundRefreshingCode === f.fund_code ? '刷新中…' : '手动刷新基金披露'}
                      </button>
                    </div>
                  </div>
                  <div className="action-group" style={{ flexWrap: 'wrap', marginTop: 4 }}>
                    {f.partial_coverage ? (
                      <span className="pill warn">
                        部分覆盖（未推进水位{f.pages_fetched ? ` · 已翻 ${f.pages_fetched} 页` : ''}）
                      </span>
                    ) : f.refresh_status === 'failed' ? (
                      <span className="pill warn">最近刷新失败（已保留旧水位）</span>
                    ) : f.coverage_complete ? (
                      <span className="pill green">
                        覆盖完整{f.pages_fetched ? ` · ${f.pages_fetched} 页` : ''}
                      </span>
                    ) : (
                      <span className="pill">
                        {f.refresh_status === 'never_refreshed' ? '尚未刷新' : f.refresh_status}
                      </span>
                    )}
                    {f.last_success_at && (
                      <small className="muted mono">
                        最后成功：{formatDateTime(f.last_success_at)}
                      </small>
                    )}
                  </div>
                  {(f.coverage_note || f.failure_reason) && (
                    <small
                      className={f.partial_coverage || f.refresh_status === 'failed' ? 'conflict-tag' : 'muted'}
                      style={{ display: 'block', marginTop: 2 }}
                    >
                      {f.failure_reason || f.coverage_note}
                    </small>
                  )}
                  {f.proxy_cue && <small className="muted">{f.proxy_cue}</small>}
                  {f.underlying_companies.length > 0 ? (
                    <div className="n4-underlying-strip">
                      <small className="muted">A5 底层穿透关联：</small>
                      {f.underlying_companies.slice(0, 6).map((u, i) => (
                        <span key={`${u.child_key}-${i}`} className="pill green">
                          {u.child_symbol}（权重 {formatExposureRatioPct(u.effective_weight)}）
                        </span>
                      ))}
                      {f.undisclosed_weight && (
                        <span className="pill warn">
                          未披露 {formatExposureRatioPct(f.undisclosed_weight)}
                        </span>
                      )}
                    </div>
                  ) : (
                    <small className="muted">
                      暂无已导入的 A5 底层成分披露；未披露权重：{f.undisclosed_weight ? formatExposureRatioPct(f.undisclosed_weight) : '100%'}。
                    </small>
                  )}
                  {f.disclosures.length > 0 && (
                    <ul className="contemp-events-list" style={{ marginTop: 6 }}>
                      {f.disclosures.slice(0, 4).map((d) => (
                        <li key={d.event_id}>
                          <div className="action-group" style={{ flexWrap: 'wrap' }}>
                            <span className="pill">{d.category_label}</span>
                            <span>{d.title}</span>
                            {d.canonical_url && isSafeEvidenceHttpsUrl(d.canonical_url) && (
                              <a
                                href={d.canonical_url}
                                target="_blank"
                                rel="noopener noreferrer"
                                className="text-button"
                              >
                                原文 ↗
                              </a>
                            )}
                          </div>
                        </li>
                      ))}
                    </ul>
                  )}
                </div>
              ))}
            </div>
          ) : (
            <div className="empty compact-empty">
              <h3>当前无 6 位国内场外基金持仓</h3>
              <p>添加已确认的 6 位国内公募基金后，可在此查看四类白名单披露（分红/限购/清盘/定期披露）与 A5 底层穿透公司关联。</p>
            </div>
          )}
        </section>

        {/* 4. Crypto Spot Context (VERIFIED_CRYPTO_DIRECTORY + Macro & Volatility Boundary) */}
        <section className="card" aria-label="加密资产观察边界">
          <div className="section-heading wrap-heading">
            <div>
              <span className="eyebrow">CRYPTO · VERIFIED DIRECTORY & VOLATILITY</span>
              <h2>加密资产官方入口与波动背景</h2>
            </div>
            <span className="pill">不抓币圈快讯 · 低分位 ≠ 风险消失</span>
          </div>
          <p className="muted" style={{ fontSize: 12, marginTop: 0 }}>
            {cryptoContext?.boundary_note}
          </p>
          {cryptoContext && cryptoContext.holdings.length > 0 ? (
            <div className="n4-fund-list">
              {cryptoContext.holdings.map((c) => (
                <div key={c.asset_key} className="n4-fund-card">
                  <div className="action-group" style={{ flexWrap: 'wrap', justifyContent: 'space-between' }}>
                    <b>
                      {c.symbol} · {c.display_name}（{c.currency}）
                    </b>
                    <div className="action-group" style={{ flexWrap: 'wrap' }}>
                      <span className={`pill ${c.verified_in_directory ? 'green' : 'warn'}`}>
                        {c.verified_in_directory ? '已收录官方目录' : '未收录官方目录'}
                      </span>
                      {c.vol_percentile_250d != null && (
                        <span className="pill mono">
                          250日波动分位 {formatExposureRatioPct(c.vol_percentile_250d)}（n={c.vol_sample_days}）
                        </span>
                      )}
                    </div>
                  </div>
                  {c.official_entries.length > 0 ? (
                    <div className="action-group" style={{ flexWrap: 'wrap', marginTop: 4 }}>
                      {c.official_entries.map((e) => (
                        <a
                          key={e.url}
                          href={e.url}
                          target="_blank"
                          rel="noopener noreferrer"
                          className="text-button"
                          title={e.scope}
                        >
                          {e.institution} ↗
                        </a>
                      ))}
                    </div>
                  ) : (
                    <small className="muted">{c.gap_note}</small>
                  )}
                </div>
              ))}
            </div>
          ) : (
            <div className="empty compact-empty">
              <h3>当前无已确认加密现货持仓</h3>
              <p>已确认加密现货将自动匹配 VERIFIED_CRYPTO_DIRECTORY 官方与治理入口，并结合宏观日程及波动分位观察。</p>
            </div>
          )}
        </section>
      </div>
    )
  }

  function renderArchivesTab() {
    return (
      <>
        <section className="card">
          <div className="section-heading wrap-heading">
            <div>
              <span className="eyebrow">SAVED REPORTS</span>
              <h2>本人已保存报告 {reportsLoadedOnce && <span className="count">{reportTotal}</span>}</h2>
            </div>
            <button
              type="button"
              className="secondary compact-btn"
              disabled={reportsLoading}
              onClick={() => void fetchReports(null)}
            >
              {reportsLoading ? '刷新中…' : '刷新列表'}
            </button>
          </div>

          {reportsError && (
            <div className="conflict-banner news-error-banner" role="alert">
              <div>
                <strong>报告列表加载失败</strong>
                <p>{reportsError}</p>
              </div>
              <button
                type="button"
                className="secondary compact-btn"
                disabled={reportsLoading}
                onClick={() => void fetchReports(null)}
              >
                重试
              </button>
            </div>
          )}

          {reportsLoading && !reportsLoadedOnce ? (
            <p className="muted">正在读取本人已保存报告…</p>
          ) : reportItems.length === 0 ? (
            <div className="empty compact-empty">
              <h3>还没有已保存的持仓报告</h3>
              <p>可在页面右上角点击「导出账本报告」生成新的冻结 Markdown 报告；新报告不再自动附加历史 SOL 背景材料。</p>
            </div>
          ) : (
            <>
              <div className="news-report-list">
                {reportItems.map((item) => (
                  <div className="news-report-row" key={item.id}>
                    <div className="news-report-info">
                      <strong>{item.account_scope}</strong>
                      <small>
                        创建时间：{formatDateTime(item.created_at)} · 账本版本 v{item.ledger_version} · 编号{' '}
                        <code className="mono">{item.id.slice(0, 8)}</code>
                      </small>
                    </div>
                    <a
                      className="secondary compact-btn"
                      href={item.download_url}
                    >
                      下载 Markdown ↓
                    </a>
                  </div>
                ))}
              </div>
              {reportHasMore && reportNextCursor && (
                <div className="news-pagination-bar">
                  <button
                    type="button"
                    className="secondary"
                    disabled={reportsLoadingMore}
                    onClick={() => void fetchReports(reportNextCursor)}
                  >
                    {reportsLoadingMore ? '加载中…' : `加载更多报告（已显示 ${reportItems.length} / ${reportTotal}）`}
                  </button>
                </div>
              )}
            </>
          )}
          <div className="card-foot">
            仅展示当前登录/本地账本归属名下的 SavedReport，按创建时间与编号稳定分页；已有历史报告保持原样不回写。
          </div>
        </section>

        {/* Restricted legacy historical excerpts: displayed ONLY when authorized & available */}
        {legacyExcerpts.length > 0 && (
          <section className="card">
            <div className="section-heading wrap-heading">
              <div>
                <span className="eyebrow">LEGACY HISTORICAL EXCERPT</span>
                <h2>历史研究节选（受限兼容）</h2>
              </div>
              <span className="pill">非最新消息 · 原授权身份可见</span>
            </div>
            <div className="news-report-list">
              {legacyExcerpts.map((item) => (
                <div className="news-report-row" key={item.id}>
                  <div className="news-report-info">
                    <strong>{item.title}</strong>
                    <small>{item.excerpt_scope}</small>
                    <small>
                      适用行情窗口：{formatDateTime(item.as_of)} · 校验摘要{' '}
                      <code className="mono">{item.sha256.slice(0, 12)}</code>
                    </small>
                  </div>
                  <a className="secondary compact-btn" href={item.download_url}>
                    下载历史节选 ↓
                  </a>
                </div>
              ))}
            </div>
            <div className="card-foot">
              历史材料通过受限清单封装，仅保留原有节选与权限范围；不开放目录扫描，也不再随新报告自动附加。
            </div>
          </section>
        )}
      </>
    )
  }

  return (
    <div className="news-desk-shell">
      <section className="card news-hero">
        <span className="eyebrow">CONTEXT, WITH EVIDENCE</span>
        <h2>
          消息是解释的线索，
          <br />
          不是收益的证明。
        </h2>
        <p>
          离线复用统一持仓视图与组合透视口径，提供同币种风险提醒、通用人工核验入口与个人研究档案。所有页面加载均为本地只读，不发起外部网络请求。
        </p>
      </section>

      {/* Top status bar: currency, valuation timestamp, data gaps, last refresh status */}
      <section className="card insights-topbar news-topbar">
        <div className="insights-topbar-row">
          <div className="insights-currency-group">
            {currencies.length === 0 ? (
              <span className="pill">暂无币种分组</span>
            ) : currencies.length === 1 ? (
              <span className="pill green insights-single-currency">
                {activeCurrency?.currency} · 当前币种
              </span>
            ) : (
              <div className="insights-currency-tabs" role="tablist" aria-label="按币种切换消息观察">
                {currencies.map((c) => {
                  const active = c.currency === activeCurrency?.currency
                  return (
                    <button
                      key={c.currency}
                      type="button"
                      role="tab"
                      aria-selected={active}
                      className={`currency-tab-btn ${active ? 'active' : ''}`}
                      onClick={() => handleSelectCurrency(c.currency)}
                    >
                      <b>{c.currency}</b>
                      <span>
                        {formatFlexibleNumber(c.valued_market_value, 4)} · {c.total_asset_count} 项
                      </span>
                    </button>
                  )
                })}
              </div>
            )}

            {activeCurrency && (
              <div className="insights-date-meta">
                <span>
                  {activeCurrency.mixed_dates || activeCurrency.mixed_as_of ? '估值时间范围' : '估值时间'}：
                  <b>{formatNewsDateRange(activeCurrency)}</b>
                  {activeCurrency.mixed_dates && <em className="mixed-date-tag">含不同估值日期</em>}
                </span>
                <small>
                  上次刷新：{overview?.last_refresh_result.status_label ?? '无订阅'}（本地只读，加载页面无外部请求）
                </small>
              </div>
            )}
          </div>

          <div className="insights-gap-actions">
            {activeCurrency && activeCurrency.missing_value_rows > 0 && (
              <button
                type="button"
                className="gap-pill warn"
                onClick={() =>
                  onOpenPositions(
                    activeCurrency.assets.find((a) => a.missing_value_rows > 0 || a.known_value == null)?.key,
                  )
                }
              >
                缺价 {activeCurrency.missing_value_rows} 笔 ↗
              </button>
            )}
            {activeCurrency && activeCurrency.needs_choice_rows > 0 && (
              <button
                type="button"
                className="gap-pill warn"
                onClick={() => onOpenPositions(activeCurrency.assets.find((a) => a.needs_choice)?.key)}
              >
                待确认来源 {activeCurrency.needs_choice_rows} 笔 ↗
              </button>
            )}
            {activeCurrency && activeCurrency.unclassified_asset_count > 0 && (
              <button
                type="button"
                className="gap-pill"
                onClick={() =>
                  onOpenPositions(activeCurrency.assets.find((a) => a.display_category === 'unclassified')?.key)
                }
              >
                待分类 {activeCurrency.unclassified_asset_count} 项 ↗
              </button>
            )}
            <button
              type="button"
              className="secondary compact-btn"
              disabled={reloadingAll || overviewLoading}
              onClick={() => void handleRefreshLocal()}
            >
              {reloadingAll || overviewLoading ? '刷新中…' : '刷新本地视图'}
            </button>
          </div>
        </div>
      </section>

      <div className="analytics-subtabs news-subtabs-4" role="tablist" aria-label="消息观察功能分区">
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === 'watchlist'}
          className={activeTab === 'watchlist' ? 'active' : ''}
          onClick={() => setActiveTab('watchlist')}
        >
          <b>持仓观察</b>
          <small>统一口径清单 · 同币种提醒 · 安全人工入口</small>
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === 'events'}
          className={activeTab === 'events' ? 'active' : ''}
          onClick={() => setActiveTab('events')}
        >
          <b>事件观察</b>
          <small>本地只读事件流 · 去重暴露 · SEC 手动刷新</small>
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === 'sources'}
          className={activeTab === 'sources' ? 'active' : ''}
          onClick={() => setActiveTab('sources')}
        >
          <b>信源与宏观</b>
          <small>宏观分位 · 宏观日程 · 国内基金穿透 · 加密目录</small>
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === 'archives'}
          className={activeTab === 'archives' ? 'active' : ''}
          onClick={() => setActiveTab('archives')}
        >
          <b>研究档案</b>
          <small>本人已保存报告分页下载{legacyExcerpts.length > 0 ? ' · 含原授权历史节选' : ''}</small>
        </button>
      </div>

      {profileNotice && (
        <div className="toast success" role="status">
          {profileNotice}
          <button type="button" aria-label="关闭提示" onClick={() => setProfileNotice('')}>
            ×
          </button>
        </div>
      )}

      {activeTab === 'watchlist'
        ? renderWatchlistTab()
        : activeTab === 'events'
          ? renderEventsTab()
          : activeTab === 'sources'
            ? renderSourcesTab()
            : renderArchivesTab()}

      {drawerState && (
        <ResearchProfileDrawer
          profile={drawerState.profile}
          asset={drawerState.asset}
          liveAssets={holdingView?.assets ?? []}
          initialTab={drawerState.initialTab}
          onClose={() => setDrawerState(null)}
          onOpenPositions={onOpenPositions}
          onChanged={async (msg) => {
            setProfileNotice(msg)
            await Promise.all([onReloadDashboard(), fetchOverview()])
          }}
        />
      )}
    </div>
  )
}
