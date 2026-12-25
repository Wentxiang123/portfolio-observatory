import { useMemo } from 'react'
import {
  convertCurrencyAmount,
  divideExactDecimalStrings,
  formatDateTime,
  formatFlexibleNumber,
  formatNumber,
  formatPct,
  getFxCrossRate,
  parseExactDecimal,
  sumExactDecimalStrings,
  type FxRates,
  type HoldingGroup,
} from './holdings'

const PREFERRED_DISPLAY_CURRENCIES = ['CNY', 'USD', 'MYR', 'HKD', 'USDT', 'EUR', 'JPY', 'GBP'] as const

type TotalAssetsCardProps = {
  groups: HoldingGroup[]
  fxRates?: FxRates
  displayCurrency: string
  onChangeCurrency: (currency: string) => void
  onRefreshFx: () => Promise<void>
  refreshingFx?: boolean
}

export function TotalAssetsCard({
  groups,
  fxRates,
  displayCurrency,
  onChangeCurrency,
  onRefreshFx,
  refreshingFx = false,
}: TotalAssetsCardProps) {
  const rates = fxRates?.rates

  const currencyOptions = useMemo(() => {
    const held = groups.map((g) => g.currency.toUpperCase())
    const ordered = [...PREFERRED_DISPLAY_CURRENCIES, ...held]
    const seen = new Set<string>()
    const result: string[] = []
    for (const c of ordered) {
      if (seen.has(c)) continue
      if (rates && Object.keys(rates).length > 0 && !rates[c] && !held.includes(c)) continue
      seen.add(c)
      result.push(c)
    }
    return result.length > 0 ? result : ['CNY', 'USD']
  }, [groups, rates])

  const targetCur = currencyOptions.includes(displayCurrency)
    ? displayCurrency
    : currencyOptions[0] ?? 'CNY'

  const summary = useMemo(() => {
    const convertedTotals: string[] = []
    const convertedHoldings: string[] = []
    const convertedCash: string[] = []
    const missingFxCurrencies: string[] = []
    const totalHoldingCount = groups.reduce((acc, g) => acc + g.count, 0)
    const allValuationComplete = groups.every((g) => g.complete)

    const breakdown = groups.map((g) => {
      const rate = getFxCrossRate(g.currency, targetCur, rates)
      const totalConv = convertCurrencyAmount(g.total_value, g.currency, targetCur, rates)
      const marketConv = convertCurrencyAmount(g.market_value, g.currency, targetCur, rates)
      const cashConv = convertCurrencyAmount(g.cash, g.currency, targetCur, rates)

      if (totalConv == null || marketConv == null || cashConv == null) {
        missingFxCurrencies.push(g.currency)
      } else {
        convertedTotals.push(totalConv)
        convertedHoldings.push(marketConv)
        convertedCash.push(cashConv)
      }

      return {
        currency: g.currency,
        originalTotal: g.total_value,
        originalMarket: g.market_value,
        originalCash: g.cash,
        count: g.count,
        rate,
        convertedTotal: totalConv,
      }
    })

    const hasConverted = convertedTotals.length > 0
    const totalConverted = hasConverted ? sumExactDecimalStrings(convertedTotals) : null
    const holdingsConverted = hasConverted ? sumExactDecimalStrings(convertedHoldings) : null
    const cashConverted = hasConverted ? sumExactDecimalStrings(convertedCash) : null

    const totalDec = totalConverted ? parseExactDecimal(totalConverted) : null
    const totalPositive = Boolean(totalDec && totalDec.unscaled > 0n)
    const cashDec = cashConverted ? parseExactDecimal(cashConverted) : null
    const cashPositive = Boolean(cashDec && cashDec.unscaled > 0n)

    const cashWeight =
      totalPositive && cashConverted != null && cashPositive
        ? divideExactDecimalStrings(cashConverted, totalConverted!)
        : totalPositive
          ? '0'
          : null

    const holdingsWeight =
      totalPositive && holdingsConverted != null
        ? divideExactDecimalStrings(holdingsConverted, totalConverted!)
        : null

    return {
      totalConverted,
      holdingsConverted,
      cashConverted,
      cashWeight,
      holdingsWeight,
      totalHoldingCount,
      allValuationComplete,
      missingFxCurrencies,
      breakdown,
    }
  }, [groups, targetCur, rates])

  const fxTimeLabel = fxRates?.fetched_at
    ? formatDateTime(fxRates.fetched_at)
    : fxRates?.as_of
      ? formatDateTime(fxRates.as_of)
      : null

  return (
    <section className="card total-assets-hero" aria-label="总资产汇总">
      <div className="total-assets-top">
        <div>
          <span className="eyebrow">个人资产 · 实时折算</span>
          <h2>
            总资产汇总
            {!summary.allValuationComplete && <span className="total-sub-badge">部分估值</span>}
            {summary.missingFxCurrencies.length > 0 && (
              <span className="total-sub-badge warn">
                缺 {summary.missingFxCurrencies.join(' / ')} 汇率
              </span>
            )}
          </h2>
        </div>

        <div className="total-assets-controls">
          <div className="fx-currency-switcher" role="tablist" aria-label="切换总资产折算币种">
            {currencyOptions.map((cur) => (
              <button
                key={cur}
                type="button"
                role="tab"
                aria-selected={cur === targetCur}
                className={cur === targetCur ? 'active' : ''}
                onClick={() => onChangeCurrency(cur)}
              >
                {cur}
              </button>
            ))}
          </div>
          <button
            type="button"
            className="fx-refresh-btn"
            disabled={refreshingFx}
            onClick={() => void onRefreshFx()}
            title="立即拉取最新参考汇率"
          >
            <svg
              className={refreshingFx ? 'is-spinning' : ''}
              width="13"
              height="13"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              strokeWidth="2.2"
              strokeLinecap="round"
              strokeLinejoin="round"
              aria-hidden="true"
            >
              <path d="M21 12a9 9 0 1 1-2.64-6.36" />
              <polyline points="21 3 21 9 15 9" />
            </svg>
            {refreshingFx ? '刷新中…' : '刷新汇率'}
          </button>
        </div>
      </div>

      <div className="total-assets-main">
        <div className="total-assets-figure">
          <strong>
            {summary.totalConverted != null ? formatNumber(summary.totalConverted, 2) : '—'}
            <small>{targetCur}</small>
          </strong>
          <div className="total-assets-substats">
            <span>
              持仓市值{' '}
              <b>
                {summary.holdingsConverted != null
                  ? `${formatNumber(summary.holdingsConverted, 2)} ${targetCur}`
                  : '—'}
              </b>
              {summary.holdingsWeight != null && (
                <em>（{formatPct(summary.holdingsWeight)}）</em>
              )}
            </span>
            <span>
              现金仓位{' '}
              <b>
                {summary.cashConverted != null
                  ? `${formatNumber(summary.cashConverted, 2)} ${targetCur}`
                  : '—'}
              </b>
              {summary.cashWeight != null && <em>（{formatPct(summary.cashWeight)}）</em>}
            </span>
            <span>
              {summary.totalHoldingCount} 项持仓 · {groups.length} 种原币种
            </span>
          </div>
        </div>
      </div>

      {summary.breakdown.length > 0 && (
        <div className="total-assets-breakdown">
          {summary.breakdown.map((item) => (
            <div className="fx-breakdown-chip" key={item.currency}>
              <div className="fx-breakdown-head">
                <b>{item.currency}</b>
                <span>
                  {formatFlexibleNumber(item.originalTotal, 4)} {item.currency}
                </span>
              </div>
              <div className="fx-breakdown-conv">
                {item.currency === targetCur ? (
                  <span>原币种计价（1:1）</span>
                ) : item.convertedTotal != null && item.rate != null ? (
                  <>
                    <span>
                      ≈ {formatNumber(item.convertedTotal, 2)} {targetCur}
                    </span>
                    <small>
                      1 {item.currency} ≈ {formatFlexibleNumber(item.rate, 4)} {targetCur}
                    </small>
                  </>
                ) : (
                  <span className="fx-missing-text">暂无 {item.currency}/{targetCur} 汇率</span>
                )}
              </div>
            </div>
          ))}
        </div>
      )}

      <div className="total-assets-foot">
        <span>
          {fxRates?.source
            ? `参考汇率：${fxRates.source}${fxTimeLabel ? ` · 更新于 ${fxTimeLabel}` : ''}${fxRates.stale ? '（沿用缓存）' : '（允许延迟，自动定期更新）'}`
            : fxRates?.error ?? '正在获取参考汇率…'}
        </span>
        {fxRates?.error && fxRates?.source && <span className="fx-foot-warn">{fxRates.error}</span>}
      </div>

      <div className="hero-glow-orb" aria-hidden="true" />
    </section>
  )
}
