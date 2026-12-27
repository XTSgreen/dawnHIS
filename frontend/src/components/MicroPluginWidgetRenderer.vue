<script setup lang="ts">
const props = defineProps<{ widgets: Record<string, unknown>[] }>()

interface TrendRow { code: string; name: string; latest: string; trend: string; flag: string }

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? value as Record<string, unknown> : {}
}

function formatValue(value: unknown, unit = ''): string {
  if (value === null || value === undefined || value === '') return '暂无数据'
  const num = typeof value === 'number'
    ? (Number.isInteger(value) ? String(value) : String(Number(value.toFixed(2))))
    : String(value)
  return unit ? `${num} ${unit}` : num
}

function pointTime(value: unknown): string {
  const raw = String(value ?? '')
  return raw.length >= 16 ? raw.slice(5, 16).replace('T', ' ') : (raw || '-')
}

function trendRows(widget: Record<string, unknown>): TrendRow[] {
  const series = asRecord(widget.series)
  return Object.entries(series).map(([code, raw]) => {
    const points = Array.isArray(raw) ? raw.map((item) => asRecord(item)) : []
    const last = points[points.length - 1] ?? {}
    const unit = String(last.unit ?? points[0]?.unit ?? '')
    const trend = points.map((point) => {
      const flag = point.abnormal_flag ? `(${String(point.abnormal_flag)})` : ''
      return `${pointTime(point.collected_at ?? point.observed_at)} ${String(point.value ?? '-')}${flag}`
    }).join(' → ') || '-'
    return {
      code,
      name: String(last.name ?? points[0]?.name ?? code),
      latest: formatValue(last.value, unit),
      trend,
      flag: String(last.abnormal_flag ?? ''),
    }
  })
}

function metricValue(widget: Record<string, unknown>): string {
  return formatValue(widget.value, String(widget.unit ?? ''))
}

function activeAlerts(widget: Record<string, unknown>): Record<string, unknown>[] {
  const raw = widget.active_alerts
  return Array.isArray(raw) ? raw.map((item) => asRecord(item)) : []
}

function alertType(severity: unknown): 'error' | 'warning' | 'info' | 'success' {
  const value = String(severity ?? '').toUpperCase()
  if (value === 'HIGH' || value === 'CRITICAL' || value === 'ERROR') return 'error'
  if (value === 'WARN' || value === 'WARNING' || value === 'MEDIUM') return 'warning'
  return 'info'
}
</script>

<template>
  <div class="stack">
    <template v-for="(widget, index) in props.widgets" :key="String(widget.id || widget.key || index)">
      <el-card v-if="widget.type === 'metric_card'" shadow="never" :body-style="{ padding: '8px 12px' }">
        <span class="muted">{{ String(widget.title || widget.label || '指标') }}</span>
        <strong class="mt8" style="display: block">{{ metricValue(widget) }}</strong>
      </el-card>

      <div v-else-if="widget.type === 'trend_table'">
        <div class="muted mb8">{{ String(widget.title || '检验趋势') }}</div>
        <el-table :data="trendRows(widget)" size="small" border>
          <el-table-column prop="name" label="项目" width="110" />
          <el-table-column prop="latest" label="最新值" width="130" />
          <el-table-column prop="trend" label="趋势轨迹" min-width="220" />
        </el-table>
      </div>

      <div v-else-if="widget.type === 'alert_banner'">
        <div class="muted mb8">{{ String(widget.title || '安全提醒') }}</div>
        <el-alert
          v-for="(alert, alertIndex) in activeAlerts(widget)"
          :key="String(alert.key || alertIndex)"
          :type="alertType(alert.severity || alert.level)"
          :title="`${String(alert.title || alert.name || '预警')}：${String(alert.message || '')}`"
          :closable="false"
          show-icon
          class="mb8"
        />
        <el-tag v-if="activeAlerts(widget).length === 0" size="small" type="success" effect="plain">
          未触发预警
        </el-tag>
      </div>

      <el-card v-else-if="widget.type === 'draft_action'" shadow="never" :body-style="{ padding: '8px 12px' }">
        <el-space wrap>
          <el-tag size="small" type="warning" effect="plain">候选草稿动作</el-tag>
          <strong>{{ String(widget.title || widget.label || '草稿动作') }}</strong>
        </el-space>
      </el-card>
    </template>
  </div>
</template>
