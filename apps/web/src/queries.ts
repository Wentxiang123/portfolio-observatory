import { QueryClient } from '@tanstack/react-query'

export const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: 10_000,
      gcTime: 5 * 60_000,
      refetchOnWindowFocus: false,
      retry: 1,
    },
  },
})

export function ownerScope(ownerId: string | null | undefined): string {
  return (ownerId || 'local').trim() || 'local'
}

export const qk = {
  dashboard: (owner: string) => ['owner', ownerScope(owner), 'dashboard'] as const,
  accounts: (owner: string) => ['owner', ownerScope(owner), 'accounts'] as const,
  batches: (owner: string) => ['owner', ownerScope(owner), 'batches'] as const,
  audit: (owner: string) => ['owner', ownerScope(owner), 'audit'] as const,
  profiles: (owner: string) => ['owner', ownerScope(owner), 'profiles'] as const,
  trades: (owner: string, params: Record<string, unknown>) =>
    ['owner', ownerScope(owner), 'trades', params] as const,
  systemStatus: (owner: string) => ['owner', ownerScope(owner), 'system-status'] as const,
  autoPrep: (owner: string) => ['owner', ownerScope(owner), 'auto-prep'] as const,
  analyticsScopes: (owner: string) => ['owner', ownerScope(owner), 'analytics-scopes'] as const,
  analyticsMonth: (
    owner: string,
    granularity: string,
    dateFrom: string,
    dateTo: string,
    currency: string,
    displayCurrency: string,
    benchmark: string,
    refreshNonce: number,
  ) =>
    [
      'owner',
      ownerScope(owner),
      'analytics-period',
      granularity,
      dateFrom,
      dateTo,
      currency,
      displayCurrency,
      benchmark,
      refreshNonce,
    ] as const,
  analyticsEvidence: (
    owner: string,
    snapshotId: string,
    metric: string,
    targetDate: string | null,
    page: number,
  ) =>
    ['owner', ownerScope(owner), 'analytics-evidence', snapshotId, metric, targetDate ?? '', page] as const,
  analyticsBehavior: (owner: string, snapshotId: string) =>
    ['owner', ownerScope(owner), 'analytics-behavior', snapshotId] as const,
  analyticsLookthrough: (owner: string, currency: string, asOf: string) =>
    ['owner', ownerScope(owner), 'analytics-lookthrough', currency, asOf] as const,
  analyticsVolatility: (owner: string, currency: string) =>
    ['owner', ownerScope(owner), 'analytics-volatility', currency] as const,
  analyticsDataHealth: (
    owner: string,
    currency: string,
    dateFrom: string,
    dateTo: string,
    refreshNonce: number,
  ) =>
    ['owner', ownerScope(owner), 'analytics-data-health', currency, dateFrom, dateTo, refreshNonce] as const,
  analyticsHoldingEstimate: (
    owner: string,
    currency: string,
    dateFrom: string,
    dateTo: string,
    refreshNonce: number,
  ) =>
    ['owner', ownerScope(owner), 'analytics-holding-estimate', currency, dateFrom, dateTo, refreshNonce] as const,
  monthlyHighlights: (
    owner: string,
    dateFrom: string,
    dateTo: string,
    currency: string,
    focusGroupId: string | null,
    focusBatchId: string | null,
    snapshotId: string,
    refreshNonce: number,
  ) =>
    [
      'owner',
      ownerScope(owner),
      'monthly-highlights',
      dateFrom,
      dateTo,
      currency,
      focusGroupId ?? '',
      focusBatchId ?? '',
      snapshotId,
      refreshNonce,
    ] as const,
  researchJob: (owner: string, jobId: string) =>
    ['owner', ownerScope(owner), 'research-job', jobId] as const,
}

export async function invalidatePortfolioQueries(owner?: string): Promise<void> {
  if (owner) {
    await queryClient.invalidateQueries({ queryKey: ['owner', ownerScope(owner)] })
  } else {
    await queryClient.invalidateQueries({ queryKey: ['owner'] })
  }
}
