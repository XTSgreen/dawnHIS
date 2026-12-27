import { buildRequestConfig, createIsolatedInstance, newIdempotencyKey, normalizeAxiosError, type RequestOptions } from './base'
import type { PublicBoardResult, SessionTicket } from './realtime'

export type ApiRecord = Record<string, unknown>

const publicHttp = createIsolatedInstance()

function buildConfig(options?: RequestOptions) {
  return buildRequestConfig(options)
}

export async function publicGet<T>(url: string, options?: RequestOptions): Promise<T> {
  try {
    const response = await publicHttp.get<T>(url, buildConfig(options))
    return response.data
  } catch (error) {
    throw normalizeAxiosError(error)
  }
}

export async function publicPost<T>(url: string, body?: unknown, options?: RequestOptions): Promise<T> {
  try {
    const response = await publicHttp.post<T>(url, body ?? {}, buildConfig(options))
    return response.data
  } catch (error) {
    throw normalizeAxiosError(error)
  }
}

export const PUBLIC_SSE_STREAM_PATH = '/api/v3/realtime/stream'

export interface PublicSlot {
  slot_id: string
  schedule_id?: string
  department_code?: string
  slot_date?: string
  start_at?: string
  end_at?: string
  available?: boolean
  remaining?: number
}

function publicHeaders(identityToken: string, fingerprint: string): Record<string, string> {
  const headers: Record<string, string> = {}
  if (identityToken.trim()) headers['X-Identity-Token'] = identityToken.trim()
  if (fingerprint.trim()) headers['X-Device-Fingerprint'] = fingerprint.trim()
  return headers
}

export const publicApi = {
  createPublicSession(terminalCode: string, departmentCode?: string): Promise<SessionTicket> {
    return publicPost<SessionTicket>('/api/v3/realtime/sessions', {
      terminal_code: terminalCode,
      ...(departmentCode ? { department_code: departmentCode } : {}),
    })
  },
  publicHeartbeat(sessionId: string, sseTicket: string): Promise<ApiRecord> {
    return publicPost<ApiRecord>(
      '/api/v3/realtime/heartbeat',
      { session_id: sessionId },
      { headers: { 'X-SSE-Ticket': sseTicket } },
    )
  },
  queueBoard(params: { date?: string; limit?: number } = {}): Promise<PublicBoardResult> {
    return publicGet<PublicBoardResult>('/api/v3/realtime/public/queue-board', { params })
  },
  pharmacyBoard(params: { date?: string; limit?: number } = {}): Promise<PublicBoardResult> {
    return publicGet<PublicBoardResult>('/api/v3/realtime/public/pharmacy-board', { params })
  },
  availableSlots(
    params: { department_code?: string; slot_date?: string; limit?: number },
    identityToken: string,
    fingerprint: string,
  ): Promise<{ results: PublicSlot[] }> {
    return publicGet<{ results: PublicSlot[] }>('/api/v3/patient-resource/slots/available', {
      params,
      headers: publicHeaders(identityToken, fingerprint),
    })
  },
  matchOrRegister(
    payload: ApiRecord,
    identityToken: string,
    fingerprint: string,
  ): Promise<ApiRecord> {
    return publicPost<ApiRecord>('/api/v3/patient-resource/patients/match-or-register', payload, {
      headers: publicHeaders(identityToken, fingerprint),
      idempotencyKey: newIdempotencyKey(),
    })
  },
  holdSlot(
    slotId: string,
    payload: ApiRecord,
    identityToken: string,
    fingerprint: string,
  ): Promise<ApiRecord> {
    return publicPost<ApiRecord>(
      `/api/v3/patient-resource/slots/${encodeURIComponent(slotId)}/hold`,
      payload,
      { headers: publicHeaders(identityToken, fingerprint), idempotencyKey: newIdempotencyKey() },
    )
  },
  bookRegistration(
    payload: ApiRecord,
    identityToken: string,
    fingerprint: string,
  ): Promise<ApiRecord> {
    return publicPost<ApiRecord>('/api/v3/patient-resource/registrations', payload, {
      headers: publicHeaders(identityToken, fingerprint),
      idempotencyKey: newIdempotencyKey(),
    })
  },
  demoCardToken(payload: ApiRecord): Promise<ApiRecord> {
    return publicPost<ApiRecord>('/api/v3/patient-resource/identity/demo-card-token', payload, {
      idempotencyKey: newIdempotencyKey(),
    })
  },
}
