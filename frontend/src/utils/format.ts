import { ApiError } from '@/api/base'

export function errorMessage(err: unknown): string {
  if (err instanceof ApiError) {
    const prefix = err.code ? `[${err.code}] ` : ''
    const suffix = err.unknown
      ? '（结果未知，请先查询状态，切勿重复提交）'
      : err.status === 409
        ? '（请刷新最新数据后人工确认，不自动覆盖）'
        : ''
    return `${prefix}${err.message}${suffix}`
  }
  if (err instanceof Error) return err.message
  return '操作失败，请稍后重试'
}

export function pretty(value: unknown): string {
  if (value === null || value === undefined) return ''
  try {
    return JSON.stringify(value, null, 2)
  } catch {
    return String(value)
  }
}

export function extractRows(result: unknown): Record<string, unknown>[] {
  if (!result || typeof result !== 'object') return []
  const obj = result as Record<string, unknown>
  const keys = [
    'items', 'objects', 'results', 'rows', 'terminals', 'grants', 'exports', 'cohorts', 'slots',
    'orders', 'dispenses', 'returns', 'recalls', 'administrations', 'skin_tests', 'approvals',
    'simulations', 'encounters', 'notes', 'versions', 'consults', 'defects', 'alerts', 'reports',
    'specimens', 'charges', 'settlements', 'refunds', 'shifts', 'ledgers',
  ]
  for (const key of keys) {
    const value = obj[key]
    if (Array.isArray(value)) return value.filter((row): row is Record<string, unknown> => !!row && typeof row === 'object')
  }
  return []
}

export function text(value: unknown, fallback = '-'): string {
  if (value === null || value === undefined || value === '') return fallback
  if (typeof value === 'boolean') return value ? '是' : '否'
  return String(value)
}

export function parseJsonField(raw: string, field: string): Record<string, unknown> {
  const parsed: unknown = JSON.parse(raw || '{}')
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    throw new Error(`${field} 必须为 JSON 对象`)
  }
  return parsed as Record<string, unknown>
}
