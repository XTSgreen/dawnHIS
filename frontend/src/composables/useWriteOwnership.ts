import type { usePatientContextStore } from '@/stores/patientContext'
import { contextMatchesTarget, requireLockedTarget } from '@/composables/usePatientContextSync'

export type PatientContext = ReturnType<typeof usePatientContextStore>

export interface PatientTarget {
  epoch: number
  encounterId: string
  patientId: string
}

export interface TargetOwner {
  encounterId: string
  patientId: string
}

export function captureWriteTarget(
  context: PatientContext,
  encounterId = '',
  patientId = '',
): PatientTarget {
  return {
    epoch: context.contextEpoch,
    encounterId: String(encounterId || context.activeEncounterId || '').trim(),
    patientId: String(
      patientId || context.activePatientId || context.current?.patient?.patient_id || '',
    ).trim(),
  }
}

export function targetStillCurrent(context: PatientContext, target: PatientTarget): boolean {
  if (context.contextEpoch !== target.epoch) return false
  return contextMatchesTarget(context, target.encounterId, target.patientId, target.epoch)
}

export function rememberTargetOwner(
  owners: Map<string, TargetOwner>,
  id: string,
  target: PatientTarget,
): void {
  const key = String(id || '').trim()
  if (!key) return
  owners.set(key, { encounterId: target.encounterId, patientId: target.patientId })
}

export function requireWriteTarget(context: PatientContext, target: PatientTarget): void {
  requireLockedTarget(context, target.encounterId, target.patientId)
}

export function assertTargetOwner(
  context: PatientContext,
  owners: Map<string, TargetOwner>,
  id: string,
  label: string,
): void {
  const key = String(id || '').trim()
  if (!key) throw new Error(`请填写${label} ID`)
  const owner = owners.get(key)
  if (!owner) return
  if (!contextMatchesTarget(context, owner.encounterId, owner.patientId)) {
    throw new Error(`${label}归属与当前锁定患者不一致，拒绝跨患者写入`)
  }
}
