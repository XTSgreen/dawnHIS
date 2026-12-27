import { ref } from 'vue'
import type { usePatientContextStore } from '@/stores/patientContext'

type PatientContext = ReturnType<typeof usePatientContextStore>

export function useOpdForms() {
  const startEncounterId = ref('')
  const startEncounterVersion = ref('')
  const noteForm = ref({
    encounter_id: '', note_type: 'OUTPATIENT', template_code: 'OUTPATIENT', template_version: 1,
    content_json: '{"chief_complaint":"","diagnosis":"","plan":""}', expected_version: '',
  })
  const signForm = ref({ note_id: '', password: '', expected_version: '' })
  const amendForm = ref({
    note_id: '', base_version_id: '', reason_code: 'SUPPLEMENT', reason_text: '',
    content_json: '', password: '', expected_version: '',
  })
  const versionsForm = ref({ note_id: '' })
  const overrideForm = ref({
    patient_id: '', encounter_id: '', order_id: '', plan_id: '',
    override_type: 'WINDOW_OVERRIDE', reason_code: 'WINDOW_EXCEEDED', reason_text: '',
    requester_id: '', ttl_seconds: '300', password: '',
  })
  const orderForm = ref({
    encounter_id: '', order_type: 'DRUG', drug_code: '', dose: '1', dose_unit: 'mg', route: 'PO',
    freq_code: 'QD', start_at: '', end_at: '', max_daily_dose: '0', min_interval_minutes: '0',
    prn_max_per_day: '0', indication_codes: '', authorized_qty: '', total_doses: '',
  })
  const actionForm = ref({
    order_id: '', action: 'verify', expected_version: '', opinion: '',
    warning_reason: '', reason_code: '', override_approval_no: '',
  })
  const planForm = ref({
    order_id: '', rule_type: 'FIXED_TIMES', start_at: '', end_at: '', fixed_times: '08:00,20:00',
  })

  function resetForContext(context: PatientContext) {
    const enc = context.activeEncounterId
    const pid = context.activePatientId
    startEncounterId.value = enc
    startEncounterVersion.value = ''
    noteForm.value = {
      encounter_id: enc, note_type: 'OUTPATIENT', template_code: 'OUTPATIENT', template_version: 1,
      content_json: '{"chief_complaint":"","diagnosis":"","plan":""}', expected_version: '',
    }
    signForm.value = { note_id: '', password: '', expected_version: '' }
    amendForm.value = {
      note_id: '', base_version_id: '', reason_code: 'SUPPLEMENT', reason_text: '',
      content_json: '', password: '', expected_version: '',
    }
    versionsForm.value = { note_id: '' }
    overrideForm.value = {
      patient_id: pid, encounter_id: enc, order_id: '', plan_id: '',
      override_type: 'WINDOW_OVERRIDE', reason_code: 'WINDOW_EXCEEDED', reason_text: '',
      requester_id: '', ttl_seconds: '300', password: '',
    }
    orderForm.value = {
      encounter_id: enc, order_type: 'DRUG', drug_code: '', dose: '1', dose_unit: 'mg', route: 'PO',
      freq_code: 'QD', start_at: '', end_at: '', max_daily_dose: '0', min_interval_minutes: '0',
      prn_max_per_day: '0', indication_codes: '', authorized_qty: '', total_doses: '',
    }
    actionForm.value = {
      order_id: '', action: 'verify', expected_version: '', opinion: '',
      warning_reason: '', reason_code: '', override_approval_no: '',
    }
    planForm.value = { order_id: '', rule_type: 'FIXED_TIMES', start_at: '', end_at: '', fixed_times: '08:00,20:00' }
  }

  return {
    startEncounterId, startEncounterVersion, noteForm, signForm, amendForm, versionsForm,
    overrideForm, orderForm, actionForm, planForm, resetForContext,
  }
}
