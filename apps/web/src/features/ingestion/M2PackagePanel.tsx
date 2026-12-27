import { useCallback, useEffect, useRef, useState } from 'react'
import { api } from '../../api'
import {
  compareSnapshotWithLivePositions,
  hasRealAccountId,
  type LiveHoldingPosition,
  type SnapshotCompareRow,
} from './snapshotCompare'

export type PackageAttachment = {
  id: string
  source_id: string
  filename: string
  suffix: string
  mime_type: string
  byte_size: number
  sha256: string
  storage_status: string
  page_count: number | null
  width: number | null
  height: number | null
  sort_order: number
  active_in_manifest: boolean
}

export type OverlapCandidate = {
  id: string
  left_row_index: number
  right_row_index: number
  left_attachment_id: string
  right_attachment_id: string
  text_preview: string
  resolution: 'pending' | 'same_row' | 'two_trades' | 'uncertain'
}

export type RowLocator = {
  attachment_id?: string
  page_no?: number
  bbox?: number[] | null
  transform?: { orig_width?: number; orig_height?: number }
}

type ExtractionProgress = {
  source_id: string
  source_status: string
  job_id?: string
  generation: number
  manifest_version: number
  status: string
  completed_pages: number
  total_pages: number | null
  failed_pages: Array<{ attachment_id?: string; page_no?: number; error_code?: string; error_message?: string }>
  error_code: string | null
  error_message: string | null
  cancel_requested: boolean
}

type OcrStatus = {
  ok: boolean
  weights_available: boolean
  code: string
  message: string
}

function ImageWithOverlay({
  sourceId,
  attachment,
  bbox,
  origWidth,
  origHeight,
  maxHeight = 360,
}: {
  sourceId: string
  attachment: PackageAttachment
  bbox?: number[] | null
  origWidth?: number
  origHeight?: number
  maxHeight?: number
}) {
  const w = origWidth || attachment.width || 0
  const h = origHeight || attachment.height || 0
  if (!attachment.mime_type.startsWith('image/')) {
    return (
      <a
        className="secondary"
        href={`/api/ingestion/sources/${encodeURIComponent(sourceId)}/attachments/${encodeURIComponent(attachment.id)}/original`}
        download={attachment.filename}
      >
        下载 PDF 原件核对（{attachment.filename}）
      </a>
    )
  }
  return (
    <div
      style={{
        position: 'relative',
        display: 'inline-block',
        maxWidth: '100%',
        border: '1px solid #d1d5db',
        borderRadius: 6,
        overflow: 'hidden',
      }}
    >
      <img
        src={`/api/ingestion/sources/${encodeURIComponent(sourceId)}/attachments/${encodeURIComponent(attachment.id)}/original`}
        alt={attachment.filename}
        style={{ display: 'block', maxWidth: '100%', maxHeight }}
      />
      {bbox && bbox.length === 4 && w > 0 && h > 0 && (
        <svg
          viewBox={`0 0 ${w} ${h}`}
          style={{ position: 'absolute', inset: 0, width: '100%', height: '100%', pointerEvents: 'none' }}
        >
          <rect
            x={bbox[0]}
            y={bbox[1]}
            width={Math.max(4, bbox[2] - bbox[0])}
            height={Math.max(4, bbox[3] - bbox[1])}
            fill="rgba(234, 179, 8, 0.24)"
            stroke="#ca8a04"
            strokeWidth={Math.max(2, w * 0.005)}
          />
        </svg>
      )}
    </div>
  )
}

