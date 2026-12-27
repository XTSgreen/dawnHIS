import { computed, onMounted, onUnmounted, ref } from 'vue'
import { publicApi } from '@/api/publicClient'
import { SSE_STREAM_PATH, type PublicBoardResult } from '@/api/realtime'
import { createSseClient, type ConnectionState, type SseClient } from '@/realtime/sseClient'
import { errorMessage } from '@/utils/format'

export interface SafeBoardRow {
  display_seq: string
  no: string
  department_code: string
  room_or_window: string
  status: string
  called_at: string
}

function pick(item: Record<string, unknown>, key: string): string {
  const value = item[key]
  if (typeof value === 'string') return value
  if (typeof value === 'number' && Number.isFinite(value)) return String(value)
  return ''
}

export function usePublicBoard(kind: 'queue' | 'pharmacy') {
  const terminalCode = kind === 'queue' ? 'QUEUE-01' : 'PHARM-DISP-01'
  const board = ref<PublicBoardResult | null>(null)
  const connection = ref<ConnectionState>('IDLE')
  const offline = ref(false)
  const revoked = ref(false)
  const error = ref('')
  const lastSeq = ref(0)

  let client: SseClient | null = null
  let reloadTimer: number | null = null
  let pollTimer: number | null = null
  let mounted = true

  const connectionLabel = computed(() => {
    const labels: Record<ConnectionState, string> = {
      IDLE: '待机',
      CONNECTING: '连接中',
      OPEN: '在线',
      RECONNECTING: '重连中',
      RESYNCING: '重同步中',
      CLOSED: '已断开',
    }
    return labels[connection.value]
  })

  const rows = computed<SafeBoardRow[]>(() => {
    if (offline.value || revoked.value) return []
    const items = Array.isArray(board.value?.items) ? board.value?.items : []
    const numberKey = kind === 'queue' ? 'ticket_no' : 'pickup_no'
    return items
      .filter((item): item is Record<string, unknown> => Boolean(item) && typeof item === 'object')
      .map((item) => ({
        display_seq: pick(item, 'display_seq'),
        no: pick(item, numberKey),
        department_code: pick(item, 'department_code'),
        room_or_window: pick(item, 'room_or_window'),
        status: pick(item, 'status'),
        called_at: pick(item, 'called_at'),
      }))
      .filter((row) => row.no !== '')
  })

  async function fetchBoard(): Promise<boolean> {
    if (revoked.value) return false
    try {
      const result = kind === 'queue'
        ? await publicApi.queueBoard({ limit: 100 })
        : await publicApi.pharmacyBoard({ limit: 100 })
      if (!mounted || revoked.value) return false
      board.value = result
      error.value = ''
      if (connection.value === 'OPEN') offline.value = false
      return true
    } catch (err) {
      if (!mounted) return false
      board.value = null
      offline.value = true
      error.value = errorMessage(err)
      return false
    }
  }

  function scheduleReload(): void {
    if (reloadTimer !== null) window.clearTimeout(reloadTimer)
    reloadTimer = window.setTimeout(() => {
      reloadTimer = null
      void fetchBoard()
    }, 500)
  }

  function markRevoked(message: string): void {
    revoked.value = true
    offline.value = true
    board.value = null
    lastSeq.value = 0
    error.value = message
  }

  async function connect(): Promise<void> {
    try {
      const ticket = await publicApi.createPublicSession(terminalCode)
      if (!mounted) return
      lastSeq.value = 0
      client = createSseClient({
        url: SSE_STREAM_PATH,
        ticket: ticket.sse_ticket,
        baseBackoffMs: 1500,
        maxBackoffMs: 15000,
        callbacks: {
          getLastEventId: () => lastSeq.value,
          onState: (state) => {
            if (!mounted || revoked.value) return
            connection.value = state
            if (state === 'OPEN') {
              offline.value = false
              scheduleReload()
            } else if (state === 'RECONNECTING' || state === 'CLOSED') {
              offline.value = true
            }
          },
          onFrame: (frame) => {
            if (frame.seq > lastSeq.value) lastSeq.value = frame.seq
            scheduleReload()
          },
          onGap: async (_lastSeq, receivedSeq) => {
            const ok = await fetchBoard()
            if (ok) lastSeq.value = Math.max(lastSeq.value, receivedSeq)
            return ok
          },
          onResyncSignal: async () => fetchBoard(),
          onUnauthorized: () => {
            if (!mounted) return
            connection.value = 'CLOSED'
            markRevoked('设备未授权或已撤销')
          },
        },
      })
      client.start()
    } catch (err) {
      if (!mounted) return
      connection.value = 'CLOSED'
      markRevoked(errorMessage(err))
    }
  }

  onMounted(async () => {
    await fetchBoard()
    await connect()
    pollTimer = window.setInterval(() => {
      if (!revoked.value) void fetchBoard()
    }, 30000)
  })

  onUnmounted(() => {
    mounted = false
    client?.stop()
    client = null
    if (reloadTimer !== null) window.clearTimeout(reloadTimer)
    if (pollTimer !== null) window.clearInterval(pollTimer)
    board.value = null
    lastSeq.value = 0
  })

  return { board, rows, connection, connectionLabel, offline, error }
}
