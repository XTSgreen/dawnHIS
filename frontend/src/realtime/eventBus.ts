export interface RealtimeEventSignal {
  eventType: string
  seq: number
}

type RealtimeEventListener = (event: RealtimeEventSignal) => void

const listeners = new Set<RealtimeEventListener>()

export function subscribeRealtimeEvents(listener: RealtimeEventListener): () => void {
  listeners.add(listener)
  return () => {
    listeners.delete(listener)
  }
}

export function dispatchRealtimeEvent(eventType: string, seq: number): void {
  const normalized = String(eventType || '').trim().toUpperCase()
  if (!normalized) return
  const signal: RealtimeEventSignal = { eventType: normalized, seq }
  for (const listener of Array.from(listeners)) {
    try {
      listener(signal)
    } catch {
    }
  }
}

export function matchesRealtimeEvent(eventType: string, patterns: string[]): boolean {
  const value = String(eventType || '').toUpperCase()
  return patterns.some((pattern) => {
    const token = String(pattern || '').toUpperCase()
    if (!token) return false
    return token.endsWith('*') ? value.startsWith(token.slice(0, -1)) : value === token
  })
}
