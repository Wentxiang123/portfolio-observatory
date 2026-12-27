import { useCallback, useEffect, useMemo, useState } from 'react'
import { api, parseApiError } from './api'
import { formatFlexibleNumber, localDatetimeToIsoWithOffset, toDatetimeLocalValue } from './holdings'

type InTransitActionItem = {
  id: string
  symbol: string
  action_type: ActionType
  settlement_status?: string
  occurred_at: string
  effective_nav_date?: string | null
  quantity: string | null
  price: string | null
  amount: string | null
  fee: string
  currency: string
  reverted?: boolean
}

export type PositionActionTarget = {
  accountId: string | null
  assetKey: string
  symbol: string
  displayName?: string
  currency: string
  assetType: string
  market: string
  marketSymbol: string
  currentQuantity?: string | null
  currentCost?: string | null
}

type ActionType =
  | 'buy_external'
  | 'buy_cash'
  | 'sell_cash'
  | 'sell_withdraw'
  | 'baseline_correction'

const ACTION_OPTIONS: { value: ActionType; label: string; desc: string }[] = [
  {
    value: 'buy_external',
    label: '加仓（外部资金买入）',
    desc: '增加持仓数量与成本，并记为外部净转入，不虚增当日净收益。',
  },
  {
    value: 'buy_cash',
    label: '加仓（使用组合内现金）',
    desc: '增加持仓数量与成本，同时自动扣减对应币种组合现金（无外部流入）。',
  },
  {
    value: 'sell_cash',
    label: '减仓（转回组合内现金）',
    desc: '减少持仓数量、按加权成本结转已实现盈亏，卖出款转入组合现金。',
  },
  {
    value: 'sell_withdraw',
    label: '减仓（卖出并提现转出）',
    desc: '减少持仓数量并记为外部净转出，不把提现本金误算为当日亏损。',
  },
  {
    value: 'baseline_correction',
    label: '首次建基线 / 录入纠错',
    desc: '直接修正持仓基线数量与成本，不产生外部资金流与虚假盈亏。',
  },
]

