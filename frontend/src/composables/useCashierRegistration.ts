import { ref } from 'vue'
import { patientApi } from '@/api/clinical'
import type { useCommand } from './useCommand'
import { extractRows } from '@/utils/format'

type Cmd = ReturnType<typeof useCommand>

function pickId(res: Record<string, unknown>, keys: string[]): string {
  for (const key of keys) {
    const value = res[key]
    if (typeof value === 'string' && value) return value
  }
  return ''
}

export function useCashierRegistration(cmd: Cmd, onEncounter?: (id: string) => void) {
  const emForm = ref({
    id_type: 'NATIONAL_ID', id_no: '', issuer: 'CN', name: '', birth_date: '', sex: 'M', department_code: '',
  })
  const regForm = ref({ patient_id: '', department_code: '', slot_date: '' })
  const encounterMode = ref<'OUTPATIENT' | 'EMERGENCY'>('OUTPATIENT')
  const ticketForm = ref({ ticket_id: '' })
  const slots = ref<Record<string, unknown>[]>([])
  const selectedSlotId = ref('')
  const holdId = ref('')
  const holdToken = ref('')
  const holdExpiresAt = ref('')
  const registrationResult = ref<Record<string, unknown> | null>(null)
  const cancelForm = ref({ registration_id: '', reason: '', expected_version: '' })

  function matchRegister() {
    return cmd.run(async () => {
      const res = await patientApi.matchOrRegister({
        identifiers: [{
          id_type: emForm.value.id_type,
          value: emForm.value.id_no,
          issuer: emForm.value.id_type === 'PHONE' ? '' : (emForm.value.issuer || 'CN'),
        }],
        name: emForm.value.name,
        birth_date: emForm.value.birth_date,
        sex: emForm.value.sex,
        department_code: emForm.value.department_code,
        channel: 'STAFF',
      })
      const patientId = pickId(res, ['patient_id', 'id'])
      if (patientId) {
        regForm.value.patient_id = patientId
        regForm.value.department_code ||= emForm.value.department_code
      }
      return res
    }, 'EMPI 匹配/建档完成')
  }

  function querySlots() {
    return cmd.load(async () => {
      const params: Record<string, unknown> = { limit: 50 }
      if (regForm.value.department_code.trim()) params.department_code = regForm.value.department_code.trim()
      if (regForm.value.slot_date.trim()) params.slot_date = regForm.value.slot_date.trim()
      const res = await patientApi.availableSlots(params)
      slots.value = extractRows(res)
      if (!slots.value.some((slot) => String(slot.slot_id) === selectedSlotId.value)) selectedSlotId.value = ''
      return res
    }, '可用排班号源已刷新')
  }

  function holdSelectedSlot() {
    return cmd.run(async () => {
      if (!selectedSlotId.value) throw new Error('请先选择可预约号源')
      const res = await patientApi.holdSlot(selectedSlotId.value, {
        patient_id: regForm.value.patient_id,
        channel: 'STAFF',
        hold_ttl_seconds: 300,
      })
      holdId.value = typeof res.hold_id === 'string' ? res.hold_id : ''
      holdToken.value = typeof res.hold_token === 'string' ? res.hold_token : ''
      holdExpiresAt.value = typeof res.expires_at === 'string' ? res.expires_at : ''
      return res
    }, '号源预占成功，请确认挂号')
  }

  function confirmRegistration() {
    const mode = encounterMode.value
    return cmd.run(async () => {
      if (!holdId.value || !holdToken.value) throw new Error('请先完成号源预占')
      const res = await patientApi.bookRegistration({
        hold_id: holdId.value,
        hold_token: holdToken.value,
        encounter_mode: mode,
        department_code: regForm.value.department_code.trim() || undefined,
      })
      registrationResult.value = res
      holdToken.value = ''
      const encounterId = pickId(res, ['encounter_id', 'id'])
      if (encounterId) onEncounter?.(encounterId)
      return res
    }, mode === 'EMERGENCY'
      ? '急诊挂号成功，请转急诊护理站完成预检分诊后生成候诊票'
      : '正式挂号成功，已生成挂号单与候诊号')
  }

  function checkInTicket() {
    return cmd.run(async () => {
      const ticketId = ticketForm.value.ticket_id.trim()
      if (!ticketId) throw new Error('请填写候诊票 ID')
      return patientApi.checkInTicket(ticketId)
    }, '到诊签到成功，患者已进入可叫号队列')
  }

  function cancelRegistration() {
    const version = cancelForm.value.expected_version.trim() === '' ? null : Number(cancelForm.value.expected_version)
    return cmd.run(() => patientApi.cancelRegistration(cancelForm.value.registration_id, {
      reason: cancelForm.value.reason,
      ...(version !== null ? { expected_version: version } : {}),
    }, version !== null ? { ifMatch: version } : undefined), '挂号已取消')
  }

  return {
    emForm, regForm, encounterMode, ticketForm, slots, selectedSlotId, holdId, holdExpiresAt,
    registrationResult, cancelForm, matchRegister, querySlots, holdSelectedSlot,
    confirmRegistration, cancelRegistration, checkInTicket,
  }
}
