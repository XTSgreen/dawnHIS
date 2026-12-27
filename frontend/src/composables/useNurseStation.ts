import { onMounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { diagnosticsApi, ordersApi, patientApi } from '@/api/clinical'
import { gatewayApi } from '@/api/governance'
import { useCommand } from '@/composables/useCommand'
import { useNurseForms } from '@/composables/useNurseForms'
import {
  contextMatchesTarget, lockPatientContext, requireLockedTarget, usePatientContextSync,
} from '@/composables/usePatientContextSync'
import { useRealtimeRefresh } from '@/composables/useRealtimeEvents'
import {
  assertTargetOwner, captureWriteTarget, rememberTargetOwner, requireWriteTarget,
  targetStillCurrent, type TargetOwner,
} from '@/composables/useWriteOwnership'
import { useSessionStore } from '@/stores/session'
import { extractRows } from '@/utils/format'

type TabKey = 'overview' | 'tasks' | 'medication'

const TRIAGE_VITALS = {
  gcs: [3, 15], spo2: [0, 100], sbp: [0, 300], dbp: [0, 200],
  hr: [0, 300], rr: [0, 80], temp: [25, 46], pain: [0, 10],
} as const
export function useNurseStation() {
  const route = useRoute()
  const session = useSessionStore()
  const sectionToTab: Record<string, TabKey> = { home: 'overview', tasks: 'tasks', medication: 'medication' }
  const tab = ref<TabKey>(sectionToTab[String(route.meta.section ?? 'home')] ?? 'overview')
  watch(() => route.meta.section, (section) => {
    tab.value = sectionToTab[String(section ?? 'home')] ?? 'overview'
  })

  const cmd = useCommand()
  const mars = ref<Record<string, unknown>[]>([])
  const skinTests = ref<Record<string, unknown>[]>([])
  const specimens = ref<Record<string, unknown>[]>([])
  const criticals = ref<Record<string, unknown>[]>([])
  const approvals = ref<Record<string, unknown>[]>([])
  const plans = ref<Record<string, unknown>[]>([])
  const planQueue = ref<Record<string, unknown>[]>([])
  const skinTestOwners = new Map<string, TargetOwner>()
  let orderPlanLoadSeq = 0
  const {
    marQuery, skinQuery, specimenQuery, specimenForm, skinOrderForm, skinRecordForm,
    gateForm, dualVisible, dualSkinTestId, dualResult, dualVersion, overrideForm,
    overrideQuery, adminForm, prnForm, triageForm, resetForContext,
  } = useNurseForms()
  const patientContext = usePatientContextSync((context) => {
    resetForContext(context)
    clearOrderPlans()
    cmd.result.value = null
  })
  async function lockContext(encounterId?: string, patientId?: string): Promise<number> {
    return lockPatientContext(patientContext, encounterId, patientId)
  }
  function clearOrderPlans() {
    orderPlanLoadSeq += 1
    plans.value = []
  }
  function runForPatient<T>(task: () => Promise<T>, okMessage: string) {
    const epoch = patientContext.contextEpoch
    return cmd.run(task, okMessage, () => patientContext.contextEpoch !== epoch)
  }
  function refreshAfter<T>(task: () => Promise<T>, ok: string) {
    return runForPatient(task, ok).then((res) => {
      if (res !== undefined) void patientContext.refreshCurrent()
      return res
    })
  }
  function refreshSummary() { return cmd.load(() => gatewayApi.summary(), '护理概览已刷新') }
  async function fetchMars(): Promise<Record<string, unknown>> {
    const epoch = patientContext.contextEpoch
    const params: Record<string, unknown> = {}
    if (marQuery.value.order_id.trim()) params.order_id = marQuery.value.order_id.trim()
    if (marQuery.value.plan_id.trim()) params.plan_id = marQuery.value.plan_id.trim()
    const res = await ordersApi.listAdministrations(params)
    if (epoch !== patientContext.contextEpoch) return res
    mars.value = extractRows(res)
    return res
  }
  function loadMars() {
    const epoch = patientContext.contextEpoch
    return cmd.load(fetchMars, '给药任务已刷新', '', () => patientContext.contextEpoch !== epoch)
  }
  async function fetchSkinTests(): Promise<Record<string, unknown>> {
    const epoch = patientContext.contextEpoch
    const params: Record<string, unknown> = {}
    if (skinQuery.value.patient_id.trim()) params.patient_id = skinQuery.value.patient_id.trim()
    if (skinQuery.value.order_id.trim()) params.order_id = skinQuery.value.order_id.trim()
    const res = await ordersApi.listSkinTests(params)
    if (epoch !== patientContext.contextEpoch) return res
    skinTests.value = extractRows(res)
    return res
  }
  function loadSkinTests() {
    const epoch = patientContext.contextEpoch
    return cmd.load(fetchSkinTests, '皮试任务已刷新', '', () => patientContext.contextEpoch !== epoch)
  }
  async function fetchSpecimens(): Promise<Record<string, unknown>> {
    const epoch = patientContext.contextEpoch
    const status = specimenQuery.value.status.trim()
    const res = await diagnosticsApi.listSpecimens(status ? { status } : {})
    if (epoch !== patientContext.contextEpoch) return res
    specimens.value = extractRows(res)
    return res
  }
  function loadSpecimens() {
    const epoch = patientContext.contextEpoch
    return cmd.load(fetchSpecimens, '标本任务已刷新', '', () => patientContext.contextEpoch !== epoch)
  }
  async function fetchCriticals(): Promise<Record<string, unknown>> {
    const epoch = patientContext.contextEpoch
    const res = await diagnosticsApi.listCriticals({ limit: 100 })
    if (epoch !== patientContext.contextEpoch) return res
    criticals.value = extractRows(res)
    return res
  }
  function loadCriticals() {
    const epoch = patientContext.contextEpoch
    return cmd.load(fetchCriticals, '危急值列表已刷新', '', () => patientContext.contextEpoch !== epoch)
  }
  async function fetchPlans(orderId: string): Promise<Record<string, unknown>> {
    const seq = ++orderPlanLoadSeq
    plans.value = []
    if (!orderId) return { plans: [] }
    const epoch = patientContext.contextEpoch
    const res = await ordersApi.listPlans(orderId)
    if (epoch !== patientContext.contextEpoch || seq !== orderPlanLoadSeq) return res
    const rows = Array.isArray(res.plans)
      ? res.plans.filter((row): row is Record<string, unknown> => Boolean(row) && typeof row === 'object')
      : extractRows(res)
    plans.value = rows
      .filter((row) => !row.order_id || String(row.order_id) === orderId)
      .map((row) => ({ ...row, order_id: String(row.order_id || orderId) }))
    return res
  }
  function loadPlans() {
    const orderId = adminForm.value.order_id.trim()
    if (!orderId) {
      clearOrderPlans()
      return cmd.load(() => Promise.resolve({ plans: [] }), '请先点选任务行带入医嘱 ID 再加载执行计划')
    }
    const epoch = patientContext.contextEpoch
    return cmd.load(
      () => fetchPlans(orderId), '待执行给药计划已刷新', '',
      () => patientContext.contextEpoch !== epoch,
    )
  }
  async function fetchPlanQueue(): Promise<Record<string, unknown>> {
    const res = await ordersApi.listPlanWorkqueue()
    planQueue.value = Array.isArray(res.plans)
      ? res.plans.filter((row): row is Record<string, unknown> => Boolean(row) && typeof row === 'object')
      : extractRows(res)
    return res
  }
  function loadPlanQueue() {
    return cmd.load(fetchPlanQueue, '病区待执行计划队列已刷新')
  }
  function applyPlanDoseRoute(row: Record<string, unknown>) {
    const dose = row.dose ?? row.dose_given
    if (dose !== null && dose !== undefined && String(dose).trim() !== '') {
      adminForm.value.dose_given = String(dose)
    }
    if (typeof row.route === 'string' && row.route.trim()) {
      adminForm.value.route = row.route.trim()
    }
  }
  async function selectPlanQueueRow(row: Record<string, unknown>) {
    const orderId = String(row.order_id || '')
    const planId = String(row.plan_id || row.id || '')
    const patientId = String(row.patient_id || '')
    const encounterId = String(row.encounter_id || '')
    const drugCode = String(row.drug_code || '')
    clearOrderPlans()
    const epoch = await lockContext(encounterId, patientId)
    if (!contextMatchesTarget(patientContext, encounterId, patientId, epoch)) return
    bindTaskIds(orderId, planId, patientId, encounterId, drugCode)
    adminForm.value.plan_id = planId
    adminForm.value.order_id = orderId
    applyPlanDoseRoute(row)
    if (orderId) void fetchPlans(orderId).catch(() => undefined)
  }
  function loadEncountersForTriage() {
    const epoch = patientContext.contextEpoch
    return cmd.load(async () => {
      const res = await patientApi.listEncounters({ limit: 20 })
      if (epoch !== patientContext.contextEpoch) return res
      return res
    }, '病区就诊上下文已加载', '', () => patientContext.contextEpoch !== epoch)
  }
  function bindTaskIds(orderId: string, planId: string, patientId: string, encounterId: string, drugCode = '') {
    Object.assign(adminForm.value, { order_id: orderId, plan_id: planId, patient_id: patientId, encounter_id: encounterId })
    Object.assign(gateForm.value, { order_id: orderId, plan_id: planId, patient_id: patientId, encounter_id: encounterId, drug_code: drugCode })
    Object.assign(prnForm.value, { order_id: orderId, plan_id: planId, patient_id: patientId, encounter_id: encounterId })
    Object.assign(skinOrderForm.value, {
      order_id: orderId, plan_id: planId, patient_id: patientId, encounter_id: encounterId, drug_code: drugCode,
    })
    if (encounterId) triageForm.value.encounter_id = encounterId
  }
  async function selectMarsRow(row: Record<string, unknown>) {
    const orderId = String(row.order_id || '')
    const planId = String(row.plan_id || '')
    const patientId = String(row.patient_id || '')
    const encounterId = String(row.encounter_id || '')
    clearOrderPlans()
    const epoch = await lockContext(encounterId, patientId)
    if (!contextMatchesTarget(patientContext, encounterId, patientId, epoch)) return
    bindTaskIds(orderId, planId, patientId, encounterId, String(row.drug_code || ''))
    adminForm.value.batch_no = String(row.batch_no || '')
    if (orderId) void fetchPlans(orderId).catch(() => undefined)
  }
  function selectPlanRow(row: Record<string, unknown>) {
    const planId = String(row.plan_id || row.id || '')
    const rowOrderId = String(row.order_id || '').trim()
    const currentOrderId = adminForm.value.order_id.trim()
    if (rowOrderId && currentOrderId && rowOrderId !== currentOrderId) return
    const orderId = rowOrderId || currentOrderId
    if (!planId || !orderId) return
    Object.assign(adminForm.value, { plan_id: planId, order_id: orderId })
    for (const form of [prnForm, skinOrderForm, gateForm]) {
      Object.assign(form.value, { plan_id: planId, order_id: orderId })
    }
    applyPlanDoseRoute(row)
  }
  async function selectSkinTestRow(row: Record<string, unknown>) {
    const skinTestId = String(row.skin_test_id || row.id || '')
    const orderId = String(row.order_id || '')
    const planId = String(row.plan_id || '')
    const patientId = String(row.patient_id || '')
    const encounterId = String(row.encounter_id || '')
    const drugCode = String(row.drug_code || '')
    clearOrderPlans()
    const epoch = await lockContext(encounterId, patientId)
    if (!contextMatchesTarget(patientContext, encounterId, patientId, epoch)) return
    bindTaskIds(orderId, planId, patientId, encounterId, drugCode)
    rememberTargetOwner(skinTestOwners, skinTestId, captureWriteTarget(patientContext, encounterId, patientId))
    Object.assign(skinRecordForm.value, {
      skin_test_id: skinTestId, order_id: orderId, plan_id: planId,
      patient_id: patientId, encounter_id: encounterId,
    })
    dualSkinTestId.value = skinTestId
    dualResult.value = String(row.result || '').toUpperCase() === 'POSITIVE' ? 'POSITIVE' : 'NEGATIVE'
    dualVersion.value = typeof row.version === 'number' ? row.version : null
    if (orderId) void fetchPlans(orderId).catch(() => undefined)
  }
  async function selectSpecimenRow(row: Record<string, unknown>) {
    const specimenId = String(row.specimen_id || row.id || '')
    const orderId = String(row.order_id || '')
    const patientId = String(row.patient_id || '')
    const encounterId = String(row.encounter_id || '')
    const epoch = await lockContext(encounterId, patientId)
    if (!contextMatchesTarget(patientContext, encounterId, patientId, epoch)) return
    specimenForm.value.specimen_id = specimenId
    specimenForm.value.barcode = String(row.barcode || '')
    specimenForm.value.order_id = orderId
    specimenForm.value.patient_id = patientId
    specimenForm.value.encounter_id = encounterId
    triageForm.value.encounter_id = encounterId
  }
  function submitTriage() {
    return refreshAfter(async () => {
      const encounterId = triageForm.value.encounter_id.trim()
      if (!encounterId) throw new Error('请填写急诊就诊 ID')
      const vitals: Record<string, number> = {}
      for (const key of Object.keys(TRIAGE_VITALS) as (keyof typeof TRIAGE_VITALS)[]) {
        const raw = String(triageForm.value[key] ?? '').trim()
        if (raw === '') continue
        const value = Number(raw)
        const [low, high] = TRIAGE_VITALS[key]
        if (!Number.isFinite(value) || value < low || value > high) {
          throw new Error(`生命体征 ${key} 无效（应为 ${low}-${high}）`)
        }
        vitals[key] = value
      }
      const complaint = triageForm.value.chief_complaint.trim()
      if (Object.keys(vitals).length === 0 && !complaint) {
        throw new Error('请至少录入 1 项实测生命体征或危急主诉，禁止提交空值')
      }
      return patientApi.triage(encounterId, {
        level: Number(triageForm.value.level),
        vitals,
        chief_complaint: complaint,
      })
    }, '急诊分诊已提交')
  }
  function collectSpecimen() {
    return refreshAfter(() => {
      requireLockedTarget(patientContext, specimenForm.value.encounter_id, specimenForm.value.patient_id)
      return diagnosticsApi.specimenAction(specimenForm.value.specimen_id, 'collect', {
        barcode: specimenForm.value.barcode || undefined,
      })
    }, '标本采集已提交')
  }
  function orderSkinTest() {
    return refreshAfter(async () => {
      const target = captureWriteTarget(patientContext, skinOrderForm.value.encounter_id, skinOrderForm.value.patient_id)
      requireWriteTarget(patientContext, target)
      const orderId = skinOrderForm.value.order_id
      const planId = skinOrderForm.value.plan_id
      const drugCode = skinOrderForm.value.drug_code
      const testType = skinOrderForm.value.test_type
      const res = await ordersApi.orderSkinTest({
        order_id: orderId, plan_id: planId, drug_code: drugCode, test_type: testType,
      })
      const skinTestId = res.skin_test_id ?? res.id
      const respPatient = typeof res.patient_id === 'string' ? res.patient_id.trim() : ''
      const respEncounter = typeof res.encounter_id === 'string' ? res.encounter_id.trim() : ''
      const responseMatches = Boolean(
        respPatient && respEncounter && respPatient === target.patientId && respEncounter === target.encounterId,
      )
      if (typeof skinTestId === 'string' && responseMatches) {
        rememberTargetOwner(skinTestOwners, skinTestId, target)
        if (targetStillCurrent(patientContext, target)) {
          skinRecordForm.value.skin_test_id ||= skinTestId
          dualSkinTestId.value ||= skinTestId
        }
      }
      return res
    }, '皮试医嘱已结构化开立')
  }
  function recordSkinResult() {
    return refreshAfter(async () => {
      const skinTestId = skinRecordForm.value.skin_test_id.trim()
      const result = skinRecordForm.value.result
      const target = captureWriteTarget(patientContext, skinRecordForm.value.encounter_id, skinRecordForm.value.patient_id)
      assertTargetOwner(patientContext, skinTestOwners, skinTestId, '皮试')
      const res = await ordersApi.recordSkinTest(skinTestId, {
        result, batch_no: skinRecordForm.value.batch_no, notes: skinRecordForm.value.notes,
      })
      if (targetStillCurrent(patientContext, target)) {
        dualSkinTestId.value = skinTestId
        dualResult.value = result
      }
      return res
    }, '皮试结果已录入，等待双人独立双签')
  }
  function openDualSign() {
    dualSkinTestId.value = skinRecordForm.value.skin_test_id
    dualResult.value = skinRecordForm.value.result
    dualVersion.value = null
    dualVisible.value = true
  }
  function onDualSuccess(response: Record<string, unknown>) {
    cmd.error.value = ''
    cmd.message.value = response.status === 'COMPLETED' ? '皮试双签完成，已刷新最新状态' : '已记录当前签署人签名槽'
    cmd.result.value = response
    void fetchSkinTests().catch(() => undefined)
    void patientContext.refreshCurrent()
  }
  function onDualUnauthorized(message: string) {
    cmd.error.value = message
  }
  function checkGate() {
    return runForPatient(() => {
      requireLockedTarget(patientContext, gateForm.value.encounter_id, gateForm.value.patient_id)
      return ordersApi.skinTestGate({
        order_id: gateForm.value.order_id,
        plan_id: gateForm.value.plan_id,
        patient_id: gateForm.value.patient_id,
        drug_code: gateForm.value.drug_code,
      })
    }, '皮试硬闸校验完成')
  }
  function applyApprovalNo() {
    adminForm.value.approval_no = overrideForm.value.approval_no.trim()
    cmd.message.value = '已填入医师签发的审批号，供给药消费'
  }
  function loadApprovals() {
    const epoch = patientContext.contextEpoch
    return cmd.load(async () => {
      const res = await ordersApi.listOverrideApprovals(overrideQuery.value.order_id.trim() ? { order_id: overrideQuery.value.order_id.trim() } : {})
      if (epoch !== patientContext.contextEpoch) return res
      approvals.value = extractRows(res)
      return res
    }, '审批令牌列表已刷新', '', () => patientContext.contextEpoch !== epoch)
  }
  function executeAdministration() {
    const payload: Record<string, unknown> = {
      plan_id: adminForm.value.plan_id, order_id: adminForm.value.order_id,
      admin_seq: Number(adminForm.value.admin_seq) || 1, patient_no: adminForm.value.patient_no,
      dose_given: adminForm.value.dose_given, route: adminForm.value.route,
      batch_no: adminForm.value.batch_no, indication_code: adminForm.value.indication_code,
      approval_no: adminForm.value.approval_no, patient_id: adminForm.value.patient_id,
    }
    for (const key of ['order_id', 'patient_id'] as const) {
      const value = String(payload[key] ?? '').trim()
      if (value) payload[key] = value
      else delete payload[key]
    }
    return refreshAfter(() => {
      requireLockedTarget(patientContext, adminForm.value.encounter_id, adminForm.value.patient_id)
      return ordersApi.executeAdministration(payload)
    }, '统一给药执行已提交')
  }
  function checkPrn() {
    const payload: Record<string, unknown> = {
      order_id: prnForm.value.order_id,
      plan_id: prnForm.value.plan_id,
      indication_code: prnForm.value.indication_code,
    }
    if (prnForm.value.proposed_at.trim()) payload.proposed_at = prnForm.value.proposed_at.trim()
    return runForPatient(() => {
      requireLockedTarget(patientContext, prnForm.value.encounter_id, prnForm.value.patient_id)
      return ordersApi.prnEligibility(payload)
    }, 'PRN 适应证与间隔校验完成')
  }
  useRealtimeRefresh(
    ['ORDER_ACTIVATED', 'ORDER_STOPPED', 'ORDER_DISCONTINUED', 'ORDER_CANCELLED', 'SPECIMEN_*', 'CRITICAL_VALUE_*'],
    () => {
      void patientContext.refreshCurrent()
      void fetchMars().catch(() => undefined)
      void fetchSpecimens().catch(() => undefined)
      void fetchCriticals().catch(() => undefined)
      if (skinQuery.value.patient_id.trim() || skinQuery.value.order_id.trim()) {
        void fetchSkinTests().catch(() => undefined)
      }
      if (adminForm.value.order_id.trim()) {
        void fetchPlans(adminForm.value.order_id.trim()).catch(() => undefined)
      }
      void fetchPlanQueue().catch(() => undefined)
    },
  )
  onMounted(() => {
    void fetchPlanQueue().catch(() => undefined)
    if (tab.value === 'overview') void refreshSummary()
    if (tab.value === 'tasks') {
      void fetchMars()
      void fetchSkinTests()
      void fetchSpecimens()
      void fetchCriticals()
    }
    if (tab.value === 'medication') void loadApprovals()
  })

  return {
    tab, cmd, session, patientContext, mars, skinTests, specimens, criticals, approvals, plans, planQueue,
    marQuery, skinQuery, specimenQuery, specimenForm,
    skinOrderForm, skinRecordForm, gateForm, dualVisible, dualSkinTestId, dualResult, dualVersion,
    overrideForm, overrideQuery, adminForm, prnForm, triageForm,
    refreshSummary, loadMars, loadSkinTests, loadSpecimens, loadCriticals, loadPlans, loadPlanQueue,
    loadEncountersForTriage, selectMarsRow, selectPlanRow, selectPlanQueueRow, selectSkinTestRow, selectSpecimenRow,
    submitTriage, collectSpecimen, orderSkinTest, recordSkinResult, openDualSign,
    onDualSuccess, onDualUnauthorized, checkGate, applyApprovalNo, loadApprovals,
    executeAdministration, checkPrn,
  }
}
