<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { readIdCard } from '@/api/hwBridge'
import { publicApi, type PublicSlot } from '@/api/publicClient'
import { useCommand } from '@/composables/useCommand'
import { pretty, text } from '@/utils/format'

const IDLE_RESET_MS = 60000
const DEMO_SYNTHETIC_ID = '11010519491231002X'
const cmd = useCommand()
const identityToken = ref('')
const fingerprint = ref('')
const name = ref('')
const birthDate = ref('')
const sex = ref('M')
const idType = ref('NATIONAL_ID')
const issuer = ref('CN')
const idNo = ref('')
const departmentCode = ref('')
const slotDate = ref('')
const slots = ref<PublicSlot[]>([])
const selectedSlotId = ref('')
const patientId = ref('')
const holdId = ref('')
const holdToken = ref('')
const holdExpiresAt = ref('')
const ticketNo = ref('')
const resultCard = ref<{
  ticketNo: string; ticketId: string; encounterId: string; departmentCode: string; slotHint: string
} | null>(null)
let idleTimer: ReturnType<typeof setTimeout> | undefined

const step = computed(() => (resultCard.value ? 3 : holdId.value ? 2 : patientId.value ? 1 : 0))

function pickId(res: Record<string, unknown>, keys: string[]): string {
  for (const key of keys) {
    const value = res[key]
    if (typeof value === 'string' && value) return value
  }
  const nested = res.patient
  if (nested && typeof nested === 'object') {
    const record = nested as Record<string, unknown>
    for (const key of keys) {
      if (typeof record[key] === 'string' && record[key]) return record[key] as string
    }
  }
  return ''
}

function armIdleTimer(): void {
  if (idleTimer !== undefined) clearTimeout(idleTimer)
  idleTimer = setTimeout(() => {
    resetAll()
  }, IDLE_RESET_MS)
}

function clearPatientPii(): void {
  identityToken.value = ''
  fingerprint.value = ''
  name.value = ''
  birthDate.value = ''
  sex.value = ''
  idType.value = 'NATIONAL_ID'
  issuer.value = 'CN'
  idNo.value = ''
  departmentCode.value = ''
  slotDate.value = ''
  slots.value = []
  selectedSlotId.value = ''
  patientId.value = ''
  holdId.value = ''
  holdToken.value = ''
  holdExpiresAt.value = ''
  ticketNo.value = ''
}

function resetAll(): void {
  clearPatientPii()
  resultCard.value = null
  cmd.error.value = ''
  cmd.message.value = ''
  cmd.result.value = null
  armIdleTimer()
}

function matchOrRegister() {
  return cmd.run(async () => {
    if (!identityToken.value.trim() || !fingerprint.value.trim()) {
      throw new Error('请填写身份令牌与设备指纹')
    }
    if (!idNo.value.trim() || !name.value.trim()) throw new Error('请填写证件号与姓名')
    const res = await publicApi.matchOrRegister({
      channel: 'SELF_SERVICE',
      identifiers: [{
        id_type: idType.value.trim() || 'NATIONAL_ID',
        value: idNo.value.trim(),
        issuer: idType.value.trim() === 'PHONE' ? '' : (issuer.value.trim() || 'CN'),
      }],
      name: name.value.trim(),
      birth_date: birthDate.value.trim(),
      sex: sex.value.trim(),
      department_code: departmentCode.value.trim(),
      identity_token: identityToken.value.trim(),
      device_fingerprint: fingerprint.value.trim(),
    }, identityToken.value, fingerprint.value)
    const id = pickId(res, ['patient_id', 'id'])
    if (id) patientId.value = id
    return res
  }, '身份匹配完成').finally(armIdleTimer)
}

function clearCardIdentity(keepToken = false): void {
  if (!keepToken) identityToken.value = ''
  name.value = ''
  birthDate.value = ''
  sex.value = ''
  idType.value = 'NATIONAL_ID'
  issuer.value = 'CN'
  idNo.value = ''
  patientId.value = ''
}

