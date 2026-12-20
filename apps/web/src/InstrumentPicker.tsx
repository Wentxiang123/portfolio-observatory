import { useEffect, useMemo, useRef, useState } from 'react'
import { parseApiError } from './api'
import { ASSET_TYPE_LABELS, formatDateTime, type AssetType } from './holdings'
import {
  resolveInstrumentsApi,
  type PendingProfileDraft,
  type ResolveCandidate,
  type ResolveRowResult,
} from './researchProfiles'

type PickerIdentity = {
  symbol: string
  currency: string
  assetType: AssetType
  market: string
  marketSymbol: string
  accountId: string
}

function buildPickerIdentity(input: {
  symbol: string
  currency: string
  assetType: AssetType
  market: string
  marketSymbol: string
  accountId?: string
}): PickerIdentity {
  return {
    symbol: input.symbol.trim(),
    currency: input.currency.trim().toUpperCase(),
    assetType: input.assetType,
    market: input.market.trim().toUpperCase(),
    marketSymbol: input.marketSymbol.trim(),
    accountId: (input.accountId ?? '').trim(),
  }
}

function serializePickerIdentity(identity: PickerIdentity): string {
  return JSON.stringify([
    identity.symbol,
    identity.currency,
    identity.assetType,
    identity.market,
    identity.marketSymbol,
    identity.accountId,
  ])
}

function matchesCandidateApplyTransition(
  next: PickerIdentity,
  base: PickerIdentity,
  cand: ResolveCandidate,
): boolean {
  if (next.symbol !== base.symbol) return false
  if (next.accountId !== base.accountId) return false
  const candMarket = cand.market.trim().toUpperCase()
  const candCurrency = cand.currency.trim().toUpperCase()
  const candMarketSymbol = (cand.provider_symbol || cand.canonical_code).trim()
  const assetTypeOk = next.assetType === cand.asset_type || next.assetType === base.assetType
  const marketOk = next.market === candMarket || next.market === base.market
  const marketSymbolOk = next.marketSymbol === candMarketSymbol || next.marketSymbol === base.marketSymbol
  const currencyOk = next.currency === candCurrency || next.currency === base.currency
  return assetTypeOk && marketOk && marketSymbolOk && currencyOk
}

type InstrumentPickerProps = {
  symbol: string
  currency: string
  assetType: AssetType
  market: string
  marketSymbol: string
  accountId?: string
  identityChangeSeq?: number
  profileDraft: PendingProfileDraft | null
  onChangeProfileDraft: (next: PendingProfileDraft | null) => void
  onApplyCandidate: (candidate: ResolveCandidate) => void
  disabled?: boolean
}