export function M2PackageCreatorBar({
  onCreated,
}: {
  onCreated: (sourceId: string) => void
}) {
  const [ocrStatus, setOcrStatus] = useState<OcrStatus | null>(null)
  const [pkgTitle, setPkgTitle] = useState('')
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')

  useEffect(() => {
    let active = true
    void api<OcrStatus>('/ingestion/ocr/status')
      .then((res) => {
        if (active) setOcrStatus(res)
      })
      .catch(() => {})
    return () => {
      active = false
    }
  }, [])

  const handleCreate = async () => {
    setBusy(true)
    setErr('')
    try {
      const res = await api<{ id: string }>('/ingestion/packages', {
        title: pkgTitle.trim() || undefined,
      })
      setPkgTitle('')
      onCreated(res.id)
    } catch (e) {
      setErr(e instanceof Error ? e.message : '创建图片/扫描包失败')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="info-note" role="region" aria-label="图片与扫描PDF导入包" style={{ marginBottom: 12 }}>
      <div className="action-group" style={{ flexWrap: 'wrap', justifyContent: 'space-between', alignItems: 'center' }}>
        <div>
          <b>图片账单与扫描 PDF 导入包</b>
          <small className="muted" style={{ display: 'block', marginTop: 2 }}>
            原件留存本机并按顺序识别；建包后在核对弹窗内上传、删改调序、并排核对重叠及独立提交快照。
          </small>
        </div>
        <div className="action-group" style={{ flexWrap: 'wrap' }}>
          {ocrStatus && (
            <span className={`pill ${ocrStatus.weights_available ? 'green' : 'warn'}`}>
              {ocrStatus.weights_available ? '离线 OCR 权重就绪' : '缺本地权重 · 人工核对降级'}
            </span>
          )}
          <input
            type="text"
            aria-label="新建图片包名称"
            placeholder="可选：包名称"
            value={pkgTitle}
            onChange={(e) => setPkgTitle(e.target.value)}
            style={{ width: 180 }}
          />
          <button type="button" className="secondary" disabled={busy} onClick={() => void handleCreate()}>
            新建图片/扫描包
          </button>
        </div>
      </div>
      {err && <div className="toast error" role="alert" style={{ marginTop: 8 }}>{err}</div>}
    </div>
  )
}

export function M2PackageDialogSection({
  sourceId,
  sourceKind,
  sourceStatus,
  activeCommitGroupId,
  selectedAccountId,
  selectedMode,
  statementKind,
  snapshotRows,
  attachments,
  overlapCandidates,
  rowLocators,
  highlightedLocator,
  onClearHighlight,
  onSyncDetail,
  onOpenDerivedSource,
}: {
  sourceId: string
  sourceKind: string
  sourceStatus: string
  activeCommitGroupId: string | null
  selectedAccountId?: string | null
  selectedMode: string
  statementKind?: string
  snapshotRows?: Array<{ symbol: string; trade_currency: string; quantity: string | null; gross_amount: string | null }>
  attachments: PackageAttachment[]
  overlapCandidates: OverlapCandidate[]
  rowLocators: Record<number, RowLocator>
  highlightedLocator: RowLocator | null
  onClearHighlight?: () => void
  onSyncDetail: () => void
  onOpenDerivedSource: (derivedSourceId: string) => void
}) {
  const [busy, setBusy] = useState(false)
  const [msg, setMsg] = useState('')
  const [err, setErr] = useState('')
  const [progress, setProgress] = useState<ExtractionProgress | null>(null)
  const [pollNonce, setPollNonce] = useState(0)
  const [viewerAttId, setViewerAttId] = useState<string>('')
  const [activeOverlapId, setActiveOverlapId] = useState<string>('')
  const [liveState, setLiveState] = useState<{
    scopeKey: string
    status: 'loaded' | 'error'
    positions: LiveHoldingPosition[]
    errorMessage?: string
  } | null>(null)

  const onSyncRef = useRef(onSyncDetail)
  useEffect(() => {
    onSyncRef.current = onSyncDetail
  }, [onSyncDetail])

  // Track terminal generation synced ONCE to avoid polling loop overwriting user edits,
  // and guard out-of-order /progress responses with a monotonic sequence counter.
  const syncedTerminalKeyRef = useRef<string>('')
  const progressSeqRef = useRef<number>(0)

  const fetchProgress = useCallback(async (sid: string) => {
    const seq = ++progressSeqRef.current
    try {
      const p = await api<ExtractionProgress>(`/ingestion/sources/${encodeURIComponent(sid)}/progress`)
      if (seq < progressSeqRef.current) return null
      setProgress((prev) => {
        if (prev && prev.source_id === p.source_id && p.generation < prev.generation) {
          return prev
        }
        return p
      })
      const terminal = p.status === 'succeeded' || p.status === 'partial' || p.status === 'failed' || p.status === 'cancelled'
      const tKey = `${sid}:${p.generation}:${p.status}`
      if (terminal && p.generation > 0 && syncedTerminalKeyRef.current !== tKey) {
        syncedTerminalKeyRef.current = tKey
        onSyncRef.current()
      }
      return p
    } catch {
      return null
    }
  }, [])

  useEffect(() => {
    if (sourceKind !== 'package') return
    let stopped = false
    let intervalId: number | null = null
    const startInterval = () => {
      if (stopped || intervalId !== null) return
      intervalId = window.setInterval(() => {
        if (stopped) return
        void fetchProgress(sourceId).then((p) => {
          if (p && p.status !== 'queued' && p.status !== 'running') {
            if (intervalId !== null) {
              window.clearInterval(intervalId)
              intervalId = null
            }
          }
        })
      }, 1000)
    }
    const initTimer = window.setTimeout(() => {
      if (stopped) return
      void fetchProgress(sourceId).then((p) => {
        if (!stopped && (sourceStatus === 'extracting' || p?.status === 'queued' || p?.status === 'running')) {
          startInterval()
        }
      })
    }, 0)
    if (sourceStatus === 'extracting') {
      startInterval()
    }
    return () => {
      stopped = true
      window.clearTimeout(initTimer)
      if (intervalId !== null) {
        window.clearInterval(intervalId)
      }
    }
  }, [sourceId, sourceKind, sourceStatus, pollNonce, fetchProgress])

  const isMixedCommitted =
    sourceStatus === 'committed' &&
    Boolean(activeCommitGroupId) &&
    selectedMode !== 'manual_snapshot' &&
    (statementKind === 'mixed' || Boolean(snapshotRows && snapshotRows.length > 0))
  const validRealAccount = hasRealAccountId(selectedAccountId)
  const liveScopeKey = `${sourceId}:${activeCommitGroupId ?? ''}:${selectedAccountId ?? ''}`
  const scopedLive = liveState?.scopeKey === liveScopeKey ? liveState : null

  useEffect(() => {
    if (!isMixedCommitted || !validRealAccount) return
    let active = true
    const aid = selectedAccountId!
    const reqScope = liveScopeKey
    void api<{ positions?: LiveHoldingPosition[]; account?: { currency?: string | null } | null; currency?: string | null }>(
      `/dashboard/${encodeURIComponent(aid)}`,
    )
      .then((res) => {
        if (!active) return
        const acctCurRaw = res.account?.currency ?? res.currency
        const acctCur = acctCurRaw ? String(acctCurRaw).trim().toUpperCase() : undefined
        const normalized = (res.positions ?? []).map((p) => ({
          ...p,
          currency: p.currency ?? acctCur ?? null,
        }))
        setLiveState({ scopeKey: reqScope, status: 'loaded', positions: normalized })
      })
      .catch((e) => {
        if (!active) return
        setLiveState({
          scopeKey: reqScope,
          status: 'error',
          positions: [],
          errorMessage: e instanceof Error ? e.message : '加载实时持仓失败',
        })
      })
    return () => {
      active = false
    }
  }, [isMixedCommitted, validRealAccount, selectedAccountId, liveScopeKey])

  const effectiveProgress =
    sourceKind === 'package' && progress?.source_id === sourceId ? progress : null
  const activeAttachments = attachments.filter((a) => a.active_in_manifest)
  const isExtracting =
    sourceStatus === 'extracting' ||
    effectiveProgress?.status === 'queued' ||
    effectiveProgress?.status === 'running'
  const isMutable = sourceKind === 'package' && !isExtracting && !['committed', 'cancelled'].includes(sourceStatus)

  const effectiveViewerAttId =
    (highlightedLocator?.attachment_id && activeAttachments.some((a) => a.id === highlightedLocator.attachment_id)
      ? highlightedLocator.attachment_id
      : viewerAttId && activeAttachments.some((a) => a.id === viewerAttId)
        ? viewerAttId
        : activeAttachments[0]?.id) || ''
  const activeViewerAtt = activeAttachments.find((a) => a.id === effectiveViewerAttId) ?? null

  const handleUpload = async (files: FileList | null) => {
    if (!files || files.length === 0) return
    setBusy(true)
    setErr('')
    setMsg('')
    try {
      for (const f of Array.from(files)) {
        const fd = new FormData()
        fd.append('file', f)
        await api(`/ingestion/sources/${encodeURIComponent(sourceId)}/attachments`, fd)
      }
      setMsg(`已上传 ${files.length} 份附件（原件留存本机）。`)
      onSyncRef.current()
    } catch (e) {
      setErr(e instanceof Error ? e.message : '上传附件失败')
    } finally {
      setBusy(false)
    }
  }

  const handleDeleteAtt = async (attId: string) => {
    setBusy(true)
    setErr('')
    try {
      await api(`/ingestion/sources/${encodeURIComponent(sourceId)}/attachments/${encodeURIComponent(attId)}`, undefined, 'DELETE')
      setMsg('已移除附件并更新清单版本（旧预览已失效）。')
      onSyncRef.current()
    } catch (e) {
      setErr(e instanceof Error ? e.message : '移除附件失败')
    } finally {
      setBusy(false)
    }
  }

  const handleMoveAtt = async (index: number, delta: -1 | 1) => {
    const target = index + delta
    if (target < 0 || target >= activeAttachments.length) return
    const ordered = activeAttachments.map((a) => a.id)
    const tmp = ordered[index]
    ordered[index] = ordered[target]
    ordered[target] = tmp
    setBusy(true)
    setErr('')
    try {
      await api(`/ingestion/sources/${encodeURIComponent(sourceId)}/attachments/reorder`, { attachment_ids: ordered }, 'PUT')
      setMsg('已调整附件顺序并更新清单版本（旧预览已失效）。')
      onSyncRef.current()
    } catch (e) {
      setErr(e instanceof Error ? e.message : '调整顺序失败')
    } finally {
      setBusy(false)
    }
  }

  const handleExtract = async () => {
    setBusy(true)
    setErr('')
    setMsg('')
    try {
      const res = await api<{ generation: number }>(`/ingestion/sources/${encodeURIComponent(sourceId)}/extract`, {})
      setMsg(`已开始识别（第 #${res.generation} 次）。`)
      setPollNonce((n) => n + 1)
      await fetchProgress(sourceId)
      onSyncRef.current()
    } catch (e) {
      setErr(e instanceof Error ? e.message : '启动识别失败')
    } finally {
      setBusy(false)
    }
  }

  const handleCancelExtract = async () => {
    setBusy(true)
    setErr('')
    try {
      await api(`/ingestion/sources/${encodeURIComponent(sourceId)}/extract/cancel`, {})
      setMsg('已取消识别并回到草稿状态。')
      setPollNonce((n) => n + 1)
      await fetchProgress(sourceId)
      onSyncRef.current()
    } catch (e) {
      setErr(e instanceof Error ? e.message : '取消识别失败')
    } finally {
      setBusy(false)
    }
  }

  const handleResolveOverlap = async (candidateId: string, resolution: 'same_row' | 'two_trades' | 'uncertain') => {
    setBusy(true)
    setErr('')
    try {
      await api(`/ingestion/sources/${encodeURIComponent(sourceId)}/overlaps/resolve`, {
        candidate_id: candidateId,
        resolution,
      })
      onSyncRef.current()
    } catch (e) {
      setErr(e instanceof Error ? e.message : '保存重叠裁决失败')
    } finally {
      setBusy(false)
    }
  }

  const handleDeriveSnapshot = async () => {
    if (!activeCommitGroupId) return
    setBusy(true)
    setErr('')
    try {
      const res = await api<{ id: string }>(
        `/ingestion/commit-groups/${encodeURIComponent(activeCommitGroupId)}/derive-snapshot`,
        {},
      )
      onOpenDerivedSource(res.id)
    } catch (e) {
      setErr(e instanceof Error ? e.message : '派生持仓快照草稿失败')
    } finally {
      setBusy(false)
    }
  }

  const activeOverlap =
    overlapCandidates.find((c) => c.id === activeOverlapId) ?? overlapCandidates[0] ?? null
  const leftOverlapAtt = activeOverlap
    ? attachments.find((a) => a.id === activeOverlap.left_attachment_id) ?? null
    : null
  const rightOverlapAtt = activeOverlap
    ? attachments.find((a) => a.id === activeOverlap.right_attachment_id) ?? null
    : null
  const leftLoc = activeOverlap ? rowLocators[activeOverlap.left_row_index] : undefined
  const rightLoc = activeOverlap ? rowLocators[activeOverlap.right_row_index] : undefined

  return (
    <div style={{ marginBottom: 14, padding: 12, border: '1px solid #e5e7eb', borderRadius: 8 }} aria-label="导入包附件与原图核对区">
      <div className="action-group" style={{ flexWrap: 'wrap', marginBottom: 10 }}>
        {isMutable && (
          <label className="secondary" style={{ cursor: busy ? 'not-allowed' : 'pointer', padding: '6px 12px' }}>
            上传截图 / 扫描 PDF
            <input
              type="file"
              multiple
              accept=".png,.jpg,.jpeg,.webp,.pdf"
              disabled={busy}
              style={{ display: 'none' }}
              onChange={(e) => {
                void handleUpload(e.target.files)
                e.target.value = ''
              }}
            />
          </label>
        )}
        {sourceKind === 'package' && !['committed', 'cancelled'].includes(sourceStatus) && (
          <button
            type="button"
            className="primary"
            disabled={busy || isExtracting || activeAttachments.length === 0}
            onClick={() => void handleExtract()}
          >
            {isExtracting ? '识别中…' : '开始识别'}
          </button>
        )}
        {isExtracting && (
          <button type="button" className="secondary" disabled={busy} onClick={() => void handleCancelExtract()}>
            取消识别（回到草稿）
          </button>
        )}
        {sourceStatus === 'committed' && activeCommitGroupId && selectedMode !== 'manual_snapshot' && !isMixedCommitted && (
          <button type="button" className="secondary" disabled={busy} onClick={() => void handleDeriveSnapshot()}>
            派生持仓快照草稿
          </button>
        )}
      </div>

      {err && <div className="toast error" role="alert" style={{ marginBottom: 8 }}>{err}</div>}
      {msg && <div className="info-note" role="status" style={{ marginBottom: 8 }}>{msg}</div>}

      {isMixedCommitted && (
        <div className="info-note" role="region" aria-label="混合包提交后持仓比对" style={{ marginBottom: 10 }}>
          <div className="action-group" style={{ justifyContent: 'space-between', flexWrap: 'wrap', alignItems: 'center' }}>
            <div>
              <b>混合包成交已提交 · 当前最新持仓比对</b>
              <small className="muted" style={{ display: 'block' }}>
                {!validRealAccount
                  ? '未绑定真实账户，暂无法拉取账户实时持仓比对。'
                  : scopedLive?.status === 'error'
                    ? `实时持仓加载失败：${scopedLive.errorMessage || '请稍后重试'}`
                    : scopedLive?.status === 'loaded'
                      ? `已重新拉取账户实时持仓（${scopedLive.positions.length} 项），核对无误后可派生独立持仓快照草稿。`
                      : '正在加载账户实时持仓…'}
              </small>
            </div>
            <button type="button" className="primary" disabled={busy} onClick={() => void handleDeriveSnapshot()}>
              派生持仓快照草稿
            </button>
          </div>
          {validRealAccount && scopedLive?.status === 'error' && (
            <div className="toast error" role="alert" style={{ marginTop: 6 }}>
              实时持仓加载失败：{scopedLive.errorMessage || '请稍后重试'}（未将加载失败视作无持仓）
            </div>
          )}
          {snapshotRows && snapshotRows.length > 0 && validRealAccount && scopedLive?.status === 'loaded' && (
            <ul style={{ margin: '6px 0 0', paddingLeft: 18, fontSize: 12 }}>
              {snapshotRows.map((sr: SnapshotCompareRow, i: number) => {
                const cmp = compareSnapshotWithLivePositions(sr, scopedLive.positions)
                return (
                  <li key={`${sr.symbol}-${i}`}>
                    <b>{cmp.symbol}</b>（{cmp.snapshotCurrency || '—'}）：截图股数 {sr.quantity ?? '—'} / 市值 {sr.gross_amount ?? '—'} ·
                    实时持仓：
                    {cmp.hasLivePosition
                      ? `股数 ${cmp.liveQuantityDisplay} / 现值 ${cmp.liveValueDisplay}${cmp.liveCurrency ? ` ${cmp.liveCurrency}` : ''}`
                      : '暂无账本持仓'} ·
                    差异：{cmp.diffSummary}
                  </li>
                )
              })}
            </ul>
          )}
        </div>
      )}

      {effectiveProgress && effectiveProgress.status !== 'idle' && (
        <div className="info-note" role="status" aria-label="OCR 识别进度" style={{ marginBottom: 10 }}>
          <b>识别代次 #{effectiveProgress.generation}</b> · 状态 <b>{effectiveProgress.status}</b> ·
          已完成 {effectiveProgress.completed_pages} / {effectiveProgress.total_pages ?? '未知'} 页
          {effectiveProgress.failed_pages.length > 0 ? ` · 失败 ${effectiveProgress.failed_pages.length} 页` : ''}
          {effectiveProgress.error_message ? ` · ${effectiveProgress.error_message}` : ''}
        </div>
      )}

      {activeAttachments.length > 0 && (
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(240px, 1fr))', gap: 12 }}>
          <div>
            <h4 style={{ margin: '0 0 6px', fontSize: 13 }}>附件清单（{activeAttachments.length}）</h4>
            <ul style={{ listStyle: 'none', padding: 0, margin: 0, display: 'grid', gap: 6 }}>
              {activeAttachments.map((att, idx) => (
                <li key={att.id} style={{ display: 'flex', gap: 4, alignItems: 'center' }}>
                  <button
                    type="button"
                    className={`preset-btn ${att.id === effectiveViewerAttId ? 'active' : ''}`}
                    style={{ flex: 1, textAlign: 'left' }}
                    onClick={() => {
                      onClearHighlight?.()
                      setViewerAttId(att.id)
                    }}
                  >
                    #{idx + 1} {att.filename}
                  </button>
                  {isMutable && (
                    <>
                      <button type="button" className="secondary" aria-label={`上移 ${att.filename}`} disabled={busy || idx === 0} onClick={() => void handleMoveAtt(idx, -1)}>↑</button>
                      <button type="button" className="secondary" aria-label={`下移 ${att.filename}`} disabled={busy || idx === activeAttachments.length - 1} onClick={() => void handleMoveAtt(idx, 1)}>↓</button>
                      <button type="button" className="secondary" aria-label={`删除 ${att.filename}`} disabled={busy} onClick={() => void handleDeleteAtt(att.id)}>删</button>
                    </>
                  )}
                </li>
              ))}
            </ul>
          </div>

          <div aria-label="原图回看与框选高亮">
            <h4 style={{ margin: '0 0 6px', fontSize: 13 }}>
              原件回看{activeViewerAtt ? `：${activeViewerAtt.filename}` : ''}
            </h4>
            {activeViewerAtt && (
              <ImageWithOverlay
                sourceId={sourceId}
                attachment={activeViewerAtt}
                bbox={highlightedLocator?.attachment_id === activeViewerAtt.id ? highlightedLocator.bbox : null}
                origWidth={highlightedLocator?.transform?.orig_width}
                origHeight={highlightedLocator?.transform?.orig_height}
              />
            )}
          </div>
        </div>
      )}

      {overlapCandidates.length > 0 && (
        <div style={{ marginTop: 12 }} aria-label="多图重叠并排裁决">
          <h4 style={{ margin: '0 0 6px', fontSize: 13 }}>相邻截图重叠候选（并排高亮核对后才可提交）</h4>
          <ul style={{ listStyle: 'none', padding: 0, margin: 0, display: 'grid', gap: 8 }}>
            {overlapCandidates.map((cand) => (
              <li key={cand.id} className="info-note" style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                <div>
                  <button type="button" className="text-button" onClick={() => setActiveOverlapId(cand.id)}>
                    <b>行 #{cand.left_row_index + 1} ↔ 行 #{cand.right_row_index + 1}</b>
                  </button>
                  <span className="pill" style={{ marginLeft: 8 }}>{cand.resolution}</span>
                  <div className="muted" style={{ fontSize: 12 }}>{cand.text_preview}</div>
                </div>
                {sourceKind === 'package' && (sourceStatus === 'review' || sourceStatus === 'blocked') && (
                  <div className="action-group">
                    <button type="button" className="secondary" disabled={busy} onClick={() => void handleResolveOverlap(cand.id, 'same_row')}>同一行</button>
                    <button type="button" className="secondary" disabled={busy} onClick={() => void handleResolveOverlap(cand.id, 'two_trades')}>两笔成交</button>
                    <button type="button" className="secondary" disabled={busy} onClick={() => void handleResolveOverlap(cand.id, 'uncertain')}>暂不确定</button>
                  </div>
                )}
              </li>
            ))}
          </ul>
          {activeOverlap && leftOverlapAtt && rightOverlapAtt && (
            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(220px, 1fr))', gap: 10, marginTop: 10 }}>
              <div>
                <small className="muted">左图高亮（行 #{activeOverlap.left_row_index + 1}）</small>
                <ImageWithOverlay
                  sourceId={sourceId}
                  attachment={leftOverlapAtt}
                  bbox={leftLoc?.bbox}
                  origWidth={leftLoc?.transform?.orig_width}
                  origHeight={leftLoc?.transform?.orig_height}
                  maxHeight={240}
                />
              </div>
              <div>
                <small className="muted">右图高亮（行 #{activeOverlap.right_row_index + 1}）</small>
                <ImageWithOverlay
                  sourceId={sourceId}
                  attachment={rightOverlapAtt}
                  bbox={rightLoc?.bbox}
                  origWidth={rightLoc?.transform?.orig_width}
                  origHeight={rightLoc?.transform?.orig_height}
                  maxHeight={240}
                />
              </div>
            </div>
          )}
        </div>
      )}
    </div>
  )
}
