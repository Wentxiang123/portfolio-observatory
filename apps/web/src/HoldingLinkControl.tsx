import { useState } from 'react'
import { api, parseApiError } from './api'
import {
  platformLabel,
  resolveMarketLink,
  validatePublicHttpsUrl,
  type MarketLinkMeta,
} from './holdings'

type HoldingLinkControlProps = {
  accountId: string
  symbol: string
  meta: MarketLinkMeta
  onUpdated: () => Promise<void>
  compact?: boolean
}

export function HoldingLinkControl({
  accountId,
  symbol,
  meta,
  onUpdated,
  compact = false,
}: HoldingLinkControlProps) {
  const resolved = resolveMarketLink(meta)
  const [open, setOpen] = useState(false)
  const [urlInput, setUrlInput] = useState(meta.market_url ?? '')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  function openEditor() {
    setUrlInput(meta.market_url ?? '')
    setError('')
    setOpen(true)
  }

  async function saveLink(nextUrl: string | null) {
    setError('')
    if (nextUrl !== null) {
      const check = validatePublicHttpsUrl(nextUrl)
      if (!check.valid) {
        setError(check.error ?? '链接不符合要求')
        return
      }
      nextUrl = check.normalized
    }
    setBusy(true)
    try {
      await api<{ market_url: string | null }>(
        '/holding-links',
        { account_id: accountId, symbol, url: nextUrl },
        'PUT',
      )
      await onUpdated()
      setOpen(false)
    } catch (err) {
      const parsed = parseApiError(err)
      setError(parsed.message)
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className={`link-actions ${compact ? 'compact' : ''}`}>
      {resolved.url ? (
        <>
          <a
            className="text-button market-link"
            href={resolved.url}
            target="_blank"
            rel="noopener noreferrer"
            title={`${resolved.label ?? '行情链接'}：${resolved.url}`}
          >
            查看行情 ↗
          </a>
          <button
            type="button"
            className="link-edit-btn"
            onClick={openEditor}
            aria-label={`绑定或修改 ${symbol} 行情链接`}
          >
            {resolved.isCustom ? '已绑定' : '绑定'}
          </button>
        </>
      ) : (
        <button
          type="button"
          className="text-button"
          onClick={openEditor}
          aria-label={`绑定 ${symbol} 行情链接`}
        >
          绑定行情
        </button>
      )}

      {open && (
        <div className="modal-backdrop" onClick={() => !busy && setOpen(false)}>
          <section
            className="modal modal-sm"
            role="dialog"
            aria-modal="true"
            aria-label={`绑定 ${symbol} 行情链接`}
            onClick={(e) => e.stopPropagation()}
          >
            <div className="modal-header">
              <div>
                <span className="eyebrow">MARKET LINK</span>
                <h2>
                  {symbol} 行情链接绑定
                </h2>
              </div>
              <button
                type="button"
                className="close"
                aria-label="关闭绑定弹窗"
                disabled={busy}
                onClick={() => setOpen(false)}
              >
                ×
              </button>
            </div>
            <div className="modal-body">
              <p className="muted">
                来源：{platformLabel(meta.platform) || '未指定来源'}
                {meta.currency ? ` · ${meta.currency}` : ''}
                {meta.market ? ` · 市场 ${meta.market}` : ''}
                {meta.market_symbol ? ` · 代码 ${meta.market_symbol}` : ''}
              </p>
              {resolved.defaultUrl && (
                <div className="info-note">
                  默认匹配链接：
                  <a
                    href={resolved.defaultUrl}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="market-link"
                  >
                    {resolved.defaultUrl} ↗
                  </a>
                  <br />
                  留空或点击「清除绑定」将回退为默认匹配链接。
                </div>
              )}
              {!resolved.defaultUrl && (
                <div className="info-note">
                  当前标的未匹配到已知默认行情站点。可填写任意公开 HTTPS 行情页面地址（例如券商/基金/交易所公开页面）。
                </div>
              )}
              {error && (
                <div className="error modal-error" role="alert">
                  {error}
                </div>
              )}
              <form
                id={`link-form-${accountId}-${symbol}`}
                onSubmit={(e) => {
                  e.preventDefault()
                  void saveLink(urlInput.trim() ? urlInput.trim() : null)
                }}
              >
                <label>
                  公开 HTTPS 行情网址
                  <input
                    type="url"
                    placeholder="https://finance.yahoo.com/quote/AAPL"
                    value={urlInput}
                    onChange={(e) => {
                      setUrlInput(e.target.value)
                      setError('')
                    }}
                  />
                </label>
                <p className="muted field-hint">
                  仅接受公开 HTTPS 链接，不可包含查询参数（?）、用户信息（@）或片段（#）；不会写入持仓金额、收益、数量或账户信息。
                </p>
              </form>
            </div>
            <div className="modal-footer">
              <div>
                {meta.market_url && (
                  <button
                    type="button"
                    className="danger-button"
                    disabled={busy}
                    onClick={() => void saveLink(null)}
                  >
                    清除绑定
                  </button>
                )}
              </div>
              <div>
                <button
                  type="button"
                  className="secondary"
                  disabled={busy}
                  onClick={() => setOpen(false)}
                >
                  取消
                </button>
                <button
                  type="submit"
                  form={`link-form-${accountId}-${symbol}`}
                  className="primary"
                  disabled={busy}
                >
                  {busy ? '保存中…' : '保存链接'}
                </button>
              </div>
            </div>
          </section>
        </div>
      )}
    </div>
  )
}
