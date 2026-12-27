<script setup lang="ts">
import { onMounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { patientApi } from '@/api/clinical'
import { aiApi, gatewayApi, twinApi } from '@/api/governance'
import { useCommand } from '@/composables/useCommand'
import { extractRows, parseJsonField, pretty, text } from '@/utils/format'

type TabKey = 'overview' | 'schedule' | 'ops' | 'whatif'
const route = useRoute()
const sectionToTab: Record<string, TabKey> = { home: 'overview', tasks: 'ops', sla: 'schedule' }
const tab = ref<TabKey>(sectionToTab[String(route.meta.section ?? 'home')] ?? 'overview')
watch(() => route.meta.section, (section) => {
  tab.value = sectionToTab[String(section ?? 'home')] ?? 'overview'
})

const cmd = useCommand()
const schedules = ref<Record<string, unknown>[]>([])
const availableSlots = ref<Record<string, unknown>[]>([])
const aiSlots = ref<Record<string, unknown>[]>([])
const simulations = ref<Record<string, unknown>[]>([])
const scheduleQuery = ref({ department_code: '' })
const scheduleForm = ref({
  doctor_id: '', department_code: '', start_at: '', end_at: '', capacity: '10',
  room_id: '', cancel_before_seconds: '0',
})
const slotQuery = ref({ department_code: '', slot_date: '' })
const workerLimit = ref(100)
const circuitKey = ref('')
const snapshotDigest = ref('')
const runSimulationId = ref('')
const simForm = ref({
  scenario_type: 'QUEUE', horizon_min: 60, seed: 42, label: '容量 What-If',
  params: '{"arrival_rate": 24, "service_capacity": 2, "service_time_min": 8}',
})

function refreshSummary() { return cmd.load(() => gatewayApi.summary(), '运营概览已刷新') }

function loadSchedules() {
  const params: Record<string, unknown> = { limit: 100 }
  if (scheduleQuery.value.department_code.trim()) params.department_code = scheduleQuery.value.department_code.trim()
  return cmd.load(async () => {
    const res = await patientApi.listSchedules(params)
    schedules.value = extractRows(res)
    return res
  }, '排班列表已刷新')
}

function publishSchedule() {
  return cmd.run(() => patientApi.publishSchedule({
    ...scheduleForm.value,
    capacity: Number(scheduleForm.value.capacity) || 0,
    cancel_before_seconds: Number(scheduleForm.value.cancel_before_seconds) || 0,
  }), '排班已发布')
}

function querySlots() {
  const params: Record<string, unknown> = { limit: 100 }
  if (slotQuery.value.department_code.trim()) params.department_code = slotQuery.value.department_code.trim()
  if (slotQuery.value.slot_date.trim()) params.slot_date = slotQuery.value.slot_date.trim()
  return cmd.load(async () => {
    const res = await patientApi.availableSlots(params)
    availableSlots.value = extractRows(res)
    return res
  }, '可用号源已刷新')
}

function runWorker() {
  return cmd.run(() => gatewayApi.workerTick({ limit: Number(workerLimit.value) || 100 }), '手工调度巡检已触发')
}

function loadAiSlots() {
  return cmd.load(async () => {
    const res = await aiApi.listSlots()
    aiSlots.value = extractRows(res)
    return res
  }, 'AI 插槽状态已刷新')
}

function slotStatus(row: Record<string, unknown>): string {
  const status = String(row.status || '').trim().toUpperCase()
  if (status) return status
  return row.enabled === true ? 'ENABLED' : 'DISABLED'
}

function slotAction(slotKey: string, row: Record<string, unknown>, action: 'enable' | 'disable') {
  return cmd.run(async () => {
    const payload: Record<string, unknown> = {}
    const version = Number(row.slot_version)
    if (Number.isFinite(version) && version > 0) payload.slot_version = version
    const res = await aiApi.slotAction(slotKey, action, payload)
    const list = await aiApi.listSlots()
    aiSlots.value = extractRows(list)
    return res
  }, action === 'enable' ? 'AI 插槽已启用' : 'AI 插槽已停用')
}

function queryCircuit() {
  return cmd.load(() => aiApi.circuitDetail(circuitKey.value.trim()), '熔断详情已查询')
}

function circuitProbe() {
  return cmd.run(() => aiApi.circuitProbe(circuitKey.value.trim()), '探针已执行')
}

function circuitRecover() {
  return cmd.run(() => aiApi.circuitRecover(circuitKey.value.trim(), { approved: true }), '熔断恢复已提交')
}

function loadSimulations() {
  return cmd.load(async () => {
    const res = await twinApi.listSimulations(20)
    simulations.value = extractRows(res)
    return res
  }, '仿真记录已刷新')
}

function fetchSnapshot() {
  const horizon = Number(simForm.value.horizon_min) || 60
  return cmd.load(async () => {
    const res = await twinApi.snapshot(horizon)
    const digest = res.digest ?? res.snapshot_digest
    snapshotDigest.value = typeof digest === 'string' ? digest : ''
    return res
  }, '快照摘要已获取')
}

function submitSimulation() {
  return cmd.run(async () => {
    if (!snapshotDigest.value) throw new Error('请先获取快照摘要')
    const params = parseJsonField(simForm.value.params, '仿真参数')
    const res = await twinApi.submitSimulation({
      scenario_type: simForm.value.scenario_type,
      params,
      seed: Number(simForm.value.seed) || 0,
      horizon_min: Number(simForm.value.horizon_min) || 60,
      snapshot_digest: snapshotDigest.value,
      baseline_snapshot_digest: snapshotDigest.value,
      label: simForm.value.label,
      purpose: 'WHAT_IF',
    })
    const simId = res.simulation_id ?? res.id
    if (typeof simId === 'string') runSimulationId.value = simId
    return res
  }, 'What-If 仿真已提交并排队')
}

function runSimulation() {
  const id = runSimulationId.value.trim()
  return cmd.run(async () => {
    const res = await twinApi.runSimulation(id, { worker_id: 'frontend-whatif' })
    const list = await twinApi.listSimulations(20)
    simulations.value = extractRows(list)
    return res
  }, '仿真已执行，返回基线对比指标')
}

onMounted(() => {
  if (tab.value === 'overview') void refreshSummary()
  if (tab.value === 'schedule') void loadSchedules()
  if (tab.value === 'ops') {
    void loadAiSlots()
    void loadSimulations()
  }
  if (tab.value === 'whatif') void loadSimulations()
})
</script>

<template>
  <div>
    <h2 class="page-title">dawnHIS 运营</h2>
    <el-alert v-if="cmd.error.value" :title="cmd.error.value" type="error" :closable="false" show-icon class="mb8" />
    <el-alert v-if="cmd.message.value" :title="cmd.message.value" type="success" :closable="false" class="mb8" />
    <pre v-if="cmd.result.value" class="json-box mono">{{ pretty(cmd.result.value) }}</pre>

    <el-tabs v-model="tab" size="small">
      <el-tab-pane label="运营概览" name="overview">
        <el-button size="small" :loading="cmd.busy.value" @click="refreshSummary">刷新运营概览</el-button>
      </el-tab-pane>

      <el-tab-pane label="排班管理与号源 SLA" name="schedule">
        <el-form :inline="true" size="small">
          <el-form-item label="科室"><el-input v-model="scheduleQuery.department_code" style="width: 100px" /></el-form-item>
          <el-form-item>
            <el-button size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value" @click="loadSchedules">刷新排班</el-button>
          </el-form-item>
        </el-form>
        <el-form :inline="true" size="small">
          <el-form-item label="医师 ID"><el-input v-model="scheduleForm.doctor_id" style="width: 220px" /></el-form-item>
          <el-form-item label="科室"><el-input v-model="scheduleForm.department_code" style="width: 90px" /></el-form-item>
          <el-form-item label="开始"><el-input v-model="scheduleForm.start_at" placeholder="ISO-8601" style="width: 180px" /></el-form-item>
          <el-form-item label="结束"><el-input v-model="scheduleForm.end_at" placeholder="ISO-8601" style="width: 180px" /></el-form-item>
          <el-form-item label="容量"><el-input v-model="scheduleForm.capacity" style="width: 65px" /></el-form-item>
          <el-form-item label="诊室"><el-input v-model="scheduleForm.room_id" style="width: 80px" /></el-form-item>
          <el-form-item>
            <el-button type="primary" size="small" :disabled="cmd.busy.value" @click="publishSchedule">发布排班</el-button>
          </el-form-item>
        </el-form>
        <el-table :data="schedules" size="small" border max-height="140">
          <el-table-column label="排班 ID" width="220"><template #default="{ row }">{{ text(row.schedule_id || row.id) }}</template></el-table-column>
          <el-table-column label="科室" width="90"><template #default="{ row }">{{ text(row.department_code) }}</template></el-table-column>
          <el-table-column label="状态" width="100"><template #default="{ row }">{{ text(row.status) }}</template></el-table-column>
          <el-table-column label="开始" min-width="170"><template #default="{ row }">{{ text(row.start_at) }}</template></el-table-column>
          <el-table-column label="版本" width="70"><template #default="{ row }">{{ text(row.version) }}</template></el-table-column>
        </el-table>
        <el-form :inline="true" size="small" class="mt8">
          <el-form-item label="号源科室"><el-input v-model="slotQuery.department_code" style="width: 90px" /></el-form-item>
          <el-form-item label="日期"><el-input v-model="slotQuery.slot_date" placeholder="YYYY-MM-DD" style="width: 120px" /></el-form-item>
          <el-form-item>
            <el-button size="small" :disabled="cmd.busy.value" @click="querySlots">查询可用号源</el-button>
          </el-form-item>
        </el-form>
        <el-table :data="availableSlots" size="small" border max-height="120">
          <el-table-column label="号源 ID" width="220"><template #default="{ row }">{{ text(row.slot_id || row.id) }}</template></el-table-column>
          <el-table-column label="开始" min-width="170"><template #default="{ row }">{{ text(row.start_at) }}</template></el-table-column>
          <el-table-column label="剩余" width="70"><template #default="{ row }">{{ text(row.remaining) }}</template></el-table-column>
          <el-table-column label="可用" width="70"><template #default="{ row }">{{ text(row.available) }}</template></el-table-column>
        </el-table>
      </el-tab-pane>

      <el-tab-pane label="任务调度与 AI 熔断" name="ops">
        <el-form :inline="true" size="small">
          <el-form-item label="批量上限"><el-input-number v-model="workerLimit" :min="1" :max="500" size="small" /></el-form-item>
          <el-form-item>
            <el-button type="primary" size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value" @click="runWorker">
              手动巡检 Worker
            </el-button>
            <el-button size="small" :disabled="cmd.busy.value" @click="loadAiSlots">刷新 AI 插槽</el-button>
          </el-form-item>
          <el-form-item label="插槽键"><el-input v-model="circuitKey" style="width: 150px" /></el-form-item>
          <el-form-item>
            <el-button size="small" :disabled="cmd.busy.value" @click="queryCircuit">查熔断</el-button>
            <el-button size="small" :disabled="cmd.busy.value" @click="circuitProbe">执行服务端探针</el-button>
            <el-button size="small" :disabled="cmd.busy.value" @click="circuitRecover">恢复</el-button>
          </el-form-item>
        </el-form>
        <el-table :data="aiSlots" size="small" border max-height="180">
          <el-table-column label="插槽" min-width="140"><template #default="{ row }">{{ text(row.slot_key) }}</template></el-table-column>
          <el-table-column label="版本" width="70"><template #default="{ row }">{{ text(row.slot_version) }}</template></el-table-column>
          <el-table-column label="状态" width="110"><template #default="{ row }">{{ slotStatus(row) }}</template></el-table-column>
          <el-table-column label="模式" width="110"><template #default="{ row }">{{ text(row.mode) }}</template></el-table-column>
          <el-table-column label="操作" width="150">
            <template #default="{ row }">
              <el-button size="small" :disabled="cmd.busy.value" @click="slotAction(String(row.slot_key), row, 'enable')">启用</el-button>
              <el-button size="small" :disabled="cmd.busy.value" @click="slotAction(String(row.slot_key), row, 'disable')">停用</el-button>
            </template>
          </el-table-column>
        </el-table>
      </el-tab-pane>

      <el-tab-pane label="What-If 仿真" name="whatif">
        <el-form :inline="true" size="small">
          <el-form-item label="场景">
            <el-select v-model="simForm.scenario_type" style="width: 115px">
              <el-option label="QUEUE 队列" value="QUEUE" />
              <el-option label="BED 床位" value="BED" />
              <el-option label="SCHEDULE 排班" value="SCHEDULE" />
            </el-select>
          </el-form-item>
          <el-form-item label="时域(分)"><el-input v-model.number="simForm.horizon_min" style="width: 75px" /></el-form-item>
          <el-form-item label="随机种子"><el-input v-model.number="simForm.seed" style="width: 85px" /></el-form-item>
          <el-form-item label="标签"><el-input v-model="simForm.label" style="width: 150px" /></el-form-item>
          <el-form-item>
            <el-button size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value" @click="fetchSnapshot">
              获取只读快照
            </el-button>
          </el-form-item>
        </el-form>
        <p class="muted mb8">快照摘要：{{ snapshotDigest || '未获取' }}</p>
        <el-form label-width="88px" size="small">
          <el-form-item label="仿真参数 JSON">
            <el-input v-model="simForm.params" type="textarea" :rows="2" placeholder='{"arrival_rate": 24, "service_capacity": 2, "service_time_min": 8}' />
          </el-form-item>
          <el-form-item>
            <el-button type="primary" size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value" @click="submitSimulation">
              提交 What-If 仿真
            </el-button>
            <el-input v-model="runSimulationId" placeholder="仿真运行 ID" style="width: 230px; margin: 0 8px;" />
            <el-button size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value" @click="runSimulation">
              执行并返回基线对比
            </el-button>
            <el-button size="small" :disabled="cmd.busy.value" @click="loadSimulations">刷新仿真记录</el-button>
          </el-form-item>
        </el-form>
        <el-table :data="simulations" size="small" border max-height="150">
          <el-table-column label="运行 ID" width="220"><template #default="{ row }">{{ text(row.simulation_id || row.id) }}</template></el-table-column>
          <el-table-column label="场景" width="100"><template #default="{ row }">{{ text(row.scenario_type) }}</template></el-table-column>
          <el-table-column label="状态" width="110"><template #default="{ row }">{{ text(row.status) }}</template></el-table-column>
          <el-table-column label="标签" min-width="120"><template #default="{ row }">{{ text(row.label) }}</template></el-table-column>
          <el-table-column label="版本" width="70"><template #default="{ row }">{{ text(row.version) }}</template></el-table-column>
        </el-table>
      </el-tab-pane>
    </el-tabs>
  </div>
</template>
