import { useCallback, useEffect, useRef, useState } from 'react'
import { api } from '../../api'
import { resolveLegacyBatchBjMonths } from '../../app/router'
import { Card, Empty, Icon } from '../app/shared'
import {
  BATCH_FIELD_LABELS,
  BATCH_FIELDS,
  fmt,
  formatLocalDate,
  kindNames,
  platformName,
  statusNames,
  type Batch,
  type Preview,
  type Row,
  type TimestampRow,
} from '../app/constants'

export type ImportUploadOptions = {
  syncParse: boolean
  autoCommit: boolean
  commitMode: 'auto' | 'record_only' | 'ledger'
  timezoneMode: 'auto' | 'manual_override'
  timezoneIana?: string
  timezoneOffset?: string
  timezoneConfirmed?: boolean
}

export type ImportUploadResult = Batch & {
  auto_committed?: boolean
  commit_mode?: string | null
  commit_result?: { new_count?: number; duplicate_count?: number } | null
  auto_commit_skipped_reason?: string | null
}

const IANA_OPTIONS = [
  { value: 'Asia/Shanghai', label: 'Asia/Shanghai（北京时间 UTC+08:00）' },
  { value: 'Asia/Kuala_Lumpur', label: 'Asia/Kuala_Lumpur（MYT UTC+08:00）' },
  { value: 'Asia/Hong_Kong', label: 'Asia/Hong_Kong（HKT UTC+08:00）' },
  { value: 'Asia/Singapore', label: 'Asia/Singapore（SGT UTC+08:00）' },
  { value: 'America/New_York', label: 'America/New_York（美东自动区分 EST/EDT）' },
  { value: 'UTC', label: 'UTC（协调世界时）' },
]

function confidenceLabel(conf?: string): string {
  if (conf === 'high') return '高置信度'
  if (conf === 'medium') return '中置信度（建议核实）'
  if (conf === 'conflict') return '存在冲突（已阻断自动入账）'
  return '未知（需人工确认）'
}

function dstLabel(issue?: string | null): string {
  if (issue === 'ambiguous') return 'DST 歧义重叠'
  if (issue === 'nonexistent') return 'DST 不存在时刻'
  if (issue === 'invalid') return '时间无法解析'
  return issue ?? ''
}

function commitModeImpactText(mode: 'auto' | 'record_only' | 'ledger', platform: string): string {
  if (mode === 'record_only') return '仅记录交易明细 · 不改动现金与持仓'
  if (mode === 'ledger') return '严格账本入账 · 会变动现金与持仓并校验余额'
  if (platform === 'moomoo') return 'moomoo 默认仅记录明细（不改现金持仓）；其他账本严格校验余额'
  return '默认按严格账本入账 · 会变动现金与持仓'
}

type ImportCenterProps = {
  batches: Batch[]
  busy: boolean
  error: string
  importPlatform: string
  importCurrency: string
  focusBatchId?: string | null
  onClearFocusBatch?: () => void
  onInspectBatchTrades?: (batchId: string) => void
  onOpenReviewBatch?: (params: { month?: string; currency?: string; focusBatchId: string }) => void
  onChangePlatform: (platform: string) => void
  onChangeCurrency: (currency: string) => void
  onUpload: (file?: File, opts?: ImportUploadOptions) => Promise<ImportUploadResult | null>
  onOpenQuickImport: () => void
  onReload: () => Promise<void>
  onNotice: (msg: string) => void
  onNavigateTrades: () => void
  onNavigateOverview: () => void
  act: (fn: () => Promise<void>) => Promise<void>
  onRetractResetAudit: () => void
}

