import { useState } from 'react'
import { api } from '../../api'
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
} from '../app/constants'

export type ImportUploadOptions = {
  syncParse: boolean
  autoCommit: boolean
  commitMode: 'auto' | 'record_only' | 'ledger'
  timezoneOffset: string
  timezoneConfirmed: boolean
}

export type ImportUploadResult = Batch & {
  auto_committed?: boolean
  commit_mode?: string | null
  commit_result?: { new_count?: number; duplicate_count?: number } | null
  auto_commit_skipped_reason?: string | null
}

type ImportCenterProps = {
  batches: Batch[]
  busy: boolean
  error: string
  importPlatform: string
  importCurrency: string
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
  const [preview, setPreview] = useState<Preview | null>(null)
  const [reviewTzConfirmed, setReviewTzConfirmed] = useState(false)
  const [reviewTzOffset, setReviewTzOffset] = useState('+08:00')
  const [reviewCommitMode, setReviewCommitMode] = useState<'ledger' | 'record_only'>('ledger')
  const [reviewReconAck, setReviewReconAck] = useState(false)
  const [reviewSkipNote, setReviewSkipNote] = useState('')
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null)
  const [confirmRetract, setConfirmRetract] = useState(false)
  // Pre-upload options: synchronous parse + optional zero-click auto-commit
  const [uploadTzOffset, setUploadTzOffset] = useState('+08:00')
  const [uploadCommitMode, setUploadCommitMode] = useState<'auto' | 'record_only' | 'ledger'>('auto')
  const [autoCommitOnUpload, setAutoCommitOnUpload] = useState(true)

  const reviewUnit = selected?.currency ?? importCurrency

  function openBatch(b: Batch, skipReason = '') {
    setSelected(b)
    setRows((b.payload.rows ?? []).map((r) => ({ ...r })))
    setPreview(null)
    setReviewSkipNote(skipReason)
    setConfirmRetract(false)
    setReviewTzConfirmed(Boolean(b.payload.timezone_confirmed))
    setReviewTzOffset(b.payload.timezone_offset || uploadTzOffset || '+08:00')
    setReviewReconAck(Boolean(b.payload.reconciliation_acknowledged))
    setReviewCommitMode(
      b.payload.statement_summary?.parser === 'moomoo_english_pdf' ? 'record_only' : 'ledger',
    )
  }

  async function handleFileSelect(file?: File) {
    if (!file) return
    const res = await onUpload(file, {
      syncParse: true,
      autoCommit: autoCommitOnUpload,
      commitMode: uploadCommitMode,
      timezoneOffset: uploadTzOffset,
      timezoneConfirmed: true,
    })
    if (res && !res.auto_committed && ['review', 'failed'].includes(res.status)) {
      openBatch(res, res.auto_commit_skipped_reason || '')
    }
  }

  async function saveReview(): Promise<Batch | null> {
    if (!selected) return null
    const body: Record<string, unknown> = { version: selected.version, rows }
    if (selected.payload.requires_timezone_confirm) {
      body.timezone_confirmed = reviewTzConfirmed
      body.timezone_offset = reviewTzOffset
    }
    if ((selected.payload.reconciliation_issues?.length ?? 0) > 0) {
      body.reconciliation_acknowledged = reviewReconAck
    }
    const updated = await api<Batch>(`/batches/${selected.id}`, body, 'PUT')
    const merged = { ...selected, ...updated }
    setSelected(merged)
    setRows(updated.payload.rows ?? [])
    await onReload()
    setPreview(await api<Preview>(`/batches/${selected.id}/preview`, { mode: reviewCommitMode }))
    return merged
  }

  async function saveAndCommitDirectly() {
    if (!selected) return
    const body: Record<string, unknown> = { version: selected.version, rows }
    if (selected.payload.requires_timezone_confirm) {
      body.timezone_confirmed = reviewTzConfirmed
      body.timezone_offset = reviewTzOffset
    }
    if ((selected.payload.reconciliation_issues?.length ?? 0) > 0) {
      body.reconciliation_acknowledged = reviewReconAck
    }
    const updated = await api<Batch>(`/batches/${selected.id}`, body, 'PUT')
    const nextVersion = updated.version
    await api(`/batches/${selected.id}/commit`, {
      version: nextVersion,
      mode: reviewCommitMode,
    })
    setSelected(null)
    setRows([])
    setPreview(null)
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
      <div className="import-source-bar">
        <div>
          <b>统一导入中心：账单核对 &amp; 交易明细导入</b>
          <small>
            支持 OKX 统一账单 PDF、moomoo 英文月结单 PDF、标准 CSV/XLSX 与多格式批量交易明细导入。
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
          账单时区
          <select
            aria-label="上传默认账单时区"
            value={uploadTzOffset}
            onChange={(e) => setUploadTzOffset(e.target.value)}
          >
            <option value="+08:00">UTC+08:00（MYT/北京时间）</option>
            <option value="-04:00">UTC-04:00（EDT 美东夏令时）</option>
            <option value="-05:00">UTC-05:00（EST 美东冬令时）</option>
            <option value="+00:00">UTC+00:00（UTC）</option>
          </select>
        </label>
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
            <option value="record_only">仅记录交易明细（不改持仓/现金）</option>
            <option value="ledger">严格账本入账（校验现金余额）</option>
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
        <button type="button" className="secondary" disabled={busy} onClick={onOpenQuickImport}>
          快速导入交易明细
        </button>
      </div>

      <div className="upload-layout">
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
            <h2>把账单放在这里</h2>
            <p>
              {autoCommitOnUpload
                ? '拖入文件后立即同步解析，对账无误直接入账（无需排队）'
                : '拖入文件后立即同步解析，打开核对窗口确认再入账'}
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
            <small>CSV / XLSX / PDF / PNG / JPG / WebP · 最大 20 MB · 上传即同步解析</small>
          </div>
        </Card>

        <Card className="import-guide">
          <span className="eyebrow">A REVIEWABLE LEDGER</span>
          <h2>每一步，都可核对</h2>
          {[
            ['01', '保存原始凭证', '本地保存原文件，文件哈希用于识别重复上传。'],
            ['02', '自动解析与对账', '支持 OKX 统一账单与 moomoo 英文月结单 PDF（自动忽略 MYR 等值重复统计）。'],
            ['03', '明确确认后才入账', '未确认时区或存在不平账差异时自动阻断静默入账；未入账批次可安全清理。'],
          ].map(([n, title, text]) => (
            <div key={n}>
              <b>{n}</b>
              <p>
                <strong>{title}</strong>
                <span>{text}</span>
              </p>
            </div>
          ))}
          <a className="text-button" href={`/api/template?currency=${importCurrency}`}>
            <Icon name="download" size={16} />
            下载 CSV 模板（内含示例，请替换）
          </a>
        </Card>
      </div>

      <div className="info-note">
        已适配 OKX 统一交易 PDF 与 moomoo 英文月结单 PDF（跨页小计与原币种费用精确匹配，MYR
        等值仅作参考不重复统计）；支付宝及未匹配版式可保存并对照模板补录，或使用上方「快速导入交易明细」。
      </div>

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
              <button className="close" onClick={() => setSelected(null)} aria-label="关闭核对">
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
              {selected.payload.reconciliation_issues?.map((msg, i) => (
                <p className="error" key={`rec-${i}`}>
                  核对阻断：{msg}
                </p>
              ))}
              {selected.payload.requires_timezone_confirm &&
                ['review', 'failed'].includes(selected.status) && (
                  <div className="info-note">
                    <b>请明确确认原账单时区（禁止静默入账）</b>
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
                        时区偏移{' '}
                        <select
                          aria-label="原账单时区偏移"
                          value={reviewTzOffset}
                          onChange={(e) => {
                            setReviewTzOffset(e.target.value)
                            setPreview(null)
                          }}
                        >
                          <option value="+08:00">UTC+08:00（MYT / SGT / 北京时间）</option>
                          <option value="-04:00">UTC-04:00（EDT 美东夏令时）</option>
                          <option value="-05:00">UTC-05:00（EST 美东冬令时）</option>
                          <option value="+00:00">UTC+00:00（UTC）</option>
                        </select>
                      </label>
                      <label style={{ display: 'flex', gap: 6, alignItems: 'center' }}>
                        <input
                          type="checkbox"
                          checked={reviewTzConfirmed}
                          onChange={(e) => {
                            setReviewTzConfirmed(e.target.checked)
                            setPreview(null)
                          }}
                        />
                        我已核实上述交易时间的原始时区
                      </label>
                    </div>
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
                  <b>导入模式：</b>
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
                          await api(`/batches/${selected.id}/retract`, { version: selected.version })
                          setSelected(null)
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
                <button className="secondary" onClick={() => setSelected(null)}>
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
                          Boolean(
                            selected.payload.requires_timezone_confirm &&
                              !selected.payload.timezone_confirmed,
                          ) ||
                          ((selected.payload.reconciliation_issues?.length ?? 0) > 0 &&
                            !selected.payload.reconciliation_acknowledged)
                        }
                        onClick={() =>
                          void act(async () => {
                            await api(`/batches/${selected.id}/commit`, {
                              version: selected.version,
                              mode: reviewCommitMode,
                            })
                            setSelected(null)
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
