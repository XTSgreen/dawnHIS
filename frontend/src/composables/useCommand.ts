import { computed, ref } from 'vue'
import { errorMessage } from '@/utils/format'

export function useCommand() {
  const busy = ref(false)
  const pendingReads = ref(0)
  const loading = computed(() => pendingReads.value > 0)
  const activeReads = ref<Record<string, number>>({})
  const readErrors = ref<Record<string, string>>({})
  const error = ref('')
  const message = ref('')
  const result = ref<unknown>(null)

  async function run<T = unknown>(
    task: () => Promise<T>,
    okMessage = '操作成功',
    isStale?: () => boolean,
  ): Promise<T | undefined> {
    if (busy.value) return undefined
    busy.value = true
    error.value = ''
    message.value = ''
    try {
      const value = await task()
      if (isStale?.()) return undefined
      result.value = value
      message.value = okMessage
      return value
    } catch (err) {
      if (isStale?.()) return undefined
      result.value = null
      error.value = errorMessage(err)
      return undefined
    } finally {
      busy.value = false
    }
  }

  async function load<T = unknown>(
    task: () => Promise<T>,
    okMessage = '加载完成',
    key = '',
    isStale?: () => boolean,
  ): Promise<T | undefined> {
    pendingReads.value += 1
    if (key) activeReads.value = { ...activeReads.value, [key]: (activeReads.value[key] ?? 0) + 1 }
    try {
      const value = await task()
      if (isStale?.()) return undefined
      result.value = value
      message.value = okMessage
      if (key) {
        const nextErrors = { ...readErrors.value }
        delete nextErrors[key]
        readErrors.value = nextErrors
      }
      return value
    } catch (err) {
      if (isStale?.()) return undefined
      result.value = null
      const text = errorMessage(err)
      error.value = text
      if (key) readErrors.value = { ...readErrors.value, [key]: text }
      return undefined
    } finally {
      pendingReads.value = Math.max(0, pendingReads.value - 1)
      if (key) {
        const next = { ...activeReads.value }
        const remaining = (next[key] ?? 1) - 1
        if (remaining <= 0) delete next[key]
        else next[key] = remaining
        activeReads.value = next
      }
    }
  }

  function isActive(key: string): boolean {
    return (activeReads.value[key] ?? 0) > 0
  }

  return {
    busy,
    loading,
    readBusy: loading,
    pendingReads,
    activeReads,
    readErrors,
    error,
    message,
    result,
    run,
    load,
    query: load,
    isActive,
  }
}
