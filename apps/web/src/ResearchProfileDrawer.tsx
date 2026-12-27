import { useCallback, useEffect, useState } from 'react'
import { parseApiError } from './api'
import { ASSET_TYPE_LABELS, formatDateTime, type AssetType, type PortfolioAsset } from './holdings'
import {
  MAX_BOOKMARKS_PER_PROFILE,
  MAX_STANDARD_EXPOSURES,
  MAX_TAGS_PER_PROFILE,
  MAX_TAG_LENGTH,
  SEC_ENTITY_KIND_OPTIONS,
  STANDARD_EXPOSURE_OPTIONS,
  clearSecBindingApi,
  confirmProfileRebindApi,
  confirmSecBindingApi,
  fetchProfileDetail,
  normalizeCikDraft,
  patchProfileApi,
  previewProfileRebindApi,
  previewSecBindingApi,
  updateProfilePreferencesApi,
  upsertProfilesApi,
  validateBookmarkDraft,
  type ProfileBookmark,
  type ProfileRebindPreview,
  type ResearchProfile,
  type SecBindingPreview,
  type SecEntityKind,
} from './researchProfiles'

type DrawerTab = 'profile' | 'preferences' | 'rebind'

type ResearchProfileDrawerProps = {
  /** Present when editing/re-binding an existing profile */
  profile: ResearchProfile | null
  /** Present when creating a new profile for a live holding asset */
  asset?: PortfolioAsset | null
  /** All current active holdings for rebind target selection */
  liveAssets: PortfolioAsset[]
  initialTab?: DrawerTab
  onClose: () => void
  onChanged: (message: string) => Promise<void>
  onOpenPositions?: (assetKey?: string) => void
}

function toAssetType(raw?: string | null): AssetType {
  if (raw === 'stock' || raw === 'etf' || raw === 'fund' || raw === 'crypto' || raw === 'other') return raw
  return 'other'
}