function simulateCardRead() {
  return cmd.run(async () => {
    try {
      if (!fingerprint.value.trim()) throw new Error('请先填写设备指纹')
      const card = await readIdCard()
      clearCardIdentity()
      if (card.simulated === false) identityToken.value = ''
      const info = card.result
      const str = (key: string) => (typeof info[key] === 'string' ? info[key] as string : '')
      if (str('name')) name.value = str('name')
      if (str('birth_date')) birthDate.value = str('birth_date')
      if (str('sex')) sex.value = str('sex')
      if (str('id_type')) idType.value = str('id_type')
      if (str('issuer')) issuer.value = str('issuer')
      const rawId = str('id_no')
      if (rawId && !rawId.includes('*')) idNo.value = rawId
      else if (!idNo.value.trim() && card.simulated) idNo.value = DEMO_SYNTHETIC_ID
      if (!name.value.trim() || !idNo.value.trim()) throw new Error('读卡信息缺少姓名或证件号，请手动补充')
      if (card.simulated) {
        const res = await publicApi.demoCardToken({
          device_fingerprint: fingerprint.value.trim(),
          name: name.value.trim(),
          id_no: idNo.value.trim(),
          id_type: idType.value.trim() || 'NATIONAL_ID',
          issuer: issuer.value.trim() || 'CN',
          ...(birthDate.value.trim() ? { birth_date: birthDate.value.trim() } : {}),
          sex: sex.value.trim() || 'M',
        })
        const token = res.identity_token ?? res.token
        if (typeof token !== 'string' || !token) throw new Error('读卡响应缺少身份令牌')
        identityToken.value = token
      } else {
        const realToken = str('identity_token') || str('token')
        if (realToken) identityToken.value = realToken
      }
      return {
        bridge: { channel: card.channel, simulated: card.simulated }, card: info,
        token_issued: Boolean(identityToken.value.trim()),
      }
    } catch (err) {
      clearCardIdentity()
      if ((err as { status?: number } | null)?.status === 403) {
        throw new Error('当前为生产模式，请使用实体读卡器')
      }
      throw err
    }
  }, '读卡完成').finally(armIdleTimer)
}

function querySlots() {
  return cmd.load(async () => {
    if (!identityToken.value.trim()) throw new Error('请先填写身份令牌')
    const res = await publicApi.availableSlots({
      department_code: departmentCode.value.trim() || undefined,
      slot_date: slotDate.value.trim() || undefined,
      limit: 50,
    }, identityToken.value, fingerprint.value)
    slots.value = Array.isArray(res.results) ? res.results : []
    if (!slots.value.some((slot) => slot.slot_id === selectedSlotId.value)) selectedSlotId.value = ''
    return res
  }, '可预约号源已刷新').finally(armIdleTimer)
}

function holdSelectedSlot() {
  return cmd.run(async () => {
    if (!patientId.value) throw new Error('请先完成身份匹配/建档')
    if (!selectedSlotId.value) throw new Error('请先选择排班时段')
    const res = await publicApi.holdSlot(selectedSlotId.value, {
      patient_id: patientId.value,
      channel: 'SELF_SERVICE',
      hold_ttl_seconds: 300,
      identity_token: identityToken.value.trim(),
      device_fingerprint: fingerprint.value.trim(),
    }, identityToken.value, fingerprint.value)
    holdId.value = typeof res.hold_id === 'string' ? res.hold_id : ''
    holdToken.value = typeof res.hold_token === 'string' ? res.hold_token : ''
    holdExpiresAt.value = typeof res.expires_at === 'string' ? res.expires_at : ''
    return res
  }, '号源预占成功').finally(armIdleTimer)
}

