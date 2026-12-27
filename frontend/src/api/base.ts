import axios, { AxiosError, AxiosHeaders, type AxiosInstance } from 'axios'

export interface ApiErrorBody {
  code?: string
  message?: string
  detail?: unknown
}

export class ApiError extends Error {
  status: number
  code: string
  detail: unknown
  unknown: boolean
  retryable: boolean

  constructor(status: number, code: string, message: string, detail: unknown = null) {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.code = code
    this.detail = detail
    this.unknown = status === 0 || status === 504 || code.includes('UNKNOWN')
    this.retryable = status === 429 || status >= 500 || status === 0
  }
}

const STATUS_MESSAGES: Record<number, string> = {
  0: '网络异常或请求超时，结果可能未知',
  400: '请求格式错误',
  401: '登录状态已失效，请重新登录',
  403: '无权限执行该操作',
  404: '目标对象不存在或不可见',
  409: '版本或状态冲突，请刷新最新数据后人工确认',
  422: '请求参数校验失败',
  429: '操作过于频繁，请稍后重试',
  500: '服务端内部错误',
  503: '依赖服务暂不可用，请稍后重试',
  504: '服务端处理超时，结果未知，请查询状态，切勿重复提交',
}

export interface RequestOptions {
  params?: Record<string, unknown>
  headers?: Record<string, string>
  idempotencyKey?: string
  ifMatch?: string | number
  signal?: AbortSignal
  skipAuthRedirect?: boolean
}

export function newIdempotencyKey(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID()
  }
  const bytes = new Uint8Array(16)
  crypto.getRandomValues(bytes)
  bytes[6] = (bytes[6] & 0x0f) | 0x40
  bytes[8] = (bytes[8] & 0x3f) | 0x80
  const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('')
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`
}

export function normalizeAxiosError(error: unknown): ApiError {
  if (error instanceof ApiError) return error
  const axiosError = error as AxiosError<ApiErrorBody>
  const status = axiosError?.response?.status ?? 0
  const body = axiosError?.response?.data
  const code =
    (body && typeof body === 'object' && typeof body.code === 'string' && body.code) ||
    (status === 0 ? 'NETWORK_ERROR' : `HTTP_${status}`)
  const message =
    (body && typeof body === 'object' && typeof body.message === 'string' && body.message) ||
    STATUS_MESSAGES[status] ||
    '请求失败，请稍后重试'
  const detail = body && typeof body === 'object' ? body.detail ?? null : null
  return new ApiError(status, code, message, detail)
}

export function buildRequestConfig(options?: RequestOptions) {
  const headers: Record<string, string> = { ...(options?.headers ?? {}) }
  if (options?.ifMatch !== undefined && options.ifMatch !== null && options.ifMatch !== '') {
    headers['If-Match'] = String(options.ifMatch)
  }
  if (options?.idempotencyKey) headers['Idempotency-Key'] = options.idempotencyKey
  return {
    params: options?.params,
    headers,
    signal: options?.signal,
    ...(options?.skipAuthRedirect ? { skipAuthRedirect: true } : {}),
  }
}

export function attachInstanceInterceptors(
  instance: AxiosInstance,
  options: {
    getAccessToken?: () => string | null
    onUnauthorized?: (url: string, error?: ApiError, config?: unknown) => void
  },
): void {
  instance.interceptors.request.use((config) => {
    const headers = config.headers as AxiosHeaders
    const token = options.getAccessToken?.()
    if (token && !headers.has('Authorization')) headers.set('Authorization', `Bearer ${token}`)
    const rawAuth = headers.get('Authorization')
    const authText = typeof rawAuth === 'string' ? rawAuth : ''
    const sentAuthToken = authText.replace(/^Bearer\s+/i, '').trim() || null
    const tokenConfig = config as typeof config & { _sentAuthToken?: string | null }
    tokenConfig._sentAuthToken = sentAuthToken
    const method = (config.method ?? 'get').toLowerCase()
    if (['post', 'put', 'patch'].includes(method) && !headers.has('Idempotency-Key')) {
      headers.set('Idempotency-Key', newIdempotencyKey())
    }
    return config
  })
  instance.interceptors.response.use(
    (response) => response,
    (error: unknown) => {
      const normalized = normalizeAxiosError(error)
      if (normalized.status === 401 && options.onUnauthorized) {
        const axiosError = error as AxiosError
        const url = String(axiosError?.config?.url ?? '')
        options.onUnauthorized(url, normalized, axiosError?.config)
      }
      return Promise.reject(normalized)
    },
  )
}

export function createIsolatedInstance(): AxiosInstance {
  const instance = axios.create({
    baseURL: '',
    timeout: 20000,
    headers: { 'Content-Type': 'application/json' },
  })
  attachInstanceInterceptors(instance, {})
  return instance
}
