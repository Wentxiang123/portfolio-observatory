import { useMemo, useRef, useState } from 'react'
import { api, parseApiError } from './api'
import { COMMON_CURRENCIES, localDatetimeToIsoWithOffset, toDatetimeLocalValue } from './holdings'
import type { PositionActionTarget } from './PositionActionModal'

type ActionType =
  | 'buy_external'
  | 'buy_cash'
  | 'sell_cash'
  | 'sell_withdraw'
  | 'baseline_correction'

type PreviewRow = {
  row_no: number
  selected: boolean
  status: 'ready' | 'warning' | 'duplicate' | 'error' | 'skipped'
  symbol: string
  currency: string
  asset_type: 'stock' | 'etf' | 'fund' | 'crypto' | 'other'
  market: string
  market_symbol: string
  account_id: string | null
  asset_key: string
  action_type: ActionType | null
  occurred_at: string | null
  quantity: string | null
  price: string | null
  amount: string | null
  fee: string | null
  fee_missing?: boolean
  suspected_duplicate?: boolean
  note: string
  external_ref: string
  matched_holding: string | null
  fingerprint: string | null
  issues: string[]
  warnings: string[]
}

type PreviewResponse = {
  file_name: string
  detected_format: string
  notes: string[]
  summary: {
    total: number
    ready: number
    warning: number
    duplicate: number
    error: number
    skipped: number
    selected: number
  }
  rows: PreviewRow[]
}

type CommitResponse = {
  ok: boolean
  batch_id: string
  imported: number
  apply_to_holdings: boolean
  affected_dates: string[]
  affected_symbols: string[]
}

const ACTION_LABELS: Record<ActionType, string> = {
  buy_external: '加仓（外部资金）',
  buy_cash: '加仓（组合现金）',
  sell_cash: '减仓（转回现金）',
  sell_withdraw: '减仓（提现转出）',
  baseline_correction: '基线/纠错',
}

const STATUS_META: Record<PreviewRow['status'], { label: string; cls: string }> = {
  ready: { label: '可导入', cls: 'pill-ok' },
  warning: { label: '提醒', cls: 'pill-warn' },
  duplicate: { label: '疑似重复', cls: 'pill-muted' },
  error: { label: '需修正', cls: 'pill-err' },
  skipped: { label: '已跳过', cls: 'pill-muted' },
}

const ACCEPT_ATTR = '.csv,.tsv,.txt,.xlsx,.xls,.json,.pdf'

