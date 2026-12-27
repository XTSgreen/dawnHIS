import { nextTick, watch } from 'vue'
import { usePatientContextStore } from '@/stores/patientContext'

type PatientContext = ReturnType<typeof usePatientContextStore>

export function usePatientContextSync(
  onEpochChange: (context: PatientContext) => void,
): PatientContext {
  const patientContext = usePatientContextStore()
  watch(
    () => patientContext.contextEpoch,
    () => {
      onEpochChange(patientContext)
    },
    { flush: 'sync' },
  )
  return patientContext
}

export async function lockPatientContext(
  context: PatientContext,
  encounterId = '',
  patientId = '',
): Promise<number> {
  const pending = context.selectPatient({
    encounterId: encounterId || undefined,
    patientId: patientId || undefined,
  })
  const epoch = context.contextEpoch
  await pending
  await nextTick()
  return epoch
}

export function contextMatchesTarget(
  context: PatientContext,
  encounterId = '',
  patientId = '',
  epoch?: number,
): boolean {
  if (epoch !== undefined && context.contextEpoch !== epoch) return false
  if (!context.isLocked) return false
  const enc = String(encounterId || '').trim()
  const pid = String(patientId || '').trim()
  if (!enc && !pid) return false
  if (enc && String(context.activeEncounterId || '').trim() !== enc) return false
  if (pid && String(context.activePatientId || '').trim() !== pid) return false
  return true
}

export function requireLockedTarget(
  context: PatientContext,
  encounterId = '',
  patientId = '',
): void {
  if (!contextMatchesTarget(context, encounterId, patientId)) {
    throw new Error('患者上下文已切换或未锁定，请重新点选当前患者后再提交')
  }
}
