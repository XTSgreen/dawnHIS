import type { Ref } from 'vue'
import type { usePatientContextStore } from '@/stores/patientContext'
import { contextMatchesTarget, lockPatientContext } from '@/composables/usePatientContextSync'

type PatientContext = ReturnType<typeof usePatientContextStore>

interface OpdScopeRefs {
  startEncounterId: Ref<string>
  startEncounterVersion: Ref<string>
  ticketId: Ref<string>
  ticketVersion: Ref<string>
}

export function useOpdPatientScope(patientContext: PatientContext, refs: OpdScopeRefs) {
  async function lockContext(encounterId?: string, patientId?: string): Promise<number> {
    return lockPatientContext(patientContext, encounterId, patientId)
  }

  async function selectEncounter(row: Record<string, unknown>) {
    const encounterId = String(row.encounter_id || row.id || '')
    const patientId = String(row.patient_id || '')
    const epoch = await lockContext(encounterId, patientId)
    if (!contextMatchesTarget(patientContext, encounterId, patientId, epoch)) return
    refs.startEncounterId.value = encounterId
    refs.startEncounterVersion.value = String(row.version ?? '')
  }

  async function selectQueueTicket(row: Record<string, unknown>) {
    const encounterId = String(row.encounter_id || '')
    const patientId = String(row.patient_id || '')
    const epoch = await lockContext(encounterId, patientId)
    if (!contextMatchesTarget(patientContext, encounterId, patientId, epoch)) return
    refs.ticketId.value = String(row.ticket_id || '')
    refs.ticketVersion.value = String(row.version ?? '')
    if (encounterId) refs.startEncounterId.value = encounterId
  }

  return { lockContext, selectEncounter, selectQueueTicket }
}