export function InstrumentPicker({
  symbol,
  currency,
  assetType,
  market,
  marketSymbol,
  accountId = '',
  identityChangeSeq,
  profileDraft,
  onChangeProfileDraft,
  onApplyCandidate,
  disabled = false,
}: InstrumentPickerProps) {
  const [allowNetwork, setAllowNetwork] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [privacyNotice, setPrivacyNotice] = useState('')
  const [result, setResult] = useState<ResolveRowResult | null>(null)
  const [selectedCandidateId, setSelectedCandidateId] = useState<string>('')

  const currentIdentity = useMemo(
    () =>
      buildPickerIdentity({
        symbol,
        currency,
        assetType,
        market,
        marketSymbol,
        accountId,
      }),
    [symbol, currency, assetType, market, marketSymbol, accountId],
  )
  const currentSignature = useMemo(() => serializePickerIdentity(currentIdentity), [currentIdentity])

  const requestSeqRef = useRef(0)
  const latestIdentityRef = useRef(currentIdentity)
  const latestSignatureRef = useRef(currentSignature)
  const lastCommittedSignatureRef = useRef(currentSignature)
  const lastIdentityChangeSeqRef = useRef(identityChangeSeq)
  const applyingCandidateRef = useRef<{
    base: PickerIdentity
    candidate: ResolveCandidate
  } | null>(null)
  const onChangeProfileDraftRef = useRef(onChangeProfileDraft)
  const profileDraftRef = useRef(profileDraft)

  useEffect(() => {
    latestIdentityRef.current = currentIdentity
    latestSignatureRef.current = currentSignature
    onChangeProfileDraftRef.current = onChangeProfileDraft
    profileDraftRef.current = profileDraft
  })

  useEffect(() => {
    return () => {
      requestSeqRef.current += 1
    }
  }, [])

  useEffect(() => {
    const seqChanged =
      identityChangeSeq !== undefined && identityChangeSeq !== lastIdentityChangeSeqRef.current
    const sigChanged = currentSignature !== lastCommittedSignatureRef.current
    const pendingApply = applyingCandidateRef.current

    if (!seqChanged && !sigChanged) {
      if (pendingApply) {
        applyingCandidateRef.current = null
      }
      return
    }

    lastIdentityChangeSeqRef.current = identityChangeSeq
    lastCommittedSignatureRef.current = currentSignature
    applyingCandidateRef.current = null

    if (
      !seqChanged &&
      pendingApply &&
      matchesCandidateApplyTransition(currentIdentity, pendingApply.base, pendingApply.candidate)
    ) {
      return
    }

    requestSeqRef.current += 1
    setBusy(false)
    setError('')
    setResult(null)
    setSelectedCandidateId('')
    if (profileDraftRef.current && !profileDraftRef.current.manual_name) {
      onChangeProfileDraftRef.current(null)
    }
  }, [currentIdentity, currentSignature, identityChangeSeq, selectedCandidateId])

  async function runResolve(useNetwork: boolean) {
    const cleanSymbol = symbol.trim()
    if (!cleanSymbol) {
      setError('请先填写标的代码再识别。')
      return
    }
    const reqSeq = ++requestSeqRef.current
    const reqSignature = latestSignatureRef.current
    applyingCandidateRef.current = null
    setBusy(true)
    setError('')
    try {
      const resp = await resolveInstrumentsApi(
        [
          {
            client_row_id: 'single',
            symbol: cleanSymbol,
            currency: currency || null,
            asset_type: assetType === 'other' ? null : assetType,
            market: market || null,
            market_symbol: marketSymbol || null,
          },
        ],
        useNetwork,
      )
      if (reqSeq !== requestSeqRef.current || reqSignature !== latestSignatureRef.current) {
        return
      }
      setPrivacyNotice(resp.privacy_notice)
      const row = resp.results[0] ?? null
      setResult(row)
      if (row && row.auto_prefill && row.candidates.length === 1) {
        const only = row.candidates[0]
        applyingCandidateRef.current = {
          base: latestIdentityRef.current,
          candidate: only,
        }
        setSelectedCandidateId(only.candidate_id)
        onApplyCandidate(only)
      } else {
        setSelectedCandidateId('')
      }
    } catch (err) {
      if (reqSeq !== requestSeqRef.current || reqSignature !== latestSignatureRef.current) {
        return
      }
      setError(parseApiError(err).message)
    } finally {
      if (reqSeq === requestSeqRef.current) {
        setBusy(false)
      }
    }
  }

  function handleSelectCandidate(cand: ResolveCandidate) {
    applyingCandidateRef.current = {
      base: latestIdentityRef.current,
      candidate: cand,
    }
    setSelectedCandidateId(cand.candidate_id)
    onApplyCandidate(cand)
  }

  function handleManualNameChange(nextName: string) {
    const trimmed = nextName.trim()
    if (!trimmed) {
      setSelectedCandidateId('')
      onChangeProfileDraft(null)
      return
    }
    onChangeProfileDraft({
      display_name: nextName,
      asset_type: profileDraft?.asset_type ?? assetType,
      market: profileDraft?.market ?? market,
      currency: profileDraft?.currency ?? currency,
      raw_symbol: symbol.trim(),
      canonical_code: profileDraft?.canonical_code ?? (marketSymbol.trim() || symbol.trim()),
      provider_symbol: profileDraft?.provider_symbol ?? (marketSymbol.trim() || symbol.trim()),
      exchange: profileDraft?.exchange ?? '',
      external_ids: profileDraft?.external_ids ?? {},
      source: 'manual',
      manual_name: true,
      existing_profile_id: profileDraft?.existing_profile_id ?? null,
      expected_version: profileDraft?.expected_version ?? null,
    })
  }

  return (
    <div className="instrument-picker span-2">
      <div className="picker-head">
        <div>
          <strong>标的识别与正式名称（本地优先，断网可手填）</strong>
          <small>
            先查本地已存档案与参考目录；仅当勾选联网时才发送公开代码与市场参数，不发送金额、数量、成本、账户或笔记。
          </small>
        </div>
        <div className="picker-actions">
          <button
            type="button"
            className="secondary compact-btn"
            disabled={disabled || busy || !symbol.trim()}
            onClick={() => void runResolve(false)}
          >
            {busy && !allowNetwork ? '识别中…' : '本地识别'}
          </button>
          <label className="picker-net-toggle">
            <input
              type="checkbox"
              checked={allowNetwork}
              disabled={disabled || busy}
              onChange={(e) => setAllowNetwork(e.target.checked)}
            />
            <span>允许联网</span>
          </label>
          {allowNetwork && (
            <button
              type="button"
              className="secondary compact-btn"
              disabled={disabled || busy || !symbol.trim()}
              onClick={() => void runResolve(true)}
            >
              {busy ? '联网查询中…' : '联网识别'}
            </button>
          )}
        </div>
      </div>

      {allowNetwork && (
        <p className="picker-privacy-note">
          {privacyNotice ||
            '联网查询仅发送公开代码及必要市场参数，不会发送持仓金额、数量、成本、盈亏、账户或笔记；外部公开数据源可能看到查询的代码、IP 与时间。'}
        </p>
      )}

      <div className="picker-manual-row">
        <label>
          正式名称（可选；保存持仓后自动绑定研究档案，手填名称优先且不被外部刷新覆盖）
          <input
            type="text"
            maxLength={160}
            disabled={disabled}
            placeholder="例如：Amazon.com, Inc. / 华夏成长混合（留空可原样存仓）"
            value={profileDraft?.display_name ?? ''}
            onChange={(e) => handleManualNameChange(e.target.value)}
          />
        </label>
        {profileDraft?.display_name && (
          <div className="picker-draft-tags">
            <span className="pill green">
              {profileDraft.manual_name ? '手动名称（锁定）' : '候选预填'}
            </span>
            <button
              type="button"
              className="text-button"
              disabled={disabled}
              onClick={() => {
                setSelectedCandidateId('')
                onChangeProfileDraft(null)
              }}
            >
              清除名称
            </button>
          </div>
        )}
      </div>

      {error && (
        <div className="error picker-alert" role="alert">
          {error}
        </div>
      )}

      {result && (
        <div className="picker-result-box">
          <div className="picker-result-status">
            <span
              className={`pill ${
                result.status === 'matched'
                  ? 'green'
                  : result.status === 'ambiguous' || result.status === 'error'
                    ? 'warn'
                    : ''
              }`}
            >
              {result.status === 'matched'
                ? '唯一匹配（已预填，请核对）'
                : result.status === 'ambiguous'
                  ? '多候选或存在冲突（请逐项确认）'
                  : result.status === 'error'
                    ? '联网识别失败（可手填/原样存仓）'
                    : '未找到匹配（可手填/原样存仓）'}
            </span>
            <small>原始代码：{result.raw_symbol}</small>
            {result.used_network && <span className="pill">已联网</span>}
            {result.is_derivative && <span className="pill warn">衍生品/永续不继承现货</span>}
          </div>

          {result.scope_notice && <p className="picker-scope-note">查询范围提示：{result.scope_notice}</p>}
          {result.error && <p className="picker-error-note">{result.error}</p>}

          {result.candidates.length > 0 && (
            <div className="picker-candidate-list">
              {result.candidates.map((cand) => {
                const chosen = selectedCandidateId === cand.candidate_id
                return (
                  <div
                    key={cand.candidate_id}
                    className={`picker-candidate-card ${chosen ? 'chosen' : ''} ${
                      cand.conflicts.length > 0 ? 'has-conflict' : ''
                    }`}
                  >
                    <div className="picker-candidate-main">
                      <div className="picker-candidate-title">
                        <strong>{cand.display_name}</strong>
                        <span className="pill">{ASSET_TYPE_LABELS[cand.asset_type] ?? cand.asset_type}</span>
                        {cand.market && <span className="pill">{cand.market}</span>}
                        {cand.currency && <span className="pill">{cand.currency}</span>}
                      </div>
                      <small>
                        代码：{cand.canonical_code}
                        {cand.exchange ? ` · 交易所：${cand.exchange}` : ''}
                        {' · '}数据源：{cand.source_label} · 核验：{formatDateTime(cand.verified_at)}
                      </small>
                      {cand.conflicts.length > 0 && (
                        <div className="picker-conflicts">
                          {cand.conflicts.map((c) => (
                            <small key={c} className="conflict-tag">
                              ⚠ {c}
                            </small>
                          ))}
                        </div>
                      )}
                    </div>
                    <button
                      type="button"
                      className={chosen ? 'primary compact-btn' : 'secondary compact-btn'}
                      disabled={disabled}
                      onClick={() => handleSelectCandidate(cand)}
                    >
                      {chosen ? '已选择' : '选择此候选'}
                    </button>
                  </div>
                )
              })}
            </div>
          )}
        </div>
      )}
    </div>
  )
}