export function ImportCenter({
  batches,
  busy,
  error,
  importPlatform,
  importCurrency,
  focusBatchId = null,
  onClearFocusBatch,
  onInspectBatchTrades,
  onOpenReviewBatch,
  onChangePlatform,
  onChangeCurrency,
  onUpload,
  onOpenQuickImport,
  onReload,
  onNotice,
  onNavigateTrades,
  onNavigateOverview,
  act,
  onRetractResetAudit,
}: ImportCenterProps) {
  const [selected, setSelected] = useState<Batch | null>(null)
  const [rows, setRows] = useState<Row[]>([])
  const [timestampRows, setTimestampRows] = useState<TimestampRow[]>([])
  const [preview, setPreview] = useState<Preview | null>(null)
  const [previewError, setPreviewError] = useState('')
  const [reviewTzMode, setReviewTzMode] = useState<'auto' | 'manual_override'>('auto')
  const [reviewTzConfirmed, setReviewTzConfirmed] = useState(false)
  const [reviewTzIana, setReviewTzIana] = useState('Asia/Shanghai')
  const [reviewCommitMode, setReviewCommitMode] = useState<'ledger' | 'record_only'>('ledger')
  const [reviewReconAck, setReviewReconAck] = useState(false)
  const [reviewSkipNote, setReviewSkipNote] = useState('')
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null)
  const [confirmRetract, setConfirmRetract] = useState(false)
  const [reviewPickerBatchId, setReviewPickerBatchId] = useState<string | null>(null)
  const [reviewPickerMonth, setReviewPickerMonth] = useState<string>('')
  // Pre-upload options: auto-detect timezone & auto-commit OFF by default (B0 bill protection)
  const [uploadTzMode, setUploadTzMode] = useState<'auto' | 'manual_override'>('auto')
  const [uploadTzIana, setUploadTzIana] = useState('Asia/Shanghai')
  const [uploadCommitMode, setUploadCommitMode] = useState<'auto' | 'record_only' | 'ledger'>('auto')
  const [autoCommitOnUpload, setAutoCommitOnUpload] = useState(false)
  const [showAdvancedUpload, setShowAdvancedUpload] = useState(false)
  const selectedIdRef = useRef<string | null>(null)
  const focusBatchIdRef = useRef<string | null>(focusBatchId)
  const focusReqIdRef = useRef(0)
  const detailReqIdRef = useRef(0)
  const openedByFocusRef = useRef<string | null>(null)
  const prevFocusPropRef = useRef<string | null>(null)

  useEffect(() => {
    selectedIdRef.current = selected?.id ?? null
  }, [selected])

  useEffect(() => {
    focusBatchIdRef.current = focusBatchId
  }, [focusBatchId])

  const reviewUnit = selected?.currency ?? importCurrency

  const openBatch = useCallback((b: Batch, skipReason = '', fromFocus = false) => {
    const reqId = ++detailReqIdRef.current
    const targetId = b.id
    selectedIdRef.current = targetId
    openedByFocusRef.current = fromFocus ? targetId : null
    setSelected(b)
    setRows((b.payload.rows ?? []).map((r) => ({ ...r })))
    setTimestampRows(b.timestamp_rows ?? [])
    setPreview(b.preview ?? null)
    setPreviewError(b.preview_error ?? '')
    setReviewSkipNote(skipReason)
    setConfirmRetract(false)
    setReviewTzConfirmed(Boolean(b.payload.timezone_confirmed))
    setReviewTzMode(b.payload.timezone_mode === 'manual_override' ? 'manual_override' : 'auto')
    const detIana = b.payload.timezone_iana || b.payload.statement_summary?.timezone_detection?.iana
    if (detIana && IANA_OPTIONS.some((o) => o.value === detIana)) {
      setReviewTzIana(detIana)
    } else {
      setReviewTzIana(uploadTzIana || 'Asia/Shanghai')
    }
    setReviewReconAck(Boolean(b.payload.reconciliation_acknowledged))
    setReviewCommitMode(
      b.payload.statement_summary?.parser === 'moomoo_english_pdf' ? 'record_only' : 'ledger',
    )
    if (!b.timestamp_rows) {
      void api<Batch>(`/batches/${encodeURIComponent(targetId)}`)
        .then((detail) => {
          // Guard against stale response overwriting a different batch or reopening after close!
          if (detailReqIdRef.current !== reqId || selectedIdRef.current !== targetId) return
          setTimestampRows(detail.timestamp_rows ?? [])
        })
        .catch(() => {})
    }
  }, [uploadTzIana])

  const closeBatchModal = useCallback((clearUrl = true) => {
    detailReqIdRef.current += 1
    focusReqIdRef.current += 1
    selectedIdRef.current = null
    openedByFocusRef.current = null
    setSelected(null)
    if (clearUrl && focusBatchIdRef.current) {
      onClearFocusBatch?.()
    }
  }, [onClearFocusBatch])

  // Auto-open/close batch modal strictly synchronized with `#trades?tab=imports&batch_id=<id>` & browser Back/Forward!
  useEffect(() => {
    let cancelled = false
    const prevFocus = prevFocusPropRef.current
    prevFocusPropRef.current = focusBatchId

    if (!focusBatchId) {
      focusReqIdRef.current += 1
      // Browser navigated back/forward to clear `batch_id`: close modal if opened by that deep link!
      if (prevFocus && openedByFocusRef.current === prevFocus) {
        detailReqIdRef.current += 1
        selectedIdRef.current = null
        openedByFocusRef.current = null
        void Promise.resolve().then(() => {
          if (!cancelled) setSelected(null)
        })
      }
      return () => {
        cancelled = true
      }
    }

    if (selectedIdRef.current === focusBatchId && openedByFocusRef.current === focusBatchId) return
    const reqId = ++focusReqIdRef.current
    const targetId = focusBatchId
    const hit = batches.find((b) => b.id === targetId)
    if (hit) {
      void Promise.resolve().then(() => {
        if (cancelled || focusReqIdRef.current !== reqId || focusBatchIdRef.current !== targetId) return
        openBatch(hit, '', true)
      })
      return () => {
        cancelled = true
      }
    }
    void api<Batch>(`/batches/${encodeURIComponent(targetId)}`)
      .then((detail) => {
        if (cancelled || focusReqIdRef.current !== reqId || focusBatchIdRef.current !== targetId) return
        if (detail?.id === targetId) openBatch(detail, '', true)
      })
      .catch(() => {
        if (cancelled || focusReqIdRef.current !== reqId || focusBatchIdRef.current !== targetId) return
        onClearFocusBatch?.()
      })
    return () => {
      cancelled = true
    }
  }, [focusBatchId, batches, openBatch, onClearFocusBatch])

  useEffect(() => {
    if (!selected) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !busy) closeBatchModal()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [selected, busy, closeBatchModal])

  async function handleFileSelect(file?: File) {
    if (!file) return
    const lowerName = (file.name || '').toLowerCase()
    if (/\.(png|jpe?g|webp|svg)$/.test(lowerName)) {
      onNotice('图片账单请使用「导入草稿与核对台」中的图片/扫描包入口（支持本机离线 OCR、原图回看与独立快照提交），请勿同时向旧入口投递。')
      return
    }
    const opts: ImportUploadOptions = {
      syncParse: true,
      autoCommit: autoCommitOnUpload,
      commitMode: uploadCommitMode,
      timezoneMode: uploadTzMode,
    }
    if (uploadTzMode === 'manual_override') {
      opts.timezoneIana = uploadTzIana
      opts.timezoneConfirmed = true
    }
    const res = await onUpload(file, opts)
    if (res && !res.auto_committed && ['review', 'failed'].includes(res.status)) {
      openBatch(res, res.auto_commit_skipped_reason || '')
    }
  }

  function buildReviewBody() {
    if (!selected) return null
    const body: Record<string, unknown> = {
      version: selected.version,
      rows,
      timezone_mode: reviewTzMode,
      mode: reviewCommitMode,
    }
    if (reviewTzMode === 'manual_override') {
      body.timezone_iana = reviewTzIana
      body.timezone_confirmed = reviewTzConfirmed
    } else if (selected.payload.requires_timezone_confirm) {
      body.timezone_confirmed = reviewTzConfirmed
    }
    if ((selected.payload.reconciliation_issues?.length ?? 0) > 0) {
      body.reconciliation_acknowledged = reviewReconAck
    }
    return body
  }

  async function saveReview(): Promise<Batch | null> {
    if (!selected) return null
    const body = buildReviewBody()
    if (!body) return null
    const updated = await api<Batch>(`/batches/${selected.id}`, body, 'PUT')
    const merged = { ...selected, ...updated }
    setSelected(merged)
    setRows(updated.payload.rows ?? [])
    setTimestampRows(updated.timestamp_rows ?? [])
    setPreview(updated.preview ?? null)
    setPreviewError(updated.preview_error ?? '')
    await onReload()
    return merged
  }

  async function saveAndCommitDirectly() {
    if (!selected) return
    const updated = await saveReview()
    if (!updated) return
    if (
      (updated.payload.issues?.length ?? 0) > 0 ||
      (updated.payload.dst_issues?.length ?? 0) > 0 ||
      (updated.payload.requires_timezone_confirm && !updated.payload.timezone_confirmed) ||
      ((updated.payload.reconciliation_issues?.length ?? 0) > 0 &&
        !updated.payload.reconciliation_acknowledged) ||
      !updated.preview
    ) {
      setReviewSkipNote(updated.preview_error || '保存后仍存在待核对问题，请先处理后再确认入账。')
      return
    }
    await api(`/batches/${encodeURIComponent(selected.id)}/commit`, {
      version: updated.version,
      mode: reviewCommitMode,
    })
    closeBatchModal(false)
    setRows([])
    setTimestampRows([])
    setPreview(null)
    setPreviewError('')
    setReviewSkipNote('')
    onRetractResetAudit()
    onNotice('')
    await onReload()
    if (reviewCommitMode === 'record_only') {
      onNavigateTrades()
      onNotice('已确认并记录交易明细（不改持仓与现金）。')
    } else {
      onNavigateOverview()
      onNotice('已确认入账。持仓、盈亏和风险分析已重新计算。')
    }
  }

  return (
    <>
      <div className="import-source-bar" style={{ flexWrap: 'wrap' }}>
        <div>
          <b>统一导入中心：账单核对 &amp; 交易明细导入</b>
          <small>
            {commitModeImpactText(uploadCommitMode, importPlatform)}（IBKR 活动账单多段 CSV 及通用多表请优先使用上方「导入草稿与核对台」）
          </small>
        </div>
        <label>
          平台来源
          <select
            aria-label="账单平台来源"
            value={importPlatform}
            onChange={(e) => {
              const p = e.target.value
              onChangePlatform(p)
              onChangeCurrency(
                ({ OKX: 'USDT', moomoo: 'USD', Alipay: 'CNY' } as Record<string, string>)[p] ?? 'USD',
              )
            }}
          >
            <option value="OKX">OKX</option>
            <option value="moomoo">moomoo</option>
            <option value="Alipay">支付宝</option>
            <option value="Other">其他</option>
          </select>
        </label>
        <label>
          账单计价币
          <select
            aria-label="账单计价币"
            value={importCurrency}
            onChange={(e) => onChangeCurrency(e.target.value)}
          >
            {['USDT', 'USD', 'CNY', 'MYR', 'HKD', 'EUR', 'JPY', 'GBP'].map((c) => (
              <option key={c}>{c}</option>
            ))}
          </select>
        </label>
        <label>
          时间依据
          <select
            aria-label="上传时间依据"
            value={uploadTzMode}
            onChange={(e) => setUploadTzMode(e.target.value as 'auto' | 'manual_override')}
          >
            <option value="auto">按文件自动识别（推荐）</option>
            <option value="manual_override">主动指定 IANA 时区</option>
          </select>
        </label>
        {uploadTzMode === 'manual_override' && (
          <label>
            指定时区
            <select
              aria-label="上传指定 IANA 时区"
              value={uploadTzIana}
              onChange={(e) => setUploadTzIana(e.target.value)}
            >
              {IANA_OPTIONS.map((o) => (
                <option key={o.value} value={o.value}>
                  {o.label}
                </option>
              ))}
            </select>
          </label>
        )}
        <label>
          入账方式
          <select
            aria-label="上传默认入账方式"
            value={uploadCommitMode}
            onChange={(e) =>
              setUploadCommitMode(e.target.value as 'auto' | 'record_only' | 'ledger')
            }
          >
            <option value="auto">自动选择（moomoo 仅明细 / 其余账本）</option>
            <option value="record_only">仅记录明细（不改现金持仓）</option>
            <option value="ledger">严格账本（变动现金持仓）</option>
          </select>
        </label>
        <label style={{ display: 'flex', flexDirection: 'row', alignItems: 'center', gap: 6 }}>
          <input
            type="checkbox"
            checked={autoCommitOnUpload}
            onChange={(e) => setAutoCommitOnUpload(e.target.checked)}
          />
          <span>无差异直接入账</span>
        </label>
        <button
          type="button"
          className="text-button"
          aria-expanded={showAdvancedUpload}
          onClick={() => setShowAdvancedUpload((v) => !v)}
        >
          高级选项 {showAdvancedUpload ? '▴' : '▾'}
        </button>
        <button type="button" className="secondary" disabled={busy} onClick={onOpenQuickImport}>
          批量导入明细
        </button>
      </div>

      {showAdvancedUpload && (
        <div
          className="import-source-bar"
          style={{ marginTop: -8 }}
        >
          <small>
            规则保护：含 <code>Z</code> 或 <code>±HH:MM</code> 的绝对时间永不被默认或表单偏移改写；仅无时区记录在自动高置信度或主动指定时区下解释。
          </small>
          <a className="text-button" href={`/api/template?currency=${importCurrency}`}>
            <Icon name="download" size={16} />
            下载 CSV 模板
          </a>
        </div>
      )}

      <Card className="dropzone">
        <div
          onDragOver={(e) => e.preventDefault()}
          onDrop={(e) => {
            e.preventDefault()
            void handleFileSelect(e.dataTransfer.files[0])
          }}
        >
          <div className="upload-icon">
            <Icon name="upload" size={30} />
          </div>
          <h2>拖入或选择账单文件</h2>
          <p>
            {autoCommitOnUpload
              ? '自动识别平台与时区，核对无误直接入账'
              : '上传后立即解析，核对确认再入账'}
          </p>
          <label className={`primary file-button ${busy ? 'disabled' : ''}`}>
            {busy ? '正在解析…' : '选择账单'}
            <input
              type="file"
              aria-label="选择账单文件"
              disabled={busy}
              accept=".csv,.xlsx,.pdf,.png,.jpg,.jpeg,.webp"
              onChange={(e) => {
                void handleFileSelect(e.target.files?.[0])
                e.target.value = ''
              }}
            />
          </label>
          <small title="支持 OKX 统一交易 PDF、moomoo 英文月结单 PDF、标准 CSV/XLSX 与截图凭证">
            支持 OKX / moomoo PDF、CSV / XLSX、图片 · 最大 20 MB
          </small>
        </div>
      </Card>

      <Card>
        <div className="section-heading">
          <h2>
            导入批次 <span className="count">{batches.length}</span>
          </h2>
          <button className="text-button" onClick={() => void act(onReload)}>
            <Icon name="refresh" size={16} />
            刷新
          </button>
        </div>
        {batches.length ? (
          <div className="batch-list">
            {batches.map((b) => (
              <div key={b.id}>
                <span className="document-icon">{b.filename.split('.').pop()?.toUpperCase()}</span>
                <div className="batch-name">
                  <b>{b.filename}</b>
                  <small>
                    {platformName(b.platform)} · {b.currency} · {formatLocalDate(b.created_at)} ·{' '}
                    {b.payload.rows?.length ?? 0} 条候选记录 · v{b.version}
                    {b.payload.requires_timezone_confirm && !b.payload.timezone_confirmed
                      ? ' · 待确认时区'
                      : ''}
                    {(b.payload.reconciliation_issues?.length ?? 0) > 0 ? ' · 有核对差异' : ''}
                  </small>
                </div>
                <span className={`pill ${b.status === 'committed' ? 'green' : ''}`}>
                  {statusNames[b.status]}
                </span>
                {b.status === 'failed' && (
                  <button
                    className="secondary"
                    disabled={busy}
                    onClick={() =>
                      void act(async () => {
                        await api(`/batches/${b.id}/retry`, {})
                        await onReload()
                        onNotice('已重新提交解析任务。')
                      })
                    }
                  >
                    重试
                  </button>
                )}
                {onInspectBatchTrades && ['committed', 'retracted'].includes(b.status) && (
                  <button
                    type="button"
                    className="text-button"
                    onClick={() => onInspectBatchTrades(b.id)}
                  >
                    查看交易记录
                  </button>
                )}
                {onOpenReviewBatch && ['committed', 'retracted'].includes(b.status) && (() => {
                  const { months, reliable } = resolveLegacyBatchBjMonths(b)
                  const singleReliableMonth = reliable && months.length === 1 ? months[0] : null
                  if (singleReliableMonth) {
                    return (
                      <button
                        type="button"
                        className="text-button"
                        onClick={() =>
                          onOpenReviewBatch({
                            month: singleReliableMonth,
                            currency: b.currency || undefined,
                            focusBatchId: b.id,
                          })
                        }
                      >
                        复盘 {singleReliableMonth}
                      </button>
                    )
                  }
                  const isPicking = reviewPickerBatchId === b.id
                  if (!isPicking) {
                    return (
                      <button
                        type="button"
                        className="text-button"
                        onClick={() => {
                          setReviewPickerBatchId(b.id)
                          setReviewPickerMonth(months.length > 0 ? months[months.length - 1] : '')
                        }}
                      >
                        {months.length > 1 ? '选择跨月复盘' : '选择月份复盘'}
                      </button>
                    )
                  }
                  const validPick = /^\d{4}-\d{2}$/.test(reviewPickerMonth)
                  return (
                    <span className="action-group" style={{ gap: 6, flexWrap: 'wrap' }}>
                      {months.length > 1 ? (
                        <select
                          aria-label="选择旧批次复盘月份"
                          value={reviewPickerMonth}
                          onChange={(e) => setReviewPickerMonth(e.target.value)}
                          style={{ padding: '4px 6px', fontSize: 12 }}
                        >
                          {months.map((m) => (
                            <option key={m} value={m}>
                              {m}（北京月）
                            </option>
                          ))}
                        </select>
                      ) : (
                        <input
                          type="month"
                          aria-label="选择旧批次复盘月份"
                          value={reviewPickerMonth}
                          onChange={(e) => setReviewPickerMonth(e.target.value)}
                          style={{ padding: '3px 6px', fontSize: 12 }}
                        />
                      )}
                      <button
                        type="button"
                        className="secondary"
                        disabled={!validPick}
                        onClick={() => {
                          if (!validPick) return
                          setReviewPickerBatchId(null)
                          onOpenReviewBatch({
                            month: reviewPickerMonth,
                            currency: b.currency || undefined,
                            focusBatchId: b.id,
                          })
                        }}
                      >
                        打开复盘
                      </button>
                      <button
                        type="button"
                        className="text-button"
                        onClick={() => setReviewPickerBatchId(null)}
                      >
                        取消
                      </button>
                    </span>
                  )
                })()}
                <button
                  className="secondary"
                  disabled={['queued', 'parsing'].includes(b.status)}
                  onClick={() => openBatch(b)}
                >
                  {b.status === 'committed' ? '查看凭证' : '核对记录'}
                  <Icon name="arrow" size={16} />
                </button>
                {!['committed', 'retracted', 'parsing'].includes(b.status) &&
                  (confirmDeleteId === b.id ? (
                    <>
                      <button
                        className="danger-button"
                        disabled={busy}
                        onClick={() =>
                          void act(async () => {
                            await api(`/batches/${b.id}`, undefined, 'DELETE')
                            setConfirmDeleteId(null)
                            await onReload()
                            onNotice('已安全清理未入账批次。')
                          })
                        }
                      >
                        确认删除
                      </button>
                      <button className="text-button" onClick={() => setConfirmDeleteId(null)}>
                        取消
                      </button>
                    </>
                  ) : (
                    <button
                      className="text-button"
                      disabled={busy}
                      onClick={() => setConfirmDeleteId(b.id)}
                    >
                      删除
                    </button>
                  ))}
              </div>
            ))}
          </div>
        ) : (
          <Empty title="尚未上传账单" />
        )}
      </Card>

      {selected && (
        <div className="modal-backdrop">
          <section className="modal" role="dialog" aria-modal="true" aria-label="核对账单">
            <div className="modal-header">
              <div>
                <span className="eyebrow">REVIEW BEFORE POSTING</span>
                <h2>{selected.filename}</h2>
              </div>
              <button className="close" onClick={() => closeBatchModal(true)} aria-label="关闭核对">
                ×
              </button>
            </div>
            <div className="modal-body">
              {error && (
                <div className="error modal-error" role="alert">
                  {error}
                </div>
              )}
              {reviewSkipNote && (
                <p className="info-note">
                  <b>已为您暂停自动入账，请核对后确认：</b>
                  {reviewSkipNote}
                </p>
              )}
              <div className="review-summary">
                <span className="pill">{statusNames[selected.status]}</span>
                <span>
                  {platformName(selected.platform)} · {reviewUnit} · {rows.length} 条记录 · 版本{' '}
                  {selected.version}
                </span>
                <a
                  className="text-button"
                  href={`/api/batches/${selected.id}/source`}
                  target="_blank"
                  rel="noreferrer"
                >
                  打开原始凭证 ↗
                </a>
                {onInspectBatchTrades && ['committed', 'retracted'].includes(selected.status) && (
                  <button
                    type="button"
                    className="text-button"
                      onClick={() => {
                        const bid = selected.id
                        closeBatchModal(false)
                        onInspectBatchTrades(bid)
                      }}
                  >
                    查看关联交易 ↗
                  </button>
                )}
              </div>
              {selected.payload.notes?.map((n) => (
                <p className="info-note" key={n}>
                  {n}
                </p>
              ))}
              {selected.payload.statement_summary && (
                <div className="preview-result">
                  <b>
                    月结单汇总核对（
                    {selected.payload.statement_summary.reconciled ? '已平账' : '待核对差异'}）
                  </b>
                  <p>
                    成交 {selected.payload.statement_summary.trade_count ?? 0} 笔 · 期末持仓{' '}
                    {selected.payload.statement_summary.ending_position_count ?? 0} 项
                    {Object.entries(selected.payload.statement_summary.by_currency ?? {})
                      .map(
                        ([cur, st]) =>
                          ` · ${cur} 成交额 ${st.amount_sum} / 手续费 ${st.fee_sum} / 净额 ${st.net_sum}`,
                      )
                      .join('')}
                  </p>
                  {(selected.payload.statement_summary.equivalent_subtotals_ignored_count ?? 0) >
                    0 && (
                    <small>
                      已自动忽略{' '}
                      {selected.payload.statement_summary.equivalent_subtotals_ignored_count} 条{' '}
                      {selected.payload.statement_summary.base_currency} 等值小计行，绝不重复计费。
                    </small>
                  )}
                  {(selected.payload.statement_summary.statement_period ||
                    selected.payload.statement_summary.timezone_detection?.reasons?.length) && (
                    <p style={{ marginTop: 6 }}>
                      <b>自动识别元数据</b>：
                      {selected.payload.statement_summary.statement_period
                        ? `账期 ${selected.payload.statement_summary.statement_period} · `
                        : ''}
                      {selected.payload.statement_summary.recommended_mode
                        ? `推荐模式 ${selected.payload.statement_summary.recommended_mode === 'ledger' ? '严格账本' : '仅记录明细'} · `
                        : ''}
                      {selected.payload.statement_summary.timezone_detection?.offset
                        ? `时区 UTC${selected.payload.statement_summary.timezone_detection.offset}（${
                            selected.payload.statement_summary.timezone_detection.confidence === 'high'
                              ? '高置信度自动确认'
                              : selected.payload.statement_summary.timezone_detection.confidence === 'conflict'
                                ? '存在冲突待确认'
                                : '建议人工核实'
                          }）`
                        : ''}
                      {selected.payload.statement_summary.timezone_detection?.reasons?.length
                        ? ` — ${selected.payload.statement_summary.timezone_detection.reasons.join('；')}`
                        : ''}
                    </p>
                  )}
                  {selected.payload.statement_summary.cash_changes &&
                    Object.keys(selected.payload.statement_summary.cash_changes).length > 0 && (
                      <p style={{ marginTop: 6 }}>
                        <b>Changes in Cash 现金核对</b>（
                        {selected.payload.statement_summary.cash_reconciled ? '已平账' : '待核对差异'}
                        {selected.payload.statement_summary.cash_has_fx_exchange
                          ? ' · 含跨币种换汇'
                          : ''}
                        ）：
                        {Object.entries(selected.payload.statement_summary.cash_changes)
                          .filter(([, c]) => c.movement_count > 0 || Number(c.starting_cash) !== 0 || Number(c.ending_cash) !== 0)
                          .map(
                            ([cur, c]) =>
                              ` ${cur} 期初 ${c.starting_cash} → 期末 ${c.ending_cash}（${c.movement_count} 条流水）`,
                          )
                          .join(' · ')}
                      </p>
                    )}
                </div>
              )}
              {selected.payload.statement_summary?.timezone_detection && (
                <div
                  className={
                    selected.payload.statement_summary.timezone_detection.confidence === 'high'
                      ? 'preview-result'
                      : 'error'
                  }
                  style={{ marginBottom: 8 }}
                >
                  <b>
                    时区规则检测：
                    {confidenceLabel(selected.payload.statement_summary.timezone_detection.confidence)}
                  </b>
                  <p>
                    {selected.payload.statement_summary.timezone_detection.iana
                      ? `识别时区 ${selected.payload.statement_summary.timezone_detection.iana}`
                      : selected.payload.statement_summary.timezone_detection.offset
                        ? `识别偏移 UTC${selected.payload.statement_summary.timezone_detection.offset}`
                        : '未自动确定时区'}
                    {selected.payload.statement_summary.timezone_detection.source
                      ? ` · 来源 ${selected.payload.statement_summary.timezone_detection.source}`
                      : ''}
                    {selected.payload.statement_summary.timezone_detection.reasons?.length
                      ? ` — ${selected.payload.statement_summary.timezone_detection.reasons.join('；')}`
                      : ''}
                  </p>
                  {selected.payload.statement_summary.timezone_detection.confidence !== 'high' && (
                    <small>
                      低置信度、存在冲突或落入 DST 边界时已暂停自动入账，请人工核实后再确认。
                    </small>
                  )}
                </div>
              )}
              {(selected.payload.dst_issues?.length ?? 0) > 0 && (
                <p className="error">
                  夏令时边界阻断：检测到 {selected.payload.dst_issues?.length} 笔记录落入歧义重叠或不存在时刻，请直接修正为带显式偏移的时间。
                </p>
              )}
              {selected.payload.reconciliation_issues?.map((msg, i) => (
                <p className="error" key={`rec-${i}`}>
                  核对阻断：{msg}
                </p>
              ))}
              {['review', 'failed'].includes(selected.status) && (
                <div className="info-note">
                  <b>时间依据与时区设置</b>
                  <small style={{ display: 'block', marginTop: 4 }}>
                    含 Z 或 ±HH:MM 的绝对时间永不被改写；仅无时区记录按所选 IANA 时区解释。
                  </small>
                  <div
                    style={{
                      display: 'flex',
                      gap: 12,
                      alignItems: 'center',
                      marginTop: 8,
                      flexWrap: 'wrap',
                    }}
                  >
                    <label>
                      时间依据{' '}
                      <select
                        aria-label="核对时间依据"
                        value={reviewTzMode}
                        onChange={(e) => {
                          setReviewTzMode(e.target.value as 'auto' | 'manual_override')
                          setPreview(null)
                        }}
                      >
                        <option value="auto">保持自动识别 / 原始绝对时间</option>
                        <option value="manual_override">主动指定 IANA 时区（仅无时区行）</option>
                      </select>
                    </label>
                    {reviewTzMode === 'manual_override' && (
                      <label>
                        IANA 时区{' '}
                        <select
                          aria-label="原账单时区偏移"
                          value={reviewTzIana}
                          onChange={(e) => {
                            setReviewTzIana(e.target.value)
                            setPreview(null)
                          }}
                        >
                          {IANA_OPTIONS.map((o) => (
                            <option key={o.value} value={o.value}>
                              {o.label}
                            </option>
                          ))}
                        </select>
                      </label>
                    )}
                    {(selected.payload.requires_timezone_confirm || reviewTzMode === 'manual_override') && (
                      <label style={{ display: 'flex', gap: 6, alignItems: 'center' }}>
                        <input
                          type="checkbox"
                          checked={reviewTzConfirmed}
                          onChange={(e) => {
                            setReviewTzConfirmed(e.target.checked)
                            setPreview(null)
                          }}
                        />
                        我已核实无时区交易时间的原始时区
                      </label>
                    )}
                  </div>
                </div>
              )}
              {timestampRows.length > 0 && (
                <div className="table-scroll" style={{ marginBottom: 10 }}>
                  <table>
                    <thead>
                      <tr>
                        <th>资产</th>
                        <th>原文时间</th>
                        <th>时区标记</th>
                        <th>入库 UTC</th>
                        <th>北京时间</th>
                        <th>归属日</th>
                        <th>状态</th>
                      </tr>
                    </thead>
                    <tbody>
                      {timestampRows.map((tr, i) => (
                        <tr key={`${tr.source_id}-${i}`}>
                          <td>{tr.symbol || '—'}</td>
                          <td><code>{tr.raw_occurred_at || '—'}</code></td>
                          <td>{tr.has_explicit_tz ? '绝对时间（不可改写）' : '无时区'}</td>
                          <td><code>{tr.utc_iso || '—'}</code></td>
                          <td>{tr.bj_display || '—'}</td>
                          <td>
                            {tr.attribution_date || '—'}
                            {tr.is_cross_day ? <span className="pill" style={{ marginLeft: 4 }}>跨日</span> : null}
                          </td>
                          <td>
                            {tr.dst_issue ? (
                              <span className="error">{dstLabel(tr.dst_issue)}</span>
                            ) : (
                              <span>正常</span>
                            )}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
              {selected.payload.issues?.map((i) => (
                <p className="error" key={i.row}>
                  第 {i.row} 行：{i.error}
                </p>
              ))}
              {selected.payload.raw_text && (
                <details>
                  <summary>查看原文</summary>
                  <pre className="raw-text">{selected.payload.raw_text}</pre>
                </details>
              )}
              {['png', 'jpg', 'jpeg', 'webp'].includes(
                selected.filename.split('.').pop()?.toLowerCase() ?? '',
              ) && (
                <img
                  className="source-image"
                  src={`/api/batches/${selected.id}/source`}
                  alt="上传账单原图"
                />
              )}
              <div className="table-scroll review-table">
                <table>
                  <thead>
                    <tr>
                      {BATCH_FIELD_LABELS.map((l) => (
                        <th key={l}>{l}</th>
                      ))}
                      <th />
                    </tr>
                  </thead>
                  <tbody>
                    {rows.map((row, idx) => (
                      <tr key={idx}>
                        {BATCH_FIELDS.map((key) => (
                          <td key={key}>
                            {selected.status === 'committed' || selected.status === 'retracted' ? (
                              <span>{row[key]}</span>
                            ) : key === 'kind' ? (
                              <select
                                aria-label={`${idx + 1}行类型`}
                                value={row[key]}
                                onChange={(e) => {
                                  setRows(
                                    rows.map((r, i) =>
                                      i === idx ? { ...r, [key]: e.target.value } : r,
                                    ),
                                  )
                                  setPreview(null)
                                }}
                              >
                                {Object.entries(kindNames).map(([k, v]) => (
                                  <option key={k} value={k}>
                                    {v}
                                  </option>
                                ))}
                              </select>
                            ) : (
                              <input
                                aria-label={`${idx + 1}行${BATCH_FIELD_LABELS[BATCH_FIELDS.indexOf(key)]}`}
                                value={row[key] ?? ''}
                                onChange={(e) => {
                                  setRows(
                                    rows.map((r, i) =>
                                      i === idx ? { ...r, [key]: e.target.value } : r,
                                    ),
                                  )
                                  setPreview(null)
                                }}
                              />
                            )}
                          </td>
                        ))}
                        <td>
                          {['review', 'failed'].includes(selected.status) && (
                            <button
                              className="text-button"
                              aria-label={`删除第${idx + 1}行候选`}
                              onClick={() => {
                                setRows(rows.filter((_, i) => i !== idx))
                                setPreview(null)
                              }}
                            >
                              ×
                            </button>
                          )}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              {['review', 'failed'].includes(selected.status) && (
                <button
                  className="secondary"
                  onClick={() => {
                    setRows([
                      ...rows,
                      {
                        source_id: `manual-${crypto.randomUUID()}`,
                        occurred_at: new Date().toISOString(),
                        kind: 'BUY',
                        symbol: '',
                        currency: reviewUnit,
                        quantity: '',
                        price: '',
                        fee: '',
                        fee_currency: reviewUnit,
                      },
                    ])
                    setPreview(null)
                  }}
                >
                  ＋ 添加候选记录
                </button>
              )}
              {previewError && (
                <p className="error" role="alert">
                  预览校验未通过：{previewError}
                </p>
              )}
              {preview && (
                <div className="preview-result">
                  <b>预入账校验通过</b>
                  <p>
                    新增 {preview.new_count} 条，已存在且内容一致 {preview.duplicate_count} 条。
                    {preview.note ? preview.note : `入账后现金 ${fmt(preview.cash, 8)} ${reviewUnit}。`}
                  </p>
                  {preview.positions.map((p) => (
                    <p key={p.symbol}>
                      {p.symbol} 净持仓 {fmt(p.quantity, 8)} · 成本 {fmt(p.cost, 8)} {reviewUnit}
                    </p>
                  ))}
                  <small>
                    请确认来源ID、时区、手续费和账户范围。重复记录依赖稳定来源ID；不要给同一笔交易改ID后再次导入。
                  </small>
                </div>
              )}
              {['review', 'failed'].includes(selected.status) && (
                <div className="info-note">
                  <b>导入模式与影响：</b>
                  <select
                    aria-label="入账模式"
                    value={reviewCommitMode}
                    onChange={(e) => {
                      setReviewCommitMode(e.target.value as 'ledger' | 'record_only')
                      setPreview(null)
                    }}
                  >
                    <option value="record_only">
                      仅记录交易明细（不改持仓/现金，适合月结单纯成交导入）
                    </option>
                    <option value="ledger">严格账本入账（校验完整现金与期末持仓余额）</option>
                  </select>
                  <small style={{ display: 'block', marginTop: 4 }}>
                    {reviewCommitMode === 'record_only'
                      ? '影响范围：仅写入交易明细，不改动现金和持仓数量。'
                      : '影响范围：写入账本事件，会变动现金和持仓并校验余额连续性。'}
                  </small>
                </div>
              )}
              {['review', 'failed'].includes(selected.status) &&
                (selected.payload.reconciliation_issues?.length ?? 0) > 0 && (
                  <label style={{ display: 'flex', gap: 6, alignItems: 'center', marginTop: 8 }}>
                    <input
                      type="checkbox"
                      checked={reviewReconAck}
                      onChange={(e) => {
                        setReviewReconAck(e.target.checked)
                        setPreview(null)
                      }}
                    />
                    我已人工复核上述核对差异，同意按当前记录保存
                  </label>
                )}
              {confirmRetract && (
                <div className="info-note error">
                  撤销后，该批次不再参与计算；凭证与操作记录保留。有依赖的后续流水会阻止撤销。
                </div>
              )}
            </div>
            <div className="modal-footer">
              {selected.status === 'committed' ? (
                <button
                  className="danger-button"
                  disabled={busy}
                  onClick={() =>
                    confirmRetract
                      ? void act(async () => {
                          await api(`/batches/${encodeURIComponent(selected.id)}/retract`, { version: selected.version })
                          // Clear URL `batch_id` before reload so the retracted modal never re-opens!
                          closeBatchModal(true)
                          setRows([])
                          setPreview(null)
                          onRetractResetAudit()
                          onNotice('')
                          await onReload()
                          onNotice('批次已撤销，凭证与审计记录已保留。')
                        })
                      : setConfirmRetract(true)
                  }
                >
                  {confirmRetract ? '确认撤销该批次' : '撤销批次'}
                </button>
              ) : (
                <span className="muted">核对 → 预览 → 入账</span>
              )}
              <div>
                <button className="secondary" onClick={() => closeBatchModal(true)}>
                  关闭
                </button>
                {['review', 'failed'].includes(selected.status) && (
                  <>
                    <button
                      className="secondary"
                      disabled={busy}
                      onClick={() => void act(async () => { await saveReview() })}
                    >
                      保存核对并预览
                    </button>
                    {!preview ? (
                      <button
                        className="primary"
                        disabled={
                          busy ||
                          rows.length === 0 ||
                          (selected.payload.issues?.length ?? 0) > 0 ||
                          (selected.payload.dst_issues?.length ?? 0) > 0 ||
                          Boolean(selected.payload.requires_timezone_confirm && !reviewTzConfirmed) ||
                          ((selected.payload.reconciliation_issues?.length ?? 0) > 0 && !reviewReconAck)
                        }
                        onClick={() => void act(saveAndCommitDirectly)}
                      >
                        一键确认并入账
                      </button>
                    ) : (
                      <button
                        className="primary"
                        disabled={
                          busy ||
                          (selected.payload.issues?.length ?? 0) > 0 ||
                          (selected.payload.dst_issues?.length ?? 0) > 0 ||
                          Boolean(
                            selected.payload.requires_timezone_confirm &&
                              !selected.payload.timezone_confirmed,
                          ) ||
                          ((selected.payload.reconciliation_issues?.length ?? 0) > 0 &&
                            !selected.payload.reconciliation_acknowledged)
                        }
                        onClick={() =>
                          void act(async () => {
                            await api(`/batches/${encodeURIComponent(selected.id)}/commit`, {
                              version: selected.version,
                              mode: reviewCommitMode,
                            })
                            closeBatchModal(false)
                            setRows([])
                            setPreview(null)
                            setReviewSkipNote('')
                            onRetractResetAudit()
                            onNotice('')
                            await onReload()
                            if (reviewCommitMode === 'record_only') {
                              onNavigateTrades()
                              onNotice('已仅记录交易明细（不改持仓与现金）。')
                            } else {
                              onNavigateOverview()
                              onNotice('已入账。持仓、盈亏和风险分析已重新计算。')
                            }
                          })
                        }
                      >
                        确认入账
                      </button>
                    )}
                  </>
                )}
              </div>
            </div>
          </section>
        </div>
      )}
    </>
  )
}
