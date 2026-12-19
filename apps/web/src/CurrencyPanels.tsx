import type { Dashboard } from './App'
import { HoldingLinkControl } from './HoldingLinkControl'
import { TotalAssetsCard } from './TotalAssetsCard'
import {
  ASSET_TYPE_LABELS,
  PROFIT_KIND_LABELS,
  formatDateTime,
  formatFlexibleNumber,
  formatPct,
  formatSigned,
  pnlClass,
  sourceDisplayLabel,
} from './holdings'
import { resolveAssetDisplay, type ResearchProfile } from './researchProfiles'

const number = (n: string | null, digits = 4) =>
  n == null ? '—' : Number(n).toLocaleString('zh-CN', { maximumFractionDigits: digits })
const platform = (p?: string) => (p === 'Alipay' ? '支付宝' : p)

type CurrencyPanelsProps = {
  data: Dashboard
  profilesByKey?: Record<string, ResearchProfile>
  analytics?: boolean
  displayCurrency?: string
  onChangeDisplayCurrency?: (currency: string) => void
  onRefreshFx?: () => Promise<void>
  refreshingFx?: boolean
  onReload?: () => Promise<void>
  onOpenPositions?: () => void
}

export function CurrencyPanels({
  data,
  profilesByKey,
  analytics = false,
  displayCurrency = 'CNY',
  onChangeDisplayCurrency,
  onRefreshFx,
  refreshingFx = false,
  onReload,
  onOpenPositions,
}: CurrencyPanelsProps) {
  const hv = data.holding_view
  const hasHoldingView = Boolean(hv)
  const conflictCount = hv?.positions.filter((p) => p.needs_choice).length ?? 0

  return (
    <>
      {!analytics && hasHoldingView && hv && (
        <>
          {hv.groups.length > 0 && onChangeDisplayCurrency && onRefreshFx && (
            <TotalAssetsCard
              groups={hv.groups}
              fxRates={data.fx_rates}
              displayCurrency={displayCurrency}
              onChangeCurrency={onChangeDisplayCurrency}
              onRefreshFx={onRefreshFx}
              refreshingFx={refreshingFx}
            />
          )}

          <div className="info-note">
            上方总资产已按参考汇率折算汇总「已选来源持仓市值 + 现金」；下方保留各原币种独立账面总值。
          </div>

          {conflictCount > 0 && (
            <div className="conflict-banner" role="alert">
              <div>
                <strong>有 {conflictCount} 项持仓同时存在账单与手填记录，待确认来源</strong>
                <p>请前往「我的组合」显式选择采用手填或账单口径。</p>
              </div>
              {onOpenPositions && (
                <button type="button" className="secondary" onClick={onOpenPositions}>
                  去确认来源 →
                </button>
              )}
            </div>
          )}

          {hv.groups.length > 0 && (
            <div className="currency-grid">
              {hv.groups.map((g) => (
                <section className="card currency-card" key={g.currency}>
                  <div className="section-heading">
                    <div>
                      <span className="eyebrow">MERGED CURRENT TOTAL</span>
                      <h2>{g.currency} 合并总值</h2>
                    </div>
                    <span className="pill green">{g.count} 项持仓</span>
                  </div>
                  <strong className="currency-value">
                    {formatFlexibleNumber(g.total_value, 4)} <small>{g.currency}</small>
                  </strong>
                  <p className="muted">
                    {g.complete ? '已选持仓估值完整' : '含缺价或待确认冲突项，暂为部分汇总'}
                  </p>
                  <dl>
                    <div>
                      <dt>已选持仓市值</dt>
                      <dd>{formatFlexibleNumber(g.market_value, 4)}</dd>
                    </div>
                    <div>
                      <dt>现金</dt>
                      <dd>{formatFlexibleNumber(g.cash, 4)}</dd>
                    </div>
                  </dl>
                </section>
              ))}
            </div>
          )}

          <section className="card">
            <div className="section-heading">
              <div>
                <span className="eyebrow">SELECTED CURRENT HOLDINGS</span>
                <h2>已选当前持仓</h2>
              </div>
              {onOpenPositions && (
                <button type="button" className="text-button" onClick={onOpenPositions}>
                  管理与手动录入 →
                </button>
              )}
            </div>
            {hv.positions.length > 0 ? (
              <div className="table-scroll">
                <table>
                  <thead>
                    <tr>
                      <th>资产 / 来源</th>
                      <th>来源</th>
                      <th>当前市值 / 估值时间</th>
                      <th>收益 / 收益率</th>
                      <th>成本 / 数量</th>
                      <th>行情链接</th>
                    </tr>
                  </thead>
                  <tbody>
                    {hv.positions.map((p) => {
                      const disp = resolveAssetDisplay(p.symbol, p.instrument_key, profilesByKey)
                      return (
                      <tr
                        key={`${p.account_id}:${p.symbol}:${p.source}`}
                        className={p.needs_choice ? 'row-conflict' : ''}
                      >
                        <td>
                          <div className="asset-ident">
                            <span className="asset-symbol">{p.symbol.slice(0, 1)}</span>
                            <div className="asset-ident-body">
                              <div className="asset-title-line">
                                <b>{disp.symbol}</b>
                                {disp.officialName && disp.officialName !== disp.symbol && (
                                  <span className="official-name">{disp.officialName}</span>
                                )}
                              </div>
                              <small>
                                {sourceDisplayLabel(p)} · {p.currency}
                              </small>
                              <small>
                                {ASSET_TYPE_LABELS[p.asset_type] ?? p.asset_type}
                                {p.market ? ` · ${p.market}` : ''}
                              </small>
                            </div>
                          </div>
                        </td>
                        <td>
                          <span
                            className={`pill ${
                              p.needs_choice ? 'warn' : p.source === 'manual' ? 'green' : ''
                            }`}
                          >
                            {p.needs_choice
                              ? '待确认'
                              : p.source === 'manual'
                                ? '手填'
                                : '账单'}
                          </span>
                        </td>
                        <td>
                          <b>
                            {p.value != null
                              ? `${formatFlexibleNumber(p.value, 4)} ${p.currency}`
                              : '—'}
                          </b>
                          <small>{formatDateTime(p.as_of)}</small>
                        </td>
                        <td className={pnlClass(p.profit)}>
                          {p.profit != null ? formatSigned(p.profit, 2) : '—'}
                          {p.return != null && <small>{formatPct(p.return)}</small>}
                          <small>{PROFIT_KIND_LABELS[p.profit_kind] ?? p.profit_kind}</small>
                        </td>
                        <td>
                          <div>
                            总成本：{formatFlexibleNumber(p.cost, 4)}
                            {p.cost != null && p.cost_is_estimated && <span className="est-tag">推算</span>}
                            {p.cost_conflict && <span className="pill warn compact-pill">冲突</span>}
                          </div>
                          {p.avg_cost != null && (
                            <small>
                              均价：{formatFlexibleNumber(p.avg_cost, 4)}
                              {p.avg_cost_is_estimated ? '（估算）' : ''}
                            </small>
                          )}
                          <small>
                            数量：{p.quantity != null ? `${p.quantity_is_estimated ? '约 ' : ''}${formatFlexibleNumber(p.quantity, 8)}` : '—'}
                            {p.quantity != null && p.quantity_is_estimated && <span className="est-tag">行情估算</span>}
                          </small>
                        </td>
                        <td>
                          <HoldingLinkControl
                            accountId={p.account_id}
                            symbol={p.symbol}
                            meta={{
                              symbol: p.symbol,
                              asset_type: p.asset_type,
                              market: p.market,
                              market_symbol: p.market_symbol,
                              market_url: p.market_url,
                              platform: p.platform,
                              currency: p.currency,
                            }}
                            onUpdated={onReload ?? (async () => {})}
                            compact
                          />
                        </td>
                      </tr>
                      )
                    })}
                    {hv.groups
                      .filter((g) => Number(g.cash) > 0)
                      .map((g) => (
                        <tr key={`cash:${g.currency}`} className="row-cash-position">
                          <td>
                            <div className="asset-ident">
                              <span className="asset-symbol cash-symbol">¥</span>
                              <div className="asset-ident-body">
                                <div className="asset-title-line">
                                  <b>{g.currency} 现金</b>
                                  <span className="pill">现金仓位</span>
                                </div>
                                <small>
                                  {g.manual_cash != null ? '手填现金' : '账本现金'} · {g.currency}
                                </small>
                                <small>现金 · 计入总仓位与占比</small>
                              </div>
                            </div>
                          </td>
                          <td>
                            <span className={`pill ${g.manual_cash != null ? 'green' : ''}`}>
                              {g.manual_cash != null ? '手填现金' : '账本现金'}
                            </span>
                          </td>
                          <td>
                            <b>
                              {formatFlexibleNumber(g.cash, 4)} {g.currency}
                            </b>
                            <small>现金余额</small>
                          </td>
                          <td className="muted">
                            —<small>现金无价格波动</small>
                          </td>
                          <td>
                            <div>可用余额：{formatFlexibleNumber(g.cash, 4)}</div>
                            <small>账本现金：{formatFlexibleNumber(g.ledger_cash ?? '0', 4)}</small>
                          </td>
                          <td className="muted">—</td>
                        </tr>
                      ))}
                  </tbody>
                </table>
              </div>
            ) : (
              <p className="muted">当前尚未录入或入账持仓，可前往「我的组合」手动添加或导入账单。</p>
            )}
          </section>

          {data.groups && data.groups.length > 0 && (
            <section className="card">
              <div className="section-heading">
                <div>
                  <span className="eyebrow">LEDGER METRICS BY CURRENCY</span>
                  <h2>分币种盈亏与成本参考</h2>
                </div>
                <span className="pill">账本口径</span>
              </div>
              <p className="muted">
                以下成本、浮盈与已实现盈亏仅统计已入账交易账本（不含未入账手填仓位）；当前总市值以上方合并视图为准。
              </p>
              <div className="currency-grid">
                {data.groups.map((g) => (
                  <div className="ledger-mini-card" key={g.currency}>
                    <div className="section-heading">
                      <strong>{g.currency} 账本统计</strong>
                      <span className="pill">{g.positions.length} 项账本持仓</span>
                    </div>
                    <dl>
                      <div>
                        <dt>账本现金</dt>
                        <dd>{number(g.cash)}</dd>
                      </div>
                      <div>
                        <dt>持仓成本</dt>
                        <dd>{number(g.cost)}</dd>
                      </div>
                      <div>
                        <dt>浮动盈亏</dt>
                        <dd className={Number(g.unrealized) >= 0 ? 'positive' : 'negative'}>
                          {number(g.unrealized)}
                        </dd>
                      </div>
                      <div>
                        <dt>已实现盈亏</dt>
                        <dd>{number(g.realized)}</dd>
                      </div>
                    </dl>
                    <div className="source-tags">
                      {[...new Set(g.positions.map((p) => p.platform))].map((p) => (
                        <span className="pill" key={p}>
                          {platform(p)}
                        </span>
                      ))}
                    </div>
                  </div>
                ))}
              </div>
            </section>
          )}
        </>
      )}

      {!analytics && !hasHoldingView && (
        <>
          <div className="info-note">
            所有平台持仓已归入「我的投资账户」。以下按原币种汇总；尚未引入汇率，因此不将人民币、美元和 USDT 相加。
          </div>
          <div className="currency-grid">
            {data.groups?.map((g) => (
              <section className="card currency-card" key={g.currency}>
                <div className="section-heading">
                  <div>
                    <span className="eyebrow">ALL PLATFORMS</span>
                    <h2>{g.currency} 资产</h2>
                  </div>
                  <span className="pill">{g.positions.length} 项持仓</span>
                </div>
                <strong className="currency-value">
                  {number(g.known_value)} <small>{g.currency}</small>
                </strong>
                <p className="muted">
                  {g.complete_valuation ? '所有持仓均有已存价格' : '仅已定价部分，尚有资产缺价'}
                </p>
                <dl>
                  <div>
                    <dt>现金</dt>
                    <dd>{number(g.cash)}</dd>
                  </div>
                  <div>
                    <dt>持仓成本</dt>
                    <dd>{number(g.cost)}</dd>
                  </div>
                  <div>
                    <dt>浮动盈亏</dt>
                    <dd className={Number(g.unrealized) >= 0 ? 'positive' : 'negative'}>
                      {number(g.unrealized)}
                    </dd>
                  </div>
                  <div>
                    <dt>已实现盈亏</dt>
                    <dd>{number(g.realized)}</dd>
                  </div>
                </dl>
                <div className="source-tags">
                  {[...new Set(g.positions.map((p) => p.platform))].map((p) => (
                    <span className="pill" key={p}>
                      {platform(p)}
                    </span>
                  ))}
                </div>
              </section>
            ))}
          </div>
          <section className="card">
            <h2>全部平台持仓</h2>
            <div className="table-scroll">
              <table>
                <thead>
                  <tr>
                    <th>资产 / 平台</th>
                    <th>数量</th>
                    <th>单位成本</th>
                    <th>市值 / 币种</th>
                    <th>浮盈 / 浮亏</th>
                    <th>最新价格 / 行情状态</th>
                  </tr>
                </thead>
                <tbody>
                  {data.positions.map((p) => (
                    <tr key={`${p.source_account_id}:${p.symbol}:${p.currency}`}>
                      <td>
                        <div className="asset-ident">
                          <span className="asset-symbol">{p.symbol.slice(0, 1)}</span>
                          <div className="asset-ident-body">
                            <b>{p.symbol}</b>
                            <small>{platform(p.platform)}</small>
                          </div>
                        </div>
                      </td>
                      <td>{number(p.quantity, 8)}</td>
                      <td>{number(p.average_cost, 6)}</td>
                      <td>
                        {number(p.value)} {p.currency}
                      </td>
                      <td className={pnlClass(p.pnl)}>
                        {number(p.pnl)} {p.currency}
                      </td>
                      <td>
                        {p.quote ? (
                          <>
                            {number(p.quote.price, 6)} {p.currency}
                            <small>
                              {p.quote.nav_date
                                ? `净值日期 ${p.quote.nav_date}`
                                : new Date(p.quote.as_of).toLocaleString('zh-CN')}
                            </small>
                            <small>
                              {p.quote.delay_label} · {p.quote.freshness}
                            </small>
                            {p.quote.update_error && (
                              <small className="error">更新失败，保留旧价</small>
                            )}
                          </>
                        ) : (
                          '缺少价格'
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </section>
        </>
      )}

      {analytics && (
        <>
          <div className="info-note">
            以下盈利原因拆解与价格情景分析基于「账本口径」（已入账交易与估值），不包含仅手动填写的当前市值快照。
          </div>
          {data.groups?.map((g) => (
            <section className="card" key={g.currency}>
              <div className="section-heading">
                <h2>{g.currency} · 盈利原因与情景分析</h2>
                <span className="pill">账本口径</span>
              </div>
              <div className="equation">
                <div>
                  <small>净持仓价格贡献</small>
                  <strong className={pnlClass(g.attribution.market_appreciation)}>
                    {number(g.attribution.market_appreciation)}
                  </strong>
                </div>
                <b>−</b>
                <div>
                  <small>买入费用拖累</small>
                  <strong>{number(g.attribution.trade_fee_drag)}</strong>
                </div>
                <b>=</b>
                <div>
                  <small>持仓浮盈 / 浮亏</small>
                  <strong className={pnlClass(g.unrealized)}>{number(g.unrealized)}</strong>
                </div>
              </div>
              <p className="muted">
                “—”表示数据条件不满足。各来源独立核算成本，再按相同币种汇总；不同估值窗口的24小时变化不直接相加。
              </p>
              <div className="scenario-grid">
                {g.scenarios.map((s) => (
                  <div key={s.shock}>
                    <span>
                      持仓同步 {s.shock > 0 ? '+' : ''}
                      {s.shock}%
                    </span>
                    <strong className={pnlClass(s.change)}>{number(s.change)}</strong>
                    <small>
                      账本资产 {number(s.nav)} {g.currency}
                    </small>
                  </div>
                ))}
              </div>
            </section>
          ))}
        </>
      )}

      <section className="card">
        <div className="section-heading">
          <h2>账户范围与数据质量</h2>
          <span className="pill">账本口径</span>
        </div>
        <ul className="quality-list">
          {data.warnings.map((w) => (
            <li key={w}>{w}</li>
          ))}
        </ul>
        <p className="muted">
          最大回撤、年化收益、夏普与全账户集中度仍需完整净值、资产标识及汇率数据。
        </p>
      </section>
    </>
  )
}
