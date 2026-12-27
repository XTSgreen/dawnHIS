import { ref } from 'vue'
import type { usePatientContextStore } from '@/stores/patientContext'

type PatientContext = ReturnType<typeof usePatientContextStore>

export function useIpdForms() {
  const occQuery = ref({
    patient_id: '', bed_id: '', encounter_id: '', occupancy_id: '', department_code: '', ward_code: '',
  })
  const admitForm = ref({
    patient_id: '', encounter_id: '', bed_id: '', department_code: '',
    admission_type: 'ELECTIVE', attending_id: '', admission_ref: '',
  })
  const transferForm = ref({ occupancy_id: '', target_bed_id: '', reason: '', expected_version: '' })
  const dischargeForm = ref({ occupancy_id: '', disposition: 'HOME', reason: '', expected_version: '' })
  const recallForm = ref({
    source_encounter_id: '', reason: '', recall_type: 'FOLLOW_UP', window_days: '7',
  })
  const recallAdmitForm = ref({ recall_id: '', bed_id: '', admission_ref: '' })
  const noteForm = ref({
    encounter_id: '', note_type: 'INPATIENT',
    content_json: '{"chief_complaint":"","diagnosis":"","plan":""}', expected_version: '',
  })
  const signForm = ref({ note_id: '', password: '', expected_version: '' })
  const amendForm = ref({
    note_id: '', base_version_id: '', reason_code: 'SUPPLEMENT', reason_text: '',
    content_json: '', password: '', expected_version: '',
  })
  const overrideForm = ref({
    patient_id: '', encounter_id: '', order_id: '', plan_id: '',
    override_type: 'WINDOW_OVERRIDE', reason_code: 'WINDOW_EXCEEDED', reason_text: '',
    requester_id: '', ttl_seconds: '300', password: '',
  })
  const orderForm = ref({
    encounter_id: '', order_type: 'DRUG', drug_code: '', dose: '1', dose_unit: 'mg', route: 'PO',
    freq_code: 'QD', start_at: '', authorized_qty: '', max_daily_dose: '0', min_interval_minutes: '0',
  })
  const actionForm = ref({
    order_id: '', action: 'verify', expected_version: '', opinion: '', reason_code: 'CLINICAL_CHANGE',
  })
  const closeForm = ref({ encounter_id: '', reason: '', expected_version: '' })

  function resetForContext(context: PatientContext, bedId: string) {
    const enc = context.activeEncounterId
    const pid = context.activePatientId
    const bed = enc ? bedId : ''
    occQuery.value = {
      patient_id: '', bed_id: '', encounter_id: '', occupancy_id: '', department_code: '', ward_code: '',
    }
    admitForm.value = {
      patient_id: pid, encounter_id: enc, bed_id: bed, department_code: '',
      admission_type: 'ELECTIVE', attending_id: '', admission_ref: '',
    }
    transferForm.value = { occupancy_id: '', target_bed_id: '', reason: '', expected_version: '' }
    dischargeForm.value = { occupancy_id: '', disposition: 'HOME', reason: '', expected_version: '' }
    recallForm.value = {
      source_encounter_id: enc, reason: '', recall_type: 'FOLLOW_UP', window_days: '7',
    }
    recallAdmitForm.value = { recall_id: '', bed_id: bed, admission_ref: '' }
    noteForm.value = {
      encounter_id: enc, note_type: 'INPATIENT',
      content_json: '{"chief_complaint":"","diagnosis":"","plan":""}', expected_version: '',
    }
    signForm.value = { note_id: '', password: '', expected_version: '' }
    amendForm.value = {
      note_id: '', base_version_id: '', reason_code: 'SUPPLEMENT', reason_text: '',
      content_json: '', password: '', expected_version: '',
    }
    overrideForm.value = {
      patient_id: pid, encounter_id: enc, order_id: '', plan_id: '',
      override_type: 'WINDOW_OVERRIDE', reason_code: 'WINDOW_EXCEEDED', reason_text: '',
      requester_id: '', ttl_seconds: '300', password: '',
    }
    orderForm.value = {
      encounter_id: enc, order_type: 'DRUG', drug_code: '', dose: '1', dose_unit: 'mg', route: 'PO',
      freq_code: 'QD', start_at: '', authorized_qty: '', max_daily_dose: '0', min_interval_minutes: '0',
    }
    actionForm.value = {
      order_id: '', action: 'verify', expected_version: '', opinion: '', reason_code: 'CLINICAL_CHANGE',
    }
    closeForm.value = { encounter_id: enc, reason: '', expected_version: '' }
  }

  return {
    occQuery, admitForm, transferForm, dischargeForm, recallForm, recallAdmitForm,
    noteForm, signForm, amendForm, overrideForm, orderForm, actionForm, closeForm,
    resetForContext,
  }
}
