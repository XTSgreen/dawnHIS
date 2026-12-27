import { onMounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { emrApi, ordersApi, patientApi } from '@/api/clinical'
import { gatewayApi } from '@/api/governance'
import { useCommand } from '@/composables/useCommand'
import { useOpdForms } from '@/composables/useOpdForms'
import { useOpdPatientScope } from '@/composables/useOpdPatientScope'
import { usePatientContextSync } from '@/composables/usePatientContextSync'
import { useRealtimeRefresh } from '@/composables/useRealtimeEvents'
import {
  assertTargetOwner, captureWriteTarget, rememberTargetOwner, requireWriteTarget,
  targetStillCurrent, type TargetOwner,
} from '@/composables/useWriteOwnership'
import { useSessionStore } from '@/stores/session'
import { extractRows, parseJsonField } from '@/utils/format'

export type OpdTabKey = 'overview' | 'clinic' | 'notes' | 'orders'

export const OPD_FREQ_OPTIONS = [
  'QD', 'BID', 'TID', 'QID', 'Q8H', 'Q6H', 'Q12H', 'PRN', 'LONG_PRN', 'TEMP', 'LONG', 'STAT',
]
export const OPD_PLAN_RULE_OPTIONS = ['FIXED_TIMES', 'STAT', 'PRN', 'TEMP', 'LONG', 'Q8H']

function toNumberOrNull(raw: string): number | null {
  return raw.trim() === '' ? null : Number(raw)
}

export function useOpdDoctor() {
  const route = useRoute()
  const session = useSessionStore()
  const sectionToTab: Record<string, OpdTabKey> = {
    home: 'overview', clinic: 'clinic', notes: 'notes', orders: 'orders',
  }
  const tab = ref<OpdTabKey>(sectionToTab[String(route.meta.section ?? 'home')] ?? 'overview')
  watch(() => route.meta.section, (section) => {
    tab.value = sectionToTab[String(section ?? 'home')] ?? 'overview'
  })
  const cmd = useCommand()
  const encounters = ref<Record<string, unknown>[]>([])
  const orders = ref<Record<string, unknown>[]>([])
  const departmentCode = ref('')
  const callNextInput = ref('')
  const roomId = ref('')
  const encounterQuery = ref('')
  const ticketId = ref('')
  const leaseToken = ref('')
  const ticketVersion = ref('')
  const {
    startEncounterId, startEncounterVersion, noteForm, signForm, amendForm, versionsForm,
    overrideForm, orderForm, actionForm, planForm, resetForContext,
  } = useOpdForms()
  const patientContext = usePatientContextSync((context) => {
    resetForContext(context)
    orders.value = []
    cmd.result.value = null
  })
  const noteOwners = new Map<string, TargetOwner>()
  function rememberNoteOwners(rows: unknown, fallback?: TargetOwner) {
    for (const raw of Array.isArray(rows) ? rows : [rows]) {
      if (!raw || typeof raw !== 'object') continue
      const row = raw as Record<string, unknown>
      const id = row.note_id ?? row.id
      if (typeof id !== 'string' || !id.trim()) continue
      const encounterId = String(row.encounter_id || fallback?.encounterId || '').trim()
      const patientId = String(row.patient_id || fallback?.patientId || '').trim()
      if (encounterId || patientId) {
        rememberTargetOwner(noteOwners, id, {
          epoch: patientContext.contextEpoch, encounterId, patientId,
        })
      }
    }
  }
  const { lockContext, selectEncounter, selectQueueTicket } = useOpdPatientScope(
    patientContext,
    { startEncounterId, startEncounterVersion, ticketId, ticketVersion },
  )

  function refreshSummary() {
    return cmd.load(() => gatewayApi.summary(), '门诊概览已刷新')
  }

  function runForPatient<T>(task: () => Promise<T>, okMessage: string) {
    const epoch = patientContext.contextEpoch
    return cmd.run(task, okMessage, () => patientContext.contextEpoch !== epoch)
  }

  function deviceFingerprint(): string {
    return `WEB-${session.terminalSession?.terminalCode || 'OPD-01'}`
  }

  function callNext() {
    const dept = callNextInput.value.trim() || departmentCode.value.trim()
    return cmd.run(async () => {
      const res = await patientApi.callNext({
        ...(dept ? { department_code: dept } : {}),
        session_id: session.terminalSession?.sessionId || '',
        device_fingerprint: deviceFingerprint(),
        room_id: roomId.value.trim(),
      })
      if (typeof res.ticket_id === 'string') ticketId.value = res.ticket_id
      if (typeof res.lease_token === 'string') leaseToken.value = res.lease_token
      ticketVersion.value = typeof res.version === 'number' ? String(res.version) : ''
      if (typeof res.room_id === 'string' && res.room_id) roomId.value = res.room_id
      const encounterId = typeof res.encounter_id === 'string' ? res.encounter_id : ''
      const patientId = typeof res.patient_id === 'string' ? res.patient_id : ''
      if (encounterId || patientId) {
        await lockContext(encounterId, patientId)
        if (encounterId) startEncounterId.value = encounterId
      }
      return res
    }, '已请求叫号下一位')
  }

  function acceptTicket() {
    const version = toNumberOrNull(ticketVersion.value)
    return cmd.run(async () => {
      const res = await patientApi.acceptTicket(ticketId.value.trim(), {
        lease_token: leaseToken.value,
        session_id: session.terminalSession?.sessionId || '',
        device_fingerprint: deviceFingerprint(),
        ...(version !== null ? { expected_version: version } : {}),
      }, version !== null ? { ifMatch: version } : undefined)
      if (typeof res.version === 'number') ticketVersion.value = String(res.version)
      const encounterId = typeof res.encounter_id === 'string' ? res.encounter_id : ''
      const patientId = typeof res.patient_id === 'string' ? res.patient_id : ''
      leaseToken.value = ''
      if (encounterId || patientId) await lockContext(encounterId, patientId)
      if (encounterId) startEncounterId.value = encounterId
      if (typeof res.encounter_version === 'number') startEncounterVersion.value = String(res.encounter_version)
      return res
    }, '已接诊该候诊票')
  }

  function completeTicket() {
    const version = toNumberOrNull(ticketVersion.value)
    return runForPatient(async () => {
      const res = await patientApi.completeTicket(ticketId.value.trim(), {
        ...(version !== null ? { expected_version: version } : {}),
        reason: '门诊接诊完成',
      }, version !== null ? { ifMatch: version } : undefined)
      if (typeof res.version === 'number') ticketVersion.value = String(res.version)
      return res
    }, '号票已完成，可继续叫号下一位')
  }

  function startEncounter() {
    const id = startEncounterId.value.trim()
    const version = toNumberOrNull(startEncounterVersion.value)
    return runForPatient(async () => {
      const res = await patientApi.startEncounter(
        id,
        version !== null ? { expected_version: version } : {},
        version !== null ? { ifMatch: version } : undefined,
      )
      if (typeof res.version === 'number') startEncounterVersion.value = String(res.version)
      return res
    }, '就诊已开始')
  }

  function closeEncounter() {
    const id = startEncounterId.value.trim()
    const version = toNumberOrNull(startEncounterVersion.value)
    return runForPatient(async () => {
      const res = await patientApi.closeEncounter(id, {
        status: 'CLOSED',
        reason: '门诊就诊完结',
        ...(version !== null ? { expected_version: version } : {}),
      }, version !== null ? { ifMatch: version } : undefined)
      if (typeof res.version === 'number') startEncounterVersion.value = String(res.version)
      return res
    }, '就诊已完结')
  }

  function loadEncounters() {
    const epoch = patientContext.contextEpoch
    return cmd.load(async () => {
      const params: Record<string, unknown> = { limit: 50 }
      const dept = encounterQuery.value.trim() || departmentCode.value.trim()
      if (dept) params.department_code = dept
      const res = await patientApi.listEncounters(params)
      if (epoch !== patientContext.contextEpoch) return res
      encounters.value = extractRows(res)
      return res
    }, '就诊列表已刷新', '', () => patientContext.contextEpoch !== epoch)
  }

  function saveNote() {
    return runForPatient(async () => {
      const target = captureWriteTarget(patientContext, noteForm.value.encounter_id)
      requireWriteTarget(patientContext, target)
      const content = parseJsonField(noteForm.value.content_json, '病历正文')
      const version = toNumberOrNull(noteForm.value.expected_version)
      const res = await emrApi.saveNote({
        encounter_id: target.encounterId,
        note_type: noteForm.value.note_type,
        template_code: noteForm.value.template_code,
        template_version: Number(noteForm.value.template_version) || 1,
        content_json: content,
        ...(version !== null ? { expected_version: version } : {}),
      }, version !== null ? { ifMatch: version } : undefined)
      rememberNoteOwners(res, target)
      const noteId = res.note_id ?? res.id
      if (typeof noteId === 'string' && targetStillCurrent(patientContext, target)) {
        signForm.value.note_id ||= noteId
        amendForm.value.note_id ||= noteId
        versionsForm.value.note_id ||= noteId
      }
      if (targetStillCurrent(patientContext, target) && typeof res.version === 'number') {
        const next = String(res.version)
        noteForm.value.expected_version = next
        signForm.value.expected_version = next
        amendForm.value.expected_version = next
      }
      return res
    }, '病历草稿已保存，签署版本已同步')
  }

  function signNote() {
    const target = captureWriteTarget(patientContext)
    return runForPatient(async () => {
      const noteId = signForm.value.note_id.trim()
      assertTargetOwner(patientContext, noteOwners, noteId, '病历')
      const version = toNumberOrNull(signForm.value.expected_version)
      const res = await emrApi.signNote(
        noteId,
        { password: signForm.value.password, ...(version !== null ? { expected_version: version } : {}) },
        version !== null ? { ifMatch: version } : undefined,
      )
      rememberNoteOwners(res, target)
      return res
    }, '病历已签署')
  }

  function amendNote() {
    const target = captureWriteTarget(patientContext)
    return runForPatient(async () => {
      const noteId = amendForm.value.note_id.trim()
      assertTargetOwner(patientContext, noteOwners, noteId, '病历')
      const content = parseJsonField(amendForm.value.content_json, '修订正文')
      const version = toNumberOrNull(amendForm.value.expected_version)
      const res = await emrApi.amendNote(
        noteId,
        {
          base_version_id: amendForm.value.base_version_id || undefined,
          reason_code: amendForm.value.reason_code,
          reason_text: amendForm.value.reason_text,
          content_json: content,
          password: amendForm.value.password,
          ...(version !== null ? { expected_version: version } : {}),
        },
        version !== null ? { ifMatch: version } : undefined,
      )
      rememberNoteOwners(res, target)
      return res
    }, '病历受控修订已提交')
  }

  function verifyNote() {
    return cmd.run(() => emrApi.verifyNote(versionsForm.value.note_id), '病历快照验签完成')
  }

  function loadVersions() {
    const epoch = patientContext.contextEpoch
    return cmd.load(async () => {
      const res = await emrApi.listNoteVersions(versionsForm.value.note_id)
      if (epoch !== patientContext.contextEpoch) return res
      rememberNoteOwners(res.versions ?? res)
      return res
    }, '病历版本列表已加载', '', () => patientContext.contextEpoch !== epoch)
  }

  function draftOrder() {
    return runForPatient(async () => {
      const target = captureWriteTarget(patientContext, orderForm.value.encounter_id)
      requireWriteTarget(patientContext, target)
      const payload: Record<string, unknown> = { ...orderForm.value, encounter_id: target.encounterId }
      payload.dose = orderForm.value.dose
      payload.max_daily_dose = orderForm.value.max_daily_dose
      payload.min_interval_minutes = Number(orderForm.value.min_interval_minutes) || 0
      payload.prn_max_per_day = Number(orderForm.value.prn_max_per_day) || 0
      if (orderForm.value.indication_codes.trim()) {
        payload.indication_codes = orderForm.value.indication_codes
          .split(',').map((item) => item.trim()).filter(Boolean)
      } else {
        delete payload.indication_codes
      }
      if (!orderForm.value.start_at.trim()) delete payload.start_at
      if (!orderForm.value.end_at.trim()) delete payload.end_at
      if (!orderForm.value.authorized_qty.trim()) delete payload.authorized_qty
      if (!orderForm.value.total_doses.trim()) delete payload.total_doses
      else payload.total_doses = Number(orderForm.value.total_doses)
      const res = await ordersApi.draftOrder(payload)
      const orderId = res.order_id ?? res.id
      if (typeof orderId === 'string' && targetStillCurrent(patientContext, target)) {
        actionForm.value.order_id = orderId
        planForm.value.order_id = orderId
      }
      void patientContext.refreshCurrent()
      return res
    }, '医嘱草稿已保存')
  }

  function evaluateSafety() {
    const payload: Record<string, unknown> = {
      encounter_id: orderForm.value.encounter_id,
      drug_code: orderForm.value.drug_code,
      dose: orderForm.value.dose,
      dose_unit: orderForm.value.dose_unit,
      route: orderForm.value.route,
      freq_code: orderForm.value.freq_code,
    }
    if (actionForm.value.order_id.trim()) payload.order_id = actionForm.value.order_id.trim()
    return runForPatient(() => ordersApi.evaluateSafety(payload), '用药安全评估完成')
  }

  function loadOrders() {
    const epoch = patientContext.contextEpoch
    return cmd.load(async () => {
      const encounterId = orderForm.value.encounter_id.trim()
      const res = await ordersApi.listOrders(encounterId ? { encounter_id: encounterId } : {})
      if (epoch !== patientContext.contextEpoch) return res
      orders.value = extractRows(res)
      return res
    }, '医嘱列表已刷新', '', () => patientContext.contextEpoch !== epoch)
  }

  function runOrderAction() {
    const orderId = actionForm.value.order_id.trim()
    const version = toNumberOrNull(actionForm.value.expected_version)
    const options = version !== null ? { ifMatch: version } : undefined
    const action = actionForm.value.action
    if (action === 'verify') {
      return runForPatient(() => ordersApi.verifyOrder(orderId, {
        opinion: actionForm.value.opinion,
        warning_reason: actionForm.value.warning_reason,
        ...(actionForm.value.override_approval_no.trim()
          ? { override_approval_no: actionForm.value.override_approval_no.trim() } : {}),
        ...(version !== null ? { expected_version: version } : {}),
      }, options), '医嘱核验完成')
    }
    if (action === 'activate') {
      return runForPatient(async () => {
        const res = await ordersApi.activateOrder(
          orderId, version !== null ? { expected_version: version } : {}, options,
        )
        await patientContext.refreshCurrent()
        return res
      }, '医嘱已生效，已自动流转至收费台与药房待办')
    }
    if (action === 'discontinue') {
      return runForPatient(() => ordersApi.discontinueOrder(orderId, {
        reason_code: actionForm.value.reason_code || 'CLINICAL_CHANGE',
        reason_text: actionForm.value.opinion,
        ...(version !== null ? { expected_version: version } : {}),
      }, options), '停嘱已提交')
    }
    return runForPatient(() => ordersApi.cancelOrder(orderId, {
      reason_text: actionForm.value.opinion,
      ...(version !== null ? { expected_version: version } : {}),
    }, options), '草稿医嘱已作废')
  }

  function issueOverrideApproval() {
    const password = overrideForm.value.password
    overrideForm.value.password = ''
    return runForPatient(() => ordersApi.issueOverrideApproval({
      ...overrideForm.value,
      password,
      ttl_seconds: Number(overrideForm.value.ttl_seconds) || 300,
    }), '独立审批令牌已签发')
  }

  function applyIssuedApproval() {
    const result = cmd.result.value as Record<string, unknown> | null
    if (result && typeof result.approval_no === 'string') {
      actionForm.value.override_approval_no = result.approval_no
    }
  }

  function generatePlans() {
    const payload: Record<string, unknown> = {
      order_id: planForm.value.order_id,
      rule_type: planForm.value.rule_type,
    }
    if (planForm.value.rule_type === 'FIXED_TIMES') {
      payload.fixed_times = planForm.value.fixed_times
        .split(',').map((item) => item.trim()).filter(Boolean)
    }
    if (planForm.value.start_at.trim()) payload.start_at = planForm.value.start_at
    if (planForm.value.end_at.trim()) payload.end_at = planForm.value.end_at
    return runForPatient(() => ordersApi.generatePlans(payload), '执行计划已生成')
  }

  useRealtimeRefresh(['ORDER_*', 'REPORT_RELEASED', 'CRITICAL_VALUE_*', 'QUEUE_*', 'MICRO_PLUGIN_DRAFT_APPLIED'], () => {
    void patientContext.refreshCurrent()
    if (tab.value === 'orders') void loadOrders()
    if (tab.value === 'clinic') void loadEncounters()
    if (tab.value === 'overview') void refreshSummary()
  })

  onMounted(() => {
    departmentCode.value = ''
    if (!roomId.value) roomId.value = `ROOM-${session.user?.username || 'OPD'}`
    if (tab.value === 'overview') void refreshSummary()
    if (tab.value === 'clinic') void loadEncounters()
    if (tab.value === 'orders') void loadOrders()
  })

  return {
    tab, cmd, session, encounters, orders, patientContext,
    departmentCode, callNextInput, roomId, encounterQuery,
    ticketId, leaseToken, ticketVersion, startEncounterId, startEncounterVersion,
    noteForm, signForm, amendForm, versionsForm, overrideForm,
    orderForm, actionForm, planForm,
    freqOptions: OPD_FREQ_OPTIONS, planRuleOptions: OPD_PLAN_RULE_OPTIONS,
    refreshSummary, callNext, acceptTicket, completeTicket, startEncounter, closeEncounter,
    loadEncounters, selectEncounter, selectQueueTicket,
    saveNote, signNote, amendNote, verifyNote, loadVersions,
    draftOrder, evaluateSafety, loadOrders, runOrderAction,
    issueOverrideApproval, applyIssuedApproval, generatePlans,
  }
}
