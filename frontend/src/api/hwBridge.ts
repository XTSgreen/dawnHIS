export type HwChannel = 'harmony' | 'android' | 'loopback' | 'simulated' | 'unavailable'
export interface HwActionResult {
  action: string; channel: HwChannel; simulated: boolean; request_id?: string
  result: Record<string, unknown>; raw?: unknown
}
export interface HwBridgeStatus {
  available: boolean; channel: HwChannel; label: string; strict: boolean; actions?: string[]
}
export interface HwBridgeError extends Error { code?: string; status?: number }
interface NativeBridge { invoke?: (action: string, payload: string) => unknown }
declare global {
  interface Window {
    DawnHarmonyBridge?: NativeBridge
    DawnAndroidBridge?: NativeBridge
  }
}
const BRIDGE_VERSION = 'hw_bridge_v1'
const LOOPBACK_URL = String(import.meta.env.VITE_HW_BRIDGE_URL || 'http://127.0.0.1:18432').replace(/\/+$/, '')
const PAIRING_CODE = String(import.meta.env.VITE_HW_BRIDGE_PAIRING_CODE || 'DAWN-DEMO-PAIR')
const DEFAULT_TIMEOUT_MS = 1500
export function isStrictMode(): boolean {
  return import.meta.env.VITE_HW_BRIDGE_STRICT === 'true'
}
function hwError(code: string, message: string, status?: number): HwBridgeError {
  const err = new Error(message) as HwBridgeError
  err.code = code
  if (status !== undefined) err.status = status
  return err
}
function newRequestId(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') return crypto.randomUUID()
  return `req-${Date.now()}-${Math.random().toString(16).slice(2, 10)}`
}
async function fetchJson(
  url: string, init: RequestInit, timeoutMs = DEFAULT_TIMEOUT_MS,
): Promise<Record<string, unknown>> {
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), timeoutMs)
  try {
    const res = await fetch(url, { ...init, signal: controller.signal, cache: 'no-store' })
    const text = await res.text()
    let body: Record<string, unknown> = {}
    if (text) {
      try { body = JSON.parse(text) as Record<string, unknown> } catch { body = {} }
    }
    if (!res.ok) {
      const errorObj = body.error as Record<string, unknown> | undefined
      const code = typeof errorObj?.code === 'string' ? errorObj.code : `HW_HTTP_${res.status}`
      const msg = typeof errorObj?.message === 'string'
        ? errorObj.message
        : typeof body.message === 'string' ? body.message : `外设桥请求失败（HTTP ${res.status}）`
      throw hwError(code, msg, res.status)
    }
    return body
  } catch (err) {
    if (err instanceof Error && (err as HwBridgeError).code) throw err
    if (err instanceof Error && err.name === 'AbortError') throw hwError('HW_TIMEOUT', '本地外设桥请求超时')
    throw hwError('HW_LOOPBACK_UNREACHABLE', '本地外设桥未启动或不可达')
  } finally {
    clearTimeout(timer)
  }
}
interface ValidatedEnvelope {
  result: Record<string, unknown>
  simulated: boolean
  record: Record<string, unknown>
}
function validateEnvelope(raw: unknown, action: string, requestId?: string): ValidatedEnvelope {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
    throw hwError('HW_NATIVE_PROTOCOL_ERROR', '外设桥响应必须为 JSON 对象')
  }
  const obj = raw as Record<string, unknown>
  if (obj.ok !== true) {
    const err = obj.error && typeof obj.error === 'object'
      ? obj.error as Record<string, unknown> : undefined
    const code = typeof obj.code === 'string' ? obj.code
      : (typeof err?.code === 'string' ? err.code : 'HW_BRIDGE_REJECTED')
    const message = typeof obj.message === 'string' ? obj.message
      : (typeof err?.message === 'string' ? err.message : '外设桥返回失败信封')
    throw hwError(code, message)
  }
  if (obj.bridge_version !== BRIDGE_VERSION) {
    throw hwError('HW_NATIVE_PROTOCOL_ERROR', `外设桥响应 bridge_version 必须为 ${BRIDGE_VERSION}`)
  }
  if (obj.action !== action) {
    throw hwError('HW_NATIVE_PROTOCOL_ERROR', '外设桥响应 action 与请求不匹配')
  }
  if (requestId !== undefined && obj.request_id !== requestId) {
    throw hwError('HW_NATIVE_PROTOCOL_ERROR', '外设桥响应 request_id 与请求不匹配')
  }
  if (!obj.result || typeof obj.result !== 'object' || Array.isArray(obj.result)) {
    throw hwError('HW_NATIVE_PROTOCOL_ERROR', '外设桥响应缺少 result 对象')
  }
  if (obj.simulated !== undefined && typeof obj.simulated !== 'boolean') {
    throw hwError('HW_NATIVE_PROTOCOL_ERROR', '外设桥响应 simulated 必须为布尔值')
  }
  const result = obj.result as Record<string, unknown>
  if (result.simulated !== undefined && typeof result.simulated !== 'boolean') {
    throw hwError('HW_NATIVE_PROTOCOL_ERROR', '外设桥响应 result.simulated 必须为布尔值')
  }
  return {
    result,
    simulated: obj.simulated === true || result.simulated === true,
    record: obj,
  }
}
function assertSimulationAllowed(simulated: boolean, channel: HwChannel): void {
  if (!simulated) return
  if (isStrictMode()) {
    throw hwError(
      'HW_BRIDGE_SIMULATION_FORBIDDEN',
      '严格模式禁止模拟外设结果',
    )
  }
}
function nativeBridge(): { bridge: NativeBridge; channel: HwChannel; label: string } | null {
  if (typeof window === 'undefined') return null
  const harmony = window.DawnHarmonyBridge
  if (harmony && typeof harmony.invoke === 'function') {
    return { bridge: harmony, channel: 'harmony', label: '鸿蒙 ArkWeb 原生外设桥' }
  }
  const android = window.DawnAndroidBridge
  if (android && typeof android.invoke === 'function') {
    return { bridge: android, channel: 'android', label: 'Android Kiosk JSBridge' }
  }
  return null
}
async function invokeNative(
  native: { bridge: NativeBridge; channel: HwChannel; label: string },
  action: string, params: Record<string, unknown>, requestId: string,
): Promise<HwActionResult> {
  const payload = JSON.stringify({ bridge_version: BRIDGE_VERSION, request_id: requestId, action, params })
  let raw = native.bridge.invoke!(action, payload)
  if (raw && typeof (raw as Promise<unknown>).then === 'function') raw = await raw
  let parsed: unknown = raw
  if (typeof raw === 'string') {
    try { parsed = JSON.parse(raw) } catch { throw hwError('HW_NATIVE_PROTOCOL_ERROR', '原生外设桥返回非 JSON 响应') }
  }
  const validated = validateEnvelope(parsed, action, requestId)
  if (validated.simulated) {
    throw hwError('HW_BRIDGE_SIMULATION_FORBIDDEN', '原生宿主外设桥禁止返回 simulated=true 模拟结果')
  }
  assertSimulationAllowed(validated.simulated, native.channel)
  return {
    action, channel: native.channel, simulated: validated.simulated,
    request_id: requestId, result: validated.result, raw: parsed,
  }
}
async function probeLoopback(): Promise<{ actions: string[]; bindAddress: string } | null> {
  try {
    const body = await fetchJson(`${LOOPBACK_URL}/bridge/v1/health`, { method: 'GET' }, 1200)
    if ((body.bridge_version ?? body.protocol_version) !== BRIDGE_VERSION) return null
    return {
      actions: Array.isArray(body.actions) ? body.actions.filter((item): item is string => typeof item === 'string') : [],
      bindAddress: typeof body.bind_address === 'string' ? body.bind_address : '127.0.0.1:18432',
    }
  } catch {
    return null
  }
}
async function invokeLoopback(
  action: string, params: Record<string, unknown>, requestId: string,
): Promise<HwActionResult> {
  const pair = await fetchJson(`${LOOPBACK_URL}/bridge/v1/pair`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ pairing_code: PAIRING_CODE, actions: [action] }),
  })
  if (pair.ok !== true || pair.bridge_version !== BRIDGE_VERSION) {
    throw hwError('HW_PAIR_FAILED', '本地外设桥配对响应信封非法')
  }
  const token = typeof pair.pair_token === 'string' ? pair.pair_token : ''
  if (!token) throw hwError('HW_PAIR_FAILED', '本地外设桥配对响应缺少 pair_token')
  const res = await fetchJson(`${LOOPBACK_URL}/bridge/v1/invoke`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${token}` },
    body: JSON.stringify({ bridge_version: BRIDGE_VERSION, request_id: requestId, action, params }),
  }, 2500)
  const validated = validateEnvelope(res, action, requestId)
  assertSimulationAllowed(validated.simulated, 'loopback')
  return {
    action, channel: 'loopback', simulated: validated.simulated,
    request_id: requestId, result: validated.result, raw: res,
  }
}
const CARD_FALLBACKS: Record<string, Record<string, unknown>> = {
  'card.read_id': {
    card_type: 'NATIONAL_ID', id_type: 'NATIONAL_ID', issuer: 'CN', name: '张*三', id_no: '110101********1234',
    birth_date: '1990-01-01', sex: 'M', nation: '汉', address: '北京市东城区***', masked: true, simulated: true,
  },
  'card.read_medicare': {
    card_type: 'MEDICARE', name: '张*三', social_security_no: '110101********1234',
    insurance_no: 'YB**********88', insurance_type: '城镇职工基本医疗保险', region: '北京市',
    masked: true, simulated: true,
  },
}
async function invokeAction(action: string, params: Record<string, unknown> = {}): Promise<HwActionResult> {
  const requestId = newRequestId()
  const strict = isStrictMode()
  const native = nativeBridge()
  if (native) {
    try {
      return await invokeNative(native, action, params, requestId)
    } catch (err) {
      const code = (err as HwBridgeError | null)?.code
      if (strict || code === 'HW_BRIDGE_SIMULATION_FORBIDDEN') throw err
    }
  }
  try {
    return await invokeLoopback(action, params, requestId)
  } catch (loopErr) {
    const loopCode = (loopErr as HwBridgeError | null)?.code
    if (strict) {
      if (loopCode === 'HW_BRIDGE_SIMULATION_FORBIDDEN') throw loopErr
      const status = loopErr instanceof Error ? (loopErr as HwBridgeError).status : undefined
      throw hwError(
        'HW_BRIDGE_UNAVAILABLE',
        `外设未连接：${action}`,
        status,
      )
    }
    const fallback = CARD_FALLBACKS[action]
    if (fallback) {
      return { action, channel: 'simulated', simulated: true, request_id: requestId, result: { ...fallback } }
    }
    if (loopCode === 'HW_BRIDGE_UNAVAILABLE' || loopCode === 'HW_LOOPBACK_UNREACHABLE' || loopCode === 'HW_TIMEOUT') {
      throw loopErr
    }
    throw hwError('HW_BRIDGE_UNAVAILABLE', `外设未连接：${action} 未找到原生桥或本地 dawn-hw-bridge`)
  }
}
export function readIdCard(params: Record<string, unknown> = {}): Promise<HwActionResult> {
  return invokeAction('card.read_id', params)
}
export function readMedicareCard(params: Record<string, unknown> = {}): Promise<HwActionResult> {
  return invokeAction('card.read_medicare', params)
}
export function printReceipt(params: Record<string, unknown> = {}): Promise<HwActionResult> {
  return invokeAction('printer.print_receipt', params)
}
export async function getBridgeStatus(): Promise<HwBridgeStatus> {
  const strict = isStrictMode()
  const native = nativeBridge()
  if (native) return { available: true, channel: native.channel, label: native.label, strict }
  const loop = await probeLoopback()
  if (loop) {
    return {
      available: true, channel: 'loopback',
      label: '本地 dawn-hw-bridge', strict, actions: loop.actions,
    }
  }
  if (!strict) {
    return { available: false, channel: 'simulated', label: '模拟读卡器', strict: false }
  }
  return { available: false, channel: 'unavailable', label: '外设未连接', strict: true }
}
