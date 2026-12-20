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
}

export async function invalidatePortfolioQueries(owner?: string): Promise<void> {
  if (owner) {
    await queryClient.invalidateQueries({ queryKey: ['owner', ownerScope(owner)] })
  } else {
    await queryClient.invalidateQueries({ queryKey: ['owner'] })
  }
}
