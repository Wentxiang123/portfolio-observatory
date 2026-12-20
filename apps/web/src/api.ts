export type ApiIssue = {
  row: number | null
  field: string
  message: string
}

export class ApiError extends Error {
  status: number
  issues: ApiIssue[]
  detail: unknown

  constructor(message: string, status: number, issues: ApiIssue[] = [], detail?: unknown) {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.issues = issues
    this.detail = detail
  }
}

function parseDetail(detail: unknown): { message: string; issues: ApiIssue[] } {
  if (typeof detail === 'string' && detail.trim()) {
    return { message: detail, issues: [] }
  }
  if (Array.isArray(detail)) {
    const issues: ApiIssue[] = detail.map((item) => {
      const record = item && typeof item === 'object' ? (item as Record<string, unknown>) : {}
      const rawLoc = Array.isArray(record.loc) ? record.loc : []
      const itemsIdx = rawLoc.findIndex((seg) => seg === 'items')
      let row: number | null = null
      let field = ''
      if (itemsIdx >= 0 && typeof rawLoc[itemsIdx + 1] === 'number') {
        row = (rawLoc[itemsIdx + 1] as number) + 1
        field = rawLoc
          .slice(itemsIdx + 2)
          .map(String)
          .join('.') || 'item'
      } else {
        field = rawLoc
          .filter((seg) => seg !== 'body')
          .map(String)
          .join('.') || 'request'
      }
      const message = typeof record.msg === 'string' ? record.msg : '字段格式不正确'
      return { row, field, message }
    })
    const first = issues[0]
    const message = first
      ? first.row != null
        ? `第 ${first.row} 行（${first.field}）：${first.message}${issues.length > 1 ? ` 等 ${issues.length} 处问题` : ''}`
        : `${first.field ? `${first.field}：` : ''}${first.message}${issues.length > 1 ? ` 等 ${issues.length} 处问题` : ''}`
      : '请求参数格式未通过校验，请检查输入内容。'
    return { message, issues }
  }
  if (detail && typeof detail === 'object') {
    const obj = detail as Record<string, unknown>
    const rawIssues = Array.isArray(obj.issues) ? obj.issues : []
    const issues: ApiIssue[] = rawIssues.map((item) => {
      const rec = item && typeof item === 'object' ? (item as Record<string, unknown>) : {}
      return {
        row: typeof rec.row === 'number' ? rec.row : null,
        field: typeof rec.field === 'string' ? rec.field : '',
        message: typeof rec.message === 'string' ? rec.message : '校验未通过',
      }
    })
    const topMsg = typeof obj.message === 'string' && obj.message.trim() ? obj.message : ''
    const first = issues[0]
    const fallbackMsg = first
      ? first.row != null
        ? `第 ${first.row} 行${first.field ? `（${first.field}）` : ''}：${first.message}`
        : first.message
      : '请求未通过校验，请检查输入内容。'
    return { message: topMsg || fallbackMsg, issues }
  }
  return { message: '请求未通过校验，请检查输入内容。', issues: [] }
}

function fallbackErrorMessage(status: number, rawText: string): string {
  const trimmed = rawText.trim()
  if (status === 502 || status === 503 || status === 504) {
    return `本地后端或数据库暂未就绪（HTTP ${status}），请确认本地数据库与后端服务已启动后重试。`
  }
  if (status >= 500) {
    return `本地后端服务发生异常（HTTP ${status}），请检查后端与数据库运行状态后重试。`
  }
  if (status === 403) {
    return trimmed.includes('Localhost')
      ? '当前接口仅允许本机回环地址直接访问（HTTP 403）。'
      : '请求被本机安全策略拒绝（HTTP 403）。'
  }
  if (status === 404) {
    return '请求的接口或记录不存在（HTTP 404）。'
  }
  if (status === 429) {
    return '请求过于频繁，请稍后再试。'
  }
  return '请求未通过校验，请检查输入内容。'
}

export function parseApiError(err: unknown): { message: string; issues: ApiIssue[]; status?: number } {
  if (err instanceof ApiError) {
    return { message: err.message, issues: err.issues, status: err.status }
  }
  if (err instanceof Error) {
    return { message: err.message, issues: [] }
  }
  return { message: '操作未完成，请稍后重试。', issues: [] }
}

export async function api<T>(
  path: string,
  body?: unknown,
  method?: string,
  options?: { signal?: AbortSignal },
): Promise<T> {
  const isLongRequest =
    path.includes('/quotes/verify') ||
    path.includes('/instruments/resolve') ||
    path.includes('/import') ||
    body instanceof FormData
  const timeoutMs = isLongRequest ? 60000 : 20000
  const controller = new AbortController()
  let timedOut = false
  const externalSignal = options?.signal
  const onExternalAbort = () => controller.abort()
  if (externalSignal) {
    if (externalSignal.aborted) {
      throw new DOMException('Request aborted', 'AbortError')
    }
    externalSignal.addEventListener('abort', onExternalAbort, { once: true })
  }
  const timer = setTimeout(() => {
    timedOut = true
    controller.abort()
  }, timeoutMs)
  let response: Response
  try {
    response = await fetch(`/api${path}`, {
      method: method ?? (body === undefined ? 'GET' : 'POST'),
      headers: body instanceof FormData || body === undefined ? {} : { 'Content-Type': 'application/json' },
      body: body === undefined ? undefined : body instanceof FormData ? body : JSON.stringify(body),
      signal: controller.signal,
    })
  } catch (err) {
    if (err instanceof DOMException && err.name === 'AbortError') {
      if (externalSignal?.aborted && !timedOut) {
        throw err
      }
      throw new ApiError('请求超时，请检查本地后端与数据库是否正常运行后重试。', 504)
    }
    throw new ApiError('无法连接到本地后端服务，请确认后端 API 已启动。', 503)
  } finally {
    clearTimeout(timer)
    if (externalSignal) {
      externalSignal.removeEventListener('abort', onExternalAbort)
    }
  }
  const rawText = await response.text().catch(() => '')
  let data: Record<string, unknown> = {}
  if (rawText) {
    try {
      const parsedJson = JSON.parse(rawText)
      if (parsedJson && typeof parsedJson === 'object') {
        data = parsedJson as Record<string, unknown>
      }
    } catch {
      // Non-JSON error body (e.g. plain-text 500/502/504 or 403)
    }
  }
  if (!response.ok) {
    if (data.detail !== undefined) {
      const parsed = parseDetail(data.detail)
      throw new ApiError(parsed.message, response.status, parsed.issues, data.detail)
    }
    throw new ApiError(fallbackErrorMessage(response.status, rawText), response.status)
  }
  return data as T
}
