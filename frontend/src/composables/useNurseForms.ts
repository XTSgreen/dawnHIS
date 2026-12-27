import { ref } from 'vue'
import type { usePatientContextStore } from '@/stores/patientContext'

type PatientContext = ReturnType<typeof usePatientContextStore>

export function useNurseForms() {
  const marQuery = ref({ order_id: '', plan_id: '' })
  const skinQuery = ref({ patient_id: '', order_id: '' })
  const specimenQuery = ref({ status: '' })
  const specimenForm = ref({
    specimen_id: '', barcode: '', order_id: '', patient_id: '', encounter_id: '',
  })
  const skinOrderForm = ref({
    order_id: '', plan_id: '', drug_code: '', test_type: 'INTRADERMAL', patient_id: '', encounter_id: '',
  })
  const skinRecordForm = ref({
    skin_test_id: '', result: 'NEGATIVE', batch_no: '', notes: '',
    order_id: '', plan_id: '', patient_id: '', encounter_id: '',
  })
  const gateForm = ref({
    order_id: '', plan_id: '', patient_id: '', encounter_id: '', drug_code: '',
  })
  const dualVisible = ref(false)
  const dualSkinTestId = ref('')
  const dualResult = ref('NEGATIVE')
  const dualVersion = ref<number | null>(null)
  const overrideForm = ref({ approval_no: '', override_type: 'WINDOW_OVERRIDE' })
  const overrideQuery = ref({ order_id: '' })
  const adminForm = ref({
    plan_id: '', order_id: '', patient_id: '', encounter_id: '', patient_no: '', admin_seq: '1',
    dose_given: '', route: 'PO', batch_no: '', indication_code: '', approval_no: '',
  })
  const prnForm = ref({
    order_id: '', plan_id: '', patient_id: '', encounter_id: '', indication_code: '', proposed_at: '',
  })
  const triageForm = ref({
    encounter_id: '', level: '2', chief_complaint: '',
    gcs: '', spo2: '', sbp: '', dbp: '', hr: '', rr: '', temp: '', pain: '',
  })

  function resetForContext(context: PatientContext) {
    const enc = context.activeEncounterId
    const pid = context.activePatientId
    marQuery.value = { order_id: '', plan_id: '' }
    skinQuery.value = { patient_id: pid, order_id: '' }
    overrideQuery.value = { order_id: '' }
    overrideForm.value = { approval_no: '', override_type: 'WINDOW_OVERRIDE' }
    specimenForm.value = { specimen_id: '', barcode: '', order_id: '', patient_id: pid, encounter_id: enc }
    skinOrderForm.value = {
      order_id: '', plan_id: '', drug_code: '', test_type: 'INTRADERMAL', patient_id: pid, encounter_id: enc,
    }
    skinRecordForm.value = {
      skin_test_id: '', result: 'NEGATIVE', batch_no: '', notes: '',
      order_id: '', plan_id: '', patient_id: pid, encounter_id: enc,
    }
    gateForm.value = { order_id: '', plan_id: '', patient_id: pid, encounter_id: enc, drug_code: '' }
    adminForm.value = {
      plan_id: '', order_id: '', patient_id: pid, encounter_id: enc, patient_no: '', admin_seq: '1',
      dose_given: '', route: 'PO', batch_no: '', indication_code: '', approval_no: '',
    }
    prnForm.value = {
      order_id: '', plan_id: '', patient_id: pid, encounter_id: enc, indication_code: '', proposed_at: '',
    }
    triageForm.value = {
      encounter_id: enc, level: '2', chief_complaint: '',
      gcs: '', spo2: '', sbp: '', dbp: '', hr: '', rr: '', temp: '', pain: '',
    }
    dualVisible.value = false
    dualSkinTestId.value = ''
    dualResult.value = 'NEGATIVE'
    dualVersion.value = null
  }

  return {
    marQuery, skinQuery, specimenQuery, specimenForm, skinOrderForm, skinRecordForm,
    gateForm, dualVisible, dualSkinTestId, dualResult, dualVersion, overrideForm,
    overrideQuery, adminForm, prnForm, triageForm, resetForContext,
  }
}
