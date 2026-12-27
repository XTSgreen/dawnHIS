import { defineStore } from 'pinia'
import { ApiError, notifyUnauthorized, setMemoryToken } from '@/api/http'
import { diagnosticsApi } from '@/api/clinical'
import { realtimeApi, SSE_STREAM_PATH, type RealtimeEventMeta } from '@/api/realtime'
import { createSseClient, type ConnectionState, type SseClient } from '@/realtime/sseClient'
import { dispatchRealtimeEvent } from '@/realtime/eventBus'
export type CriticalAlertStatus = 'UNACKED' | 'ACKING' | 'ACKED' | 'UNKNOWN'
export interface CriticalAlert {
  id: string; eventSeq: number | null; deliveryId: string | null; eventType: string
  priority: string; summary: string; receivedAt: string; status: CriticalAlertStatus
  deliveredReceipt: boolean; ackedAt: string | null; ackedBy: string | null; lastError: string
}
export interface RealtimeStartOptions {
  sessionId: string; sseTicket: string; terminalCode: string; role: string
  canReadCritical: boolean; onAuthExpired?: () => void
}
let client: SseClient | null = null
let heartbeatTimer: number | null = null
let heartbeatBusy = false
function toRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' ? (value as Record<string, unknown>) : {}
}
export const useRealtimeStore = defineStore('realtime', {
  state: () => ({
    lastSeq: 0, connection: 'IDLE' as ConnectionState, active: false, role: '',
    sessionId: '', sessionEpoch: 0, terminalCode: '', sseTicket: '',
    alerts: [] as CriticalAlert[], ackedDeliveryIds: new Set<string>(),
    deliveredEventIds: [] as number[], onlineCount: 0, totalTerminals: 0,
    serverUnackedCount: 0, serverTime: '', lastDeliveredAt: '', resyncCount: 0, lastError: '',
  }),
  getters: {
    criticalAlerts(state): CriticalAlert[] { return state.alerts },
    unackedCriticals(state): CriticalAlert[] { return state.alerts.filter((alert) => alert.status !== 'ACKED') },
    unackedCount(): number { return this.unackedCriticals.length },
    connectionLabel(state): string {
      const labels: Record<ConnectionState, string> = {
        IDLE: '空闲', CONNECTING: '连接中', OPEN: '在线', RECONNECTING: '重连中',
        RESYNCING: '重同步中', CLOSED: '已断开',
      }
      return labels[state.connection] ?? state.connection
    },
  },
  actions: {
    stop(clearAlerts = true) {
      this.sessionEpoch += 1
      if (client) { client.stop(); client = null }
      if (heartbeatTimer !== null) { window.clearInterval(heartbeatTimer); heartbeatTimer = null }
      this.active = false
      this.connection = 'CLOSED'
      this.sseTicket = ''
      this.sessionId = ''
      this.terminalCode = ''
      this.lastError = ''
      this.deliveredEventIds = []
      this.ackedDeliveryIds = new Set()
      if (clearAlerts) {
        this.lastSeq = 0
        this.alerts = []
        this.serverUnackedCount = 0
        this.lastDeliveredAt = ''
        this.resyncCount = 0
      }
    },
    start(options: RealtimeStartOptions) {
      this.stop(false)
      this.sessionId = options.sessionId
      this.sseTicket = options.sseTicket
      this.terminalCode = options.terminalCode
      this.role = options.role
      this.active = true
      this.lastSeq = 0
      this.alerts = []
      this.deliveredEventIds = []
      this.serverUnackedCount = 0
      this.lastError = ''
      this.resyncCount = 0
      this.lastDeliveredAt = ''
      this.connection = 'CONNECTING'
      const epoch = this.sessionEpoch
      const sid = options.sessionId
      client = createSseClient({
        url: SSE_STREAM_PATH,
        ticket: options.sseTicket,
        callbacks: {
          getLastEventId: () => this.lastSeq,
          onState: (state) => {
            if (!this.active || this.sessionEpoch !== epoch || this.sessionId !== sid) return
            this.connection = state
          },
          onFrame: (frame) => {
            if (this.sessionEpoch !== epoch || this.sessionId !== sid) return
            this.applyFrame(frame.event, frame.data, frame.seq)
          },
          onGap: (_lastSeq, receivedSeq) => this.sessionEpoch === epoch && this.sessionId === sid
            ? this.resync(receivedSeq) : Promise.resolve(false),
          onResyncSignal: (afterSeq) => this.sessionEpoch === epoch && this.sessionId === sid
            ? this.resync(afterSeq !== null ? afterSeq + 1 : undefined) : Promise.resolve(false),
          onUnauthorized: () => {
            if (this.sessionEpoch !== epoch || this.sessionId !== sid) return
            setMemoryToken(null); options.onAuthExpired?.(); notifyUnauthorized()
          },
        },
      })
      client.start()
      heartbeatTimer = window.setInterval(() => { void this.heartbeatNow() }, 25000)
      void this.heartbeatNow()
      if (options.canReadCritical) void this.bootstrapUnacked()
    },
    applyFrame(eventName: string, dataRaw: string, fallbackSeq: number) {
      try {
        const data = toRecord(JSON.parse(dataRaw))
        const seq = typeof data.seq === 'number' && Number.isSafeInteger(data.seq) ? data.seq : fallbackSeq
        this.applyMetaEvent(seq, eventName, data)
      } catch {
      }
    },
    applyMetaEvent(seq: number, eventName: string, data: Record<string, unknown>) {
      if (Number.isSafeInteger(seq) && seq > this.lastSeq) this.lastSeq = seq
      if (data.is_public_safe === true) return
      const eventType = String(data.event_type || eventName || '').toUpperCase()
      const priority = String(data.priority || 'ROUTINE').toUpperCase()
      const payload = Object.keys(toRecord(data.safe_payload)).length
        ? toRecord(data.safe_payload)
        : toRecord(data.payload)
      dispatchRealtimeEvent(eventType, seq)
      if (eventType.includes('CRITICAL_VALUE_ACKED') || eventType.includes('CRITICAL_VALUE_ACKNOWLEDGED')) {
        this.removeAcknowledgedCritical(seq, data, payload)
        return
      }
      const isCritical = eventType.includes('CRITICAL') || priority === 'STAT'
      if (!isCritical) return
      const createdAt = String(data.created_at || new Date().toISOString())
      this.upsertCritical(seq, eventType, priority, createdAt, payload, data)
    },
    recordAcked(...values: Array<string | null | undefined>) {
      for (const value of values) {
        const text = String(value ?? '').trim()
        if (!text) continue
        this.ackedDeliveryIds.add(text)
        if (text.startsWith('delivery:')) this.ackedDeliveryIds.add(text.slice('delivery:'.length))
      }
    },
    removeAcknowledgedCritical(seq: number, data: Record<string, unknown>, payload: Record<string, unknown>) {
      const keys = new Set<string>()
      for (const source of [data, payload]) {
        for (const field of [
          'critical_id', 'record_id', 'event_id', 'delivery_id',
          'alert_id', 'critical_value_id', 'ack_id',
        ]) {
          const value = source[field]
          if (value !== null && value !== undefined && String(value).trim() !== '') {
            keys.add(String(value).trim())
          }
        }
      }
      if (!keys.size && seq > 0) keys.add(String(seq))
      if (!keys.size) return
      this.recordAcked(...keys)
      this.alerts = this.alerts.filter((alert) => {
        const candidates = [alert.id, alert.deliveryId]
        if (alert.eventSeq !== null) {
          candidates.push(String(alert.eventSeq), `event:${alert.eventSeq}`)
        }
        for (const raw of candidates) {
          if (!raw) continue
          if (keys.has(raw)) {
            this.recordAcked(alert.id, alert.deliveryId)
            return false
          }
          if (raw.startsWith('delivery:') && keys.has(raw.slice('delivery:'.length))) {
            this.recordAcked(alert.id, alert.deliveryId)
            return false
          }
        }
        return true
      })
    },
    hasDeliveredEvent(eventSeq: number | null): boolean {
      return eventSeq !== null && this.deliveredEventIds.includes(eventSeq)
    },
    upsertCritical(seq: number, eventType: string, priority: string, createdAt: string, payload: Record<string, unknown>, frame: Record<string, unknown> = {}) {
      const rawIds = Array.isArray(payload.delivery_ids) ? payload.delivery_ids : Array.isArray(frame.delivery_ids) ? frame.delivery_ids : []
      const deliveryIds = Array.from(new Set(rawIds.map((item) => String(item ?? '').trim()).filter(Boolean)))
      if (deliveryIds.length) {
        for (const deliveryId of deliveryIds) {
          this.upsertCritical(seq, eventType, priority, createdAt, { ...payload, delivery_id: deliveryId, delivery_ids: [] }, {})
        }
        return
      }
      const rawDelivery = payload.delivery_id ?? payload.critical_value_id ?? payload.alert_id
      const deliveryId = typeof rawDelivery === 'string' && rawDelivery.trim() ? rawDelivery.trim() : null
      const id = deliveryId ? `delivery:${deliveryId}` : `event:${seq}`
      if (this.ackedDeliveryIds.has(id) || (deliveryId !== null && this.ackedDeliveryIds.has(deliveryId)) || this.ackedDeliveryIds.has(String(seq))) return
      const existing = this.alerts.find((alert) => alert.id === id)
      if (existing) {
        if (existing.eventSeq === null && seq > 0) {
          existing.eventSeq = seq
          void this.sendDeliveryReceipt(existing.id)
        }
        return
      }
      const itemCode = typeof payload.item_code === 'string' ? payload.item_code : ''
      const alert: CriticalAlert = {
        id,
        eventSeq: seq > 0 ? seq : null,
        deliveryId,
        eventType: eventType || 'CRITICAL',
        priority,
        summary: itemCode ? `危急值项目 ${itemCode}` : `危急值事件 ${eventType || 'CRITICAL'}`,
        receivedAt: createdAt,
        status: 'UNACKED',
        deliveredReceipt: false,
        ackedAt: null,
        ackedBy: null,
        lastError: '',
      }
      this.alerts.push(alert)
      void this.sendDeliveryReceipt(alert.id)
    },
    async bootstrapUnacked() {
      const epoch = this.sessionEpoch
      const sessionId = this.sessionId
      try {
        const result = await diagnosticsApi.listCriticals({ limit: 100 })
        if (epoch !== this.sessionEpoch || sessionId !== this.sessionId) return
        const rows = Array.isArray(result.items)
          ? result.items
          : Array.isArray(result.objects)
            ? result.objects
            : []
        for (const raw of rows) {
          const row = toRecord(raw)
          const status = String(row.status || '').toUpperCase()
          if (status === 'ACKED' || status === 'CLOSED') continue
          const deliveryRaw = row.delivery_id ?? row.id
          if (typeof deliveryRaw !== 'string' || !deliveryRaw) continue
          if (
            this.ackedDeliveryIds.has(String(deliveryRaw))
            || this.ackedDeliveryIds.has(String(row.id ?? ''))
            || this.ackedDeliveryIds.has(String(row.critical_value_id ?? ''))
          ) continue
          const id = `delivery:${deliveryRaw}`
          if (this.alerts.some((alert) => alert.id === id)) continue
          const itemCode = typeof row.item_code === 'string' ? row.item_code : ''
          this.alerts.push({
            id,
            eventSeq: null,
            deliveryId: deliveryRaw,
            eventType: 'CRITICAL_VALUE_DELIVERY',
            priority: status === 'ESCALATED' ? 'STAT' : 'URGENT',
            summary: `危急值项目 ${itemCode || '未命名'} · ${status || 'PENDING'}`,
            receivedAt: typeof row.delivered_at === 'string' ? row.delivered_at : new Date().toISOString(),
            status: 'UNACKED',
            deliveredReceipt: false,
            ackedAt: null,
            ackedBy: null,
            lastError: '',
          })
        }
      } catch {
      }
    },
    async sendDeliveryReceipt(alertId: string) {
      const epoch = this.sessionEpoch
      const sid = this.sessionId
      const ticket = this.sseTicket
      const alert = this.alerts.find((item) => item.id === alertId)
      if (!alert || alert.eventSeq === null || alert.deliveredReceipt) return
      if (!sid || !ticket) return
      try {
        const seq = alert.eventSeq
        const receipt = await realtimeApi.createReceipt(
          { event_seq: seq, session_id: sid, receipt_type: 'DELIVERED' }, ticket,
        )
        if (this.sessionEpoch !== epoch || this.sessionId !== sid) return
        const current = this.alerts.find((item) => item.id === alertId)
        if (!current) return
        current.deliveredReceipt = true
        if (!this.deliveredEventIds.includes(seq)) this.deliveredEventIds.push(seq)
        this.lastDeliveredAt = receipt.delivered_at || new Date().toISOString()
      } catch {
      }
    },
    async recordReceipt(eventSeq: number, receiptType: 'DELIVERED' | 'ACKED') {
      const sid = this.sessionId
      const ticket = this.sseTicket
      if (!sid || !ticket) throw new Error('实时会话不存在')
      return realtimeApi.createReceipt(
        { event_seq: eventSeq, session_id: sid, receipt_type: receiptType }, ticket,
      )
    },
    async acknowledge(alertId: string, credentials: { password: string; opinion?: string }) {
      const alert = this.alerts.find((item) => item.id === alertId)
      if (!alert) return { ok: false, message: '危急值告警不存在' }
      if (alert.status === 'ACKED') return { ok: true }
      if (alert.status === 'ACKING') return { ok: false, message: '确认提交中，请等待服务端结果' }
      if (!credentials.password) {
        alert.lastError = '确认前必须完成本人独立重认证'
        return { ok: false, message: alert.lastError }
      }
      const opinion = (credentials.opinion || '').trim()
      if (alert.deliveryId && !opinion) {
        alert.lastError = '确认意见不能为空'
        return { ok: false, message: alert.lastError }
      }
      alert.status = 'ACKING'
      alert.lastError = ''
      const epoch = this.sessionEpoch
      const sid = this.sessionId
      const stale = () => this.sessionEpoch !== epoch || this.sessionId !== sid
      try {
        let ackedAt: string | null = null
        let ackedBy: string | null = null
        if (alert.deliveryId) {
          const result = await diagnosticsApi.acknowledgeCritical(alert.deliveryId, {
            password: credentials.password,
            opinion,
            credential_method: 'PASSWORD_REAUTH',
          })
          if (stale()) return { ok: false, message: '实时会话已切换，已丢弃旧告警确认结果' }
          ackedAt = typeof result.acked_at === 'string' ? result.acked_at : new Date().toISOString()
          ackedBy = typeof result.acked_by === 'string' ? result.acked_by : null
          if (alert.eventSeq !== null && this.hasDeliveredEvent(alert.eventSeq)) {
            try {
              await this.recordReceipt(alert.eventSeq, 'ACKED')
              if (stale()) return { ok: false, message: '实时会话已切换，已丢弃旧告警确认结果' }
            } catch {
            }
          }
        } else if (alert.eventSeq !== null) {
          if (!this.hasDeliveredEvent(alert.eventSeq)) {
            throw new Error('告警非本会话实时送达，缺少可确认的实时回执前置记录')
          }
          const receipt = await this.recordReceipt(alert.eventSeq, 'ACKED')
          if (stale()) return { ok: false, message: '实时会话已切换，已丢弃旧告警确认结果' }
          if (!receipt.acked && receipt.receipt_type !== 'ACKED') {
            throw new Error('服务端未返回已确认回执')
          }
          ackedAt = receipt.acked_at || new Date().toISOString()
          ackedBy = receipt.staff_id || null
        } else {
          throw new Error('告警缺少可确认的服务端标识')
        }
        if (stale()) return { ok: false, message: '实时会话已切换，已丢弃旧告警确认结果' }
        alert.status = 'ACKED'
        alert.deliveredReceipt = true
        alert.ackedAt = ackedAt
        alert.ackedBy = ackedBy
        alert.lastError = ''
        this.recordAcked(alert.id, alert.deliveryId, alert.eventSeq !== null ? String(alert.eventSeq) : null)
        this.alerts = this.alerts.filter((item) => item.id !== alert.id)
        return { ok: true }
      } catch (err) {
        if (stale()) return { ok: false, message: '实时会话已切换，已丢弃旧告警确认结果' }
        const apiError = err instanceof ApiError ? err : null
        if (apiError?.code === 'CRIT_ALREADY_ACKED') {
          this.recordAcked(alert.id, alert.deliveryId, alert.eventSeq !== null ? String(alert.eventSeq) : null)
          this.alerts = this.alerts.filter((item) => item.id !== alert.id)
          return { ok: true }
        }
        alert.status = apiError?.unknown ? 'UNKNOWN' : 'UNACKED'
        alert.lastError = apiError
          ? `${apiError.code ? `[${apiError.code}] ` : ''}${apiError.message}`
          : err instanceof Error
            ? err.message
            : '确认失败'
        return { ok: false, message: alert.lastError }
      }
    },
    async resync(targetSeq?: number): Promise<boolean> {
      const epoch = this.sessionEpoch
      const sid = this.sessionId
      const ticket = this.sseTicket
      const stale = () => this.sessionEpoch !== epoch || this.sessionId !== sid
      if (!sid || !ticket) return false
      if (this.active) this.connection = 'RESYNCING'
      try {
        let pages = 0
        while (pages < 8) {
          if (stale()) return false
          pages += 1
          const before = this.lastSeq
          const result = await realtimeApi.recentEvents(
            { after_seq: before, limit: 200, session_id: sid }, ticket,
          )
          if (stale()) return false
          const events: RealtimeEventMeta[] = Array.isArray(result.events) ? result.events : []
          for (const event of events) {
            if (stale()) return false
            if (!event || typeof event.seq !== 'number' || event.seq <= this.lastSeq) continue
            this.applyMetaEvent(event.seq, event.event_type, event as unknown as Record<string, unknown>)
          }
          const next = typeof result.next_after_seq === 'number' ? result.next_after_seq : this.lastSeq
          if (next > this.lastSeq) this.lastSeq = next
          if (targetSeq !== undefined && this.lastSeq >= targetSeq) break
          if (next <= before) break
        }
        if (stale()) return false
        this.resyncCount += 1
        this.lastError = ''
        if (this.active) this.connection = 'OPEN'
        return true
      } catch (err) {
        if (stale()) return false
        const apiError = err instanceof ApiError ? err : null
        this.lastError = apiError ? `${apiError.code}: ${apiError.message}` : '事件补拉失败，数据可能过期'
        if (this.active) this.connection = 'RECONNECTING'
        return false
      }
    },
    async heartbeatNow() {
      if (heartbeatBusy || !this.active || !this.sessionId || !this.sseTicket) return
      const epoch = this.sessionEpoch
      const sid = this.sessionId
      heartbeatBusy = true
      try {
        const result = await realtimeApi.heartbeat(sid, this.sseTicket)
        if (this.sessionEpoch !== epoch || this.sessionId !== sid) return
        this.onlineCount = result.online_count
        this.totalTerminals = result.total_terminals
        this.serverTime = result.server_time
        this.serverUnackedCount = result.unacked_critical_count
        if (result.unacked_critical_count > this.unackedCriticals.length) void this.bootstrapUnacked()
      } catch (err) {
        if (this.sessionEpoch !== epoch || this.sessionId !== sid) return
        if (err instanceof ApiError && err.status === 401) {
          this.stop(true)
          return
        }
        this.lastError = err instanceof ApiError ? `${err.code}: ${err.message}` : '实时心跳失败'
      } finally {
        heartbeatBusy = false
      }
    },
  },
})
