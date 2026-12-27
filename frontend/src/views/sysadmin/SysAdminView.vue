<script setup lang="ts">
import { onMounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { authApi, type DemoAccount, type KernelStaffRow } from '@/api/auth'
import { realtimeApi } from '@/api/realtime'
import { aiApi, gatewayApi, researchApi } from '@/api/governance'
import { useCommand } from '@/composables/useCommand'
import { extractRows, pretty, text } from '@/utils/format'

type TabKey = 'overview' | 'users' | 'terminals' | 'ai' | 'worker' | 'research'
const route = useRoute()
const sectionToTab: Record<string, TabKey> = { home: 'overview', users: 'users', terminals: 'terminals' }
const tab = ref<TabKey>(sectionToTab[String(route.meta.section ?? 'home')] ?? 'overview')
watch(() => route.meta.section, (section) => {
  tab.value = sectionToTab[String(section ?? 'home')] ?? 'overview'
})

const cmd = useCommand()
const terminals = ref<Record<string, unknown>[]>([])
const slots = ref<Record<string, unknown>[]>([])
const accounts = ref<DemoAccount[]>([])
const staffRows = ref<KernelStaffRow[]>([])
const meInfo = ref<unknown>(null)
const exportRows = ref<Record<string, unknown>[]>([])
const approveForm = ref({ export_id: '', decision: 'APPROVE', reason: '', password: '' })
const workerLimit = ref(100)
const terminalTypes = ['ADMIN', 'OPS_DIRECTOR', 'CASHIER', 'OPD_DOC', 'IPD_DOC', 'NURSE_STATION', 'PHARMACY', 'LIS_TECH', 'PACS_TECH', 'KIOSK', 'QUEUE_SCREEN', 'PHARMACY_SCREEN']
const terminalForm = ref({
  terminal_code: '',
  name: '',
  terminal_type: 'ADMIN',
  department_code: '',
  is_active: true,
})

function terminalRows(value: unknown): Record<string, unknown>[] {
  return Array.isArray(value) ? (value as Record<string, unknown>[]) : []
}

function refreshSummary() {
  return cmd.load(() => gatewayApi.summary(), '管理概览已刷新')
}

function loadUsers() {
  return cmd.load(async () => {
    const [me, staff] = await Promise.all([
      authApi.me(),
      authApi.staffList({ limit: 200 }),
    ])
    meInfo.value = me
    staffRows.value = Array.isArray(staff.items) ? staff.items : []
    try {
      const demo = await authApi.demoAccounts()
      accounts.value = demo.demo_mode ? demo.accounts : []
    } catch {
      accounts.value = []
    }
    return { staff: staffRows.value, demo_mode: accounts.value.length > 0, accounts: accounts.value, me }
  }, '人员与角色信息已加载')
}

function loadTerminals() {
  return cmd.load(async () => {
    const res = await realtimeApi.listTerminals()
    terminals.value = terminalRows(res.terminals)
    return res
  }, '终端列表已刷新')
}

function enrollTerminal() {
  return cmd.run(async () => {
    const payload: Record<string, unknown> = { ...terminalForm.value }
    if (!terminalForm.value.department_code.trim()) delete payload.department_code
    const res = await realtimeApi.enrollTerminal(payload)
    const list = await realtimeApi.listTerminals()
    terminals.value = terminalRows(list.terminals)
    return res
  }, '终端登记成功')
}

function loadSlots() {
  return cmd.load(async () => {
    const res = await aiApi.listSlots()
    slots.value = extractRows(res)
    return res
  }, 'AI 插槽概览已加载')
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
    slots.value = extractRows(list)
    return res
  }, action === 'enable' ? 'AI 插槽已启用' : 'AI 插槽已停用')
}

function circuitDetail(slotKey: string) {
  return cmd.run(() => aiApi.circuitDetail(slotKey), 'AI 熔断状态已查询')
}

function circuitProbe(slotKey: string) {
  return cmd.run(() => aiApi.circuitProbe(slotKey), '探针已执行')
}

function circuitRecover(slotKey: string) {
  return cmd.run(() => aiApi.circuitRecover(slotKey, { approved: true }), '恢复信号已提交')
}

function loadExports() {
  return cmd.load(async () => {
    const res = await researchApi.listExports({})
    exportRows.value = extractRows(res)
    return res
  }, '科研导出申请列表已刷新')
}

