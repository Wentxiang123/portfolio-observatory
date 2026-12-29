import { useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { api } from '../../api'
import {
  FIRST_CLASS_BROKERS,
  IMPORT_TASKS,
  formatCoverageSummary,
  getBrokerTaskGuide,
  summarizeMultiMonthPreview,
  type AccountCoverageData,
  type FirstClassBroker,
  type ImportTaskKind,
  type MultiMonthPreviewData,
} from './brokerGuidedModel'

type GuidedAccount = {
  id: string
  name: string
  platform: string
  currency: string
}

type GuidedSourceItem = {
  id: string
  filename: string
  status: string
  platform_display: string
  verdict: string
}

export type GuidedContext = {
  accountId: string
  mode: 'ledger' | 'record_only' | 'manual_snapshot'
  platformHint: string
  currency?: string
}

export function BrokerGuidedImportPanel({
  ownerKey,
  refreshNonce = 0,
  sources,
  onGuidedContextChange,
  onSourcesUploaded,
  onOpenSource,
}: {
  ownerKey: string
  refreshNonce?: number
  sources: GuidedSourceItem[]
  onGuidedContextChange: (ctx: GuidedContext) => void
  onSourcesUploaded: () => Promise<void>
  onOpenSource: (sourceId: string) => void
}) {
  const [broker, setBroker] = useState<FirstClassBroker>('ibkr')
  const [task, setTask] = useState<ImportTaskKind>('monthly_ledger')
  const [selectedAccountId, setSelectedAccountId] = useState('')
  const [showMultiMonth, setShowMultiMonth] = useState(false)
  const [selectedSourceIds, setSelectedSourceIds] = useState<string[]>([])
  const [previewSourceIds, setPreviewSourceIds] = useState<string[]>([])
  const [batchUploading, setBatchUploading] = useState(false)
  const [mmError, setMmError] = useState('')

  const accountsQuery = useQuery({
    queryKey: ['accounts', ownerKey, refreshNonce],
    queryFn: () => api<GuidedAccount[]>('/accounts'),
    staleTime: 30_000,
  })
  const accounts = useMemo(() => accountsQuery.data ?? [], [accountsQuery.data])

  const effectiveAccountId = useMemo(() => {
    if (selectedAccountId && accounts.some((a) => a.id === selectedAccountId)) return selectedAccountId
    return ''
  }, [accounts, selectedAccountId])

  const selectedAccount = useMemo(
    () => accounts.find((a) => a.id === effectiveAccountId) ?? null,
    [accounts, effectiveAccountId],
  )

  const coverageQuery = useQuery({
    queryKey: ['ingestion-account-coverage', ownerKey, effectiveAccountId, selectedAccount?.currency ?? '', refreshNonce],
    queryFn: () =>
      api<AccountCoverageData>(
        `/ingestion/accounts/${encodeURIComponent(effectiveAccountId)}/coverage${
          selectedAccount?.currency ? `?currency=${encodeURIComponent(selectedAccount.currency)}` : ''
        }`,
      ),
    enabled: Boolean(effectiveAccountId),
    staleTime: 5_000,
  })

  const previewKeyIds = previewSourceIds.join(',')
  const mmPreviewQuery = useQuery({
    queryKey: ['ingestion-multi-month-preview', ownerKey, effectiveAccountId, selectedAccount?.currency ?? '', previewKeyIds, refreshNonce],
    queryFn: () =>
      api<MultiMonthPreviewData>('/ingestion/multi-month/preview', {
        account_id: effectiveAccountId,
        source_ids: previewSourceIds,
        currency: selectedAccount?.currency || undefined,
      }),
    enabled: Boolean(effectiveAccountId && previewSourceIds.length > 0),
    retry: false,
  })

  const guide = useMemo(() => getBrokerTaskGuide(broker, task), [broker, task])
  const candidateSources = useMemo(
    () => sources.filter((s) => !['cancelled', 'failed'].includes(s.status)),
    [sources],
  )

  const emitContext = (nextBroker: FirstClassBroker, nextTask: ImportTaskKind, acct: GuidedAccount | null) => {
    const g = getBrokerTaskGuide(nextBroker, nextTask)
    onGuidedContextChange({
      accountId: acct?.id ?? '',
      mode: g.recommendedMode,
      platformHint: g.platformHint,
      currency: acct?.currency,
    })
  }

  const toggleSourceSelection = (sid: string) => {
    setSelectedSourceIds((prev) => (prev.includes(sid) ? prev.filter((x) => x !== sid) : [...prev, sid]))
  }

  const handleMultiFileUpload = async (files: FileList | null) => {
    if (!files || files.length === 0) return
    if (!effectiveAccountId) {
      setMmError('请先选择目标真实账户，再一次上传多月账单。')
      return
    }
    const list = Array.from(files).slice(0, 12)
    setBatchUploading(true)
    setMmError('')
    const uploadedIds: string[] = []
    try {
      for (const file of list) {
        const fd = new FormData()
        fd.append('file', file)
        if (guide.platformHint) fd.append('platform_hint', guide.platformHint)
        if (selectedAccount?.currency) fd.append('currency_hint', selectedAccount.currency.toUpperCase())
        const d = await api<{ id: string }>('/ingestion/sources', fd)
        if (d?.id && !uploadedIds.includes(d.id)) {
          uploadedIds.push(d.id)
        }
      }
      await onSourcesUploaded()
      if (uploadedIds.length > 0) {
        emitContext(broker, task, selectedAccount)
        setSelectedSourceIds(uploadedIds)
        setPreviewSourceIds(uploadedIds)
        setShowMultiMonth(true)
      }
    } catch (e) {
      setMmError(e instanceof Error ? e.message : '批量上传多月账单失败')
    } finally {
      setBatchUploading(false)
    }
  }

  const runMultiMonthPreview = () => {
    if (!effectiveAccountId) {
      setMmError('请先选择一个真实账户再进行多月账单集中核对。')
      return
    }
    if (selectedSourceIds.length === 0) {
      setMmError('请至少勾选 1 份账单草稿（推荐勾选 2~12 个自然月）。')
      return
    }
    setMmError('')
    setPreviewSourceIds([...selectedSourceIds])
  }

  const mmPreview = mmPreviewQuery.data ?? null
  const mmQueryError = mmPreviewQuery.error instanceof Error ? mmPreviewQuery.error.message : ''
  const mmSummary = mmPreview ? summarizeMultiMonthPreview(mmPreview) : null

  return (
    <div
      className="info-note"
      role="region"
      aria-label="按账户补齐导入向导"
      style={{ marginBottom: 12, padding: '12px 14px', borderRadius: 10, display: 'flex', flexDirection: 'column', gap: 10 }}
    >
      <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', justifyContent: 'space-between', gap: 8 }}>
        <div>
          <b>按账户补齐导入（IBKR 与 moomoo 并列一等入口）</b>
          <small className="muted" style={{ display: 'block' }}>
            流程：1. 选平台与真实账户 → 2. 选导入任务 → 3. 按推荐格式上传 → 4. 核对现金与证券持仓 → 5. 提交回执
          </small>
        </div>
        <div className="action-group" style={{ flexWrap: 'wrap' }}>
          {FIRST_CLASS_BROKERS.map((b) => (
            <button
              key={b.id}
              type="button"
              disabled={batchUploading}
              className={`preset-btn ${broker === b.id ? 'active' : ''}`}
              onClick={() => {
                setBroker(b.id)
                let nextAcct = selectedAccount
                if (nextAcct) {
                  const p = nextAcct.platform.toLowerCase()
                  const mismatch =
                    (b.id === 'ibkr' && (p.includes('moomoo') || p.includes('futu'))) ||
                    (b.id === 'moomoo' && p.includes('ibkr'))
                  if (mismatch) {
                    setSelectedAccountId('')
                    setPreviewSourceIds([])
                    nextAcct = null
                  }
                }
                emitContext(b.id, task, nextAcct)
              }}
            >
              {b.label}
            </button>
          ))}
        </div>
      </div>

      <div style={{ display: 'flex', flexWrap: 'wrap', gap: 10, alignItems: 'center' }}>
        <label style={{ fontSize: 12 }}>
          目标账户
          <select
            aria-label="向导选择目标账户"
            disabled={batchUploading}
            value={effectiveAccountId}
            onChange={(e) => {
              const id = e.target.value
              setSelectedAccountId(id)
              setPreviewSourceIds([])
              setMmError('')
              const acc = accounts.find((a) => a.id === id) ?? null
              let nextBroker = broker
              if (acc) {
                const plat = acc.platform.toLowerCase()
                if (plat.includes('ibkr')) nextBroker = 'ibkr'
                else if (plat.includes('moomoo') || plat.includes('futu')) nextBroker = 'moomoo'
                setBroker(nextBroker)
              }
              emitContext(nextBroker, task, acc)
            }}
            style={{ marginLeft: 6 }}
          >
            <option value="">请选择目标真实账户…</option>
            {accounts.map((a) => (
              <option key={a.id} value={a.id}>
                {a.name}（{a.platform} · {a.currency}）
              </option>
            ))}
          </select>
        </label>

        <div className="action-group" style={{ flexWrap: 'wrap' }}>
          {IMPORT_TASKS.map((t) => (
            <button
              key={t.id}
              type="button"
              disabled={batchUploading}
              className={`preset-btn ${task === t.id ? 'active' : ''}`}
              onClick={() => {
                setTask(t.id)
                emitContext(broker, t.id, selectedAccount)
              }}
            >
              {t.label}
            </button>
          ))}
        </div>
      </div>

      <div style={{ fontSize: 12, lineHeight: 1.5 }}>
        <div><b>推荐文件：</b>{guide.recommendedFile}</div>
        <div><b>核验说明：</b>{guide.verificationPromise}</div>
        <div className="muted"><b>边界提示：</b>{guide.caution}</div>
      </div>

      {effectiveAccountId && (
        <div
          role="region"
          aria-label="账户账期覆盖状态"
          style={{ borderTop: '1px solid var(--line, #e2e8f0)', paddingTop: 8, fontSize: 12 }}
        >
          <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', justifyContent: 'space-between', gap: 8 }}>
            <span>
              <b>账户账期覆盖状态：</b>
              {coverageQuery.isLoading ? '正在读取…' : formatCoverageSummary(coverageQuery.data ?? null)}
            </span>
            {coverageQuery.data?.record_only_ranges && coverageQuery.data.record_only_ranges.length > 0 && (
              <span className="pill">
                另有仅记录区间：{coverageQuery.data.record_only_ranges.map((r) => `${r.from}~${r.to}`).join('、')}
              </span>
            )}
          </div>
        </div>
      )}

      <div
        role="region"
        aria-label="多月账单集中核对"
        style={{ borderTop: '1px solid var(--line, #e2e8f0)', paddingTop: 8, fontSize: 12 }}
      >
        <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', justifyContent: 'space-between', gap: 8 }}>
          <b>多月账单集中核对（支持一次选多份乱序上传，自动按月排序并校验跨月现金/持仓衔接）</b>
          <div className="action-group" style={{ flexWrap: 'wrap' }}>
            <label className={`secondary small file-button ${batchUploading ? 'disabled' : ''}`}>
              {batchUploading ? '批量上传并排序中…' : '一次选择多月账单上传并排序'}
              <input
                type="file"
                multiple
                aria-label="一次上传多月账单"
                disabled={batchUploading}
                accept=".csv,.tsv,.txt,.xlsx,.xls,.json,.pdf"
                onChange={(e) => {
                  void handleMultiFileUpload(e.target.files)
                  e.target.value = ''
                }}
              />
            </label>
            {candidateSources.length >= 2 && (
              <button type="button" className="text-button" onClick={() => setShowMultiMonth((v) => !v)}>
                {showMultiMonth ? '收起已上传多月选择' : `从已有草稿勾选多月（${candidateSources.length} 份）`}
              </button>
            )}
          </div>
        </div>

        {(mmError || mmQueryError) && <div className="error" role="alert" style={{ marginTop: 6 }}>{mmError || mmQueryError}</div>}

        {showMultiMonth && candidateSources.length > 0 && (
          <div style={{ marginTop: 8, display: 'flex', flexDirection: 'column', gap: 8 }}>
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8 }}>
              {candidateSources.slice(0, 12).map((s) => (
                <label key={s.id} style={{ display: 'inline-flex', alignItems: 'center', gap: 4, border: '1px solid var(--line, #e2e8f0)', padding: '3px 8px', borderRadius: 6 }}>
                  <input
                    type="checkbox"
                    checked={selectedSourceIds.includes(s.id)}
                    onChange={() => toggleSourceSelection(s.id)}
                  />
                  <span>{s.filename}</span>
                </label>
              ))}
            </div>
            <div className="action-group">
              <button
                type="button"
                className="secondary small"
                disabled={mmPreviewQuery.isFetching || selectedSourceIds.length === 0}
                onClick={runMultiMonthPreview}
              >
                {mmPreviewQuery.isFetching ? '预检中…' : `跨月排序与连续性预检（已选 ${selectedSourceIds.length} 份）`}
              </button>
            </div>
          </div>
        )}

        {mmPreview && mmSummary && (
          <div style={{ marginTop: 8, display: 'flex', flexDirection: 'column', gap: 6, padding: 8, borderRadius: 6, border: '1px solid var(--line, #e2e8f0)' }}>
            <div>
              <span className={`pill ${mmSummary.tone === 'neutral' ? '' : mmSummary.tone}`}>{mmSummary.badge}</span>{' '}
              <span>{mmSummary.headline}</span>
            </div>
            <ol style={{ margin: '4px 0', paddingLeft: 18 }}>
              {mmPreview.ordered_items.map((it) => (
                <li key={it.source_id} style={{ marginBottom: 4 }}>
                  <b>{it.filename}</b>（{it.statement_from ?? '无起日'} ~ {it.statement_to ?? '无止日'}）
                  {' · '}现金 {it.opening_cash ?? '—'} → {it.closing_cash ?? '—'}
                  {' · '}{it.month_verified ? '已核对入账' : `${it.cash_reconciled ? '现金平' : '现金待核'} / ${it.positions_reconciled ? '持仓平' : '持仓待核'}`}
                  {it.can_verify_independently && !it.month_verified ? ' · 可独立核验' : ''}
                  {' '}
                  <button
                    type="button"
                    className="text-button"
                    onClick={() => {
                      emitContext(broker, task, selectedAccount)
                      onOpenSource(it.source_id)
                    }}
                  >
                    打开核对台
                  </button>
                </li>
              ))}
            </ol>
            {mmPreview.issues.length > 0 && (
              <ul className="quality-list" style={{ margin: 0 }}>
                {mmPreview.issues.slice(0, 6).map((iss, i) => (
                  <li key={`${iss.code}-${i}`}>{iss.message}</li>
                ))}
              </ul>
            )}
          </div>
        )}
      </div>
    </div>
  )
}