export function TradeImportModal({
  target,
  defaultCurrency = 'CNY',
  onClose,
  onImported,
}: {
  target?: PositionActionTarget | null
  defaultCurrency?: string
  onClose: () => void
  onImported: (notice: string) => Promise<void>
}) {
  const fileInputRef = useRef<HTMLInputElement | null>(null)
  const [inputMode, setInputMode] = useState<'file' | 'paste'>('file')
  const [file, setFile] = useState<File | null>(null)
  const [pastedText, setPastedText] = useState('')
  const [dragging, setDragging] = useState(false)

  const [currency, setCurrency] = useState(() => (target?.currency || defaultCurrency || 'CNY').toUpperCase())
  const [buyAction, setBuyAction] = useState<ActionType>('buy_external')
  const [sellAction, setSellAction] = useState<ActionType>('sell_cash')
  const [tz, setTz] = useState('Asia/Shanghai')
  const [applyToHoldings, setApplyToHoldings] = useState(true)

  const [preview, setPreview] = useState<PreviewResponse | null>(null)
  const [rows, setRows] = useState<PreviewRow[]>([])
  const [busy, setBusy] = useState(false)
  const [committing, setCommitting] = useState(false)
  const [error, setError] = useState('')

  const selectedRows = useMemo(() => rows.filter((r) => r.selected), [rows])

  const counts = useMemo(() => {
    let ready = 0
    let warn = 0
    let dup = 0
    let err = 0
    let skip = 0
    for (const r of rows) {
      if (r.status === 'ready') ready += 1
      else if (r.status === 'warning') warn += 1
      else if (r.status === 'duplicate') dup += 1
      else if (r.status === 'error') err += 1
      else skip += 1
    }
    return { ready, warn, dup, err, skip, selected: selectedRows.length }
  }, [rows, selectedRows.length])

  function handleSelectFile(f: File | null) {
    if (!f) return
    setFile(f)
    setError('')
  }

  async function handlePreview(e?: React.FormEvent) {
    e?.preventDefault()
    setError('')
    if (inputMode === 'file' && !file) {
      setError('请先选择或拖入交易记录文件（支持 CSV / TSV / TXT / Excel .xlsx/.xls / JSON / PDF）。')
      return
    }
    if (inputMode === 'paste' && !pastedText.trim()) {
      setError('请粘贴包含表头的交易记录表格内容。')
      return
    }

    setBusy(true)
    try {
      const form = new FormData()
      if (inputMode === 'file' && file) {
        form.append('file', file)
      } else {
        form.append('pasted_text', pastedText)
      }
      form.append('default_currency', currency)
      form.append('default_buy_action', buyAction)
      form.append('default_sell_action', sellAction)
      form.append('default_timezone', tz)
      if (target) {
        form.append('target_symbol', target.symbol)
        if (target.accountId) form.append('target_account_id', target.accountId)
        form.append('target_currency', target.currency)
        if (target.assetType) form.append('target_asset_type', target.assetType)
        if (target.market) form.append('target_market', target.market)
        if (target.marketSymbol) form.append('target_market_symbol', target.marketSymbol)
      }
      const res = await api<PreviewResponse>('/position-actions/import/preview', form)
      setPreview(res)
      setRows(res.rows)
      if (res.rows.length === 0) {
        setError(res.notes[0] || '未能解析出可导入的交易记录，请核对文件格式或下载标准模板。')
      }
    } catch (err) {
      setError(parseApiError(err).message)
    } finally {
      setBusy(false)
    }
  }

  function updateRow(idx: number, patch: Partial<PreviewRow>) {
    setRows((prev) =>
      prev.map((r, i) => {
        if (i !== idx) return r
        const next = { ...r, ...patch }
        // If user fixed an error row (provided symbol, occurred_at, action_type, and at least 2 of qty/price/amount)
        if (next.status === 'error') {
          const filledTriple = [next.quantity, next.price, next.amount].filter((v) => v && Number(v) > 0).length
          if (next.symbol.trim() && next.occurred_at && next.action_type && filledTriple >= 2) {
            next.status = 'ready'
            next.issues = []
          }
        }
        return next
      }),
    )
  }

  function toggleAllSelectable(checked: boolean) {
    setRows((prev) =>
      prev.map((r) => {
        if (r.status === 'skipped' || r.status === 'error') return { ...r, selected: false }
        if (checked && r.status === 'duplicate') return r // keep duplicates unchecked on bulk select
        return { ...r, selected: checked }
      }),
    )
  }

  async function handleCommit() {
    setError('')
    if (selectedRows.length === 0) {
      setError('请至少勾选一条可导入的交易记录。')
      return
    }
    const items = []
    for (const r of selectedRows) {
      if (!r.symbol.trim()) {
        setError(`第 ${r.row_no} 行缺少标的代码。`)
        return
      }
      if (!r.occurred_at) {
        setError(`第 ${r.row_no} 行（${r.symbol}）缺少有效交易时间。`)
        return
      }
      if (!r.action_type) {
        setError(`第 ${r.row_no} 行（${r.symbol}）缺少变动类型。`)
        return
      }
      const feeTrimmed = (r.fee ?? '').trim()
      items.push({
        row_no: r.row_no,
        account_id: r.account_id,
        asset_key: r.asset_key,
        currency: r.currency.trim().toUpperCase(),
        symbol: r.symbol.trim().toUpperCase(),
        asset_type: r.asset_type || 'other',
        market: r.market || '',
        market_symbol: r.market_symbol || '',
        action_type: r.action_type,
        occurred_at: r.occurred_at,
        quantity: r.quantity && r.quantity.trim() ? r.quantity.trim() : null,
        price: r.price && r.price.trim() ? r.price.trim() : null,
        amount: r.amount && r.amount.trim() ? r.amount.trim() : null,
        fee: feeTrimmed ? feeTrimmed : null,
        fee_missing: !feeTrimmed,
        note: r.note.trim(),
        external_ref: r.external_ref.trim(),
      })
    }

    setCommitting(true)
    try {
      const res = await api<CommitResponse>('/position-actions/import/commit', {
        file_name: preview?.file_name || file?.name || 'pasted_trades.tsv',
        apply_to_holdings: applyToHoldings,
        items,
      })
      const modeText = res.apply_to_holdings ? '持仓、现金与收益日历资金流已按时间顺序联动更新' : '历史交易流水与资金流已补录（当前持仓未改动）'
      await onImported(
        `已成功导入 ${res.imported} 条交易记录（涉及 ${res.affected_symbols.join('、')}），${modeText}。`,
      )
      onClose()
    } catch (err) {
      setError(parseApiError(err).message)
    } finally {
      setCommitting(false)
    }
  }

  return (
    <div className="modal-backdrop" onClick={() => !busy && !committing && onClose()}>
      <section
        className="modal modal-wide trade-import-modal"
        role="dialog"
        aria-modal="true"
        aria-label="多格式批量导入交易记录"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="modal-header">
          <div>
            <span className="eyebrow">MULTI-FORMAT TRADE IMPORT · CSV / EXCEL / JSON / PDF</span>
            <h2>
              批量导入加/减仓交易记录
              {target ? <small> · 默认关联 {target.displayName || target.symbol}</small> : null}
            </h2>
          </div>
          <button
            type="button"
            className="close"
            aria-label="关闭弹窗"
            disabled={busy || committing}
            onClick={onClose}
          >
            ×
          </button>
        </div>

        <div className="modal-body">
          {error && (
            <div className="error" role="alert">
              {error}
            </div>
          )}

          {!preview ? (
            <form id="trade-import-preview-form" onSubmit={handlePreview} className="trade-import-setup">
              <div className="trade-import-topbar">
                <div className="choice-segmented" role="group" aria-label="导入方式">
                  <button
                    type="button"
                    className={inputMode === 'file' ? 'choice-active' : ''}
                    onClick={() => setInputMode('file')}
                  >
                    上传交易文件
                  </button>
                  <button
                    type="button"
                    className={inputMode === 'paste' ? 'choice-active' : ''}
                    onClick={() => setInputMode('paste')}
                  >
                    直接粘贴表格
                  </button>
                </div>
                <div className="trade-template-links">
                  <span className="muted">下载模板：</span>
                  <a href="/api/position-actions/import/template?fmt=csv" download>CSV</a>
                  <span className="muted">·</span>
                  <a href="/api/position-actions/import/template?fmt=xlsx" download>Excel (.xlsx)</a>
                  <span className="muted">·</span>
                  <a href="/api/position-actions/import/template?fmt=json" download>JSON</a>
                </div>
              </div>

              {inputMode === 'file' ? (
                <div
                  className={`trade-dropzone${dragging ? ' is-dragging' : ''}`}
                  onDragOver={(e) => {
                    e.preventDefault()
                    setDragging(true)
                  }}
                  onDragLeave={() => setDragging(false)}
                  onDrop={(e) => {
                    e.preventDefault()
                    setDragging(false)
                    const f = e.dataTransfer.files?.[0]
                    if (f) handleSelectFile(f)
                  }}
                  onClick={() => fileInputRef.current?.click()}
                >
                  <input
                    ref={fileInputRef}
                    type="file"
                    accept={ACCEPT_ATTR}
                    style={{ display: 'none' }}
                    onChange={(e) => handleSelectFile(e.target.files?.[0] || null)}
                  />
                  <div className="trade-dropzone-title">
                    {file ? `已选择：${file.name} (${(file.size / 1024).toFixed(1)} KB)` : '点击选择文件，或将交易记录文件拖到此处'}
                  </div>
                  <div className="trade-format-tags">
                    <span>CSV</span>
                    <span>TSV / TXT</span>
                    <span>Excel (.xlsx / .xls)</span>
                    <span>JSON</span>
                    <span>PDF 账单</span>
                  </div>
                  <p className="muted" style={{ margin: 0 }}>
                    自动识别中英文券商/基金/交易所表头（自动跳过抬头说明行、兼容 GBK/UTF-8 编码、自动拆分 SOL-USDT 与 600519.SS）。
                  </p>
                </div>
              ) : (
                <label>
                  从 Excel / WPS / 券商网页复制并粘贴交易表格（含表头，Tab 或逗号分隔）
                  <textarea
                    rows={7}
                    placeholder={'交易时间\t标的代码\t方向\t数量\t成交价\t手续费\t币种\n2026-12-16 22:35:00\tAMZN\t买入\t0.5\t250.20\t0.5\tUSD'}
                    value={pastedText}
                    onChange={(e) => setPastedText(e.target.value)}
                  />
                </label>
              )}

              <div className="mapping-grid">
                <label>
                  默认币种（文件已有币种列时优先用文件）
                  <select value={currency} onChange={(e) => setCurrency(e.target.value)}>
                    {COMMON_CURRENCIES.map((c) => (
                      <option key={c} value={c}>{c}</option>
                    ))}
                  </select>
                </label>
                <label>
                  默认买入资金口径
                  <select value={buyAction} onChange={(e) => setBuyAction(e.target.value as ActionType)}>
                    <option value="buy_external">加仓（外部资金买入，推荐）</option>
                    <option value="buy_cash">加仓（扣减组合内现金）</option>
                  </select>
                </label>
                <label>
                  默认卖出资金口径
                  <select value={sellAction} onChange={(e) => setSellAction(e.target.value as ActionType)}>
                    <option value="sell_cash">减仓（转回组合内现金，推荐）</option>
                    <option value="sell_withdraw">减仓（卖出并提现转出）</option>
                  </select>
                </label>
                <label>
                  无时区字段时按此时区解释
                  <select value={tz} onChange={(e) => setTz(e.target.value)}>
                    <option value="Asia/Shanghai">北京时间 (UTC+8)</option>
                    <option value="America/New_York">美东时间 (ET)</option>
                    <option value="UTC">UTC 协调世界时</option>
                  </select>
                </label>
              </div>
            </form>
          ) : (
            <div className="trade-import-preview">
              <div className="trade-preview-summary">
                <div className="trade-summary-pills">
                  <span className="pill-neutral">格式：{preview.detected_format}</span>
                  <span className="pill-neutral">共 {rows.length} 行</span>
                  <span className="pill-ok">可导入 {counts.ready + counts.warn}</span>
                  {counts.dup > 0 && <span className="pill-muted">疑似重复 {counts.dup}</span>}
                  {counts.err > 0 && <span className="pill-err">需修正 {counts.err}</span>}
                  {counts.skip > 0 && <span className="pill-muted">已跳过 {counts.skip}</span>}
                </div>
                <div className="trade-bulk-actions">
                  <button type="button" className="secondary small" onClick={() => toggleAllSelectable(true)}>
                    全选可导入
                  </button>
                  <button type="button" className="secondary small" onClick={() => toggleAllSelectable(false)}>
                    全部取消
                  </button>
                </div>
              </div>

              {preview.notes.length > 0 && (
                <div className="info-note">
                  {preview.notes.map((n, i) => (
                    <div key={i}>{n}</div>
                  ))}
                </div>
              )}

              <div className="trade-apply-mode">
                <label className="trade-radio-option">
                  <input
                    type="radio"
                    name="apply-mode"
                    checked={applyToHoldings}
                    onChange={() => setApplyToHoldings(true)}
                  />
                  <span>
                    <strong>同步更新当前持仓与现金（推荐）</strong>
                    <small className="muted"> · 按交易时间顺序重放加/减仓，自动更新数量、成本、现金与收益日历</small>
                  </span>
                </label>
                <label className="trade-radio-option">
                  <input
                    type="radio"
                    name="apply-mode"
                    checked={!applyToHoldings}
                    onChange={() => setApplyToHoldings(false)}
                  />
                  <span>
                    <strong>仅补录历史交易流水</strong>
                    <small className="muted"> · 若您当前持仓数量已是最新，选此项只记入收益日历资金流与分段变动，不叠加现有持仓</small>
                  </span>
                </label>
              </div>

              <div className="trade-preview-table-wrap">
                <table className="trade-preview-table">
                  <thead>
                    <tr>
                      <th style={{ width: 34 }}>选</th>
                      <th style={{ width: 72 }}>状态</th>
                      <th style={{ minWidth: 165 }}>交易时间 (北京时间)</th>
                      <th style={{ minWidth: 96 }}>代码</th>
                      <th style={{ width: 76 }}>币种</th>
                      <th style={{ minWidth: 145 }}>变动类型</th>
                      <th style={{ minWidth: 92 }}>数量</th>
                      <th style={{ minWidth: 92 }}>成交单价</th>
                      <th style={{ minWidth: 96 }}>成交金额</th>
                      <th style={{ minWidth: 74 }}>手续费</th>
                      <th style={{ minWidth: 120 }}>备注</th>
                    </tr>
                  </thead>
                  <tbody>
                    {rows.map((r, idx) => {
                      const meta = STATUS_META[r.status]
                      const disabled = r.status === 'skipped'
                      return (
                        <tr key={`${r.row_no}-${idx}`} className={r.selected ? 'is-selected' : 'is-unselected'}>
                          <td>
                            <input
                              type="checkbox"
                              checked={r.selected}
                              disabled={disabled || r.status === 'error'}
                              onChange={(e) => updateRow(idx, { selected: e.target.checked })}
                              aria-label={`选择第 ${r.row_no} 行`}
                            />
                          </td>
                          <td>
                            <span className={`trade-status-pill ${meta.cls}`}>{meta.label}</span>
                            <div className="muted" style={{ fontSize: 11 }}>#{r.row_no}</div>
                          </td>
                          <td>
                            <input
                              type="datetime-local"
                              disabled={disabled}
                              value={r.occurred_at ? toDatetimeLocalValue(r.occurred_at) : ''}
                              onChange={(e) =>
                                updateRow(idx, {
                                  occurred_at: e.target.value ? localDatetimeToIsoWithOffset(e.target.value) : null,
                                })
                              }
                            />
                          </td>
                          <td>
                            <input
                              type="text"
                              disabled={disabled}
                              value={r.symbol}
                              onChange={(e) => updateRow(idx, { symbol: e.target.value.toUpperCase() })}
                            />
                            {r.matched_holding && (
                              <div className="muted" style={{ fontSize: 11, marginTop: 2 }}>{r.matched_holding}</div>
                            )}
                            {r.issues.map((iss, j) => (
                              <div className="trade-row-err" key={`err-${j}`}>{iss}</div>
                            ))}
                            {r.warnings.map((w, j) => (
                              <div className="trade-row-warn" key={`warn-${j}`}>{w}</div>
                            ))}
                          </td>
                          <td>
                            <input
                              type="text"
                              disabled={disabled}
                              value={r.currency}
                              onChange={(e) => updateRow(idx, { currency: e.target.value.toUpperCase() })}
                            />
                          </td>
                          <td>
                            <select
                              disabled={disabled}
                              value={r.action_type || 'buy_external'}
                              onChange={(e) => updateRow(idx, { action_type: e.target.value as ActionType })}
                            >
                              {(Object.keys(ACTION_LABELS) as ActionType[]).map((k) => (
                                <option key={k} value={k}>{ACTION_LABELS[k]}</option>
                              ))}
                            </select>
                          </td>
                          <td>
                            <input
                              type="text"
                              disabled={disabled}
                              value={r.quantity ?? ''}
                              onChange={(e) => updateRow(idx, { quantity: e.target.value })}
                            />
                          </td>
                          <td>
                            <input
                              type="text"
                              disabled={disabled}
                              value={r.price ?? ''}
                              onChange={(e) => updateRow(idx, { price: e.target.value })}
                            />
                          </td>
                          <td>
                            <input
                              type="text"
                              disabled={disabled}
                              value={r.amount ?? ''}
                              onChange={(e) => updateRow(idx, { amount: e.target.value })}
                            />
                          </td>
                          <td>
                            <input
                              type="text"
                              disabled={disabled}
                              placeholder={r.fee_missing ? '缺失' : '0'}
                              value={r.fee ?? ''}
                              onChange={(e) => updateRow(idx, { fee: e.target.value, fee_missing: !e.target.value.trim() })}
                            />
                          </td>
                          <td>
                            <input
                              type="text"
                              disabled={disabled}
                              value={r.note}
                              onChange={(e) => updateRow(idx, { note: e.target.value })}
                            />
                          </td>
                        </tr>
                      )
                    })}
                  </tbody>
                </table>
              </div>
            </div>
          )}
        </div>

        <div className="modal-footer">
          <span className="muted">
            {preview
              ? `已选 ${selectedRows.length} 条；将严格按交易时间先后原子提交，单批出错全部回滚。`
              : '上传前仅本地解析预览，不会修改现有持仓或账本数据。'}
          </span>
          <div>
            {preview ? (
              <>
                <button
                  type="button"
                  className="secondary"
                  disabled={committing}
                  onClick={() => {
                    setPreview(null)
                    setRows([])
                    setError('')
                  }}
                >
                  重新选择文件
                </button>
                <button
                  type="button"
                  disabled={committing || selectedRows.length === 0}
                  onClick={() => void handleCommit()}
                >
                  {committing ? '正在导入…' : `确认导入 ${selectedRows.length} 条记录`}
                </button>
              </>
            ) : (
              <>
                <button type="button" className="secondary" disabled={busy} onClick={onClose}>
                  取消
                </button>
                <button type="submit" form="trade-import-preview-form" disabled={busy}>
                  {busy ? '正在解析…' : '解析并预览'}
                </button>
              </>
            )}
          </div>
        </div>
      </section>
    </div>
  )
}
