import { onMounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { emrApi, ordersApi, patientApi } from '@/api/clinical'
import { gatewayApi } from '@/api/governance'
import { useCommand } from '@/composables/useCommand'
import { useIpdConsults } from '@/composables/useIpdConsults'
import { useIpdForms } from '@/composables/useIpdForms'
import {
  contextMatchesTarget, lockPatientContext, usePatientContextSync,
} from '@/composables/usePatientContextSync'
import { useRealtimeRefresh } from '@/composables/useRealtimeEvents'
import {
  assertTargetOwner, captureWriteTarget, rememberTargetOwner, requireWriteTarget,
  targetStillCurrent, type PatientTarget, type TargetOwner,
} from '@/composables/useWriteOwnership'
import { extractRows, parseJsonField } from '@/utils/format'

export type IpdTabKey = 'overview' | 'wards' | 'notes' | 'orders'

export const IPD_FREQ_OPTIONS = [
  'QD', 'BID', 'TID', 'QID', 'Q8H', 'Q6H', 'Q12H', 'PRN', 'LONG_PRN', 'TEMP', 'LONG', 'STAT',
]
export const IPD_PLAN_RULE_OPTIONS = ['FIXED_TIMES', 'STAT', 'PRN', 'TEMP', 'LONG', 'Q8H']

function toNumberOrNull(raw: string): number | null {
  return raw.trim() === '' ? null : Number(raw)
}

function recordRows(value: unknown): Record<string, unknown>[] {
  return Array.isArray(value)
    ? value.filter((row): row is Record<string, unknown> => Boolean(row) && typeof row === 'object')
    : []
}

export function useIpdDoctor() {
  const route = useRoute()
  const sectionToTab: Record<string, IpdTabKey> = {
    home: 'overview', wards: 'wards', notes: 'notes', orders: 'orders',
  }
  const tab = ref<IpdTabKey>(sectionToTab[String(route.meta.section ?? 'home')] ?? 'overview')
  watch(() => route.meta.section, (section) => {
    tab.value = sectionToTab[String(section ?? 'home')] ?? 'overview'
  })
  const cmd = useCommand()
  const occupancies = ref<Record<string, unknown>[]>([])
  const occupancy = ref<Record<string, unknown> | null>(null)
  const recalls = ref<Record<string, unknown>[]>([])
  const orders = ref<Record<string, unknown>[]>([])
  const {
    consults, consultQuery, consultCreate, consultRespond, consultComplete,
    selectConsult, loadConsults, requestConsult, respondConsult, completeConsult,
    resetForContext: resetConsultsForContext,
  } = useIpdConsults(cmd)
  const {
    occQuery, admitForm, transferForm, dischargeForm, recallForm, recallAdmitForm,
    noteForm, signForm, amendForm, overrideForm, orderForm, actionForm, closeForm,
    resetForContext: resetFormsForContext,
  } = useIpdForms()
  const boundBedId = ref('')
  const patientContext = usePatientContextSync((context) => {
    resetFormsForContext(context, boundBedId.value)
    if (!context.activeEncounterId) boundBedId.value = ''
    resetConsultsForContext(context.activeEncounterId)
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

  function refreshAfter<T>(task: () => Promise<T>, okMessage: string) {
    const epoch = patientContext.contextEpoch
    return cmd.run(task, okMessage, () => patientContext.contextEpoch !== epoch).then((res) => {
      if (res !== undefined) void patientContext.refreshCurrent()
      return res
    })
  }

  async function lockContext(encounterId?: string, patientId?: string): Promise<number> {
    return lockPatientContext(patientContext, encounterId, patientId)
  }

  function refreshSummary() {
    return cmd.load(() => gatewayApi.summary(), '住院概览已刷新')
  }

  function loadOccupancy() {
    const params: Record<string, unknown> = {}
    for (const [key, value] of Object.entries(occQuery.value)) {
      if (value.trim()) params[key] = value.trim()
    }
    const epoch = patientContext.contextEpoch
    return cmd.load(async () => {
      const res = await patientApi.activeOccupancy(params)
      if (epoch !== patientContext.contextEpoch) return res
      const rows = Array.isArray(res.items)
        ? recordRows(res.items)
        : res.occupancy && typeof res.occupancy === 'object'
          ? [res.occupancy as Record<string, unknown>]
          : extractRows(res)
      occupancies.value = rows
      occupancy.value = rows[0] ?? null
      return res
    }, '在床占用已查询', '', () => patientContext.contextEpoch !== epoch)
  }

  async function selectOccupancy(row: Record<string, unknown>) {
    const id = String(row.occupancy_id || row.id || '')
    const version = String(row.version ?? '')
    const patientId = String(row.patient_id || '')
    const encounterId = String(row.encounter_id || '')
    const bedId = String(row.bed_id || '')
    const epoch = await lockContext(encounterId, patientId)
    if (!contextMatchesTarget(patientContext, encounterId, patientId, epoch)) return
    boundBedId.value = bedId
    transferForm.value.occupancy_id = id
    transferForm.value.expected_version = version
    dischargeForm.value.occupancy_id = id
    dischargeForm.value.expected_version = version
    dischargeForm.value.disposition = 'HOME'
    occQuery.value.occupancy_id = id
    recallAdmitForm.value.bed_id = bedId
  }

  function admitBed() {
    const payload: Record<string, unknown> = {}
    for (const [key, value] of Object.entries(admitForm.value)) {
      const trimmed = String(value ?? '').trim()
      if (trimmed !== '') payload[key] = trimmed
    }
    return refreshAfter(() => patientApi.admitBed(payload), '入床登记完成')
  }

  function transferBed() {
    const version = toNumberOrNull(transferForm.value.expected_version)
    return refreshAfter(() => patientApi.transferBed(transferForm.value.occupancy_id, {
      target_bed_id: transferForm.value.target_bed_id,
      reason: transferForm.value.reason,
      ...(version !== null ? { expected_version: version } : {}),
    }, version !== null ? { ifMatch: version } : undefined), '转床完成')
  }

  function dischargeBed() {
    const version = toNumberOrNull(dischargeForm.value.expected_version)
    return refreshAfter(() => patientApi.dischargeBed(dischargeForm.value.occupancy_id, {
      disposition: dischargeForm.value.disposition,
      reason: dischargeForm.value.reason,
      ...(version !== null ? { expected_version: version } : {}),
    }, version !== null ? { ifMatch: version } : undefined), '床位离院完成')
  }

  function createRecall() {
    return refreshAfter(async () => {
      const res = await patientApi.createRecall({
        source_encounter_id: recallForm.value.source_encounter_id,
        reason: recallForm.value.reason,
        recall_type: recallForm.value.recall_type,
        window_days: Number(recallForm.value.window_days) || undefined,
      })
      const recallId = res.recall_id ?? res.id
      if (typeof recallId === 'string') recallAdmitForm.value.recall_id ||= recallId
      return res
    }, '出院召回已创建')
  }

  function loadRecalls() {
    const epoch = patientContext.contextEpoch
    return cmd.load(async () => {
      const res = await patientApi.listRecalls({ limit: 50 })
      if (epoch !== patientContext.contextEpoch) return res
      recalls.value = extractRows(res)
      return res
    }, '召回列表已刷新', '', () => patientContext.contextEpoch !== epoch)
  }

  function admitRecall() {
    return refreshAfter(() => patientApi.admitRecall(recallAdmitForm.value.recall_id, {
      bed_id: recallAdmitForm.value.bed_id,
      admission_ref: recallAdmitForm.value.admission_ref,
    }), '召回入院完成')
  }

  function syncNoteVersion(res: Record<string, unknown>, target: PatientTarget) {
    if (!targetStillCurrent(patientContext, target) || typeof res.version !== 'number') return
    const next = String(res.version)
    noteForm.value.expected_version = next
    signForm.value.expected_version = next
    amendForm.value.expected_version = next
  }

  function saveNote() {
    return refreshAfter(async () => {
      const target = captureWriteTarget(patientContext, noteForm.value.encounter_id)
      requireWriteTarget(patientContext, target)
      const version = toNumberOrNull(noteForm.value.expected_version)
      const res = await emrApi.saveNote({
        encounter_id: target.encounterId,
        note_type: noteForm.value.note_type,
        content_json: parseJsonField(noteForm.value.content_json, '病历正文'),
        ...(version !== null ? { expected_version: version } : {}),
      }, version !== null ? { ifMatch: version } : undefined)
      rememberNoteOwners(res, target)
      const noteId = res.note_id ?? res.id
      if (typeof noteId === 'string' && targetStillCurrent(patientContext, target)) {
        signForm.value.note_id ||= noteId
        amendForm.value.note_id ||= noteId
      }
      syncNoteVersion(res, target)
      return res
    }, '住院病历草稿已保存')
  }

  function signNote() {
    const target = captureWriteTarget(patientContext)
    return refreshAfter(async () => {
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
    return refreshAfter(async () => {
      const noteId = amendForm.value.note_id.trim()
      assertTargetOwner(patientContext, noteOwners, noteId, '病历')
      const version = toNumberOrNull(amendForm.value.expected_version)
      const res = await emrApi.amendNote(noteId, {
        base_version_id: amendForm.value.base_version_id || undefined,
        reason_code: amendForm.value.reason_code,
        reason_text: amendForm.value.reason_text,
        content_json: parseJsonField(amendForm.value.content_json, '修订正文'),
        password: amendForm.value.password,
        ...(version !== null ? { expected_version: version } : {}),
      }, version !== null ? { ifMatch: version } : undefined)
      rememberNoteOwners(res, target)
      return res
    }, '病历受控修订已提交')
  }

  function draftOrder() {
    return refreshAfter(async () => {
      const target = captureWriteTarget(patientContext, orderForm.value.encounter_id)
      requireWriteTarget(patientContext, target)
      const payload: Record<string, unknown> = {
        encounter_id: target.encounterId,
        order_type: orderForm.value.order_type,
        drug_code: orderForm.value.drug_code,
        dose: orderForm.value.dose,
        dose_unit: orderForm.value.dose_unit,
        route: orderForm.value.route,
        freq_code: orderForm.value.freq_code,
        max_daily_dose: orderForm.value.max_daily_dose,
        min_interval_minutes: Number(orderForm.value.min_interval_minutes) || 0,
      }
      if (orderForm.value.start_at.trim()) payload.start_at = orderForm.value.start_at
      if (orderForm.value.authorized_qty.trim()) payload.authorized_qty = orderForm.value.authorized_qty
      const res = await ordersApi.draftOrder(payload)
      const orderId = res.order_id ?? res.id
      if (typeof orderId === 'string' && targetStillCurrent(patientContext, target)) {
        actionForm.value.order_id ||= orderId
      }
      return res
    }, '住院医嘱草稿已保存')
  }

  function loadOrders() {
    const epoch = patientContext.contextEpoch
    return cmd.load(async () => {
      const encounterId = orderForm.value.encounter_id.trim()
      const res = await ordersApi.listOrders(encounterId ? { encounter_id: encounterId } : {})
      if (epoch !== patientContext.contextEpoch) return res
      orders.value = extractRows(res)
      return res
    }, '住院医嘱已刷新', '', () => patientContext.contextEpoch !== epoch)
  }

  function runOrderAction() {
    const orderId = actionForm.value.order_id.trim()
    const version = toNumberOrNull(actionForm.value.expected_version)
    const options = version !== null ? { ifMatch: version } : undefined
    if (actionForm.value.action === 'verify') {
      return refreshAfter(() => ordersApi.verifyOrder(orderId, {
        opinion: actionForm.value.opinion,
        ...(version !== null ? { expected_version: version } : {}),
      }, options), '医嘱核验完成')
    }
    if (actionForm.value.action === 'activate') {
      return refreshAfter(() => ordersApi.activateOrder(
        orderId, version !== null ? { expected_version: version } : {}, options,
      ), '医嘱已生效，已自动流转至收费台与药房待办')
    }
    return refreshAfter(() => ordersApi.discontinueOrder(orderId, {
      reason_code: actionForm.value.reason_code,
      reason_text: actionForm.value.opinion,
      ...(version !== null ? { expected_version: version } : {}),
    }, options), '停嘱已提交')
  }

  function issueOverrideApproval() {
    const epoch = patientContext.contextEpoch
    const password = overrideForm.value.password
    overrideForm.value.password = ''
    return cmd.run(() => ordersApi.issueOverrideApproval({
      ...overrideForm.value,
      password,
      ttl_seconds: Number(overrideForm.value.ttl_seconds) || 300,
    }), '独立审批令牌已签发', () => patientContext.contextEpoch !== epoch)
  }

  function closeEncounter() {
    const version = toNumberOrNull(closeForm.value.expected_version)
    return refreshAfter(() => patientApi.closeEncounter(closeForm.value.encounter_id, {
      status: 'CLOSED',
      reason: closeForm.value.reason,
      ...(version !== null ? { expected_version: version } : {}),
    }, version !== null ? { ifMatch: version } : undefined), '结束住院就诊完成')
  }

  useRealtimeRefresh(
    ['ORDER_*', 'REPORT_RELEASED', 'CRITICAL_VALUE_*', 'SPECIMEN_*', 'BED_*', 'ENCOUNTER_*'],
    () => {
      void patientContext.refreshCurrent()
      if (tab.value === 'wards') void loadOccupancy()
      if (tab.value === 'orders') void loadOrders()
      if (tab.value === 'notes') void loadConsults()
    },
  )

  onMounted(() => {
    if (tab.value === 'overview') void refreshSummary()
    if (tab.value === 'wards') void loadOccupancy()
    if (tab.value === 'orders') void loadOrders()
  })

  return {
    tab, cmd, patientContext, occupancies, occupancy, recalls, orders, consults,
    occQuery, admitForm, transferForm, dischargeForm, recallForm, recallAdmitForm,
    noteForm, signForm, amendForm, overrideForm,
    consultQuery, consultCreate, consultRespond, consultComplete,
    orderForm, actionForm, closeForm,
    freqOptions: IPD_FREQ_OPTIONS, planRuleOptions: IPD_PLAN_RULE_OPTIONS,
    refreshSummary, loadOccupancy, selectOccupancy, admitBed, transferBed,
    dischargeBed, createRecall, loadRecalls, admitRecall,
    saveNote, signNote, amendNote,
    loadConsults, selectConsult, requestConsult, respondConsult, completeConsult,
    draftOrder, loadOrders, runOrderAction, issueOverrideApproval, closeEncounter,
  }
}
