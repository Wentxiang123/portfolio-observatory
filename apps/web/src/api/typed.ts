import { api } from '../api'
import type { paths } from './generated/schema'

export type ApiPaths = paths

type JsonContent<T> = T extends { content: { 'application/json': infer R } } ? R : Record<string, unknown>

type GetPaths = {
  [K in keyof paths]: paths[K] extends { get: unknown } ? K : never
}[keyof paths]

type PostPaths = {
  [K in keyof paths]: paths[K] extends { post: unknown } ? K : never
}[keyof paths]

export function toRelativeApiPath(fullPath: string): string {
  return fullPath.startsWith('/api/') ? fullPath.slice(4) : fullPath
}

/**
 * Type-checked GET helper bound to the generated OpenAPI schema (`schema.d.ts`).
 * Callers pass full `/api/...` paths; `/api` prefix is normalized for `api()`.
 */
export function apiGet<P extends GetPaths, T = JsonContent<paths[P]['get'] extends { responses: { 200: infer R } } ? R : never>>(
  path: P,
  options?: { query?: string; signal?: AbortSignal },
): Promise<T> {
  const rel = toRelativeApiPath(String(path))
  const finalPath = options?.query ? `${rel}?${options.query}` : rel
  return api<T>(finalPath, undefined, 'GET', { signal: options?.signal })
}

/**
 * Type-checked POST helper bound to the generated OpenAPI schema (`schema.d.ts`).
 */
export function apiPost<P extends PostPaths, T = JsonContent<paths[P]['post'] extends { responses: { 200: infer R } } ? R : never>>(
  path: P,
  body?: unknown,
  options?: { signal?: AbortSignal },
): Promise<T> {
  return api<T>(toRelativeApiPath(String(path)), body ?? {}, 'POST', { signal: options?.signal })
}
