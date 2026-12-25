import { lazy, Suspense, type ReactNode } from 'react'
import type { Dashboard } from '../../App'
import { Card, Icon } from '../app/shared'
import { fmt, pct, signed } from '../app/constants'
import { formatFlexibleNumber, type FxRates } from '../../holdings'
import type { ResearchProfile } from '../../researchProfiles'
import { TotalAssetsCard } from '../../TotalAssetsCard'

const PortfolioLiveChartCard = lazy(() =>
  import('../../PortfolioLiveChartCard').then((m) => ({ default: m.PortfolioLiveChartCard })),
)

export type OverviewTodoItem = {
  key: string
  tone: 'warn' | 'alert' | 'info'
  label: string
  detail: string
  actionLabel: string
  onClick: () => void
}

type OverviewPageProps = {
  data: Dashboard
  accountCount: number
  pendingBatches: number
  inTransitCount: number
  diagnosticAlert: { title: string; detail: string } | null
  profilesByKey: Record<string, ResearchProfile>
  displayCurrency: string
  fxRates?: FxRates
  refreshingFx: boolean
  allocationCard: ReactNode
  onChangeDisplayCurrency: (currency: string) => void
  onRefreshFx: () => Promise<void>
  onOpenPositions: () => void
  onOpenImports: () => void
  onOpenInTransit: () => void
  onOpenCalendar: () => void
  onOpenDiagnostics: () => void
}

