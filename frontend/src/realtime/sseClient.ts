export type ConnectionState =
  | 'IDLE'
  | 'CONNECTING'
  | 'OPEN'
  | 'RECONNECTING'
  | 'RESYNCING'
  | 'CLOSED'

export interface SseFrame {
  id?: string
  event: string
  data: string
}

export interface SseCallbacks {
  getLastEventId: () => number
  onState: (state: ConnectionState) => void
  onFrame: (frame: SseFrame & { seq: number }) => void
  onGap: (lastSeq: number, receivedSeq: number) => Promise<boolean>
  onResyncSignal: (afterSeq: number | null) => Promise<boolean>
  onUnauthorized: () => void
}

export interface SseClientOptions {
  url: string
  ticket: string
  callbacks: SseCallbacks
  baseBackoffMs?: number
  maxBackoffMs?: number
}

function parseSeq(raw: string | undefined): number | null {
  if (!raw || !/^\d{1,19}$/.test(raw)) return null
  const value = Number(raw)
  return Number.isSafeInteger(value) && value >= 0 ? value : null
}

function parseFrame(raw: string): SseFrame | null {
  let id: string | undefined
  let event = 'message'
  const dataLines: string[] = []
  for (const rawLine of raw.split('\n')) {
    const line = rawLine.replace(/\r$/, '')
    if (!line || line.startsWith(':')) continue
    const idx = line.indexOf(':')
    const field = idx >= 0 ? line.slice(0, idx) : line
    let value = idx >= 0 ? line.slice(idx + 1) : ''
    if (value.startsWith(' ')) value = value.slice(1)
    if (field === 'id') id = value
    else if (field === 'event') event = value || 'message'
    else if (field === 'data') dataLines.push(value)
  }
  if (!id && dataLines.length === 0 && event === 'message') return null
  return { id, event, data: dataLines.join('\n') }
}

function parseRetryAfter(value: string | null): number | null {
  if (!value) return null
  const seconds = Number(value)
  if (Number.isFinite(seconds) && seconds >= 0) return seconds * 1000
  const date = Date.parse(value)
  if (Number.isFinite(date)) return Math.max(0, date - Date.now())
  return null
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => window.setTimeout(resolve, ms))
}

export class SseClient {
  private readonly url: string
  private readonly ticket: string
  private readonly cb: SseCallbacks
  private readonly baseBackoffMs: number
  private readonly maxBackoffMs: number
  private abortController: AbortController | null = null
  private closed = false
  private attempt = 0

  constructor(options: SseClientOptions) {
    this.url = options.url
    this.ticket = options.ticket
    this.cb = options.callbacks
    this.baseBackoffMs = options.baseBackoffMs ?? 1000
    this.maxBackoffMs = options.maxBackoffMs ?? 15000
  }

  start(): void {
    if (this.closed) return
    void this.loop()
  }

  stop(): void {
    this.closed = true
    this.abortController?.abort()
    this.abortController = null
  }

  private async loop(): Promise<void> {
    while (!this.closed) {
      this.cb.onState(this.attempt > 0 ? 'RECONNECTING' : 'CONNECTING')
      const controller = new AbortController()
      this.abortController = controller
      let outcome: 'ended' | 'reconnect' | 'failed' = 'ended'
      let retryAfterMs: number | null = null
      try {
        const response = await fetch(this.url, {
          method: 'GET',
          credentials: 'include',
          cache: 'no-store',
          headers: {
            Accept: 'text/event-stream',
            'X-SSE-Ticket': this.ticket,
            'Last-Event-ID': String(this.cb.getLastEventId()),
          },
          signal: controller.signal,
        })
        if (response.status === 401 || response.status === 403) {
          if (!this.closed) {
            this.cb.onState('CLOSED')
            this.cb.onUnauthorized()
          }
          return
        }
        if (!response.ok || !response.body) {
          retryAfterMs = parseRetryAfter(response.headers.get('Retry-After'))
          outcome = 'failed'
          throw new Error(`SSE_HTTP_${response.status}`)
        }
        this.attempt = 0
        if (!this.closed) this.cb.onState('OPEN')
        outcome = await this.readStream(response.body)
      } catch {
        if (this.closed) return
        if (controller.signal.aborted) outcome = 'reconnect'
        else outcome = 'failed'
      }
      if (this.closed) return
      if (outcome === 'reconnect') continue
      this.attempt = Math.min(this.attempt + 1, 8)
      this.cb.onState('RECONNECTING')
      const backoff = Math.min(this.maxBackoffMs, this.baseBackoffMs * 2 ** (this.attempt - 1))
      const jitter = Math.floor(Math.random() * Math.max(1, Math.floor(backoff * 0.25)))
      const delay = retryAfterMs !== null ? Math.min(this.maxBackoffMs * 2, retryAfterMs) : backoff + jitter
      await sleep(delay)
    }
  }

  private async readStream(body: ReadableStream<Uint8Array>): Promise<'ended' | 'reconnect' | 'failed'> {
    const reader = body.getReader()
    const decoder = new TextDecoder('utf-8')
    let buffer = ''
    try {
      while (!this.closed) {
        const { value, done } = await reader.read()
        if (done) return 'ended'
        if (value) {
          buffer += decoder.decode(value, { stream: true })
          buffer = buffer.replace(/\r\n/g, '\n')
          let boundary = buffer.indexOf('\n\n')
          while (boundary >= 0) {
            const raw = buffer.slice(0, boundary)
            buffer = buffer.slice(boundary + 2)
            const frame = parseFrame(raw)
            if (frame) {
              const action = await this.handleFrame(frame)
              if (action !== 'continue') {
                await reader.cancel().catch(() => undefined)
                return action === 'reconnect' ? 'reconnect' : 'failed'
              }
            }
            if (this.closed) return 'ended'
            boundary = buffer.indexOf('\n\n')
          }
        }
      }
      return 'ended'
    } finally {
      try {
        reader.releaseLock()
      } catch {
      }
    }
  }

  private async handleFrame(frame: SseFrame): Promise<'continue' | 'reconnect' | 'failed'> {
    const eventName = frame.event || 'message'
    if (eventName === 'resync') {
      let afterSeq: number | null = null
      try {
        const parsed = JSON.parse(frame.data || '{}') as { after_seq?: unknown }
        if (typeof parsed.after_seq === 'number' && Number.isSafeInteger(parsed.after_seq)) {
          afterSeq = parsed.after_seq
        }
      } catch {
        afterSeq = null
      }
      const ok = await this.cb.onResyncSignal(afterSeq)
      return ok ? 'reconnect' : 'failed'
    }
    const seq = parseSeq(frame.id)
    if (seq === null) return 'continue'
    const lastSeq = this.cb.getLastEventId()
    if (seq <= lastSeq) return 'continue'
    if (seq === lastSeq + 1) {
      this.cb.onFrame({ ...frame, event: eventName, seq })
      return 'continue'
    }
    const ok = await this.cb.onGap(lastSeq, seq)
    if (ok && this.cb.getLastEventId() >= seq) return 'continue'
    return 'reconnect'
  }
}

export function createSseClient(options: SseClientOptions): SseClient {
  return new SseClient(options)
}
