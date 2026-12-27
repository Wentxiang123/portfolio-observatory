import { useCallback, useEffect, useMemo, useState } from 'react'
import { api, parseApiError } from './api'
import { formatFlexibleNumber, type PortfolioAsset } from './holdings'

export type DcaPlan = {
  id: string
  asset_key: string
  account_id: string | null
  symbol: string
  display_name: string
  currency: string
  asset_type: string
  market: string
  market_symbol: string
  amount: string
  frequency: 'daily' | 'weekly' | 'biweekly' | 'monthly'
  day_of_week: number
  day_of_month: number
  funding_source: 'external' | 'cash'
  holiday_policy: 'next_trading_day' | 'skip'
  fee_rate: string
  start_date: string
  end_date: string | null
  max_periods: number | null
  status: 'active' | 'paused' | 'ended'
}

export type DcaExecution = {
  id: string
  plan_id: string
  asset_key: string
  symbol: string
  display_name: string
  currency: string
  market: string
  funding_source: 'external' | 'cash'
  scheduled_date: string
  effective_date: string
  status: 'pending' | 'awaiting_nav' | 'in_transit' | 'confirmed' | 'skipped'
  deducted?: boolean
  deducted_at?: string | null
  effective_nav_date?: string | null
  amount: string
  fee: string
  estimated_price: string | null
  estimated_quantity: string | null
  confirmed_price: string | null
  confirmed_quantity: string | null
  is_estimated_fill: boolean
}

type GlobalInTransitAction = {
  id: string
  symbol: string
  currency: string
  action_type: 'buy_external' | 'buy_cash' | 'sell_cash' | 'sell_withdraw' | 'baseline_correction'
  settlement_status?: string
  occurred_at: string
  effective_nav_date?: string | null
  quantity: string | null
  price: string | null
  amount: string | null
  fee: string
  note?: string
  reverted?: boolean
}

type DcaListResponse = {
  plans: DcaPlan[]
  executions: DcaExecution[]
  pending_count: number
}

const WEEKDAY_NAMES = ['周一', '周二', '周三', '周四', '周五', '周六', '周日']
const FREQ_LABELS: Record<string, string> = {
  daily: '每日',
  weekly: '每周',
  biweekly: '双周',
  monthly: '每月',
}

function todayIso(): string {
  const bj = new Date(Date.now() + 8 * 3600 * 1000)
  return `${bj.getUTCFullYear()}-${String(bj.getUTCMonth() + 1).padStart(2, '0')}-${String(bj.getUTCDate()).padStart(2, '0')}`
}