function confirmRegistration() {
  return cmd.run(async () => {
    if (!holdId.value || !holdToken.value) throw new Error('请先完成号源预占')
    const selected = slots.value.find((slot) => slot.slot_id === selectedSlotId.value)
    const deptLabel = departmentCode.value.trim()
    const slotHint = selected
      ? `${selected.slot_date || ''} ${selected.start_at || ''} - ${selected.end_at || ''}`.trim()
      : (slotDate.value.trim() || '-')
    const res = await publicApi.bookRegistration({
      hold_id: holdId.value,
      hold_token: holdToken.value,
      encounter_mode: 'OUTPATIENT',
      department_code: deptLabel,
      identity_token: identityToken.value.trim(),
      device_fingerprint: fingerprint.value.trim(),
    }, identityToken.value, fingerprint.value)
    const ticket = res.ticket_no
    const safeTicket = typeof ticket === 'string' || typeof ticket === 'number' ? String(ticket) : ''
    const ticketId = typeof res.ticket_id === 'string' ? res.ticket_id : ''
    const encounterId = typeof res.encounter_id === 'string' ? res.encounter_id : ''
    ticketNo.value = safeTicket
    resultCard.value = { ticketNo: safeTicket, ticketId, encounterId, departmentCode: deptLabel, slotHint }
    clearPatientPii()
    return {
      ticket_no: safeTicket, ticket_id: ticketId, encounter_id: encounterId,
      department_code: deptLabel, slot_hint: slotHint,
    }
  }, '挂号成功').finally(armIdleTimer)
}

onMounted(() => {
  armIdleTimer()
})
onUnmounted(() => {
  if (idleTimer !== undefined) clearTimeout(idleTimer)
  clearPatientPii()
  resultCard.value = null
})
</script>

