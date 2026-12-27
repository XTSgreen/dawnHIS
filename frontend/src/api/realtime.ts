import { apiGet, apiPost } from './http'

export interface TerminalInfo {
  id: string
  terminal_code: string
  name: string
  terminal_type: string
  department_code: string
  is_public: boolean
  is_active: boolean
  last_seen_at: string | null
}

export interface SessionTicket {
  session_id: string
  sse_ticket: string
  ticket?: string
  terminal_id: string
  terminal_code: string
  terminal_type: string
  terminal?: TerminalInfo
  active_role: string
  staff_id: string | null
  department_code: string
  ttl_seconds: number
  expires_at: string
  stream_url: string
}

export interface HeartbeatResult {
  ok: boolean
  session_id: string
  terminal_code: string
  online_count: number
  total_terminals: number
  unacked_critical_count: number
  server_time: string
}

export interface RealtimeEventMeta {
  seq: number
  event_type: string
  priority: string
  created_at: string
  is_public_safe: boolean
  safe_payload: Record<string, unknown>
  payload: Record<string, unknown>
}

export interface RecentEventsResult {
  events: RealtimeEventMeta[]
  next_after_seq: number
  count: number
  session_id: string
}

export interface ReceiptResult {
  id: string
  event_seq: number
  terminal_code: string
  session_id: string
  staff_id: string
  receipt_type: 'DELIVERED' | 'ACKED'
  delivered_at: string | null
  acked_at: string | null
  acked: boolean
  created: boolean
}

export interface PublicBoardItem {
  ticket_no?: string
  pickup_no?: string
  masked_name?: string
  department_code?: string
  room_or_window?: string
  status?: string
  called_at?: string
  display_seq?: number
}

export interface PublicBoardResult {
  board: string
  date: string
  count: number
  items: PublicBoardItem[]
}

export const SSE_STREAM_PATH = '/api/v3/realtime/stream'

export const realtimeApi = {
  createSession(payload: {
    terminal_code: string
    department_code?: string
    device_fingerprint?: string
  }): Promise<SessionTicket> {
    return apiPost<SessionTicket>('/api/v3/realtime/sessions', payload)
  },
  heartbeat(sessionId: string, sseTicket: string): Promise<HeartbeatResult> {
    return apiPost<HeartbeatResult>(
      '/api/v3/realtime/heartbeat',
      { session_id: sessionId },
      { headers: { 'X-SSE-Ticket': sseTicket }, skipAuthRedirect: true },
    )
  },
  recentEvents(
    params: { after_seq: number; limit?: number; session_id?: string },
    sseTicket: string,
  ): Promise<RecentEventsResult> {
    return apiGet<RecentEventsResult>('/api/v3/realtime/events/recent', {
      params,
      headers: { 'X-SSE-Ticket': sseTicket },
      skipAuthRedirect: true,
    })
  },
  createReceipt(
    payload: {
      event_seq?: number
      event_id?: string
      session_id: string
      receipt_type: 'DELIVERED' | 'ACKED'
    },
    sseTicket: string,
  ): Promise<ReceiptResult> {
    return apiPost<ReceiptResult>('/api/v3/realtime/receipts', payload, {
      headers: { 'X-SSE-Ticket': sseTicket },
      skipAuthRedirect: true,
    })
  },
  listTerminals(): Promise<{ terminals: TerminalInfo[]; count: number }> {
    return apiGet<{ terminals: TerminalInfo[]; count: number }>('/api/v3/realtime/terminals')
  },
  enrollTerminal(payload: Record<string, unknown>): Promise<{ terminal: TerminalInfo }> {
    return apiPost<{ terminal: TerminalInfo }>('/api/v3/realtime/terminals/enroll', payload)
  },
}
