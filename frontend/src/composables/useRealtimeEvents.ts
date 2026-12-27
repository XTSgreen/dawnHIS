import { onMounted, onUnmounted } from 'vue'
import {
  matchesRealtimeEvent,
  subscribeRealtimeEvents,
  type RealtimeEventSignal,
} from '@/realtime/eventBus'

export function useRealtimeRefresh(
  patterns: string[],
  handler: (event: RealtimeEventSignal) => void,
  waitMs = 350,
): void {
  let timer: number | null = null
  let unsubscribe: (() => void) | null = null

  onMounted(() => {
    unsubscribe = subscribeRealtimeEvents((event) => {
      if (!matchesRealtimeEvent(event.eventType, patterns)) return
      if (timer !== null) window.clearTimeout(timer)
      timer = window.setTimeout(() => {
        timer = null
        handler(event)
      }, waitMs)
    })
  })

  onUnmounted(() => {
    unsubscribe?.()
    unsubscribe = null
    if (timer !== null) window.clearTimeout(timer)
    timer = null
  })
}