<template>
  <div style="max-width: 980px; margin: 16px auto; padding: 0 12px;" @input="armIdleTimer" @change="armIdleTimer" @click="armIdleTimer">
    <h1 class="page-title" style="font-size: 17px;">dawnHIS 挂号机</h1>

    <el-alert v-if="cmd.error.value" :title="cmd.error.value" type="error" :closable="false" show-icon class="mb8" />
    <el-alert v-if="cmd.message.value" :title="cmd.message.value" type="success" :closable="false" class="mb8" />
    <el-steps :active="step" finish-status="success" simple class="mb8">
      <el-step title="身份核验" />
      <el-step title="号源查询与预占" />
      <el-step title="确认取号" />
    </el-steps>

    <el-divider content-position="left">1. 身份核验</el-divider>
    <el-form :inline="true" size="small">
      <el-form-item label="身份令牌">
        <el-input v-model="identityToken" type="password" show-password autocomplete="off" placeholder="身份令牌" style="width: 200px" />
      </el-form-item>
      <el-form-item label="设备指纹"><el-input v-model="fingerprint" autocomplete="off" style="width: 170px" /></el-form-item>
      <el-form-item label="证件类型">
        <el-select v-model="idType" style="width: 135px">
          <el-option label="NATIONAL_ID" value="NATIONAL_ID" />
          <el-option label="CN_ID" value="CN_ID" />
          <el-option label="PASSPORT" value="PASSPORT" />
          <el-option label="PHONE" value="PHONE" />
        </el-select>
      </el-form-item>
      <el-form-item label="签发方"><el-input v-model="issuer" autocomplete="off" style="width: 65px" /></el-form-item>
      <el-form-item label="证件号"><el-input v-model="idNo" autocomplete="off" style="width: 180px" /></el-form-item>
      <el-form-item label="姓名"><el-input v-model="name" autocomplete="off" style="width: 100px" /></el-form-item>
      <el-form-item label="出生日期"><el-input v-model="birthDate" placeholder="YYYY-MM-DD" style="width: 115px" /></el-form-item>
      <el-form-item label="性别"><el-input v-model="sex" style="width: 55px" /></el-form-item>
      <el-form-item label="挂号科室"><el-input v-model="departmentCode" style="width: 90px" /></el-form-item>
      <el-form-item>
        <el-button size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value" @click="simulateCardRead">
          刷卡
        </el-button>
        <el-button type="primary" size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value" @click="matchOrRegister">
          身份匹配
        </el-button>
      </el-form-item>
    </el-form>
    <el-descriptions v-if="patientId" :column="2" border size="small" class="mb8">
      <el-descriptions-item label="患者标识已匹配">{{ patientId }}</el-descriptions-item>
      <el-descriptions-item label="当前步骤">{{ step }} / 3</el-descriptions-item>
    </el-descriptions>

    <el-divider content-position="left">2. 号源选择</el-divider>
    <el-form :inline="true" size="small">
      <el-form-item label="号源日期"><el-input v-model="slotDate" placeholder="YYYY-MM-DD" style="width: 150px" /></el-form-item>
      <el-form-item>
        <el-button size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value" @click="querySlots">查询可预约号源</el-button>
      </el-form-item>
      <el-form-item>
        <el-button type="primary" size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value || !patientId || !selectedSlotId || Boolean(holdId)" @click="holdSelectedSlot">
          预占所选号源
        </el-button>
        <el-button size="small" :disabled="cmd.busy.value" @click="resetAll">清空重来</el-button>
      </el-form-item>
    </el-form>
    <el-table :data="slots" size="small" border max-height="220" empty-text="请先查询可预约号源">
      <el-table-column label="号源 ID" width="230"><template #default="{ row }">{{ text(row.slot_id) }}</template></el-table-column>
      <el-table-column label="日期" width="110"><template #default="{ row }">{{ text(row.slot_date) }}</template></el-table-column>
      <el-table-column label="开始" min-width="170"><template #default="{ row }">{{ text(row.start_at) }}</template></el-table-column>
      <el-table-column label="结束" min-width="170"><template #default="{ row }">{{ text(row.end_at) }}</template></el-table-column>
      <el-table-column label="剩余号源" width="90"><template #default="{ row }">{{ text(row.remaining) }}</template></el-table-column>
      <el-table-column label="选择" width="100">
        <template #default="{ row }">
          <el-button size="small" :disabled="row.available === false || Boolean(holdId)" @click="selectedSlotId = String(row.slot_id)">选择</el-button>
        </template>
      </el-table-column>
    </el-table>
    <p v-if="selectedSlotId" class="muted mt8">已选号源：{{ selectedSlotId }}</p>
    <el-descriptions v-if="holdId" :column="2" border size="small" class="mt8">
      <el-descriptions-item label="预占 ID">{{ holdId }}</el-descriptions-item>
      <el-descriptions-item label="预占有效期至">{{ holdExpiresAt || '-' }}</el-descriptions-item>
      <el-descriptions-item label="预占令牌">已获取</el-descriptions-item>
      <el-descriptions-item label="取号状态">{{ resultCard ? `已取号 ${resultCard.ticketNo}` : '待确认' }}</el-descriptions-item>
    </el-descriptions>

    <el-divider content-position="left">3. 确认取号</el-divider>
    <el-space>
      <el-button type="primary" size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value || !holdId || !holdToken || Boolean(resultCard)" @click="confirmRegistration">
        确认取号
      </el-button>
    </el-space>
    <el-descriptions v-if="resultCard" :column="2" border size="small" class="mt8">
      <el-descriptions-item label="候诊号">{{ resultCard.ticketNo || '-' }}</el-descriptions-item>
      <el-descriptions-item label="号票编号">{{ resultCard.ticketId || '待急诊分诊生成' }}</el-descriptions-item>
      <el-descriptions-item label="就诊编号">{{ resultCard.encounterId || '-' }}</el-descriptions-item>
      <el-descriptions-item label="科室">{{ resultCard.departmentCode || '-' }}</el-descriptions-item>
      <el-descriptions-item label="就诊时段">{{ resultCard.slotHint || '-' }}</el-descriptions-item>
    </el-descriptions>
    <pre v-if="cmd.result.value" class="json-box mono">{{ pretty(cmd.result.value) }}</pre>
  </div>
</template>
