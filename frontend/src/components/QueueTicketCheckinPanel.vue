<script setup lang="ts">
import { onMounted, ref, watch } from 'vue'
import { patientApi } from '@/api/clinical'
import { useCommand } from '@/composables/useCommand'
import { extractRows, text } from '@/utils/format'

const props = withDefaults(defineProps<{ departmentCode?: string; selectable?: boolean }>(), {
  departmentCode: '',
  selectable: false,
})
const emit = defineEmits<{ (event: 'select', row: Record<string, unknown>): void }>()
const cmd = useCommand()
const department = ref('')
const ticketNo = ref('')
const tickets = ref<Record<string, unknown>[]>([])

function loadParams(): Record<string, unknown> {
  const params: Record<string, unknown> = { status: 'WAITING', limit: 200 }
  if (department.value.trim()) params.department_code = department.value.trim()
  if (ticketNo.value.trim()) params.ticket_no = ticketNo.value.trim()
  return params
}

function reloadTickets(): Promise<void> {
  return patientApi.listQueueTickets(loadParams()).then((res) => { tickets.value = extractRows(res) })
}

function loadTickets() {
  return cmd.load(async () => {
    const res = await patientApi.listQueueTickets(loadParams())
    tickets.value = extractRows(res)
    return res
  }, '号票列表已刷新')
}

function checkInTicket(row: Record<string, unknown>) {
  return cmd.run(async () => {
    const ticketId = String(row.ticket_id || '').trim()
    if (!ticketId) throw new Error('缺少候诊票编号')
    const res = await patientApi.checkInTicket(ticketId)
    await reloadTickets()
    return res
  }, '签到成功')
}

watch(() => props.departmentCode, (value) => { department.value = String(value || '') })
onMounted(() => {
  department.value = String(props.departmentCode || '')
  void loadTickets()
})
</script>

<template>
  <div>
    <el-space wrap class="mt8">
      <el-input v-model="department" size="small" placeholder="科室代码" style="width: 140px" />
      <el-input v-model="ticketNo" size="small" placeholder="候诊号" style="width: 140px" />
      <el-button size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value" @click="loadTickets">
        刷新待签到号票
      </el-button>
    </el-space>
    <el-alert v-if="cmd.error.value" :title="cmd.error.value" type="error" :closable="false" show-icon class="mt8" />
    <el-alert v-if="cmd.message.value" :title="cmd.message.value" type="success" :closable="false" class="mt8" />
    <el-table :data="tickets" size="small" border max-height="170" class="mt8" empty-text="暂无待签到号票">
      <el-table-column label="候诊号" width="90"><template #default="{ row }">{{ text(row.ticket_no) }}</template></el-table-column>
      <el-table-column label="号票编号" min-width="235"><template #default="{ row }">{{ text(row.ticket_id) }}</template></el-table-column>
      <el-table-column label="科室" width="90"><template #default="{ row }">{{ text(row.department_code) }}</template></el-table-column>
      <el-table-column label="签到时间" min-width="165"><template #default="{ row }">{{ text(row.checked_in_at, '未签到') }}</template></el-table-column>
      <el-table-column label="操作" width="170">
        <template #default="{ row }">
          <el-button
            v-if="selectable"
            size="small"
            @click="emit('select', row as Record<string, unknown>)"
          >
            锁定患者
          </el-button>
          <el-button size="small" :disabled="cmd.busy.value || Boolean(row.checked_in_at)" @click="checkInTicket(row)">
            到诊签到
          </el-button>
        </template>
      </el-table-column>
    </el-table>
  </div>
</template>
