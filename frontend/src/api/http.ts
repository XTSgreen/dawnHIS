import axios from 'axios'
import {
  ApiError,
  attachInstanceInterceptors,
  buildRequestConfig,
  createIsolatedInstance,
  newIdempotencyKey,
  normalizeAxiosError,
  type RequestOptions,
} from './base'

export { ApiError, newIdempotencyKey, normalizeAxiosError, createIsolatedInstance } from './base'
export type { ApiErrorBody, RequestOptions } from './base'

let accessToken: string | null = null
let unauthorizedHandler: (() => void) | null = null

export function setMemoryToken(token: string | null): void {
  accessToken = token
}

export function hasMemoryToken(): boolean {
  return Boolean(accessToken)
}

export function setUnauthorizedHandler(handler: (() => void) | null): void {
  unauthorizedHandler = handler
}

export function notifyUnauthorized(): void {
  unauthorizedHandler?.()
}

export const http = axios.create({
  baseURL: '',
  timeout: 20000,
  headers: { 'Content-Type': 'application/json' },
})

const REAUTH_URL_PATTERN = /(reauth|verify-password|break-glass|break_glass|step-up|confirm-password|password-verify)/i
const REAUTH_CODE_PATTERN = /(REAUTH|INVALID_PASSWORD|STEP_UP|PASSWORD_MISMATCH|WRONG_PASSWORD|AUTH_INVALID_CREDENTIALS)/i

function shouldSkipAuthRedirect(
  url: string,
  error: unknown,
  config: unknown,
): boolean {
  const cfg = config && typeof config === 'object' ? (config as Record<string, unknown>) : null
  if (cfg?.skipAuthRedirect === true) return true
  if (REAUTH_URL_PATTERN.test(url)) return true
  const code = error instanceof ApiError
    ? error.code
    : String((error as { code?: unknown } | null)?.code ?? '')
  return REAUTH_CODE_PATTERN.test(code)
}

attachInstanceInterceptors(http, {
  getAccessToken: () => accessToken,
  onUnauthorized: (url, error, config) => {
    if (shouldSkipAuthRedirect(url, error, config)) return
    const cfg = config && typeof config === 'object' ? (config as Record<string, unknown>) : null
    const sentToken = typeof cfg?._sentAuthToken === 'string' ? cfg._sentAuthToken : null
    if (!sentToken || !accessToken || sentToken !== accessToken) return
    setMemoryToken(null)
    if (!url.includes('/auth/login') && !url.includes('/auth/refresh')) notifyUnauthorized()
  },
})

export async function apiGet<T>(url: string, options?: RequestOptions): Promise<T> {
  const response = await http.get<T>(url, buildRequestConfig(options))
  return response.data
}

export async function apiPost<T>(url: string, body?: unknown, options?: RequestOptions): Promise<T> {
  const response = await http.post<T>(url, body ?? {}, buildRequestConfig(options))
  return response.data
}

export async function apiPut<T>(url: string, body?: unknown, options?: RequestOptions): Promise<T> {
  const response = await http.put<T>(url, body ?? {}, buildRequestConfig(options))
  return response.data
}

export async function apiPatch<T>(url: string, body?: unknown, options?: RequestOptions): Promise<T> {
  const response = await http.patch<T>(url, body ?? {}, buildRequestConfig(options))
  return response.data
}

export { ApiError as ClinicalApiError }
