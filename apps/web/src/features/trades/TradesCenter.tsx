import { lazy, Suspense } from 'react'
import { useQuery } from '@tanstack/react-query'
import type { TradesTab } from '../../app/router'
import type { Batch } from '../app/constants'
import { invalidatePortfolioQueries, qk } from '../../queries'
import { api } from '../../api'
import type { HoldingView } from '../../holdings'
import type { ImportUploadOptions, ImportUploadResult } from '../imports/ImportCenter'

const TradesPage = lazy(() => import('../../TradesPage').then((m) => ({ default: m.TradesPage })))
const ImportCenter = lazy(() =>
  import('../imports/ImportCenter').then((m) => ({ default: m.ImportCenter })),
)
const IngestionWorkbench = lazy(() =>
  import('../ingestion/IngestionWorkbench').then((m) => ({ default: m.IngestionWorkbench })),
)
const DcaPlanDrawer = lazy(() =>
  import('../../DcaPlanDrawer').then((m) => ({ default: m.DcaPlanDrawer })),
)

type TradesCenterProps = {
  ownerKey: string
  activeTab: TradesTab
  initialStatus?: string
  focusBatchId?: string | null
  focusSourceId?: string | null
  pendingBatches: number
  batches: Batch[]
  busy: boolean
  error: string
  importPlatform: string
  importCurrency: string
  onSelectTab: (tab: TradesTab, params?: { status?: string; batch_id?: string; source_id?: string }) => void
  onChangePlatform: (platform: string) => void
  onChangeCurrency: (currency: string) => void
  onUpload: (file?: File, opts?: ImportUploadOptions) => Promise<ImportUploadResult | null>
  onOpenQuickImport: () => void
  onReload: () => Promise<void>
  onNotice: (msg: string) => void
  onError: (msg: string) => void
  onOpenPositions: (symbol?: string) => void
  onOpenReviewMonth?: (params: { month?: string; currency?: string; focusGroupId?: string; focusBatchId?: string }) => void
  onNavigateOverview: () => void
  act: (fn: () => Promise<void>) => Promise<void>
  onRetractResetAudit: () => void
}

export function TradesCenter({
  ownerKey,
  activeTab,
  initialStatus,
  focusBatchId,
  focusSourceId,
  pendingBatches,
  batches,
  busy,
  error,
  importPlatform,
  importCurrency,
  onSelectTab,
  onChangePlatform,
  onChangeCurrency,
  onUpload,
  onOpenQuickImport,
  onReload,
  onNotice,
  onError,
  onOpenPositions,
  onOpenReviewMonth,
  onNavigateOverview,
  act,
  onRetractResetAudit,
}: TradesCenterProps) {
  // Fetch holdings assets strictly on demand when user enters the DCA tab!
  const dcaDashQuery = useQuery({
    queryKey: qk.dashboard(ownerKey),
    queryFn: () => api<{ holding_view?: HoldingView }>('/dashboard/all'),
    enabled: activeTab === 'dca',
    staleTime: 15_000,
  })
  const dcaAssets = dcaDashQuery.data?.holding_view?.assets ?? []

  return (
    <div className="trades-center">
      <div className="analytics-subtabs trades-subtabs" role="tablist" aria-label="交易管理分区">
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === 'records'}
          className={activeTab === 'records' ? 'active' : ''}
          onClick={() => onSelectTab('records')}
        >
          <b>交易记录</b>
          <small>账本、操作、仅明细与定投去重视图</small>
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === 'imports'}
          className={activeTab === 'imports' ? 'active' : ''}
          onClick={() => onSelectTab('imports')}
        >
          <b>
            导入批次
            {pendingBatches > 0 ? <em className="tab-badge">{pendingBatches}</em> : null}
          </b>
          <small>账单上传、预览核对、撤销与凭证追溯</small>
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === 'dca'}
          className={activeTab === 'dca' ? 'active' : ''}
          onClick={() => onSelectTab('dca')}
        >
          <b>定投</b>
          <small>计划管理、待确认队列与全局在途交收</small>
        </button>
      </div>

      <Suspense fallback={<div className="loading">正在加载交易模块…</div>}>
        {activeTab === 'records' && (
          <TradesPage
            key={`${initialStatus || 'all'}:${focusBatchId || ''}`}
            ownerKey={ownerKey}
            initialStatus={initialStatus}
            initialBatchId={focusBatchId || undefined}
            onClearBatchFilter={() =>
              onSelectTab('records', { status: initialStatus && initialStatus !== 'all' ? initialStatus : undefined })
            }
            onSyncStatusFilter={(nextStatus) =>
              onSelectTab('records', {
                status: nextStatus !== 'all' ? nextStatus : undefined,
                batch_id: focusBatchId || undefined,
              })
            }
            onOpenBatch={(bid) => onSelectTab('imports', { batch_id: bid })}
            onOpenImport={() => onSelectTab('imports')}
            onOpenPositions={onOpenPositions}
            onMutated={() => {
              void invalidatePortfolioQueries(ownerKey)
            }}
          />
        )}

        {activeTab === 'imports' && (
          <>
            <IngestionWorkbench
              ownerKey={ownerKey}
              focusSourceId={focusSourceId}
              onFocusSource={(sid) => onSelectTab('imports', { source_id: sid })}
              onClearFocusSource={() => onSelectTab('imports')}
              onInspectBatchTrades={(bid) => onSelectTab('records', { batch_id: bid })}
              onOpenPositions={() => onOpenPositions()}
              onOpenReviewMonth={(params) => onOpenReviewMonth?.(params)}
              onNotice={onNotice}
              onError={onError}
              onChanged={onReload}
            />
            <ImportCenter
              batches={batches}
              busy={busy}
              error={error}
              importPlatform={importPlatform}
              importCurrency={importCurrency}
              focusBatchId={focusBatchId}
              onClearFocusBatch={() => onSelectTab('imports')}
              onInspectBatchTrades={(bid) => onSelectTab('records', { batch_id: bid })}
              onOpenReviewBatch={(params) => onOpenReviewMonth?.(params)}
              onChangePlatform={onChangePlatform}
              onChangeCurrency={onChangeCurrency}
              onUpload={onUpload}
              onOpenQuickImport={onOpenQuickImport}
              onReload={onReload}
              onNotice={onNotice}
              onNavigateTrades={() => onSelectTab('records')}
              onNavigateOverview={onNavigateOverview}
              act={act}
              onRetractResetAudit={onRetractResetAudit}
            />
          </>
        )}

        {activeTab === 'dca' && (
          <DcaPlanDrawer
            assets={dcaAssets}
            initialTab="pending"
            inline
            onClose={() => onSelectTab('records')}
            onChanged={async () => {
              await invalidatePortfolioQueries(ownerKey)
              await onReload()
            }}
            onNotice={onNotice}
            onError={onError}
          />
        )}
      </Suspense>
    </div>
  )
}
