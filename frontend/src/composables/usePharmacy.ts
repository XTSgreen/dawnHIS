import { onMounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { ordersApi } from '@/api/clinical'
import { gatewayApi } from '@/api/governance'
import { pharmacyApi } from '@/api/pharmacyBilling'
import { useCommand } from '@/composables/useCommand'
import {
  contextMatchesTarget, lockPatientContext, usePatientContextSync,
} from '@/composables/usePatientContextSync'
import { useRealtimeRefresh } from '@/composables/useRealtimeEvents'
import { extractRows } from '@/utils/format'

export type PharmacyTabKey = 'overview' | 'review' | 'dispense' | 'returns' | 'recall'

function toNumberOrNull(raw: string): number | null {
  return raw.trim() === '' ? null : Number(raw)
}

function recordRows(value: unknown): Record<string, unknown>[] {
  return Array.isArray(value)
    ? value.filter((row): row is Record<string, unknown> => Boolean(row) && typeof row === 'object')
    : []
}

export function usePharmacy() {
  const route = useRoute()
  const sectionToTab: Record<string, PharmacyTabKey> = {
    home: 'overview', review: 'review', dispense: 'dispense',
  }
  const tab = ref<PharmacyTabKey>(sectionToTab[String(route.meta.section ?? 'home')] ?? 'overview')
  watch(() => route.meta.section, (section) => {
    tab.value = sectionToTab[String(section ?? 'home')] ?? 'overview'
  })

  const cmd = useCommand()
  const pendingOrders = ref<Record<string, unknown>[]>([])
  const returnsRows = ref<Record<string, unknown>[]>([])
  const recallRows = ref<Record<string, unknown>[]>([])
  const dispenseRows = ref<Record<string, unknown>[]>([])

  const reviewForm = ref({
    order_id: '', decision: 'APPROVED', opinion: '', expected_version: '', patient_id: '', encounter_id: '',
  })
  const dispenseForm = ref({
    order_id: '', warehouse_id: '', qty: '', encounter_id: '', patient_id: '',
  })
  const returnsQuery = ref({ dispense_line_id: '' })
  const returnForm = ref({
    dispense_line_id: '', requested_qty: '', reason_code: 'PATIENT_REFUSED', description: '',
  })
  const returnActionForm = ref({
    return_id: '', action: 'receive', received_qty: '', quality_disposition: 'RESTOCKABLE',
    target_disposition: '', reason: '', expected_version: '',
  })
  const recallForm = ref({
    drug_code: '', batch_no: '', warehouse_id: '', batch_id: '',
    recall_level: 'LEVEL_1', reason_code: 'QUALITY_DEFECT', source_ref: '',
  })
  const recallActionForm = ref({
    recall_id: '', action: 'issue', recipient_type: 'DEPARTMENT', recipient_ref: '',
    channel: 'IN_APP', dispense_line_id: '', qty: '', disposition: 'QUARANTINE',
    reason: '', expected_version: '',
  })

  const patientContext = usePatientContextSync(() => resetForContext())

  function resetForContext() {
    const enc = patientContext.activeEncounterId
    const pid = patientContext.activePatientId
    reviewForm.value = {
      order_id: '', decision: 'APPROVED', opinion: '', expected_version: '',
      patient_id: pid, encounter_id: enc,
    }
    dispenseForm.value = {
      order_id: '', warehouse_id: '', qty: '', encounter_id: enc, patient_id: pid,
    }
    returnsQuery.value = { dispense_line_id: '' }
    returnForm.value = {
      dispense_line_id: '', requested_qty: '', reason_code: 'PATIENT_REFUSED', description: '',
    }
    returnActionForm.value = {
      return_id: '', action: 'receive', received_qty: '', quality_disposition: 'RESTOCKABLE',
      target_disposition: '', reason: '', expected_version: '',
    }
    dispenseRows.value = []
    cmd.result.value = null
  }

  function flattenDispenses(rows: Record<string, unknown>[]): Record<string, unknown>[] {
    return rows.flatMap((row) => {
      const lines = recordRows(row.lines)
      if (!lines.length) {
        return [{
          ...row,
          line_id: row.line_id ?? row.id ?? '',
          batch_id: row.batch_id ?? '',
          batch_no: row.batch_no ?? '',
          qty: row.qty ?? '',
        }]
      }
      return lines.map((line) => ({
        ...row,
        line_id: line.line_id ?? line.id ?? row.line_id ?? '',
        batch_id: line.batch_id ?? row.batch_id ?? '',
        batch_no: line.batch_no ?? row.batch_no ?? '',
        qty: line.qty ?? row.qty ?? '',
        line_warehouse_id: line.warehouse_id ?? row.warehouse_id ?? '',
      }))
    })
  }

  function refreshSummary() {
    return cmd.load(() => gatewayApi.summary(), '药房概览已刷新')
  }

  async function fetchPendingOrders(): Promise<Record<string, unknown>> {
    const epoch = patientContext.contextEpoch
    const res = await ordersApi.listOrders({ review_status: 'PENDING', limit: 100 })
    if (epoch !== patientContext.contextEpoch) return res
    pendingOrders.value = extractRows(res)
    return res
  }

  function loadPendingOrders() {
    const epoch = patientContext.contextEpoch
    return cmd.load(
      async () => fetchPendingOrders(), '待审处方队列已刷新', '',
      () => patientContext.contextEpoch !== epoch,
    )
  }

  async function selectOrder(row: Record<string, unknown>) {
    const orderId = String(row.order_id || row.id || '')
    const version = String(row.version ?? '')
    const encounterId = String(row.encounter_id || '')
    const patientId = String(row.patient_id || '')
    if (!orderId) return
    const epoch = await lockPatientContext(patientContext, encounterId, patientId)
    if (!contextMatchesTarget(patientContext, encounterId, patientId, epoch)) return
    reviewForm.value = {
      order_id: orderId,
      decision: 'APPROVED',
      opinion: '',
      expected_version: version,
      patient_id: patientId || patientContext.activePatientId,
      encounter_id: encounterId || patientContext.activeEncounterId,
    }
    dispenseForm.value = {
      order_id: orderId,
      warehouse_id: '',
      qty: '',
      encounter_id: encounterId || patientContext.activeEncounterId,
      patient_id: patientId || patientContext.activePatientId,
    }
  }

  function reviewOrder() {
    const version = toNumberOrNull(reviewForm.value.expected_version)
    return cmd.run(async () => {
      const res = await ordersApi.reviewOrder(reviewForm.value.order_id, {
        decision: reviewForm.value.decision,
        opinion: reviewForm.value.opinion,
        ...(version !== null ? { expected_version: version } : {}),
      }, version !== null ? { ifMatch: version } : undefined)
      try {
        await fetchPendingOrders()
      } catch {
      }
      void patientContext.refreshCurrent()
      return res
    }, '审方结论已提交')
  }

  function dispenseWithGate() {
    const payload: Record<string, unknown> = { order_id: dispenseForm.value.order_id.trim() }
    if (dispenseForm.value.warehouse_id.trim()) payload.warehouse_id = dispenseForm.value.warehouse_id.trim()
    if (dispenseForm.value.qty.trim()) payload.qty = dispenseForm.value.qty.trim()
    if (dispenseForm.value.encounter_id.trim()) payload.encounter_id = dispenseForm.value.encounter_id.trim()
    return cmd.run(async () => {
      const res = await pharmacyApi.dispenseWithBillingGate(payload)
      const nested = res.dispense
      const dispense = nested && typeof nested === 'object'
        ? (nested as Record<string, unknown>)
        : res
      dispenseRows.value = flattenDispenses([dispense])
      try {
        await fetchPendingOrders()
      } catch {
      }
      void patientContext.refreshCurrent()
      return res
    }, '发药已完成')
  }

  function loadOrderDispenses() {
    const orderId = dispenseForm.value.order_id.trim()
    if (!orderId) return cmd.load(() => Promise.resolve({ items: [] }), '请先填写医嘱 ID')
    const epoch = patientContext.contextEpoch
    return cmd.load(async () => {
      const res = await pharmacyApi.listOrderDispenses(orderId)
      if (epoch !== patientContext.contextEpoch) return res
      dispenseRows.value = flattenDispenses(extractRows(res))
      return res
    }, '发药单已刷新', '', () => patientContext.contextEpoch !== epoch)
  }

  function loadReturns() {
    const params = returnsQuery.value.dispense_line_id.trim()
      ? { dispense_line_id: returnsQuery.value.dispense_line_id.trim() }
      : {}
    const epoch = patientContext.contextEpoch
    return cmd.load(async () => {
      const res = await pharmacyApi.listReturns(params)
      if (epoch !== patientContext.contextEpoch) return res
      returnsRows.value = extractRows(res)
      return res
    }, '退药单已刷新', '', () => patientContext.contextEpoch !== epoch)
  }

  function requestReturn() {
    return cmd.run(() => pharmacyApi.requestReturn({ ...returnForm.value }), '精确批次退药申请已提交')
  }

  function runReturnAction() {
    const id = returnActionForm.value.return_id.trim()
    const version = toNumberOrNull(returnActionForm.value.expected_version)
    const options = version !== null ? { ifMatch: version } : undefined
    const action = returnActionForm.value.action
    if (action === 'receive') {
      return cmd.run(() => pharmacyApi.receiveReturn(id, {
        received_qty: returnActionForm.value.received_qty,
        quality_disposition: returnActionForm.value.quality_disposition,
        ...(version !== null ? { expected_version: version } : {}),
      }, options), '退药接收已登记')
    }
    if (action === 'restock') {
      const payload: Record<string, unknown> = {}
      if (returnActionForm.value.target_disposition.trim()) {
        payload.target_disposition = returnActionForm.value.target_disposition.trim()
      }
      if (version !== null) payload.expected_version = version
      return cmd.run(() => pharmacyApi.restockReturn(id, payload, options), '退药回补已提交')
    }
    return cmd.run(() => pharmacyApi.cancelReturn(id, {
      reason: returnActionForm.value.reason,
      ...(version !== null ? { expected_version: version } : {}),
    }, options), '退药申请已取消')
  }

  function loadRecalls() {
    const epoch = patientContext.contextEpoch
    return cmd.load(async () => {
      const res = await pharmacyApi.listRecalls({})
      if (epoch !== patientContext.contextEpoch) return res
      recallRows.value = extractRows(res)
      return res
    }, '召回列表已刷新', '', () => patientContext.contextEpoch !== epoch)
  }

  function createRecall() {
    return cmd.run(async () => {
      const form = recallForm.value
      const payload: Record<string, unknown> = {
        drug_code: form.drug_code.trim(),
        batch_no: form.batch_no.trim(),
        recall_level: form.recall_level.trim() || 'LEVEL_1',
        reason_code: form.reason_code.trim() || 'QUALITY_DEFECT',
      }
      if (form.batch_id.trim()) payload.batch_id = form.batch_id.trim()
      if (form.warehouse_id.trim()) payload.warehouse_id = form.warehouse_id.trim()
      if (form.source_ref.trim()) payload.source_ref = form.source_ref.trim()
      const res = await pharmacyApi.createRecall(payload)
      const recallId = res.recall_id ?? res.id
      if (typeof recallId === 'string') recallActionForm.value.recall_id ||= recallId
      return res
    }, '批次召回已创建')
  }

  function runRecallAction() {
    const id = recallActionForm.value.recall_id.trim()
    const version = toNumberOrNull(recallActionForm.value.expected_version)
    const options = version !== null ? { ifMatch: version } : undefined
    const action = recallActionForm.value.action
    if (action === 'issue') {
      return cmd.run(() => pharmacyApi.issueRecall(
        id, version !== null ? { expected_version: version } : {}, options,
      ), '召回已发布')
    }
    if (action === 'notice') {
      return cmd.run(() => pharmacyApi.dispatchRecallNotice(id, {
        recipient_type: recallActionForm.value.recipient_type,
        recipient_ref: recallActionForm.value.recipient_ref,
        channel: recallActionForm.value.channel,
      }), '召回通知已发送')
    }
    if (action === 'return') {
      return cmd.run(() => pharmacyApi.executeRecallReturn(id, {
        dispense_line_id: recallActionForm.value.dispense_line_id,
        qty: recallActionForm.value.qty,
        disposition: recallActionForm.value.disposition,
        reason: recallActionForm.value.reason,
      }), '召回退药已登记')
    }
    return cmd.run(() => pharmacyApi.closeRecall(
      id, version !== null ? { expected_version: version } : {}, options,
    ), '召回已关闭')
  }

  useRealtimeRefresh(
    ['ORDER_ACTIVATED', 'ORDER_REVIEWED', 'ORDER_STOPPED', 'ORDER_DISCONTINUED', 'CHARGE_SETTLED', 'REFUND_*'],
    () => {
      void fetchPendingOrders().catch(() => undefined)
      void patientContext.refreshCurrent()
    },
  )

  onMounted(() => {
    if (tab.value === 'overview') void refreshSummary()
    if (tab.value === 'review' || tab.value === 'dispense') void loadPendingOrders()
    if (tab.value === 'returns') void loadReturns()
    if (tab.value === 'recall') void loadRecalls()
  })

  return {
    tab, cmd, patientContext, pendingOrders, returnsRows, recallRows, dispenseRows,
    reviewForm, dispenseForm, returnsQuery, returnForm, returnActionForm,
    recallForm, recallActionForm,
    refreshSummary, loadPendingOrders, selectOrder, reviewOrder, dispenseWithGate,
    loadOrderDispenses, loadReturns, requestReturn, runReturnAction,
    loadRecalls, createRecall, runRecallAction,
  }
}
