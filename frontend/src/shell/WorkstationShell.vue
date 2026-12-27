<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { useSessionStore } from '@/stores/session'
import { useRealtimeStore } from '@/stores/realtime'
import { usePatientContextStore } from '@/stores/patientContext'
import { ROUTE_LABELS } from '@/router/access'
import { errorMessage } from '@/utils/format'
import { dispatchRealtimeEvent } from '@/realtime/eventBus'
import MicroPluginDrawer from '@/components/MicroPluginDrawer.vue'

const route = useRoute()
const router = useRouter()
const session = useSessionStore()
const realtime = useRealtimeStore()
const patientContext = usePatientContextStore()
const microPluginDrawerOpen = ref(false)
const canOpenMicroPlugins = computed(() =>
  session.isAuthenticated
  && ['outpatient_doc', 'inpatient_doc', 'medical_director', 'sys_admin']
    .includes(String(session.role || '')),
)

const menuItems = computed(() =>
  (session.workstationConfig?.routes ?? []).map((path) => ({
    path,
    label: ROUTE_LABELS[path] ?? path,
  })),
)
const ROLE_TITLES: Record<string, string> = {
  sys_admin: '系统管理',
  sec_auditor: '安全审计',
  front_desk: '收费',
  outpatient_doc: '门诊医生',
  inpatient_doc: '住院医生',
  nurse: '护士站',
  pharmacist: '药房',
  technician: '医技',
  ops_director: '运营',
  researcher: '科研',
}
const currentRoleLabel = computed(() => ROLE_TITLES[String(session.role || '')] || session.roleLabel || '')
const sseTagType = computed(() => {
  if (realtime.connection === 'OPEN') return 'success'
  if (realtime.connection === 'CONNECTING' || realtime.connection === 'RESYNCING') return 'warning'
  if (realtime.connection === 'CLOSED') return 'danger'
  return 'info'
})

const ackPassword = ref('')
const ackOpinion = ref('')
const ackBusy = ref(false)
const ackError = ref('')
const deferredUntil = ref(0)
const tick = ref(Date.now())
let tickTimer: number | null = null

const isPhysician = computed(() => session.role === 'outpatient_doc' || session.role === 'inpatient_doc')
const unackedList = computed(() => realtime.unackedCriticals)
const currentAlert = computed(() => unackedList.value[0] ?? null)
const criticalDialogVisible = computed(() => Boolean(currentAlert.value) && tick.value >= deferredUntil.value)

watch(
  () => currentAlert.value?.id,
  () => {
    ackPassword.value = ''
    ackError.value = ''
    deferredUntil.value = 0
    tick.value = Date.now()
  },
)
watch(
  () => session.isAuthenticated,
  (authenticated) => {
    if (!authenticated) void router.replace({ name: 'login' })
  },
)

onMounted(() => {
  if (!session.isAuthenticated) {
    void router.replace({ name: 'login' })
    return
  }
  void session.ensureRealtime().catch((err: unknown) => ElMessage.error(errorMessage(err)))
  tickTimer = window.setInterval(() => {
    tick.value = Date.now()
  }, 5000)
})

onUnmounted(() => {
  if (tickTimer !== null) window.clearInterval(tickTimer)
  ackPassword.value = ''
})

function onSelect(path: string): void {
  if (path !== route.path) void router.push(path)
}

async function handleLogout(): Promise<void> {
  ackPassword.value = ''
  ackOpinion.value = ''
  patientContext.clearContext()
  await session.logout()
  await router.replace({ name: 'login' })
}

function deferReminder(): void {
  deferredUntil.value = Date.now() + 120000
  tick.value = Date.now()
  ackPassword.value = ''
  ackError.value = ''
  ElMessage.warning('危急值保持待确认，2 分钟后将再次置顶提醒')
}

async function submitAck(): Promise<void> {
  const alert = currentAlert.value
  if (!alert || ackBusy.value) return
  if (!ackPassword.value) {
    ackError.value = '请输入本人登录口令'
    return
  }
  if (!ackOpinion.value.trim()) {
    ackError.value = '请填写确认意见'
    return
  }
  const password = ackPassword.value
  ackPassword.value = ''
  ackBusy.value = true
  ackError.value = ''
  const result = await realtime.acknowledge(alert.id, {
    password,
    opinion: ackOpinion.value,
  })
  ackBusy.value = false
  if (result.ok) {
    ackOpinion.value = ''
    deferredUntil.value = 0
    ElMessage.success('危急值已确认')
  } else {
    ackError.value = result.message || '确认失败，告警保持待确认'
  }
  void realtime.heartbeatNow()
}

async function recordDelivery(): Promise<void> {
  const alert = currentAlert.value
  if (!alert || ackBusy.value) return
  ackBusy.value = true
  ackError.value = ''
  await realtime.sendDeliveryReceipt(alert.id)
  ackBusy.value = false
  if (alert.deliveredReceipt) ElMessage.success('已提交送达回执，仍保持待医师确认')
  else ackError.value = '送达回执提交失败，告警保持未确认'
}

async function onMicroPluginDraftApplied(): Promise<void> {
  if (!patientContext.activeEncounterId && !patientContext.activePatientId) return
  dispatchRealtimeEvent('MICRO_PLUGIN_DRAFT_APPLIED', 0)
  await patientContext.refreshCurrent()
}
</script>