export function ResearchProfileDrawer({
  profile: initialProfile,
  asset,
  liveAssets,
  initialTab = 'profile',
  onClose,
  onChanged,
  onOpenPositions,
}: ResearchProfileDrawerProps) {
  const [profile, setProfile] = useState<ResearchProfile | null>(initialProfile)
  const [activeTab, setActiveTab] = useState<DrawerTab>(initialProfile ? initialTab : 'profile')
  const [loadingDetail, setLoadingDetail] = useState(false)

  // Profile fields
  const [displayName, setDisplayName] = useState(initialProfile?.display_name ?? '')
  const [exchange, setExchange] = useState(initialProfile?.exchange ?? '')

  // Preferences fields
  const [tags, setTags] = useState<string[]>(initialProfile?.tags ?? [])
  const [standardExposures, setStandardExposures] = useState<string[]>(
    initialProfile?.standard_exposures ?? [],
  )
  const [newTagInput, setNewTagInput] = useState('')
  const [bookmarks, setBookmarks] = useState<ProfileBookmark[]>(initialProfile?.bookmarks ?? [])
  const [bmTitle, setBmTitle] = useState('')
  const [bmUrl, setBmUrl] = useState('')
  const [bmNote, setBmNote] = useState('')

  // SEC CIK entity binding fields (N2)
  const [secCikInput, setSecCikInput] = useState(
    initialProfile?.sec_binding?.cik ?? initialProfile?.external_ids?.cik ?? '',
  )
  const [secEntityKind, setSecEntityKind] = useState<SecEntityKind>(
    (initialProfile?.sec_binding?.entity_kind as SecEntityKind | undefined) ??
      (initialProfile?.asset_type === 'etf' ? 'etf' : 'issuer'),
  )
  const [secManualName, setSecManualName] = useState(
    initialProfile?.sec_binding?.entity_name ?? '',
  )
  const [secPreview, setSecPreview] = useState<SecBindingPreview | null>(null)

  // Rebind fields
  const [rebindTargetKey, setRebindTargetKey] = useState('')
  const [rebindReason, setRebindReason] = useState('待分类转正式或代码换绑')
  const [rebindPreview, setRebindPreview] = useState<ProfileRebindPreview | null>(null)

  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [versionConflict, setVersionConflict] = useState(false)
  const [notice, setNotice] = useState('')

  const syncFromProfile = useCallback((p: ResearchProfile) => {
    setProfile(p)
    setDisplayName(p.display_name)
    setExchange(p.exchange)
    setTags(p.tags ?? [])
    setStandardExposures(p.standard_exposures ?? [])
    setBookmarks(p.bookmarks ?? [])
    setSecCikInput(p.sec_binding?.cik ?? p.external_ids?.cik ?? '')
    const nextKind = p.sec_binding?.entity_kind
    setSecEntityKind(
      nextKind === 'issuer' || nextKind === 'security' || nextKind === 'etf'
        ? nextKind
        : p.asset_type === 'etf'
          ? 'etf'
          : 'issuer',
    )
    setSecManualName(p.sec_binding?.entity_name ?? '')
    setSecPreview(null)
    setRebindPreview(null)
    setVersionConflict(false)
  }, [])

  const reloadLatestProfile = useCallback(
    async (profileId: string) => {
      setLoadingDetail(true)
      setError('')
      try {
        const fresh = await fetchProfileDetail(profileId)
        syncFromProfile(fresh)
        setNotice(`已重新加载最新版本（v${fresh.version}）。`)
      } catch (err) {
        setError(parseApiError(err).message)
      } finally {
        setLoadingDetail(false)
      }
    },
    [syncFromProfile],
  )

  useEffect(() => {
    if (!initialProfile?.id || initialProfile.binding_history) return
    let cancelled = false
    void fetchProfileDetail(initialProfile.id)
      .then((fresh) => {
        if (!cancelled) syncFromProfile(fresh)
      })
      .catch(() => {
        // Keep initial summary if detail fetch fails
      })
    return () => {
      cancelled = true
    }
  }, [initialProfile?.id, initialProfile?.binding_history, syncFromProfile])

  async function handleCreateOrUpdateProfile(e: React.FormEvent) {
    e.preventDefault()
    const cleanName = displayName.trim()
    if (!cleanName) {
      setError('请填写正式名称。')
      return
    }
    setBusy(true)
    setError('')
    setNotice('')
    setVersionConflict(false)
    try {
      if (!profile) {
        if (!asset) {
          setError('缺少要绑定的当前资产键。')
          return
        }
        const resp = await upsertProfilesApi([
          {
            client_row_id: 'drawer-create',
            asset_key: asset.key,
            display_name: cleanName,
            asset_type: toAssetType(asset.asset_type),
            market: asset.market ?? '',
            currency: asset.currency,
            raw_symbol: asset.symbol,
            canonical_code: asset.market_symbol || asset.symbol,
            provider_symbol: asset.market_symbol || asset.symbol,
            exchange: exchange.trim(),
            source: 'manual',
            manual_name: true,
          },
        ])
        const row = resp.results[0]
        if (!row?.ok || !row.profile) {
          setError(row?.error || '创建研究档案失败。')
          return
        }
        syncFromProfile(row.profile)
        await onChanged(`已创建并绑定研究档案「${row.profile.display_name}」。`)
        setNotice(`已创建研究档案（v${row.profile.version}），现在可以继续管理标签与个人 HTTPS 书签。`)
      } else {
        const resp = await patchProfileApi(profile.id, {
          version: profile.version,
          display_name: cleanName,
          exchange: exchange.trim(),
          source: 'manual',
        })
        syncFromProfile(resp.profile)
        await onChanged(`已更新研究档案「${resp.profile.display_name}」（v${resp.profile.version}）。`)
        setNotice(`已保存正式名称（版本 v${resp.profile.version}，手动名称已锁定）。`)
      }
    } catch (err) {
      const parsed = parseApiError(err)
      setError(parsed.message)
      if (parsed.status === 409) setVersionConflict(true)
    } finally {
      setBusy(false)
    }
  }

  async function handleSuggestionAction(action: 'accept' | 'dismiss') {
    if (!profile) return
    setBusy(true)
    setError('')
    setNotice('')
    setVersionConflict(false)
    try {
      const resp = await patchProfileApi(
        profile.id,
        action === 'accept'
          ? { version: profile.version, accept_suggestion_field: 'display_name' }
          : { version: profile.version, dismiss_suggestion_field: 'display_name' },
      )
      syncFromProfile(resp.profile)
      await onChanged(
        action === 'accept'
          ? `已采纳外部名称建议「${resp.profile.display_name}」。`
          : '已忽略外部名称建议，保留当前手动名称。',
      )
      setNotice(action === 'accept' ? '已采纳外部建议名称。' : '已忽略外部建议，继续保留手动名称。')
    } catch (err) {
      const parsed = parseApiError(err)
      setError(parsed.message)
      if (parsed.status === 409) setVersionConflict(true)
    } finally {
      setBusy(false)
    }
  }

  function handleAddTag() {
    const clean = newTagInput.trim()
    if (!clean) return
    if (clean.length > MAX_TAG_LENGTH) {
      setError(`单个标签长度不能超过 ${MAX_TAG_LENGTH} 个字符。`)
      return
    }
    if (tags.length >= MAX_TAGS_PER_PROFILE) {
      setError(`单个研究档案最多添加 ${MAX_TAGS_PER_PROFILE} 个标签。`)
      return
    }
    if (tags.some((t) => t.toLowerCase() === clean.toLowerCase())) {
      setNewTagInput('')
      return
    }
    setTags((prev) => [...prev, clean])
    setNewTagInput('')
    setError('')
  }

  function handleRemoveTag(tag: string) {
    setTags((prev) => prev.filter((t) => t !== tag))
  }

  function handleAddBookmark() {
    if (bookmarks.length >= MAX_BOOKMARKS_PER_PROFILE) {
      setError(`单个研究档案最多保存 ${MAX_BOOKMARKS_PER_PROFILE} 条个人书签。`)
      return
    }
    const check = validateBookmarkDraft({ title: bmTitle, url: bmUrl, note: bmNote })
    if (!check.valid || !check.normalizedUrl) {
      setError(check.error || '书签格式不正确。')
      return
    }
    if (bookmarks.some((b) => b.url === check.normalizedUrl)) {
      setError('该网址已在当前书签列表中。')
      return
    }
    setBookmarks((prev) => [
      ...prev,
      {
        id: crypto.randomUUID(),
        title: bmTitle.trim(),
        url: check.normalizedUrl!,
        note: bmNote.trim(),
      },
    ])
    setBmTitle('')
    setBmUrl('')
    setBmNote('')
    setError('')
  }

  function handleRemoveBookmark(id: string) {
    setBookmarks((prev) => prev.filter((b) => b.id !== id))
  }

  function handleToggleStandardExposure(code: string) {
    setStandardExposures((prev) => {
      if (prev.includes(code)) {
        return prev.filter((x) => x !== code)
      }
      if (prev.length >= MAX_STANDARD_EXPOSURES) {
        setError(`单个研究档案最多选择 ${MAX_STANDARD_EXPOSURES} 项标准暴露枚举。`)
        return prev
      }
      setError('')
      return [...prev, code]
    })
  }

  async function handlePreviewSecBinding(allowNetwork: boolean) {
    if (!profile) return
    const norm = normalizeCikDraft(secCikInput)
    if (!norm) {
      setError('CIK 格式无效：请输入 1–10 位有效数字（例如 320193 或 0000320193）。')
      return
    }
    setBusy(true)
    setError('')
    setNotice('')
    setVersionConflict(false)
    try {
      const prev = await previewSecBindingApi(profile.id, {
        version: profile.version,
        cik: norm,
        entity_kind: secEntityKind,
        manual_entity_name: secManualName.trim(),
        allow_network: allowNetwork,
      })
      setSecCikInput(prev.cik)
      setSecPreview(prev)
    } catch (err) {
      const parsed = parseApiError(err)
      setError(parsed.message)
      if (parsed.status === 409) setVersionConflict(true)
    } finally {
      setBusy(false)
    }
  }

  async function handleConfirmSecBinding() {
    if (!profile || !secPreview || !secPreview.can_confirm) return
    setBusy(true)
    setError('')
    setNotice('')
    setVersionConflict(false)
    try {
      const res = await confirmSecBindingApi(profile.id, {
        version: secPreview.version,
        cik: secPreview.cik,
        entity_kind: secPreview.entity_kind,
        entity_name: secPreview.entity_name,
        preview_token: secPreview.preview_token,
        source: secPreview.source,
        tickers: secPreview.tickers,
        exchanges: secPreview.exchanges,
        entity_type: secPreview.entity_type,
        sic_description: secPreview.sic_description,
      })
      syncFromProfile(res.profile)
      await onChanged(
        `已确认 SEC 主体绑定：CIK ${secPreview.cik} · ${secPreview.entity_name}（v${res.version}）。`,
      )
      setNotice(`已确认 SEC 主体（CIK ${secPreview.cik}），可在「事件观察」中手动刷新其 SEC 申报。`)
    } catch (err) {
      const parsed = parseApiError(err)
      setError(parsed.message)
      if (parsed.status === 409) setVersionConflict(true)
    } finally {
      setBusy(false)
    }
  }

  async function handleClearSecBinding() {
    if (!profile) return
    setBusy(true)
    setError('')
    setNotice('')
    setVersionConflict(false)
    try {
      const res = await clearSecBindingApi(profile.id, { version: profile.version })
      syncFromProfile(res.profile)
      await onChanged(`已解除「${res.profile.display_name}」的 SEC CIK 绑定（v${res.version}）。`)
      setNotice('已解除 SEC 主体绑定。')
    } catch (err) {
      const parsed = parseApiError(err)
      setError(parsed.message)
      if (parsed.status === 409) setVersionConflict(true)
    } finally {
      setBusy(false)
    }
  }

  async function handleSavePreferences() {
    if (!profile) return
    setBusy(true)
    setError('')
    setNotice('')
    setVersionConflict(false)
    try {
      const resp = await updateProfilePreferencesApi(profile.id, {
        version: profile.version,
        tags,
        standard_exposures: standardExposures,
        bookmarks: bookmarks.map((b) => ({ id: b.id, title: b.title, url: b.url, note: b.note })),
      })
      syncFromProfile(resp.profile)
      await onChanged(`已更新「${resp.profile.display_name}」的标签、标准暴露与个人书签（v${resp.profile.version}）。`)
      setNotice(`研究标签、标准暴露与书签已保存（版本 v${resp.profile.version}）。`)
    } catch (err) {
      const parsed = parseApiError(err)
      setError(parsed.message)
      if (parsed.status === 409) setVersionConflict(true)
    } finally {
      setBusy(false)
    }
  }

  async function handlePreviewRebind() {
    if (!profile || !rebindTargetKey) {
      setError('请先选择要换绑到的目标生效持仓。')
      return
    }
    setBusy(true)
    setError('')
    setNotice('')
    setVersionConflict(false)
    try {
      const preview = await previewProfileRebindApi(profile.id, {
        target_asset_key: rebindTargetKey,
        version: profile.version,
        reason: rebindReason.trim() || 'rebind',
      })
      setRebindPreview(preview)
    } catch (err) {
      const parsed = parseApiError(err)
      setError(parsed.message)
      if (parsed.status === 409) setVersionConflict(true)
    } finally {
      setBusy(false)
    }
  }

  async function handleConfirmRebind() {
    if (!profile || !rebindPreview || !rebindPreview.can_confirm) return
    setBusy(true)
    setError('')
    setNotice('')
    setVersionConflict(false)
    try {
      const confirmed = await confirmProfileRebindApi(profile.id, {
        target_asset_key: rebindPreview.new_identity.asset_key,
        version: rebindPreview.version,
        preview_token: rebindPreview.preview_token,
        reason: rebindReason.trim() || 'rebind',
      })
      syncFromProfile(confirmed.profile)
      setRebindTargetKey('')
      await onChanged(
        `已完成事务换绑：「${confirmed.profile.display_name}」已绑定至 ${confirmed.to_asset_key}（旧绑定已留痕结束）。`,
      )
      setNotice(`换绑成功（v${confirmed.version}），历史绑定已留痕。`)
    } catch (err) {
      const parsed = parseApiError(err)
      setError(parsed.message)
      if (parsed.status === 409) setVersionConflict(true)
    } finally {
      setBusy(false)
    }
  }

  const nameSuggestion = profile?.pending_suggestions?.display_name
  const currentAssetKey = profile?.active_binding?.asset_key ?? asset?.key ?? ''

  return (
    <div className="modal-backdrop" onClick={() => !busy && onClose()}>
      <section
        className="modal modal-md"
        role="dialog"
        aria-modal="true"
        aria-label={profile ? `研究档案 · ${profile.display_name}` : '新建研究档案'}
        onClick={(e) => e.stopPropagation()}
      >
        <div className="modal-header">
          <div>
            <span className="eyebrow">
              RESEARCH PROFILE{profile ? ` · v${profile.version}` : ' · NEW'}
            </span>
            <h2>
              {profile
                ? `${profile.display_name}${profile.raw_symbol ? ` (${profile.raw_symbol})` : ''}`
                : `新建研究档案 · ${asset?.symbol ?? ''}`}
            </h2>
          </div>
          <button
            type="button"
            className="close"
            aria-label="关闭研究档案弹窗"
            disabled={busy}
            onClick={onClose}
          >
            ×
          </button>
        </div>

        <div className="modal-body">
          {profile && (
            <div className="choice-segmented profile-drawer-tabs" role="tablist" aria-label="研究档案功能切换">
              <button
                type="button"
                role="tab"
                aria-selected={activeTab === 'profile'}
                className={activeTab === 'profile' ? 'choice-active' : ''}
                onClick={() => {
                  setActiveTab('profile')
                  setError('')
                }}
              >
                档案与名称
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={activeTab === 'preferences'}
                className={activeTab === 'preferences' ? 'choice-active' : ''}
                onClick={() => {
                  setActiveTab('preferences')
                  setError('')
                }}
              >
                标签 ({tags.length}) 与书签 ({bookmarks.length})
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={activeTab === 'rebind'}
                className={activeTab === 'rebind' ? 'choice-active' : ''}
                onClick={() => {
                  setActiveTab('rebind')
                  setError('')
                }}
              >
                换绑资产键
              </button>
            </div>
          )}

          {error && (
            <div className="error modal-error" role="alert">
              <strong>{error}</strong>
              {versionConflict && profile && (
                <div style={{ marginTop: 8 }}>
                  <button
                    type="button"
                    className="secondary compact-btn"
                    disabled={loadingDetail || busy}
                    onClick={() => void reloadLatestProfile(profile.id)}
                  >
                    {loadingDetail ? '加载中…' : '重新加载最新版本'}
                  </button>
                </div>
              )}
            </div>
          )}

          {notice && (
            <div className="preview-result" role="status">
              <b>{notice}</b>
            </div>
          )}

          {activeTab === 'profile' && (
            <form className="settings-form" onSubmit={(e) => void handleCreateOrUpdateProfile(e)}>
              <div className="profile-meta-summary">
                <span>
                  当前绑定键：<code className="mono">{currentAssetKey || '未绑定'}</code>
                </span>
                {profile && (
                  <span
                    className={`pill ${
                      profile.binding_status === 'matched'
                        ? 'green'
                        : profile.binding_status === 'unmatched'
                          ? 'warn'
                          : ''
                    }`}
                  >
                    {profile.binding_status_label}
                  </span>
                )}
                {profile?.manual_locks?.display_name && <span className="pill green">手动名称优先</span>}
              </div>

              {nameSuggestion && (
                <div className="conflict-banner compact-conflict">
                  <div>
                    <strong>检测到外部名称建议（未覆盖您的手动名称）</strong>
                    <p>
                      外部来源（{nameSuggestion.source}）建议名称为「{nameSuggestion.suggested_name}」。
                    </p>
                    <div className="action-group" style={{ marginTop: 8 }}>
                      <button
                        type="button"
                        className="secondary compact-btn"
                        disabled={busy}
                        onClick={() => void handleSuggestionAction('accept')}
                      >
                        采纳建议名称
                      </button>
                      <button
                        type="button"
                        className="text-button"
                        disabled={busy}
                        onClick={() => void handleSuggestionAction('dismiss')}
                      >
                        忽略并保持手动值
                      </button>
                    </div>
                  </div>
                </div>
              )}

              <label>
                正式名称 *（修改名称只影响四个页面展示，不改变聚合或行情口径）
                <input
                  type="text"
                  maxLength={160}
                  required
                  placeholder="例如：Amazon.com, Inc. / 华夏成长混合"
                  value={displayName}
                  onChange={(e) => setDisplayName(e.target.value)}
                />
              </label>

              <label>
                交易所 / 发行说明（可选）
                <input
                  type="text"
                  maxLength={60}
                  placeholder="例如：NASDAQ / 深交所 / 境内公募基金"
                  value={exchange}
                  onChange={(e) => setExchange(e.target.value)}
                />
              </label>

              <div className="info-note" style={{ marginBottom: 0 }}>
                <p style={{ margin: 0 }}>
                  如需更改资产类型（股票 / ETF / 基金 / 加密）、交易市场或行情映射，请跳回「我的组合」原编辑流程，预览合并影响后再确认；研究档案不参与持仓去重、排除与估值。
                </p>
                {onOpenPositions && currentAssetKey && (
                  <div style={{ marginTop: 8 }}>
                    <button
                      type="button"
                      className="text-button"
                      onClick={() => {
                        onClose()
                        onOpenPositions(currentAssetKey)
                      }}
                    >
                      前往「我的组合」编辑品种与市场 →
                    </button>
                  </div>
                )}
              </div>

              <div className="action-group" style={{ justifyContent: 'flex-end' }}>
                <button type="submit" className="primary" disabled={busy}>
                  {busy ? '保存中…' : profile ? '保存档案名称' : '创建并绑定研究档案'}
                </button>
              </div>
            </form>
          )}

          {activeTab === 'profile' && profile && (
            <div className="profile-subblock sec-binding-section" aria-label="SEC EDGAR 主体绑定">
              <div className="news-detail-col-head">
                <strong>SEC EDGAR 主体绑定（CIK 规范化与人工确认）</strong>
                <a
                  className="text-button"
                  href="https://www.sec.gov/edgar/search/"
                  target="_blank"
                  rel="noopener noreferrer"
                >
                  官方 EDGAR 检索 ↗
                </a>
              </div>
              <div className="action-group" style={{ flexWrap: 'wrap' }}>
                {profile.sec_binding?.confirmed ? (
                  <span className="pill green">
                    已确认 CIK {profile.sec_binding.cik} · {profile.sec_binding.entity_kind_label}
                  </span>
                ) : profile.sec_binding?.cik ? (
                  <span className="pill warn">
                    待确认 CIK {profile.sec_binding.cik}（请先预览并确认）
                  </span>
                ) : (
                  <span className="pill">未绑定 SEC 主体（不按代码自动猜测）</span>
                )}
                {profile.sec_binding?.entity_name && (
                  <small className="muted">主体：{profile.sec_binding.entity_name}</small>
                )}
              </div>

              <div className="sec-binding-grid">
                <label>
                  SEC CIK（自动补齐 10 位）
                  <input
                    type="text"
                    maxLength={24}
                    placeholder="如 320193 或 0000320193"
                    value={secCikInput}
                    onChange={(e) => {
                      setSecCikInput(e.target.value)
                      setSecPreview(null)
                    }}
                  />
                  {secCikInput.trim() && (
                    <small className="muted mono">
                      {normalizeCikDraft(secCikInput)
                        ? `规范 10 位 CIK：${normalizeCikDraft(secCikInput)}`
                        : '请输入 1–10 位有效数字'}
                    </small>
                  )}
                </label>

                <label>
                  SEC 主体类别
                  <select
                    value={secEntityKind}
                    onChange={(e) => {
                      setSecEntityKind(e.target.value as SecEntityKind)
                      setSecPreview(null)
                    }}
                  >
                    {SEC_ENTITY_KIND_OPTIONS.map((opt) => (
                      <option key={opt.value} value={opt.value}>
                        {opt.label}
                      </option>
                    ))}
                  </select>
                </label>

                <label>
                  人工核验主体名称（离线确认或无在线映射时填写）
                  <input
                    type="text"
                    maxLength={160}
                    placeholder="例如：Apple Inc. / SPDR S&P 500 ETF Trust"
                    value={secManualName}
                    onChange={(e) => {
                      setSecManualName(e.target.value)
                      setSecPreview(null)
                    }}
                  />
                </label>
              </div>

              <div className="action-group" style={{ flexWrap: 'wrap' }}>
                <button
                  type="button"
                  className="secondary compact-btn"
                  disabled={busy || !normalizeCikDraft(secCikInput)}
                  onClick={() => void handlePreviewSecBinding(false)}
                >
                  离线校验并预览
                </button>
                <button
                  type="button"
                  className="secondary compact-btn"
                  disabled={busy || !normalizeCikDraft(secCikInput)}
                  onClick={() => void handlePreviewSecBinding(true)}
                >
                  联网预览 SEC 主体
                </button>
                {profile.sec_binding?.cik && (
                  <button
                    type="button"
                    className="danger-action-btn"
                    disabled={busy}
                    onClick={() => void handleClearSecBinding()}
                  >
                    解除 SEC 绑定
                  </button>
                )}
              </div>

              {secPreview && (
                <div className="sec-preview-card" role="region" aria-label="SEC 主体绑定预览">
                  <div className="action-group" style={{ flexWrap: 'wrap', justifyContent: 'space-between' }}>
                    <strong>
                      预览主体：{secPreview.entity_name}（CIK {secPreview.cik}）
                    </strong>
                    <span className="pill">{secPreview.entity_kind_label}</span>
                  </div>
                  <small className="muted">
                    来源：{secPreview.source === 'sec_edgar' ? 'SEC EDGAR 官方元数据' : '离线人工核验录入'}
                    {secPreview.tickers.length > 0 ? ` · 登记代码：${secPreview.tickers.join(', ')}` : ''}
                    {secPreview.exchanges.length > 0 ? ` · 交易所：${secPreview.exchanges.join(', ')}` : ''}
                  </small>
                  {secPreview.sic_description && (
                    <small className="muted">行业/分类：{secPreview.sic_description}</small>
                  )}
                  {secPreview.warnings.length > 0 && (
                    <ul className="sec-preview-warnings">
                      {secPreview.warnings.map((w, idx) => (
                        <li key={idx}>⚠ {w}</li>
                      ))}
                    </ul>
                  )}
                  <div className="action-group" style={{ flexWrap: 'wrap', marginTop: 8 }}>
                    {secPreview.can_confirm && (
                      <button
                        type="button"
                        className="primary compact-btn"
                        disabled={busy}
                        onClick={() => void handleConfirmSecBinding()}
                      >
                        {busy ? '确认中…' : '确认绑定此 SEC 主体'}
                      </button>
                    )}
                    <a
                      className="text-button"
                      href={secPreview.manual_edgar_url}
                      target="_blank"
                      rel="noopener noreferrer"
                    >
                      在 SEC EDGAR 核验此 CIK ↗
                    </a>
                  </div>
                </div>
              )}
            </div>
          )}

          {activeTab === 'preferences' && profile && (
            <div className="profile-pref-section">
              <div className="profile-subblock">
                <div className="news-detail-col-head">
                  <strong>研究标签（{tags.length} / {MAX_TAGS_PER_PROFILE}）</strong>
                  <small className="muted">标签作用于研究档案，用于消息观察筛选</small>
                </div>
                <div className="tag-editor-row">
                  <input
                    type="text"
                    maxLength={MAX_TAG_LENGTH}
                    placeholder="输入标签，如 核心持仓 / 财报观察 / 红利"
                    value={newTagInput}
                    onChange={(e) => setNewTagInput(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter') {
                        e.preventDefault()
                        handleAddTag()
                      }
                    }}
                  />
                  <button
                    type="button"
                    className="secondary compact-btn"
                    disabled={busy || !newTagInput.trim()}
                    onClick={handleAddTag}
                  >
                    ＋ 添加标签
                  </button>
                </div>
                {tags.length > 0 ? (
                  <div className="tag-chip-list">
                    {tags.map((tag) => (
                      <span className="pill green tag-chip-removable" key={tag}>
                        {tag}
                        <button
                          type="button"
                          aria-label={`移除标签 ${tag}`}
                          onClick={() => handleRemoveTag(tag)}
                        >
                          ×
                        </button>
                      </span>
                    ))}
                  </div>
                ) : (
                  <p className="muted" style={{ margin: 0 }}>
                    尚未添加自由研究标签。
                  </p>
                )}
              </div>

              <div className="profile-subblock" aria-label="可计算标准暴露枚举">
                <div className="news-detail-col-head">
                  <strong>
                    标准暴露枚举（{standardExposures.length} / {MAX_STANDARD_EXPOSURES}）
                  </strong>
                  <small className="muted">与自由标签严格分离，仅使用预定义枚举供后续宏观/暴露统计</small>
                </div>
                <div className="exposure-chip-grid">
                  {STANDARD_EXPOSURE_OPTIONS.map((opt) => {
                    const selected = standardExposures.includes(opt.code)
                    return (
                      <button
                        key={opt.code}
                        type="button"
                        className={`preset-btn ${selected ? 'active' : ''}`}
                        aria-pressed={selected}
                        disabled={busy}
                        onClick={() => handleToggleStandardExposure(opt.code)}
                      >
                        {selected ? `${opt.label} ✓` : opt.label}
                      </button>
                    )
                  })}
                </div>
              </div>

              <div className="profile-subblock">
                <div className="news-detail-col-head">
                  <strong>个人 HTTPS 书签（{bookmarks.length} / {MAX_BOOKMARKS_PER_PROFILE}）</strong>
                  <small className="muted">仅供浏览器人工点开，服务端绝不抓取</small>
                </div>
                <div className="bookmark-add-grid">
                  <input
                    type="text"
                    maxLength={80}
                    placeholder="书签名称，如 公司 IR 公告页"
                    value={bmTitle}
                    onChange={(e) => setBmTitle(e.target.value)}
                  />
                  <input
                    type="url"
                    maxLength={450}
                    placeholder="公开 https:// 网址（不含 ? # 或内网/IP）"
                    value={bmUrl}
                    onChange={(e) => setBmUrl(e.target.value)}
                  />
                  <input
                    type="text"
                    maxLength={160}
                    placeholder="说明（可选）"
                    value={bmNote}
                    onChange={(e) => setBmNote(e.target.value)}
                  />
                  <button
                    type="button"
                    className="secondary compact-btn"
                    disabled={busy || !bmTitle.trim() || !bmUrl.trim()}
                    onClick={handleAddBookmark}
                  >
                    ＋ 添加书签
                  </button>
                </div>

                {bookmarks.length > 0 ? (
                  <div className="bookmark-manage-list">
                    {bookmarks.map((bm) => (
                      <div className="bookmark-manage-item" key={bm.id}>
                        <div className="bookmark-manage-info">
                          <strong>{bm.title}</strong>
                          <small className="mono">{bm.url}</small>
                          {bm.note && <small>{bm.note}</small>}
                        </div>
                        <button
                          type="button"
                          className="danger-action-btn"
                          onClick={() => handleRemoveBookmark(bm.id)}
                        >
                          移除
                        </button>
                      </div>
                    ))}
                  </div>
                ) : (
                  <p className="muted" style={{ margin: 0 }}>
                    尚未保存个人 HTTPS 书签。添加后会与系统公开入口并列展示（重复网址自动合并并保留归属）。
                  </p>
                )}
              </div>

              <div className="action-group" style={{ justifyContent: 'flex-end' }}>
                <button
                  type="button"
                  className="primary"
                  disabled={busy}
                  onClick={() => void handleSavePreferences()}
                >
                  {busy ? '保存中…' : `保存标签与书签（v${profile.version}）`}
                </button>
              </div>
            </div>
          )}

          {activeTab === 'rebind' && profile && (
            <div className="profile-rebind-section">
              <div className="info-note" style={{ marginBottom: 0 }}>
                当持仓从待分类转为正式标识、代码复用或合并拆分导致原资产键变化时，请先预览换绑影响范围，确认后再执行事务换绑。
              </div>

              <div className="settings-form">
                <label>
                  目标生效持仓资产键
                  <select
                    value={rebindTargetKey}
                    onChange={(e) => {
                      setRebindTargetKey(e.target.value)
                      setRebindPreview(null)
                      setError('')
                    }}
                  >
                    <option value="">请选择当前生效持仓…</option>
                    {liveAssets.map((a) => (
                      <option key={a.key} value={a.key}>
                        {a.symbol} · {ASSET_TYPE_LABELS[a.asset_type] ?? a.asset_type}
                        {a.market ? ` · ${a.market}` : ''} ({a.currency}) [{a.key}]
                      </option>
                    ))}
                  </select>
                </label>
                <label>
                  换绑原因（留痕记录）
                  <input
                    type="text"
                    maxLength={200}
                    value={rebindReason}
                    onChange={(e) => {
                      setRebindReason(e.target.value)
                      setRebindPreview(null)
                    }}
                  />
                </label>
                <div className="action-group">
                  <button
                    type="button"
                    className="secondary"
                    disabled={busy || !rebindTargetKey}
                    onClick={() => void handlePreviewRebind()}
                  >
                    {busy && !rebindPreview ? '预览中…' : '预览换绑影响'}
                  </button>
                  {rebindPreview && rebindPreview.can_confirm && (
                    <button
                      type="button"
                      className="primary"
                      disabled={busy}
                      onClick={() => void handleConfirmRebind()}
                    >
                      {busy ? '换绑中…' : '确认事务换绑'}
                    </button>
                  )}
                </div>
              </div>

              {rebindPreview && (
                <div className={`rebind-preview-card ${rebindPreview.conflict ? 'has-conflict' : ''}`}>
                  <strong>换绑预览确认</strong>
                  <div className="rebind-diff-grid">
                    <div>
                      <small>原身份与绑定</small>
                      <b>{rebindPreview.old_identity.display_name}</b>
                      <small>
                        {rebindPreview.old_identity.active_bindings.length > 0
                          ? rebindPreview.old_identity.active_bindings
                              .map(
                                (b) =>
                                  `${b.asset_key}（${b.still_in_holdings ? '仍在持仓' : '当前无匹配'}）`,
                              )
                              .join('；')
                          : '当前无有效绑定'}
                      </small>
                    </div>
                    <div>
                      <small>新目标持仓</small>
                      <b>
                        {rebindPreview.new_identity.symbol}（
                        {ASSET_TYPE_LABELS[rebindPreview.new_identity.asset_type] ??
                          rebindPreview.new_identity.asset_type}
                        {rebindPreview.new_identity.market ? ` · ${rebindPreview.new_identity.market}` : ''}）
                      </b>
                      <small className="mono">{rebindPreview.new_identity.asset_key}</small>
                    </div>
                  </div>
                  <div className="rebind-impact-line">
                    <span>随档案迁移标签：{rebindPreview.impact.affected_tags_count} 个</span>
                    <span>书签：{rebindPreview.impact.affected_bookmarks_count} 条</span>
                    <span>订阅：{rebindPreview.impact.affected_subscriptions_count} 项</span>
                    <span>事件：{rebindPreview.impact.affected_events_count} 条</span>
                  </div>
                  {rebindPreview.conflict && (
                    <p className="conflict-tag" style={{ margin: '8px 0 0' }}>
                      ⚠ {rebindPreview.conflict.message}
                    </p>
                  )}
                  <small className="muted" style={{ display: 'block', marginTop: 8 }}>
                    {rebindPreview.invariants_notice}
                  </small>
                </div>
              )}

              {profile.binding_history && profile.binding_history.length > 0 && (
                <div className="profile-subblock">
                  <strong>绑定留痕历史（{profile.binding_history.length} 条）</strong>
                  <div className="binding-history-list">
                    {profile.binding_history.map((b) => (
                      <div className="binding-history-row" key={b.id}>
                        <div>
                          <span className={`pill ${b.is_active ? 'green' : ''}`}>
                            {b.is_active ? '当前有效' : '历史已结束'}
                          </span>
                          <code className="mono">{b.asset_key}</code>
                        </div>
                        <small>
                          原始代码：{b.raw_symbol || '—'} · 生效：{formatDateTime(b.effective_from)}
                          {b.effective_to ? ` · 结束：${formatDateTime(b.effective_to)}` : ''}
                          {b.reason ? ` · ${b.reason}` : ''}
                        </small>
                      </div>
                    ))}
                  </div>
                </div>
              )}
            </div>
          )}
        </div>

        <div className="modal-footer">
          <span className="muted">
            {profile ? `档案编号 ${profile.id.slice(0, 8)} · 当前版本 v${profile.version}` : '保存后按当前归属独立持久化'}
          </span>
          <div>
            <button type="button" className="secondary" disabled={busy} onClick={onClose}>
              关闭
            </button>
          </div>
        </div>
      </section>
    </div>
  )
}