export function OverviewPage({
  data,
  accountCount,
  pendingBatches,
  inTransitCount,
  diagnosticAlert,
  profilesByKey,
  displayCurrency,
  fxRates,
  refreshingFx,
  allocationCard,
  onChangeDisplayCurrency,
  onRefreshFx,
  onOpenPositions,
  onOpenImports,
  onOpenInTransit,
  onOpenCalendar,
  onOpenDiagnostics,
}: OverviewPageProps) {
  const hv = data.holding_view
  const groups = hv?.groups ?? []
  const positions = hv?.positions ?? []
  const hasCash = groups.some((g) => Number(g.cash) > 0)
  const isEmpty = !data.event_count && !hasCash && positions.length === 0 && data.positions.length === 0

  const conflictCount = positions.filter((p) => p.needs_choice).length
  const unvaluedCount = hv
    ? positions.filter((p) => p.value == null && !p.needs_choice).length
    : data.positions.filter((p) => p.value == null).length
  const unit = data.currency ?? 'USDT'
  const pnlClass = (value: string | null) =>
    value == null ? '' : Number(value) >= 0 ? 'positive' : 'negative'

  const todos: OverviewTodoItem[] = []
  if (conflictCount > 0) {
    todos.push({
      key: 'conflicts',
      tone: 'alert',
      label: `${conflictCount} 项来源待确认`,
      detail: '同时存在账单与手填记录，需选择采用口径',
      actionLabel: '去确认',
      onClick: onOpenPositions,
    })
  }
  if (pendingBatches > 0) {
    todos.push({
      key: 'pending-bills',
      tone: 'warn',
      label: `${pendingBatches} 份账单待核对`,
      detail: '核对时间、差异或异常后再入账',
      actionLabel: '去核对',
      onClick: onOpenImports,
    })
  }
  if (inTransitCount > 0) {
    todos.push({
      key: 'in-transit',
      tone: 'info',
      label: `${inTransitCount} 笔在途交易`,
      detail: '待确认申购份额或赎回到账',
      actionLabel: '查看在途',
      onClick: onOpenInTransit,
    })
  }
  if (unvaluedCount > 0) {
    todos.push({
      key: 'unvalued',
      tone: 'warn',
      label: `${unvaluedCount} 项缺失行情`,
      detail: '暂未计入完整估值，可在组合中补充或绑定',
      actionLabel: '去处理',
      onClick: onOpenPositions,
    })
  }
  if (diagnosticAlert) {
    todos.push({
      key: 'diag',
      tone: 'alert',
      label: diagnosticAlert.title,
      detail: diagnosticAlert.detail,
      actionLabel: '查看诊断',
      onClick: onOpenDiagnostics,
    })
  }

  return (
    <div className="overview-stack">
      {isEmpty && (
        <div className="onboarding">
          <div>
            <h2>{pendingBatches ? '你的账单已就绪，核对后即可查看持仓。' : '导入账单或手动录入，建立你的资产视图。'}</h2>
            <p>支持直接录入/粘贴当前持仓，也可在交易管理中上传账单核对入账。</p>
          </div>
          <div className="action-group">
            <button type="button" className="secondary" onClick={onOpenPositions}>
              手动录入持仓
            </button>
            <button type="button" className="primary" onClick={onOpenImports}>
              导入账单
              <Icon name="arrow" />
            </button>
          </div>
        </div>
      )}

      {todos.length > 0 && (
        <section className="overview-todos" aria-label="待办与提醒">
          {todos.map((item) => (
            <button
              key={item.key}
              type="button"
              className={`overview-todo-chip tone-${item.tone}`}
              onClick={item.onClick}
            >
              <div>
                <strong>{item.label}</strong>
                <small>{item.detail}</small>
              </div>
              <span className="overview-todo-action">{item.actionLabel} →</span>
            </button>
          ))}
        </section>
      )}

      {hv ? (
        <>
          {groups.length > 0 && (
            <TotalAssetsCard
              groups={groups}
              fxRates={fxRates}
              displayCurrency={displayCurrency}
              onChangeCurrency={onChangeDisplayCurrency}
              onRefreshFx={onRefreshFx}
              refreshingFx={refreshingFx}
            />
          )}

          {groups.length > 1 && (
            <div className="currency-grid">
              {groups.map((g) => (
                <Card className="currency-card" key={g.currency}>
                  <div className="section-heading">
                    <div>
                      <h2>{g.currency} 总值</h2>
                    </div>
                    <span className="pill green">{g.count} 项</span>
                  </div>
                  <strong className="currency-value">
                    {formatFlexibleNumber(g.total_value, 4)} <small>{g.currency}</small>
                  </strong>
                  <p className="muted">{g.complete ? '估值完整' : '含缺价或待确认项'}</p>
                  <dl>
                    <div>
                      <dt>持仓市值</dt>
                      <dd>{formatFlexibleNumber(g.market_value, 4)}</dd>
                    </div>
                    <div>
                      <dt>现金</dt>
                      <dd>{formatFlexibleNumber(g.cash, 4)}</dd>
                    </div>
                  </dl>
                </Card>
              ))}
            </div>
          )}

          <div className="kpi-grid kpi-grid-3">
            <Card className="kpi">
              <span>账本浮动盈亏</span>
              <strong className={pnlClass(data.unrealized)}>{signed(data.unrealized)}</strong>
              <small>
                相对账本成本 <b className={pnlClass(data.cost_return)}>{pct(data.cost_return)}</b>
              </small>
            </Card>
            <Card className="kpi">
              <span>已实现盈亏</span>
              <strong className={pnlClass(data.realized)}>{signed(data.realized)}</strong>
              <small>{data.sell_count ? `卖出 ${data.sell_count} 笔` : '暂无卖出'}</small>
            </Card>
            <Card className="kpi">
              <span>持仓范围</span>
              <strong>
                {positions.length} 项持仓 · {groups.length || 1} 币种
              </strong>
              <small>
                <button type="button" className="text-button" onClick={onOpenPositions}>
                  进入我的组合管理 →
                </button>
              </small>
            </Card>
          </div>
        </>
      ) : (
        <div className="kpi-grid">
          <Card className="hero-kpi">
            <span>账户资产 {data.complete_valuation ? '' : '· 已定价部分'}</span>
            <strong>
              {fmt(data.known_value)}
              <small>{unit}</small>
            </strong>
            <div>
              <span>持仓 {data.positions.length} 项</span>
              <span>现金 {fmt(data.cash, 4)}</span>
            </div>
            <div className="decorative-rings" aria-hidden="true" />
          </Card>
          <Card className="kpi">
            <span>持仓浮动盈亏</span>
            <strong className={pnlClass(data.unrealized)}>{signed(data.unrealized)}</strong>
            <small>
              相对成本 <b className={pnlClass(data.cost_return)}>{pct(data.cost_return)}</b>
            </small>
          </Card>
          <Card className="kpi">
            <span>已实现盈亏</span>
            <strong className={pnlClass(data.realized)}>{signed(data.realized)}</strong>
            <small>{data.sell_count ? `卖出 ${data.sell_count} 笔` : '暂无卖出'}</small>
          </Card>
          <Card className="kpi">
            <span>账户范围</span>
            <strong>{accountCount || (data.sources?.filter((s) => s.event_count > 0).length ?? 0)} 个来源</strong>
            <small>
              <button type="button" className="text-button" onClick={onOpenPositions}>
                管理持仓 →
              </button>
            </small>
          </Card>
        </div>
      )}

      {!isEmpty && (groups.length > 0 || data.positions.length > 0) && (
        <Suspense fallback={<div className="loading">正在加载实时收益曲线…</div>}>
          <PortfolioLiveChartCard
            displayCurrency={displayCurrency}
            profilesByKey={profilesByKey}
            onOpenCalendar={onOpenCalendar}
          />
        </Suspense>
      )}

      {allocationCard}
    </div>
  )
}