<template>
  <el-container class="shell">
    <el-header height="42px" class="shell-header">
      <el-space :size="8">
        <strong>dawnHIS {{ currentRoleLabel }}</strong>
        <el-tag size="small" effect="plain">{{ session.user?.display_name }} / {{ session.roleLabel }}</el-tag>
        <el-tag size="small" effect="plain">科室 {{ session.terminalSession?.departmentCode || session.user?.department_id || '未绑定' }}</el-tag>
        <el-tag size="small" :type="sseTagType" effect="plain">SSE {{ realtime.connectionLabel }}</el-tag>
        <el-button v-if="canOpenMicroPlugins" size="small" plain @click="microPluginDrawerOpen = true">
          临床微插件
        </el-button>
        <el-button
          size="small"
          :type="realtime.unackedCount > 0 ? 'danger' : 'default'"
          :disabled="realtime.unackedCount === 0"
          @click="deferredUntil = 0; tick = Date.now()"
        >
          未确认危急值 {{ realtime.unackedCount }}
        </el-button>
      </el-space>
      <el-space :size="8">
        <el-button size="small" @click="handleLogout">退出登录</el-button>
      </el-space>
    </el-header>

    <el-container>
      <el-aside width="164px" class="shell-aside">
        <el-menu :default-active="route.path" @select="onSelect">
          <el-menu-item v-for="item in menuItems" :key="item.path" :index="item.path">
            {{ item.label }}
          </el-menu-item>
        </el-menu>
      </el-aside>
      <el-main class="shell-main">
        <router-view />
      </el-main>
    </el-container>

    <el-footer height="30px" class="shell-footer">
      <span>
        终端 {{ session.terminalSession?.terminalCode || '-' }} · 在线终端 {{ realtime.onlineCount }}/{{ realtime.totalTerminals }}
        · 最后事件序号 {{ realtime.lastSeq }} · 重同步 {{ realtime.resyncCount }} 次 · 待确认 {{ realtime.unackedCount }}
      </span>
      <span v-if="realtime.lastError" class="danger">{{ realtime.lastError }}</span>
    </el-footer>

    <el-dialog
      :model-value="criticalDialogVisible"
      title="危急值确认"
      width="580px"
      :close-on-click-modal="false"
      :close-on-press-escape="false"
      :show-close="false"
      append-to-body
    >
      <template v-if="currentAlert">
        <el-alert
          type="error"
          :closable="false"
          show-icon
          class="mb8"
          :title="`待确认危急值 ${unackedList.length} 条 · 级别 ${currentAlert.priority}`"
        />
        <el-descriptions :column="1" border size="small">
          <el-descriptions-item label="告警标识">{{ currentAlert.id }}</el-descriptions-item>
          <el-descriptions-item label="摘要">{{ currentAlert.summary }}</el-descriptions-item>
          <el-descriptions-item label="接收时间">{{ currentAlert.receivedAt }}</el-descriptions-item>
          <el-descriptions-item label="事件序号">{{ currentAlert.eventSeq ?? '-' }}</el-descriptions-item>
          <el-descriptions-item label="送达回执">
            {{ currentAlert.deliveredReceipt ? '已送达' : '待提交送达回执' }}
          </el-descriptions-item>
          <el-descriptions-item label="确认状态">
            {{ currentAlert.status }}{{ currentAlert.lastError ? ` · ${currentAlert.lastError}` : '' }}
          </el-descriptions-item>
        </el-descriptions>

        <el-alert v-if="ackError" :title="ackError" type="error" :closable="false" class="mt8" />

        <template v-if="isPhysician">
          <el-form label-width="88px" size="small" class="mt8" @submit.prevent="submitAck">
            <el-form-item label="独立重认证">
              <el-input
                v-model="ackPassword"
                type="password"
                show-password
                autocomplete="off"
                placeholder="输入本人登录口令"
              />
            </el-form-item>
            <el-form-item label="确认意见">
              <el-input v-model="ackOpinion" type="textarea" :rows="2" placeholder="填写确认意见" />
            </el-form-item>
            <el-form-item>
              <el-button type="danger" size="small" :loading="ackBusy" :disabled="ackBusy" @click="submitAck">
                确认危急值并刷新
              </el-button>
              <el-button size="small" :disabled="ackBusy || currentAlert.deliveredReceipt" @click="recordDelivery">
                提交送达回执
              </el-button>
            </el-form-item>
          </el-form>
        </template>
        <template v-else>
          <el-alert
            class="mt8"
            type="warning"
            :closable="false"
            title="当前岗位不可确认"
          />
          <el-space class="mt8">
            <el-button size="small" :disabled="ackBusy || currentAlert.deliveredReceipt" @click="recordDelivery">
              提交送达回执
            </el-button>
            <el-button size="small" type="warning" :disabled="ackBusy" @click="deferReminder">
              保持待确认
            </el-button>
          </el-space>
        </template>

        <el-divider content-position="left">全部未确认 {{ unackedList.length }}</el-divider>
        <el-table :data="unackedList" size="small" border max-height="180">
          <el-table-column prop="summary" label="摘要" min-width="160" />
          <el-table-column prop="priority" label="级别" width="80" />
          <el-table-column prop="status" label="状态" width="90" />
          <el-table-column label="已送达" width="80">
            <template #default="{ row }">{{ row.deliveredReceipt ? '是' : '否' }}</template>
          </el-table-column>
        </el-table>
      </template>
    </el-dialog>

    <MicroPluginDrawer v-model="microPluginDrawerOpen" @draft-applied="onMicroPluginDraftApplied" />
  </el-container>
</template>
