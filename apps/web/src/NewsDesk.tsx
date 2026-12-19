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
import { ResearchProfileDrawer } from './ResearchProfileDrawer'
import { resolveAssetDisplay, type ResearchProfile } from './researchProfiles'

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

type NewsTab = 'watchlist' | 'archives'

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

  // Clipboard copy feedback
  const [copiedId, setCopiedId] = useState('')

  // Concurrency guards & owner-change detection
  const overviewSeqRef = useRef(0)
  const reportsSeqRef = useRef(0)
  const ownerFpRef = useRef<string | null>(null)
  const mismatchReloadedRef = useRef<string | null>(null)
  const copyTimerRef = useRef<number | null>(null)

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

  // Load research overview on mount and whenever dashboard holdings/ledger version changes.
  useEffect(() => {
    void fetchOverview()
  }, [fetchOverview, ledgerVersion, insightsKeySig])

  // Load personal report archive on mount (and when ledger version changes if already loaded).
  useEffect(() => {
    void fetchReports(null)
  }, [fetchReports, ledgerVersion])

  // Clear copy feedback timer on unmount.
  useEffect(() => {
    return () => {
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

      {/* P0a delivered sections only: Watchlist & Archives (undelivered P1a/b/c sections stay hidden) */}
      <div className="analytics-subtabs" role="tablist" aria-label="消息观察功能分区">
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === 'watchlist'}
          className={activeTab === 'watchlist' ? 'active' : ''}
          onClick={() => setActiveTab('watchlist')}
        >
          <b>持仓观察</b>
          <small>统一口径清单 · 同币种提醒 · 通用安全人工核验入口与缺口</small>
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

      {activeTab === 'watchlist' ? renderWatchlistTab() : renderArchivesTab()}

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