function approveExport() {
  const password = approveForm.value.password
  approveForm.value.password = ''
  return cmd.run(() => researchApi.approveExport(approveForm.value.export_id, {
    decision: approveForm.value.decision,
    reason: approveForm.value.reason,
    password,
  }), '审批决定已提交')
}

function runWorker() {
  return cmd.run(() => gatewayApi.workerTick({ limit: Number(workerLimit.value) || 100 }), '手工 worker 巡检已触发')
}

onMounted(() => {
  if (tab.value === 'overview') void refreshSummary()
  if (tab.value === 'terminals') void loadTerminals()
  if (tab.value === 'users') void loadUsers()
  if (tab.value === 'research') void loadExports()
})
</script>

<template>
  <div>
    <h2 class="page-title">dawnHIS 系统管理</h2>
    <el-alert v-if="cmd.error.value" :title="cmd.error.value" type="error" :closable="false" show-icon class="mb8" />
    <el-alert v-if="cmd.message.value" :title="cmd.message.value" type="success" :closable="false" class="mb8" />
    <pre v-if="cmd.result.value" class="json-box mono">{{ pretty(cmd.result.value) }}</pre>

    <el-tabs v-model="tab" size="small">
      <el-tab-pane label="管理概览" name="overview">
        <el-space>
          <el-button size="small" :loading="cmd.busy.value" @click="refreshSummary">刷新聚合概览</el-button>
        </el-space>
      </el-tab-pane>

      <el-tab-pane label="用户与角色" name="users">
        <el-button size="small" :loading="cmd.loading.value" @click="loadUsers">加载人员与角色</el-button>
        <el-table v-if="staffRows.length" :data="staffRows" size="small" border class="mt8">
          <el-table-column prop="username" label="账号" width="150" />
          <el-table-column prop="display_name" label="显示名" min-width="120" />
          <el-table-column prop="role" label="角色" width="140" />
          <el-table-column prop="department_code" label="科室" width="90" />
          <el-table-column prop="license_no" label="执业证号" min-width="130" />
          <el-table-column label="启用" width="70">
            <template #default="{ row }">{{ row.is_active ? '是' : '否' }}</template>
          </el-table-column>
        </el-table>
        <el-table v-if="accounts.length" :data="accounts" size="small" border class="mt8">
          <el-table-column prop="username" label="演示账号" width="150" />
          <el-table-column prop="role" label="角色" width="150" />
          <el-table-column prop="display_name" label="显示名" min-width="140" />
          <el-table-column prop="is_active" label="启用" width="80">
            <template #default="{ row }">{{ row.is_active ? '是' : '否' }}</template>
          </el-table-column>
        </el-table>
        <el-descriptions v-if="meInfo" :column="2" border size="small" class="mt8">
          <el-descriptions-item label="当前账号">{{ (meInfo as any).username }}</el-descriptions-item>
          <el-descriptions-item label="当前角色">{{ (meInfo as any).role_display }}</el-descriptions-item>
          <el-descriptions-item label="员工编号">{{ (meInfo as any).staff_no }}</el-descriptions-item>
          <el-descriptions-item label="科室">{{ (meInfo as any).department_id || '未绑定' }}</el-descriptions-item>
        </el-descriptions>
      </el-tab-pane>

      <el-tab-pane label="终端管理" name="terminals">
        <el-button size="small" :loading="cmd.busy.value" @click="loadTerminals">刷新终端列表</el-button>
        <el-form :inline="true" size="small" class="mt8">
          <el-form-item label="终端编码"><el-input v-model="terminalForm.terminal_code" style="width: 130px" /></el-form-item>
          <el-form-item label="名称"><el-input v-model="terminalForm.name" style="width: 130px" /></el-form-item>
          <el-form-item label="类型">
            <el-select v-model="terminalForm.terminal_type" style="width: 150px">
              <el-option v-for="item in terminalTypes" :key="item" :label="item" :value="item" />
            </el-select>
          </el-form-item>
          <el-form-item label="科室"><el-input v-model="terminalForm.department_code" style="width: 100px" /></el-form-item>
          <el-form-item>
            <el-button type="primary" size="small" :disabled="cmd.busy.value" @click="enrollTerminal">登记终端</el-button>
          </el-form-item>
        </el-form>
        <el-table :data="terminals" size="small" border>
          <el-table-column prop="terminal_code" label="终端编码" width="130" />
          <el-table-column prop="name" label="名称" min-width="120" />
          <el-table-column prop="terminal_type" label="类型" width="140" />
          <el-table-column prop="department_code" label="科室" width="100" />
          <el-table-column label="自助终端" width="70"><template #default="{ row }">{{ text(row.is_public) }}</template></el-table-column>
          <el-table-column label="启用" width="70"><template #default="{ row }">{{ text(row.is_active) }}</template></el-table-column>
          <el-table-column label="最后心跳" min-width="170"><template #default="{ row }">{{ text(row.last_seen_at) }}</template></el-table-column>
        </el-table>
      </el-tab-pane>

      <el-tab-pane label="AI 插槽与熔断" name="ai">
        <el-button size="small" :loading="cmd.loading.value" @click="loadSlots">刷新 AI 插槽</el-button>
        <el-table :data="slots" size="small" border class="mt8">
          <el-table-column label="插槽" min-width="160"><template #default="{ row }">{{ text(row.slot_key) }}</template></el-table-column>
          <el-table-column label="版本" width="70"><template #default="{ row }">{{ text(row.slot_version) }}</template></el-table-column>
          <el-table-column label="状态" width="100"><template #default="{ row }">{{ slotStatus(row) }}</template></el-table-column>
          <el-table-column label="模式" width="100"><template #default="{ row }">{{ text(row.mode) }}</template></el-table-column>
          <el-table-column label="操作" min-width="270">
            <template #default="{ row }">
              <el-space :size="4">
                <el-button size="small" :disabled="cmd.busy.value" @click="slotAction(String(row.slot_key), row, 'enable')">启用</el-button>
                <el-button size="small" :disabled="cmd.busy.value" @click="slotAction(String(row.slot_key), row, 'disable')">停用</el-button>
                <el-button size="small" :disabled="cmd.busy.value" @click="circuitDetail(String(row.slot_key))">熔断查询</el-button>
                <el-button size="small" :disabled="cmd.busy.value" @click="circuitProbe(String(row.slot_key))">执行服务端探针</el-button>
                <el-button size="small" :disabled="cmd.busy.value" @click="circuitRecover(String(row.slot_key))">恢复</el-button>
              </el-space>
            </template>
          </el-table-column>
        </el-table>
      </el-tab-pane>

      <el-tab-pane label="科研导出审批" name="research">
        <el-button size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value" @click="loadExports">刷新导出申请</el-button>
        <el-table :data="exportRows" size="small" border max-height="160" class="mt8">
          <el-table-column label="导出 ID" width="230"><template #default="{ row }">{{ text(row.export_id || row.id) }}</template></el-table-column>
          <el-table-column label="状态" width="130"><template #default="{ row }">{{ text(row.status) }}</template></el-table-column>
          <el-table-column label="格式" width="80"><template #default="{ row }">{{ text(row.format) }}</template></el-table-column>
          <el-table-column label="版本" width="70"><template #default="{ row }">{{ text(row.version) }}</template></el-table-column>
          <el-table-column label="选择"><template #default="{ row }"><el-button size="small" @click="approveForm.export_id = String(row.export_id || row.id)">选中</el-button></template></el-table-column>
        </el-table>
        <el-form :inline="true" size="small" class="mt8">
          <el-form-item label="导出 ID"><el-input v-model="approveForm.export_id" style="width: 230px" /></el-form-item>
          <el-form-item label="决定">
            <el-select v-model="approveForm.decision" style="width: 120px">
              <el-option label="批准 APPROVE" value="APPROVE" />
              <el-option label="拒绝 REJECT" value="REJECT" />
            </el-select>
          </el-form-item>
          <el-form-item label="审批意见"><el-input v-model="approveForm.reason" style="width: 150px" /></el-form-item>
          <el-form-item label="重认证口令"><el-input v-model="approveForm.password" type="password" show-password autocomplete="off" style="width: 130px" /></el-form-item>
          <el-form-item><el-button size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value" @click="approveExport">提交审批</el-button></el-form-item>
        </el-form>
      </el-tab-pane>

      <el-tab-pane label="手动巡检 Worker" name="worker">
        <el-form :inline="true" size="small">
          <el-form-item label="批量上限"><el-input-number v-model="workerLimit" :min="1" :max="500" size="small" /></el-form-item>
          <el-form-item>
            <el-button type="primary" size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value" @click="runWorker">
              触发 Worker 巡检
            </el-button>
          </el-form-item>
        </el-form>
      </el-tab-pane>
    </el-tabs>
  </div>
</template>
