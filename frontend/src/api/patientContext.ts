import { apiGet } from './http'

export interface PatientContextParams {
  encounterId?: string
  patientId?: string
}

export interface PatientContextPatient {
  patient_id: string
  mrn: string
  name: string
  sex: string
  birth_date: string | null
  age_display: string
}

export interface PatientContextEncounter {
  encounter_id: string | null
  encounter_type: string
  status: string
  department_code: string
  department_name: string
  bed_code: string
  ward_code: string
}

export interface PatientAllergyAlert {
  allergy_id?: string
  id?: string
  code?: string
  display?: string
  reaction?: string
  severity?: string
  status?: string
}

export interface PatientSkinTestAlert {
  skin_test_id?: string
  drug_code?: string
  result?: string
  status?: string
  valid_until?: string | null
  expires_at?: string | null
}

export interface PatientCriticalAlert {
  id: string
  item_code: string
  severity: string
  status: string
  can_ack: boolean
}

export interface PatientContextAlerts {
  allergies: PatientAllergyAlert[]
  skin_tests: PatientSkinTestAlert[]
  unacked_critical_count: number
  unacked_criticals: PatientCriticalAlert[]
}

export interface PatientContextWorkflow {
  pending_review_orders: number
  active_orders: number
  unpaid_charges: number
  pending_dispenses: number
  pending_schedules: number
  pending_specimens: number
}

export interface PatientContextScope {
  role: string
  minimal: boolean
  masked: boolean
}

export interface PatientContextSnapshot {
  patient: PatientContextPatient
  encounter: PatientContextEncounter
  alerts: PatientContextAlerts
  workflow: PatientContextWorkflow
  scope: PatientContextScope
  generated_at?: string
}

export function fetchPatientContext(params: PatientContextParams): Promise<PatientContextSnapshot> {
  const query: Record<string, string> = {}
  if (params.encounterId) query.encounter_id = params.encounterId
  if (params.patientId) query.patient_id = params.patientId
  return apiGet<PatientContextSnapshot>('/api/v3/gateway/patient-context', { params: query })
}