export function DcaPlanDrawer({
  assets,
  initialTab = 'pending',
  inline = false,
  onClose,
  onChanged,
  onNotice,
  onError,
}: {
  assets: PortfolioAsset[]
  initialTab?: 'pending' | 'in_transit' | 'plans'
  inline?: boolean
  onClose: () => void
  onChanged: () => Promise<void>
  onNotice: (msg: string) => void
  onError: (msg: string) => void
}) {
  const [tab, setTab] = useState<'pending' | 'in_transit' | 'plans'>(initialTab)
  const [plans, setPlans] = useState<DcaPlan[]>([])
  const [executions, setExecutions] = useState<DcaExecution[]>([])
  const [inTransitActions, setInTransitActions] = useState<GlobalInTransitAction[]>([])
  const [loading, setLoading] = useState(false)
  const [busy, setBusy] = useState(false)
  const [localError, setLocalError] = useState('')

  // Confirm override draft per execution id
  const [priceDrafts, setPriceDrafts] = useState<Record<string, string>>({})
  const [qtyDrafts, setQtyDrafts] = useState<Record<string, string>>({})
  const [settlePriceDrafts, setSettlePriceDrafts] = useState<Record<string, string>>({})
  const [settleAmountDrafts, setSettleAmountDrafts] = useState<Record<string, string>>({})

  // Create form state
  const [targetKey, setTargetKey] = useState(() => assets[0]?.key || '')
  const effectiveTargetKey = targetKey || assets[0]?.key || ''
  const [amount, setAmount] = useState('500')
  const [frequency, setFrequency] = useState<'daily' | 'weekly' | 'biweekly' | 'monthly'>('weekly')
  const [dayOfWeek, setDayOfWeek] = useState(0)
  const [dayOfMonth, setDayOfMonth] = useState(1)
  const [fundingSource, setFundingSource] = useState<'external' | 'cash'>('external')
  const [holidayPolicy, setHolidayPolicy] = useState<'next_trading_day' | 'skip'>('next_trading_day')
  const [feeRate, setFeeRate] = useState('0')
  const [startDate, setStartDate] = useState(() => todayIso())

  const load = useCallback(async () => {
    setLoading(true)
    setLocalError('')
    try {
      const [data, actsRes] = await Promise.all([
        api<DcaListResponse>('/dca/plans'),
        api<{ items: GlobalInTransitAction[] }>('/position-actions'),
      ])
      setPlans(data.plans)
      setExecutions(data.executions)
      setInTransitActions(
        (actsRes.items || []).filter((a) => !a.reverted && a.settlement_status === 'in_transit'),
      )
    } catch (e) {
      setLocalError(parseApiError(e).message)
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    let cancelled = false
    const timer = window.setTimeout(() => {
      if (!cancelled) void load()
    }, 0)
    return () => {
      cancelled = true
      window.clearTimeout(timer)
    }
  }, [load])

  const pendingExecs = useMemo(
    () => executions.filter((e) => e.status === 'pending' || e.status === 'awaiting_nav' || e.status === 'in_transit'),
    [executions],
  )

  const selectedAsset = useMemo(
    () => assets.find((a) => a.key === effectiveTargetKey) ?? assets[0] ?? null,
    [assets, effectiveTargetKey],
  )

  async function handleScan() {
    setBusy(true)
    setLocalError('')
    try {
      const r = await api<{ created: number; updated: number }>('/dca/scan', {})
      await load()
      onNotice(`定投扫描完成：新增 ${r.created} 期，补齐净值/参考价 ${r.updated} 期。`)
    } catch (e) {
      setLocalError(parseApiError(e).message)
    } finally {
      setBusy(false)
    }
  }

  async function handleCreatePlan(e: React.FormEvent) {
    e.preventDefault()
    if (!selectedAsset) {
      setLocalError('请先在「我的组合」中添加至少一项持仓标的，再设置定投计划。')
      return
    }
    setBusy(true)
    setLocalError('')
    try {
      const firstRow = selectedAsset.rows[0]
      await api('/dca/plans', {
        asset_key: selectedAsset.key,
        account_id: firstRow?.account_id ?? null,
        symbol: selectedAsset.symbol,
        display_name: selectedAsset.symbol,
        currency: selectedAsset.currency,
        asset_type: selectedAsset.asset_type || 'other',
        market: selectedAsset.market || '',
        market_symbol: selectedAsset.market_symbol || '',
        amount,
        frequency,
        day_of_week: dayOfWeek,
        day_of_month: dayOfMonth,
        funding_source: fundingSource,
        holiday_policy: holidayPolicy,
        fee_rate: feeRate || '0',
        start_date: startDate,
      })
      await load()
      setTab('pending')
      onNotice(`已创建 ${selectedAsset.symbol} 定投计划（每期 ${amount} ${selectedAsset.currency}）。`)
    } catch (err) {
      setLocalError(parseApiError(err).message)
    } finally {
      setBusy(false)
    }
  }

  async function handleConfirmOne(ex: DcaExecution) {
    setBusy(true)
    setLocalError('')
    try {
      const p = (priceDrafts[ex.id] || '').trim()
      const q = (qtyDrafts[ex.id] || '').trim()
      await api(`/dca/executions/${ex.id}/confirm`, {
        price: p || null,
        quantity: q || null,
      })
      await load()
      await onChanged()
      onNotice(`已确认 ${ex.symbol}（${ex.effective_date}）定投入账，持仓与资金流已更新。`)
    } catch (e) {
      const msg = parseApiError(e).message
      setLocalError(msg)
      onError(msg)
    } finally {
      setBusy(false)
    }
  }

  async function handleDeductOne(ex: DcaExecution) {
    setBusy(true)
    setLocalError('')
    try {
      await api(`/dca/executions/${ex.id}/deduct`, {})
      await load()
      await onChanged()
      onNotice(`已将 ${ex.symbol}（${ex.effective_date}）标记为扣款在途，本金保留且不提前计入涨跌。`)
    } catch (e) {
      const msg = parseApiError(e).message
      setLocalError(msg)
      onError(msg)
    } finally {
      setBusy(false)
    }
  }

  async function handleSettleAction(act: GlobalInTransitAction) {
    setBusy(true)
    setLocalError('')
    try {
      const p = (settlePriceDrafts[act.id] || '').trim()
      const a = (settleAmountDrafts[act.id] || '').trim()
      await api(`/position-actions/${act.id}/settle`, {
        price: p || null,
        amount: a || null,
      })
      await load()
      await onChanged()
      const isBuy = act.action_type === 'buy_external' || act.action_type === 'buy_cash'
      onNotice(`已确认 ${act.symbol} (${act.currency}) ${isBuy ? '申购份额入账' : '赎回到账'}。`)
    } catch (e) {
      const msg = parseApiError(e).message
      setLocalError(msg)
      onError(msg)
    } finally {
      setBusy(false)
    }
  }

  async function handleSkipOne(ex: DcaExecution) {
    setBusy(true)
    setLocalError('')
    try {
      await api(`/dca/executions/${ex.id}/skip`, {})
      await load()
      onNotice(`已跳过 ${ex.symbol}（${ex.effective_date}）本期定投。`)
    } catch (e) {
      setLocalError(parseApiError(e).message)
    } finally {
      setBusy(false)
    }
  }

  async function handleConfirmBatch() {
    setBusy(true)
    setLocalError('')
    try {
      const r = await api<{ confirmed: number; skipped_unpriced: number }>('/dca/executions/confirm-batch', {})
      await load()
      await onChanged()
      onNotice(`已一键确认 ${r.confirmed} 期定投入账${r.skipped_unpriced ? `（另有 ${r.skipped_unpriced} 期尚未公布净值/缺参考价）` : ''}。`)
    } catch (e) {
      setLocalError(parseApiError(e).message)
    } finally {
      setBusy(false)
    }
  }

  async function handleTogglePlan(plan: DcaPlan) {
    setBusy(true)
    setLocalError('')
    try {
      const nextStatus = plan.status === 'active' ? 'paused' : 'active'
      await api(`/dca/plans/${plan.id}`, { status: nextStatus }, 'PATCH')
      await load()
      onNotice(nextStatus === 'active' ? `已恢复 ${plan.symbol} 定投计划。` : `已暂停 ${plan.symbol} 定投计划。`)
    } catch (e) {
      setLocalError(parseApiError(e).message)
    } finally {
      setBusy(false)
    }
  }

  async function handleDeletePlan(plan: DcaPlan) {
    setBusy(true)
    setLocalError('')
    try {
      await api(`/dca/plans/${plan.id}`, undefined, 'DELETE')
      await load()
      onNotice(`已删除 ${plan.symbol} 定投计划（已确认历史持仓保留不受影响）。`)
    } catch (e) {
      setLocalError(parseApiError(e).message)
    } finally {
      setBusy(false)
    }
  }

  useEffect(() => {
    if (inline) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !busy) onClose()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [inline, busy, onClose])

  const content = (
    <>
        <div className="market-drawer-header">
          <div>
            <span className="eyebrow">DCA PLANS · AUTO SCHEDULE &amp; CONFIRM</span>
            <h2>定投计划与待确认队列</h2>
          </div>
          {!inline && (
            <button type="button" className="close" aria-label="关闭定投抽屉" disabled={busy} onClick={onClose}>
              ×
            </button>
          )}
        </div>

        <div className="market-drawer-controls">
          <div className="market-drawer-ranges">
            <button
              type="button"
              className={tab === 'pending' ? 'pill green' : 'pill'}
              onClick={() => setTab('pending')}
            >
              待确认定投 ({pendingExecs.length})
            </button>
            <button
              type="button"
              className={tab === 'in_transit' ? 'pill green' : 'pill'}
              onClick={() => setTab('in_transit')}
            >
              在途确认/到账 ({inTransitActions.length})
            </button>
            <button
              type="button"
              className={tab === 'plans' ? 'pill green' : 'pill'}
              onClick={() => setTab('plans')}
            >
              全部计划与新建 ({plans.length})
            </button>
          </div>
          <div className="market-drawer-modes">
            <button type="button" className="secondary" disabled={busy || loading} onClick={() => void handleScan()}>
              扫描漏期并拉取净值/参考价
            </button>
            {tab === 'pending' && pendingExecs.some((e) => e.estimated_price != null) && (
              <button type="button" className="primary" disabled={busy} onClick={() => void handleConfirmBatch()}>
                一键确认已估价期数
              </button>
            )}
          </div>
        </div>

        {localError && <div className="error" role="alert">{localError}</div>}

        {tab === 'in_transit' ? (
          <div className="dca-list">
            {loading ? (
              <p className="muted">正在加载全局在途记录…</p>
            ) : inTransitActions.length === 0 ? (
              <div className="info-note">
                当前没有待确认或待到账的全局在途记录（包括已全量赎回清仓的标的在途应收都会显示在此处）。
              </div>
            ) : (
              inTransitActions.map((act) => {
                const isBuy = act.action_type === 'buy_external' || act.action_type === 'buy_cash'
                const kindLabel =
                  act.action_type === 'buy_external'
                    ? '申购在途（外部转入）'
                    : act.action_type === 'buy_cash'
                      ? '申购在途（组合现金）'
                      : act.action_type === 'sell_cash'
                        ? '赎回应收（转回现金）'
                        : '赎回应收（提现转出）'
                return (
                  <div key={act.id} className="card dca-exec-card">
                    <div className="section-heading">
                      <div>
                        <b>{act.symbol} ({act.currency})</b>
                        <small className="muted" style={{ display: 'block' }}>
                          {kindLabel}
                          {act.effective_nav_date ? ` · 生效净值日 ${act.effective_nav_date}` : ''}
                        </small>
                      </div>
                      <span className="pill">{isBuy ? '申购在途' : '赎回待到账'}</span>
                    </div>
                    <p className="muted">
                      {act.quantity ? `份额 ${formatFlexibleNumber(act.quantity, 6)}` : '份额待确认'}
                      {act.amount ? ` · 金额 ${formatFlexibleNumber(act.amount, 4)} ${act.currency}` : ' · 金额待确认'}
                      {act.price ? ` · 单价/净值 ${formatFlexibleNumber(act.price, 6)}` : ''}
                    </p>
                    <div className="mapping-grid">
                      <label>
                        确认净值/单价（选填覆盖）
                        <input
                          type="number"
                          step="any"
                          min="0"
                          placeholder={act.price || '填写确认单价/净值'}
                          value={settlePriceDrafts[act.id] || ''}
                          onChange={(e) => setSettlePriceDrafts((prev) => ({ ...prev, [act.id]: e.target.value }))}
                        />
                      </label>
                      <label>
                        确认金额 ({act.currency}，选填)
                        <input
                          type="number"
                          step="any"
                          min="0"
                          placeholder={act.amount || '填写确认金额'}
                          value={settleAmountDrafts[act.id] || ''}
                          onChange={(e) => setSettleAmountDrafts((prev) => ({ ...prev, [act.id]: e.target.value }))}
                        />
                      </label>
                    </div>
                    <div className="action-group" style={{ marginTop: 8 }}>
                      <button type="button" className="primary" disabled={busy} onClick={() => void handleSettleAction(act)}>
                        {isBuy ? '确认份额入账' : '确认赎回到账'}
                      </button>
                    </div>
                  </div>
                )
              })
            )}
          </div>
        ) : tab === 'pending' ? (
          <div className="dca-list">
            {loading ? (
              <p className="muted">正在加载定投记录…</p>
            ) : pendingExecs.length === 0 ? (
              <div className="info-note">
                当前没有待确认定投期数。你可以在「全部计划与新建」中配置每周/每月定投，系统会在到期及离线重启后自动生成待确认记录。
              </div>
            ) : (
              pendingExecs.map((ex) => (
                <div key={ex.id} className="card dca-exec-card">
                  <div className="section-heading">
                    <div>
                      <b>{ex.display_name} ({ex.currency})</b>
                      <small className="muted" style={{ display: 'block' }}>
                        计划日 {ex.scheduled_date}
                        {ex.effective_date !== ex.scheduled_date ? ` → 顺延交易日 ${ex.effective_date}` : ''}
                        {' · '}{ex.funding_source === 'cash' ? '扣减组合现金' : '外部新增投入'}
                      </small>
                    </div>
                    <span className="pill">
                      {ex.status === 'in_transit' ? '扣款在途' : ex.status === 'awaiting_nav' ? '净值待公布' : '待确认'}
                    </span>
                  </div>
                  <p className="muted">
                    本期金额：{formatFlexibleNumber(ex.amount, 4)} {ex.currency}
                    {ex.estimated_price ? ` · 参考价/净值 ${formatFlexibleNumber(ex.estimated_price, 6)}` : ' · 暂缺参考价（可点击上方扫描或手填）'}
                    {ex.estimated_quantity ? ` · 预估份额 ${formatFlexibleNumber(ex.estimated_quantity, 6)}` : ''}
                  </p>
                  <div className="mapping-grid">
                    <label>
                      实际成交价/净值（选填覆盖）
                      <input
                        type="number"
                        step="any"
                        min="0"
                        placeholder={ex.estimated_price || '手填单价'}
                        value={priceDrafts[ex.id] || ''}
                        onChange={(e) => setPriceDrafts((prev) => ({ ...prev, [ex.id]: e.target.value }))}
                      />
                    </label>
                    <label>
                      实际确认份额（选填覆盖）
                      <input
                        type="number"
                        step="any"
                        min="0"
                        placeholder={ex.estimated_quantity || '自动按金额/单价推算'}
                        value={qtyDrafts[ex.id] || ''}
                        onChange={(e) => setQtyDrafts((prev) => ({ ...prev, [ex.id]: e.target.value }))}
                      />
                    </label>
                  </div>
                  <div className="action-group" style={{ marginTop: 8 }}>
                    <button type="button" className="primary" disabled={busy} onClick={() => void handleConfirmOne(ex)}>
                      确认入账
                    </button>
                    {ex.status !== 'in_transit' && (
                      <button type="button" className="secondary" disabled={busy} onClick={() => void handleDeductOne(ex)}>
                        标记已扣款（在途）
                      </button>
                    )}
                    {ex.status !== 'in_transit' && (
                      <button type="button" className="secondary" disabled={busy} onClick={() => void handleSkipOne(ex)}>
                        跳过本期
                      </button>
                    )}
                  </div>
                </div>
              ))
            )}
          </div>
        ) : (
          <div className="dca-plans-panel">
            <form className="card dca-create-form" onSubmit={handleCreatePlan}>
              <h3>新建定投计划</h3>
              <div className="mapping-grid">
                <label>
                  目标标的
                  <select value={effectiveTargetKey} onChange={(e) => setTargetKey(e.target.value)}>
                    {assets.map((a) => (
                      <option key={a.key} value={a.key}>
                        {a.symbol} ({a.currency} · {a.market || a.asset_type})
                      </option>
                    ))}
                  </select>
                </label>
                <label>
                  每期定投金额 ({selectedAsset?.currency || 'CNY'})
                  <input
                    type="number"
                    step="any"
                    min="0.0001"
                    value={amount}
                    onChange={(e) => setAmount(e.target.value)}
                    required
                  />
                </label>
                <label>
                  定投周期
                  <select value={frequency} onChange={(e) => setFrequency(e.target.value as typeof frequency)}>
                    <option value="daily">每日</option>
                    <option value="weekly">每周</option>
                    <option value="biweekly">每两周</option>
                    <option value="monthly">每月</option>
                  </select>
                </label>
                {(frequency === 'weekly' || frequency === 'biweekly') && (
                  <label>
                    扣款星期
                    <select value={dayOfWeek} onChange={(e) => setDayOfWeek(Number(e.target.value))}>
                      {WEEKDAY_NAMES.map((w, i) => (
                        <option key={w} value={i}>{w}</option>
                      ))}
                    </select>
                  </label>
                )}
                {frequency === 'monthly' && (
                  <label>
                    每月扣款日 (1-28)
                    <input
                      type="number"
                      min={1}
                      max={28}
                      value={dayOfMonth}
                      onChange={(e) => setDayOfMonth(Number(e.target.value))}
                    />
                  </label>
                )}
                <label>
                  资金来源
                  <select value={fundingSource} onChange={(e) => setFundingSource(e.target.value as typeof fundingSource)}>
                    <option value="external">外部新增资金（计入净转入，不计收益）</option>
                    <option value="cash">扣减组合内现金（不计外部转入）</option>
                  </select>
                </label>
                <label>
                  休市处理规则
                  <select value={holidayPolicy} onChange={(e) => setHolidayPolicy(e.target.value as typeof holidayPolicy)}>
                    <option value="next_trading_day">顺延至下一交易日</option>
                    <option value="skip">跳过本期</option>
                  </select>
                </label>
                <label>
                  开始日期
                  <input type="date" value={startDate} onChange={(e) => setStartDate(e.target.value)} required />
                </label>
                <label>
                  申购费率（如 0.0015 表示 0.15%）
                  <input type="number" step="0.0001" min="0" value={feeRate} onChange={(e) => setFeeRate(e.target.value)} />
                </label>
              </div>
              <button type="submit" className="primary" style={{ marginTop: 10 }} disabled={busy || !assets.length}>
                创建定投计划
              </button>
            </form>

            {plans.length > 0 && (
              <div className="dca-plan-items">
                {plans.map((p) => (
                  <div key={p.id} className="card dca-plan-item">
                    <div className="section-heading">
                      <div>
                        <b>{p.symbol} · {formatFlexibleNumber(p.amount, 4)} {p.currency}</b>
                        <small className="muted" style={{ display: 'block' }}>
                          {FREQ_LABELS[p.frequency] || p.frequency}
                          {p.frequency === 'weekly' || p.frequency === 'biweekly' ? `（${WEEKDAY_NAMES[p.day_of_week]}）` : ''}
                          {p.frequency === 'monthly' ? `（${p.day_of_month} 日）` : ''}
                          {' · '}{p.funding_source === 'cash' ? '组合内现金' : '外部资金'}
                          {' · '}{p.holiday_policy === 'skip' ? '休市跳过' : '休市顺延'}
                          {' · '}起于 {p.start_date}
                        </small>
                      </div>
                      <span className={`pill ${p.status === 'active' ? 'green' : ''}`}>
                        {p.status === 'active' ? '运行中' : p.status === 'paused' ? '已暂停' : '已结束'}
                      </span>
                    </div>
                    <div className="action-group" style={{ marginTop: 8 }}>
                      <button type="button" className="secondary" disabled={busy} onClick={() => void handleTogglePlan(p)}>
                        {p.status === 'active' ? '暂停' : '恢复'}
                      </button>
                      <button type="button" className="secondary" disabled={busy} onClick={() => void handleDeletePlan(p)}>
                        删除计划
                      </button>
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>
        )}
    </>
  )

  if (inline) {
    return (
      <section className="panel-card dca-inline-panel" aria-label="定投计划管理">
        {content}
      </section>
    )
  }

  return (
    <div className="market-drawer-backdrop" onClick={() => !busy && onClose()}>
      <aside
        className="market-drawer"
        role="dialog"
        aria-modal="true"
        aria-label="定投计划管理"
        onClick={(e) => e.stopPropagation()}
      >
        {content}
      </aside>
    </div>
  )
}
