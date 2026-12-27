import { onMounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { diagnosticsApi } from '@/api/clinical'
import { gatewayApi } from '@/api/governance'
import { useCommand } from '@/composables/useCommand'
import {
  contextMatchesTarget, lockPatientContext, usePatientContextSync,
} from '@/composables/usePatientContextSync'
import { useRealtimeRefresh } from '@/composables/useRealtimeEvents'
import { extractRows, parseJsonField } from '@/utils/format'

type TabKey = 'overview' | 'specimen' | 'lis' | 'pacs' | 'critical'

export function useDiagnostics() {
  const route = useRoute()
  const sectionToTab: Record<string, TabKey> = { home: 'overview', lis: 'lis', pacs: 'pacs' }
  const tab = ref<TabKey>(sectionToTab[String(route.meta.section ?? 'home')] ?? 'overview')
  watch(() => route.meta.section, (section) => {
    tab.value = sectionToTab[String(section ?? 'home')] ?? 'overview'
  })

  const cmd = useCommand()
  const specimens = ref<Record<string, unknown>[]>([])
  const labReports = ref<Record<string, unknown>[]>([])
  const imagingReports = ref<Record<string, unknown>[]>([])
  const criticals = ref<Record<string, unknown>[]>([])

  const specimenQuery = ref({ status: '', barcode: '' })
  const specimenApply = ref({
    order_id: '', patient_id: '', encounter_id: '', item_codes: '', barcode: '', container_type: '',
  })
  const specimenAction = ref({
    specimen_id: '', action: 'receive', barcode: '', reason_code: 'HEMOLYSIS',
    reason_text: '', new_barcode: '', expected_version: '',
  })
  const labQuery = ref({ status: '', patient_id: '', encounter_id: '' })
  const labCreate = ref({
    specimen_id: '', result_json: '{"items":[{"code":"WBC","value":"6.5"}]}', late_after_stop: false,
  })
  const imagingQuery = ref({ status: '', patient_id: '', encounter_id: '' })
  const imagingCreate = ref({
    order_id: '', accession_no: '', report_json: '{"impression":"待审核草稿"}',
  })
  const reportAction = ref({
    report_id: '', action: 'verify', expected_version: '', opinion: '', change_reason: '', content_json: '',
  })
  const criticalQuery = ref({ status: '', encounter_id: '' })
  const deliverForm = ref({ delivery_id: '', target_doctor_id: '', channel: 'IN_APP', message: '' })
  const ackForm = ref({
    delivery_id: '', password: '', opinion: '', credential_method: 'PASSWORD_REAUTH', expected_version: '',
  })
  const selectedCriticalCanAck = ref(false)

  const patientContext = usePatientContextSync(() => resetForContext())

  function resetForContext() {
    const enc = patientContext.activeEncounterId
    const pid = patientContext.activePatientId
    specimenApply.value = {
      order_id: '', patient_id: pid, encounter_id: enc, item_codes: '', barcode: '', container_type: '',
    }
    specimenAction.value = {
      specimen_id: '', action: 'receive', barcode: '', reason_code: 'HEMOLYSIS',
      reason_text: '', new_barcode: '', expected_version: '',
    }
    labQuery.value = { status: '', patient_id: pid, encounter_id: enc }
    labCreate.value = {
      specimen_id: '', result_json: '{"items":[{"code":"WBC","value":"6.5"}]}', late_after_stop: false,
    }
    imagingQuery.value = { status: '', patient_id: pid, encounter_id: enc }
    imagingCreate.value = {
      order_id: '', accession_no: '', report_json: '{"impression":"待审核草稿"}',
    }
    reportAction.value = {
      report_id: '', action: 'verify', expected_version: '', opinion: '', change_reason: '', content_json: '',
    }
    criticalQuery.value = { status: '', encounter_id: enc }
    deliverForm.value = { delivery_id: '', target_doctor_id: '', channel: 'IN_APP', message: '' }
    ackForm.value = {
      delivery_id: '', password: '', opinion: '', credential_method: 'PASSWORD_REAUTH', expected_version: '',
    }
    selectedCriticalCanAck.value = false
    cmd.result.value = null
  }

  async function lockContext(encounterId?: string, patientId?: string): Promise<number> {
    return lockPatientContext(patientContext, encounterId, patientId)
  }

  function withRefresh<T>(task: () => Promise<T>, ok: string) {
    return cmd.run(async () => {
      const res = await task()
      void patientContext.refreshCurrent()
      return res
    }, ok)
  }

  function toNumberOrNull(raw: string): number | null {
    return raw.trim() === '' ? null : Number(raw)
  }

  function refreshSummary() { return cmd.load(() => gatewayApi.summary(), '医技概览已刷新') }

  async function fetchSpecimens(): Promise<Record<string, unknown>> {
    const epoch = patientContext.contextEpoch
    const params: Record<string, unknown> = { limit: 50 }
    if (specimenQuery.value.status.trim()) params.status = specimenQuery.value.status.trim()
    if (specimenQuery.value.barcode.trim()) params.barcode = specimenQuery.value.barcode.trim()
    const res = await diagnosticsApi.listSpecimens(params)
    if (epoch !== patientContext.contextEpoch) return res
    specimens.value = extractRows(res)
    return res
  }

  function loadSpecimens() {
    const epoch = patientContext.contextEpoch
    return cmd.load(fetchSpecimens, '标本列表已刷新', '', () => patientContext.contextEpoch !== epoch)
  }

  function applySpecimen() {
    const form = specimenApply.value
    const payload: Record<string, unknown> = {}
    for (const key of ['order_id', 'patient_id', 'encounter_id', 'barcode', 'container_type'] as const) {
      const value = form[key].trim()
      if (value) payload[key] = value
    }
    if (form.item_codes.trim()) {
      payload.item_codes = form.item_codes.split(',').map((item) => item.trim()).filter(Boolean)
    }
    return withRefresh(() => diagnosticsApi.applySpecimen(payload), '标本申请/条码绑定已提交')
  }

  function runSpecimenAction() {
    const form = specimenAction.value
    const version = toNumberOrNull(form.expected_version)
    const options = version !== null ? { ifMatch: version } : undefined
    const payload: Record<string, unknown> = {}
    if (form.barcode.trim()) payload.barcode = form.barcode.trim()
    if (version !== null) payload.expected_version = version
    if (form.action === 'reject') {
      payload.reason_code = form.reason_code
      payload.reason_text = form.reason_text
    } else if (form.action === 'recollect') {
      payload.new_barcode = form.new_barcode || form.barcode
      payload.reason_code = form.reason_code || 'RECOLLECT'
    } else if (form.action === 'cancel') {
      payload.reason = form.reason_text
    }
    return withRefresh(
      () => diagnosticsApi.specimenAction(form.specimen_id, form.action, payload, options),
      '标本动作已提交',
    )
  }

  async function fetchLabReports(): Promise<Record<string, unknown>> {
    const epoch = patientContext.contextEpoch
    const params: Record<string, unknown> = { limit: 50 }
    for (const [key, value] of Object.entries(labQuery.value)) {
      if (value.trim()) params[key] = value.trim()
    }
    const res = await diagnosticsApi.listLabReports(params)
    if (epoch !== patientContext.contextEpoch) return res
    labReports.value = extractRows(res)
    return res
  }

  function loadLabReports() {
    const epoch = patientContext.contextEpoch
    return cmd.load(fetchLabReports, '检验报告列表已刷新', '', () => patientContext.contextEpoch !== epoch)
  }

  function createLabReport() {
    return withRefresh(async () => {
      const res = await diagnosticsApi.createLabReport({
        specimen_id: labCreate.value.specimen_id,
        result_json: parseJsonField(labCreate.value.result_json, '检验结果 JSON'),
        late_after_stop: labCreate.value.late_after_stop,
      })
      const reportId = res.report_id ?? res.id
      if (typeof reportId === 'string') reportAction.value.report_id ||= reportId
      return res
    }, '检验报告草稿已创建')
  }

  async function fetchImagingReports(): Promise<Record<string, unknown>> {
    const epoch = patientContext.contextEpoch
    const params: Record<string, unknown> = { limit: 50 }
    for (const [key, value] of Object.entries(imagingQuery.value)) {
      if (value.trim()) params[key] = value.trim()
    }
    const res = await diagnosticsApi.listImagingReports(params)
    if (epoch !== patientContext.contextEpoch) return res
    imagingReports.value = extractRows(res)
    return res
  }

  function loadImagingReports() {
    const epoch = patientContext.contextEpoch
    return cmd.load(fetchImagingReports, '影像报告列表已刷新', '', () => patientContext.contextEpoch !== epoch)
  }

  function createImagingReport() {
    return withRefresh(async () => {
      const res = await diagnosticsApi.createImagingReport({
        order_id: imagingCreate.value.order_id,
        accession_no: imagingCreate.value.accession_no,
        report_json: parseJsonField(imagingCreate.value.report_json, '影像报告 JSON'),
      })
      const reportId = res.report_id ?? res.id
      if (typeof reportId === 'string') reportAction.value.report_id ||= reportId
      return res
    }, '影像报告草稿已创建')
  }

  function runReportAction(kind: 'lab' | 'imaging') {
    const form = reportAction.value
    const version = toNumberOrNull(form.expected_version)
    const options = version !== null ? { ifMatch: version } : undefined
    const payload: Record<string, unknown> = {}
    if (version !== null) payload.expected_version = version
    if (form.action === 'verify') {
      payload.opinion = form.opinion
    } else if (form.action === 'amend') {
      const content = parseJsonField(form.content_json, '修订正文 JSON')
      payload.change_reason = form.change_reason
      if (kind === 'lab') payload.result_json = content
      else payload.report_json = content
    }
    return withRefresh(
      () => diagnosticsApi.reportAction(kind, form.report_id, form.action, payload, options),
      '报告动作已提交',
    )
  }

  async function fetchCriticals(): Promise<Record<string, unknown>> {
    const epoch = patientContext.contextEpoch
    const params: Record<string, unknown> = { limit: 50 }
    if (criticalQuery.value.status.trim()) params.status = criticalQuery.value.status.trim()
    if (criticalQuery.value.encounter_id.trim()) params.encounter_id = criticalQuery.value.encounter_id.trim()
    const res = await diagnosticsApi.listCriticals(params)
    if (epoch !== patientContext.contextEpoch) return res
    criticals.value = extractRows(res)
    return res
  }

  function loadCriticals() {
    const epoch = patientContext.contextEpoch
    return cmd.load(async () => {
      const res = await fetchCriticals()
      if (epoch !== patientContext.contextEpoch) return res
      selectedCriticalCanAck.value = false
      return res
    }, '危急值列表已刷新', '', () => patientContext.contextEpoch !== epoch)
  }

  async function selectSpecimenRow(row: Record<string, unknown>) {
    const patientId = String(row.patient_id || '')
    const encounterId = String(row.encounter_id || '')
    const epoch = await lockContext(encounterId, patientId)
    if (!contextMatchesTarget(patientContext, encounterId, patientId, epoch)) return
    specimenAction.value.specimen_id = String(row.specimen_id || row.id || '')
    specimenAction.value.action = 'receive'
    specimenAction.value.expected_version = String(row.version ?? '')
    specimenAction.value.barcode = String(row.barcode || '')
    specimenApply.value.order_id = String(row.order_id || '')
    specimenApply.value.patient_id = patientId
    specimenApply.value.encounter_id = encounterId
  }

  async function selectLabReportRow(row: Record<string, unknown>) {
    const patientId = String(row.patient_id || '')
    const encounterId = String(row.encounter_id || '')
    const epoch = await lockContext(encounterId, patientId)
    if (!contextMatchesTarget(patientContext, encounterId, patientId, epoch)) return
    Object.assign(reportAction.value, {
      report_id: String(row.report_id || row.id || ''), expected_version: String(row.version ?? ''),
      action: 'verify', opinion: '', change_reason: '', content_json: '',
    })
    labCreate.value.specimen_id = String(row.specimen_id || labCreate.value.specimen_id)
    labQuery.value.patient_id = patientId
    labQuery.value.encounter_id = encounterId
  }

  async function selectImagingReportRow(row: Record<string, unknown>) {
    const patientId = String(row.patient_id || '')
    const encounterId = String(row.encounter_id || '')
    const epoch = await lockContext(encounterId, patientId)
    if (!contextMatchesTarget(patientContext, encounterId, patientId, epoch)) return
    Object.assign(reportAction.value, {
      report_id: String(row.report_id || row.id || ''), expected_version: String(row.version ?? ''),
      action: 'verify', opinion: '', change_reason: '', content_json: '',
    })
    imagingCreate.value.order_id = String(row.order_id || imagingCreate.value.order_id)
    imagingCreate.value.accession_no = String(row.accession_no || imagingCreate.value.accession_no)
    imagingQuery.value.patient_id = patientId
    imagingQuery.value.encounter_id = encounterId
  }

  async function selectCriticalRow(row: Record<string, unknown>) {
    const patientId = String(row.patient_id || '')
    const encounterId = String(row.encounter_id || '')
    const epoch = await lockContext(encounterId, patientId)
    if (!contextMatchesTarget(patientContext, encounterId, patientId, epoch)) return
    const deliveryId = String(row.delivery_id || row.id || '')
    const version = String(row.version ?? '')
    deliverForm.value.delivery_id = deliveryId
    ackForm.value.delivery_id = deliveryId
    ackForm.value.expected_version = version
    ackForm.value.password = ''
    ackForm.value.opinion = ''
    selectedCriticalCanAck.value = row.can_ack === true
  }

  function deliverCritical() {
    const payload: Record<string, unknown> = {}
    if (deliverForm.value.target_doctor_id.trim()) payload.target_doctor_id = deliverForm.value.target_doctor_id.trim()
    if (deliverForm.value.message.trim()) payload.message = deliverForm.value.message
    return withRefresh(() => diagnosticsApi.deliverCritical(deliverForm.value.delivery_id, {
      ...payload,
      channel: deliverForm.value.channel,
    }), '危急值送达已记录')
  }

  function acknowledgeCritical() {
    const form = ackForm.value
    if (!selectedCriticalCanAck.value) {
      return cmd.run(() => Promise.reject(new Error('当前岗位或危急值状态不可确认')), '危急值医师重认证确认已提交')
    }
    const version = toNumberOrNull(form.expected_version)
    const payload: Record<string, unknown> = {
      opinion: form.opinion,
      credential_method: form.credential_method,
    }
    if (version !== null) payload.expected_version = version
    const options = version !== null ? { ifMatch: version } : undefined
    return withRefresh(() => diagnosticsApi.acknowledgeCritical(form.delivery_id, {
      ...payload, password: form.password,
    }, options), '危急值医师重认证确认已提交')
  }

  useRealtimeRefresh(
    ['SPECIMEN_*', 'ORDER_ACTIVATED', 'ORDER_STOPPED', 'ORDER_DISCONTINUED', 'REPORT_RELEASED', 'CRITICAL_VALUE_*'],
    () => {
      void patientContext.refreshCurrent()
      void fetchSpecimens().catch(() => undefined)
      void fetchLabReports().catch(() => undefined)
      void fetchImagingReports().catch(() => undefined)
      void fetchCriticals().catch(() => undefined)
    },
  )

  onMounted(() => {
    if (tab.value === 'overview') void refreshSummary()
    void loadSpecimens()
    void loadLabReports()
    void loadImagingReports()
    void loadCriticals()
  })

  return {
    tab, cmd, patientContext, specimens, labReports, imagingReports, criticals,
    specimenQuery, specimenApply, specimenAction, labQuery, labCreate,
    imagingQuery, imagingCreate, reportAction, criticalQuery,
    deliverForm, ackForm, selectedCriticalCanAck,
    refreshSummary, loadSpecimens, applySpecimen, runSpecimenAction,
    loadLabReports, createLabReport, loadImagingReports, createImagingReport,
    runReportAction, loadCriticals, selectSpecimenRow, selectLabReportRow,
    selectImagingReportRow, selectCriticalRow, deliverCritical, acknowledgeCritical,
  }
}