export function PositionActionModal({
  target,
  onClose,
  onSaved,
  onOpenImport,
}: {
  target: PositionActionTarget
  onClose: () => void
  onSaved: (notice: string) => Promise<void>
  onOpenImport?: () => void
}) {
  const [actionType, setActionType] = useState<ActionType>('buy_external')
  const [occurredLocal, setOccurredLocal] = useState(() => toDatetimeLocalValue(new Date().toISOString()))
  const [quantity, setQuantity] = useState('')
  const [price, setPrice] = useState('')
  const [amount, setAmount] = useState('')
  const [fee, setFee] = useState('0')
  const [note, setNote] = useState('')
  const [inTransit, setInTransit] = useState(false)
  const [inTransitList, setInTransitList] = useState<InTransitActionItem[]>([])
  const [settlePriceDrafts, setSettlePriceDrafts] = useState<Record<string, string>>({})
  const [settleAmountDrafts, setSettleAmountDrafts] = useState<Record<string, string>>({})
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  const loadInTransit = useCallback(async () => {
    try {
      const qs = target.assetKey ? `?asset_key=${encodeURIComponent(target.assetKey)}` : `?currency=${encodeURIComponent(target.currency)}`
      const res = await api<{ items: InTransitActionItem[] }>(`/position-actions${qs}`)
      const targetSym = target.symbol.trim().toUpperCase()
      setInTransitList(
        (res.items || []).filter(
          (a) =>
            !a.reverted
            && a.settlement_status === 'in_transit'
            && (Boolean(target.assetKey) || (a.symbol || '').trim().toUpperCase() === targetSym),
        ),
      )
    } catch {
      setInTransitList([])
    }
  }, [target.assetKey, target.currency, target.symbol])

  useEffect(() => {
    let cancelled = false
    const timer = window.setTimeout(() => {
      if (!cancelled) void loadInTransit()
    }, 0)
    return () => {
      cancelled = true
      window.clearTimeout(timer)
    }
  }, [loadInTransit])

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !busy) onClose()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [busy, onClose])

  const selectedMeta = useMemo(
    () => ACTION_OPTIONS.find((o) => o.value === actionType) ?? ACTION_OPTIONS[0],
    [actionType],
  )

  const computedPreview = useMemo(() => {
    const q = quantity.trim() ? Number(quantity) : NaN
    const p = price.trim() ? Number(price) : NaN
    const a = amount.trim() ? Number(amount) : NaN
    const validQ = Number.isFinite(q) && q > 0
    const validP = Number.isFinite(p) && p > 0
    const validA = Number.isFinite(a) && a > 0

    if (validQ && validP && !validA) return { qty: q, price: p, amount: q * p, derived: 'amount' as const }
    if (validA && validP && !validQ) return { qty: a / p, price: p, amount: a, derived: 'quantity' as const }
    if (validA && validQ && !validP) return { qty: q, price: a / q, amount: a, derived: 'price' as const }
    if (validQ && validP && validA) return { qty: q, price: p, amount: a, derived: null }
    return null
  }, [amount, price, quantity])

  const fundCutoffHint = useMemo(() => {
    if (target.market !== 'FUND_CN' || !occurredLocal) return null
    const hour = Number(occurredLocal.slice(11, 13))
    if (!Number.isFinite(hour)) return null
    return hour >= 15
      ? '当前下单时间已过 15:00（北京时间），场外基金净值将归属至下一交易日（T+1）。'
      : '当前下单时间在 15:00 前（北京时间），场外基金净值归属当日（T 日交易日）。'
  }, [occurredLocal, target.market])

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault()
    setError('')
    const isBuy = actionType === 'buy_external' || actionType === 'buy_cash'
    const isSell = actionType === 'sell_cash' || actionType === 'sell_withdraw'
    const useInTransit = inTransit && (isBuy || isSell)
    if (useInTransit && isBuy) {
      const aNum = Number(amount.trim())
      if (!Number.isFinite(aNum) || aNum <= 0) {
        setError('在途申购/扣款记录请填写大于 0 的扣款金额。')
        return
      }
    } else if (useInTransit && isSell) {
      const qNum = Number(quantity.trim())
      if (!Number.isFinite(qNum) || qNum <= 0) {
        setError('在途赎回记录请填写大于 0 的赎回份额。')
        return
      }
    } else if (!computedPreview) {
      setError('请至少填写「数量、成交单价、成交金额」中的任意两项正数。')
      return
    }
    setBusy(true)
    try {
      const payload = {
        account_id: target.accountId,
        asset_key: target.assetKey,
        currency: target.currency,
        symbol: target.symbol,
        asset_type: target.assetType || 'other',
        market: target.market || '',
        market_symbol: target.marketSymbol || '',
        action_type: actionType,
        settlement_status: useInTransit ? 'in_transit' : 'settled',
        occurred_at: localDatetimeToIsoWithOffset(occurredLocal),
        quantity: quantity.trim() ? quantity.trim() : null,
        price: price.trim() ? price.trim() : null,
        amount: amount.trim() ? amount.trim() : null,
        fee: fee.trim() || '0',
        note: note.trim(),
      }
      await api('/position-actions', payload)
      await onSaved(`已记录 ${target.symbol}「${selectedMeta.label}${useInTransit ? '（在途）' : ''}」，持仓与收益日历资金流已联动更新。`)
      onClose()
    } catch (err) {
      setError(parseApiError(err).message)
    } finally {
      setBusy(false)
    }
  }

  async function handleSettleInTransit(act: InTransitActionItem) {
    setBusy(true)
    setError('')
    try {
      const p = (settlePriceDrafts[act.id] || '').trim()
      const a = (settleAmountDrafts[act.id] || '').trim()
      await api(`/position-actions/${act.id}/settle`, {
        price: p || null,
        amount: a || null,
      })
      await loadInTransit()
      await onSaved(`已确认 ${act.symbol || target.symbol} 在途记录结算/到账（不重复入账）。`)
    } catch (err) {
      setError(parseApiError(err).message)
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="modal-backdrop" onClick={() => !busy && onClose()}>
      <section
        className="modal"
        role="dialog"
        aria-modal="true"
        aria-label={`${target.symbol} 加/减仓记录`}
        onClick={(e) => e.stopPropagation()}
      >
        <div className="modal-header">
          <div>
            <span className="eyebrow">POSITION ADJUSTMENT · TRADE TIME &amp; FLOW</span>
            <h2>
              {target.displayName || target.symbol} 加/减仓与变动记录
              <small> · {target.currency}</small>
            </h2>
          </div>
          <button type="button" className="close" aria-label="关闭弹窗" disabled={busy} onClick={onClose}>
            ×
          </button>
        </div>

        <form id="position-action-form" className="modal-body" onSubmit={handleSubmit}>
          {error && <div className="error" role="alert">{error}</div>}

          <div className="info-note" style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
            <span>
              当前持仓数量：{target.currentQuantity ? formatFlexibleNumber(target.currentQuantity, 6) : '未填'}
              {' · '}当前总成本：{target.currentCost ? `${formatFlexibleNumber(target.currentCost, 4)} ${target.currency}` : '未填'}
            </span>
            {onOpenImport && (
              <button type="button" className="secondary small" disabled={busy} onClick={onOpenImport}>
                改为从文件批量导入 (CSV/Excel/JSON/PDF) →
              </button>
            )}
          </div>

          <label>
            变动类型（决定现金与收益日历净转入联动）
            <select value={actionType} onChange={(e) => setActionType(e.target.value as ActionType)}>
              {ACTION_OPTIONS.map((opt) => (
                <option key={opt.value} value={opt.value}>{opt.label}</option>
              ))}
            </select>
          </label>
          <p className="muted" style={{ marginTop: -6 }}>{selectedMeta.desc}</p>

          {actionType !== 'baseline_correction' && (
            <label style={{ display: 'flex', alignItems: 'center', gap: 8, cursor: 'pointer' }}>
              <input
                type="checkbox"
                checked={inTransit}
                onChange={(e) => setInTransit(e.target.checked)}
                style={{ width: 'auto' }}
              />
              <span>
                {actionType === 'buy_external' || actionType === 'buy_cash'
                  ? '扣款未确认（在途申购：仅填金额即可，保留本金、不提前计涨跌）'
                  : '赎回待到账（在途应收：生效日后停止敞口，到账时再确认入账）'}
              </span>
            </label>
          )}

          <label>
            具体交易时间（北京时间）
            <input
              type="datetime-local"
              value={occurredLocal}
              onChange={(e) => setOccurredLocal(e.target.value)}
              required
            />
          </label>
          {fundCutoffHint && <p className="muted" style={{ marginTop: -6 }}>{fundCutoffHint}</p>}

          <div className="mapping-grid">
            <label>
              成交数量（任填两项自动推算）
              <input
                type="number"
                step="any"
                min="0"
                placeholder={computedPreview?.derived === 'quantity' ? `约 ${computedPreview.qty.toFixed(6)}` : '例如 10'}
                value={quantity}
                onChange={(e) => setQuantity(e.target.value)}
              />
            </label>
            <label>
              成交单价 ({target.currency})
              <input
                type="number"
                step="any"
                min="0"
                placeholder={computedPreview?.derived === 'price' ? `约 ${computedPreview.price.toFixed(4)}` : '例如 250.5'}
                value={price}
                onChange={(e) => setPrice(e.target.value)}
              />
            </label>
            <label>
              成交金额 ({target.currency})
              <input
                type="number"
                step="any"
                min="0"
                placeholder={computedPreview?.derived === 'amount' ? `约 ${computedPreview.amount.toFixed(2)}` : '例如 2505'}
                value={amount}
                onChange={(e) => setAmount(e.target.value)}
              />
            </label>
            <label>
              手续费 ({target.currency})
              <input
                type="number"
                step="any"
                min="0"
                value={fee}
                onChange={(e) => setFee(e.target.value)}
              />
            </label>
          </div>

          <label>
            备注（可选）
            <input
              type="text"
              maxLength={300}
              placeholder="例如：逢低分批加仓 / 部分止盈提现"
              value={note}
              onChange={(e) => setNote(e.target.value)}
            />
          </label>

          {inTransitList.length > 0 && (
            <div className="card" style={{ marginTop: 8 }}>
              <b style={{ display: 'block', marginBottom: 6 }}>当前在途待确认 / 待到账记录 ({inTransitList.length})</b>
              {inTransitList.map((act) => {
                const isBuyAct = act.action_type === 'buy_external' || act.action_type === 'buy_cash'
                return (
                  <div key={act.id} style={{ borderTop: '1px solid var(--border)', paddingTop: 8, marginTop: 8 }}>
                    <small className="muted" style={{ display: 'block', marginBottom: 6 }}>
                      <b>{act.symbol || target.symbol}</b> · {isBuyAct ? '申购在途' : '赎回应收'}
                      {act.effective_nav_date ? ` · 生效日 ${act.effective_nav_date}` : ''}
                      {act.amount ? ` · 金额 ${formatFlexibleNumber(act.amount, 4)} ${act.currency}` : ''}
                      {act.quantity ? ` · 份额 ${formatFlexibleNumber(act.quantity, 6)}` : ''}
                    </small>
                    <div className="mapping-grid">
                      <input
                        type="number"
                        step="any"
                        min="0"
                        placeholder={act.price || '确认净值/单价'}
                        value={settlePriceDrafts[act.id] || ''}
                        onChange={(e) => setSettlePriceDrafts((prev) => ({ ...prev, [act.id]: e.target.value }))}
                      />
                      <input
                        type="number"
                        step="any"
                        min="0"
                        placeholder={act.amount || '确认金额（选填）'}
                        value={settleAmountDrafts[act.id] || ''}
                        onChange={(e) => setSettleAmountDrafts((prev) => ({ ...prev, [act.id]: e.target.value }))}
                      />
                      <button
                        type="button"
                        className="secondary small"
                        disabled={busy}
                        onClick={() => void handleSettleInTransit(act)}
                      >
                        {isBuyAct ? '确认份额入账' : '确认赎回到账'}
                      </button>
                    </div>
                  </div>
                )
              })}
            </div>
          )}
        </form>

        <div className="modal-footer">
          <span className="muted">提交后保留完整历史流水，收益日历将按交易时刻分段核算</span>
          <div>
            <button type="button" className="secondary" disabled={busy} onClick={onClose}>
              取消
            </button>
            <button type="submit" form="position-action-form" className="primary" disabled={busy}>
              {busy ? '保存中…' : '保存仓位变动'}
            </button>
          </div>
        </div>
      </section>
    </div>
  )
}
