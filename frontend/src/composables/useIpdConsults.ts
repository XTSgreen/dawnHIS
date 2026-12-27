import { ref } from 'vue'
import { emrApi } from '@/api/clinical'
import { usePatientContextStore } from '@/stores/patientContext'
import type { useCommand } from './useCommand'
import { extractRows } from '@/utils/format'

type Cmd = ReturnType<typeof useCommand>

function recordRows(value: unknown): Record<string, unknown>[] {
  return Array.isArray(value)
    ? value.filter((row): row is Record<string, unknown> => Boolean(row) && typeof row === 'object')
    : []
}

function normalizeConsults(res: Record<string, unknown>): Record<string, unknown>[] {
  if (Array.isArray(res.consults)) return recordRows(res.consults)
  if (res.consult_id) return [res]
  return extractRows(res)
}

export function useIpdConsults(cmd: Cmd) {
  const patientContext = usePatientContextStore()
  const consults = ref<Record<string, unknown>[]>([])
  const consultQuery = ref({ encounter_id: '' })
  const consultCreate = ref({
    encounter_id: '', consult_type: 'GENERAL', reason: '', invitee_ids: '', due_in_minutes: '60',
  })
  const consultRespond = ref({ consult_id: '', decision: 'ACCEPT', comment: '', expected_version: '' })
  const consultComplete = ref({ consult_id: '', conclusion: '', expected_version: '' })

  function syncConsultVersion(res: Record<string, unknown>) {
    const next = typeof res.version === 'number'
      ? res.version
      : typeof res.consult_version === 'number'
        ? res.consult_version
        : null
    if (next !== null) {
      consultRespond.value.expected_version = String(next)
      consultComplete.value.expected_version = String(next)
    }
  }

  async function fetchConsults(encounterId: string): Promise<void> {
    if (!encounterId) return
    const epoch = patientContext.contextEpoch
    try {
      const res = await emrApi.listConsults({ encounter_id: encounterId })
      if (epoch !== patientContext.contextEpoch) return
      consults.value = normalizeConsults(res)
    } catch {
    }
  }

  function selectConsult(row: Record<string, unknown>) {
    const id = String(row.consult_id || row.id || '')
    const version = String(row.version ?? '')
    consultRespond.value.consult_id = id
    consultRespond.value.expected_version = version
    consultComplete.value.consult_id = id
    consultComplete.value.expected_version = version
  }

  function loadConsults() {
    const encounterId = consultQuery.value.encounter_id.trim() || consultCreate.value.encounter_id.trim()
    if (!encounterId) {
      return cmd.load(() => Promise.resolve({ consults: [] }), '请先填写就诊 ID 以刷新会诊列表')
    }
    const epoch = patientContext.contextEpoch
    return cmd.load(async () => {
      const res = await emrApi.listConsults({ encounter_id: encounterId })
      if (epoch !== patientContext.contextEpoch) return res
      consults.value = normalizeConsults(res)
      return res
    }, '会诊列表已刷新', '', () => patientContext.contextEpoch !== epoch)
  }

  function requestConsult() {
    const epoch = patientContext.contextEpoch
    return cmd.run(async () => {
      const res = await emrApi.requestConsult({
        encounter_id: consultCreate.value.encounter_id,
        consult_type: consultCreate.value.consult_type,
        reason: consultCreate.value.reason,
        invitee_ids: consultCreate.value.invitee_ids.split(',').map((item) => item.trim()).filter(Boolean),
        due_in_minutes: Number(consultCreate.value.due_in_minutes) || 60,
      })
      const consultId = res.consult_id ?? res.id
      if (typeof consultId === 'string') {
        consultRespond.value.consult_id ||= consultId
        consultComplete.value.consult_id ||= consultId
      }
      syncConsultVersion(res)
      const encounterId = consultCreate.value.encounter_id.trim()
      if (encounterId) {
        consultQuery.value.encounter_id ||= encounterId
        await fetchConsults(encounterId)
      }
      void patientContext.refreshCurrent()
      return res
    }, '会诊已发起', () => patientContext.contextEpoch !== epoch)
  }

  function respondConsult() {
    const epoch = patientContext.contextEpoch
    const consultId = consultRespond.value.consult_id
    const version = consultRespond.value.expected_version.trim() === ''
      ? null : Number(consultRespond.value.expected_version)
    return cmd.run(async () => {
      const res = await emrApi.respondConsult(consultId, {
        decision: consultRespond.value.decision,
        comment: consultRespond.value.comment,
        ...(version !== null ? { expected_version: version } : {}),
      }, version !== null ? { ifMatch: version } : undefined)
      syncConsultVersion(res)
      try {
        const detail = await emrApi.getConsult(consultId)
        syncConsultVersion(detail)
        const index = consults.value.findIndex((row) => String(row.consult_id || row.id) === consultId)
        if (index >= 0) consults.value[index] = { ...consults.value[index], ...detail }
        else if (detail.consult_id) consults.value = [detail, ...consults.value]
      } catch {
      }
      const encounterId = consultQuery.value.encounter_id.trim() || consultCreate.value.encounter_id.trim()
      if (encounterId) await fetchConsults(encounterId)
      void patientContext.refreshCurrent()
      return res
    }, '会诊应答已提交并刷新版本', () => patientContext.contextEpoch !== epoch)
  }

  function completeConsult() {
    const epoch = patientContext.contextEpoch
    const consultId = consultComplete.value.consult_id
    const version = consultComplete.value.expected_version.trim() === ''
      ? null : Number(consultComplete.value.expected_version)
    return cmd.run(async () => {
      const res = await emrApi.completeConsult(consultId, {
        conclusion: consultComplete.value.conclusion,
        ...(version !== null ? { expected_version: version } : {}),
      }, version !== null ? { ifMatch: version } : undefined)
      syncConsultVersion(res)
      const encounterId = consultQuery.value.encounter_id.trim() || consultCreate.value.encounter_id.trim()
      if (encounterId) await fetchConsults(encounterId)
      void patientContext.refreshCurrent()
      return res
    }, '会诊已完成', () => patientContext.contextEpoch !== epoch)
  }

  function resetForContext(encounterId: string) {
    consults.value = []
    consultQuery.value = { encounter_id: encounterId }
    consultCreate.value = {
      encounter_id: encounterId, consult_type: 'GENERAL', reason: '', invitee_ids: '', due_in_minutes: '60',
    }
    consultRespond.value = { consult_id: '', decision: 'ACCEPT', comment: '', expected_version: '' }
    consultComplete.value = { consult_id: '', conclusion: '', expected_version: '' }
  }

  return {
    consults, consultQuery, consultCreate, consultRespond, consultComplete,
    selectConsult, loadConsults, requestConsult, respondConsult, completeConsult,
    resetForContext,
  }
}
