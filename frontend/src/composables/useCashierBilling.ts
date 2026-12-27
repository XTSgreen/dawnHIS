import { nextTick, onMounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { billingApi } from '@/api/pharmacyBilling'
import { gatewayApi } from '@/api/governance'
import { useCommand } from '@/composables/useCommand'
import { useCashierRegistration } from '@/composables/useCashierRegistration'
import { usePatientContextSync } from '@/composables/usePatientContextSync'
import { useRealtimeRefresh } from '@/composables/useRealtimeEvents'
import { extractRows } from '@/utils/format'

type TabKey = 'overview' | 'registration' | 'charges' | 'insurance' | 'deposit' | 'shift'

export function useCashierBilling() {
  const route = useRoute()
  const sectionToTab: Record<string, TabKey> = { home: 'overview', registration: 'registration', settlement: 'charges' }
  const tab = ref<TabKey>(sectionToTab[String(route.meta.section ?? 'home')] ?? 'overview')
  watch(() => route.meta.section, (section) => {
    tab.value = sectionToTab[String(section ?? 'home')] ?? 'overview'
  })

  const cmd = useCommand()
  const workQueueRows = ref<Record<string, unknown>[]>([])
  const queueStatus = ref('DRAFT,UNPAID,PARTIAL')
  const includeRecent = ref(false)
  const catalogRows = ref<Record<string, unknown>[]>([])
  const chargeRows = ref<Record<string, unknown>[]>([])
  const refundRows = ref<Record<string, unknown>[]>([])
  const settlementRows = ref<Record<string, unknown>[]>([])

  const priceForm = ref({ catalog_code: '', qty: '1' })
  const chargeForm = ref({ encounter_id: '', source_type: 'ORDER', source_id: '', catalog_code: '', qty: '1', charge_kind: '' })
  const chargeQuery = ref({ encounter_id: '', status: '' })
  const settleChargeForm = ref({ charge_id: '', encounter_id: '', patient_id: '', amount: '' })
  const refundForm = ref({ charge_item_id: '', amount: '', qty: '', reason: '' })
  const refundQuery = ref({ encounter_id: '' })
  const insForm = ref({ encounter_id: '', insurance_no: '', id_type: 'INSURANCE' })
  const settleForm = ref({
    encounter_id: '', settle_no: '', total_amount: '0.00', fund_pay: '0.00',
    personal_account_pay: '0.00', self_pay: '0.00', other_pay: '0.00',
  })
  const settleAction = ref({
    settle_no: '', action: 'reconcile', channel_status: 'ACCEPTED', channel_trade_no: '',
    channel_amount: '', callback_no: '', signature: '', timestamp: '',
  })
  const refundChannel = ref({
    channel_status: '', channel_refund_no: '', channel_amount: '',
    signature: '', timestamp: '',
  })
  const depositForm = ref({ patient_id: '', encounter_id: '', amount: '', channel: 'CASH', channel_txn_no: '' })
  const depositQuery = ref({ patient_id: '', encounter_id: '' })
  const shiftForm = ref({ opening_float: '0.00' })
  const closeForm = ref({ shift_id: '', counted_cash: '0.00', variance_reason: '' })
  const dailyForm = ref({ business_date: '', institution_id: 'DEFAULT' })

  const {
    emForm, regForm, encounterMode, slots, selectedSlotId, holdId, holdExpiresAt,
    registrationResult, cancelForm, matchRegister, querySlots, holdSelectedSlot,
    confirmRegistration, cancelRegistration,
  } = useCashierRegistration(cmd, (id) => {
    chargeForm.value.encounter_id ||= id
    insForm.value.encounter_id ||= id
    settleForm.value.encounter_id ||= id
    refundQuery.value.encounter_id ||= id
    chargeQuery.value.encounter_id ||= id
  })

  const patientContext = usePatientContextSync(() => resetForContext())

  function resetForContext() {
    const enc = patientContext.activeEncounterId
    const pid = patientContext.activePatientId
    chargeForm.value = { encounter_id: enc, source_type: 'ORDER', source_id: '', catalog_code: '', qty: '1', charge_kind: '' }
    chargeQuery.value = { encounter_id: enc, status: '' }
    settleChargeForm.value = { charge_id: '', encounter_id: '', patient_id: pid, amount: '' }
    refundForm.value = { charge_item_id: '', amount: '', qty: '', reason: '' }
    refundQuery.value = { encounter_id: enc }
    insForm.value = { encounter_id: enc, insurance_no: '', id_type: 'INSURANCE' }
    settleForm.value = {
      encounter_id: enc, settle_no: '', total_amount: '0.00', fund_pay: '0.00',
      personal_account_pay: '0.00', self_pay: '0.00', other_pay: '0.00',
    }
    settleAction.value = {
      settle_no: '', action: 'reconcile', channel_status: 'ACCEPTED', channel_trade_no: '',
      channel_amount: '', callback_no: '', signature: '', timestamp: '',
    }
    refundChannel.value = { channel_status: '', channel_refund_no: '', channel_amount: '', signature: '', timestamp: '' }
    depositForm.value = {
      patient_id: pid, encounter_id: enc, amount: '', channel: 'CASH', channel_txn_no: '',
    }
    depositQuery.value = { patient_id: pid, encounter_id: enc }
    chargeRows.value = []
    refundRows.value = []
    settlementRows.value = []
    cmd.result.value = null
  }

  watch(() => regForm.value.patient_id, (id) => {
    if (!id) return
    depositForm.value.patient_id ||= id
    depositQuery.value.patient_id ||= id
  })

  function refreshSummary() { return cmd.load(() => gatewayApi.summary(), '收费概览已刷新') }

  function workQueueParams(): Record<string, unknown> {
    const params: Record<string, unknown> = { limit: 50 }
    if (!includeRecent.value) params.status = queueStatus.value.trim() || 'DRAFT,UNPAID,PARTIAL'
    return params
  }

  async function fetchWorkQueue(): Promise<Record<string, unknown>> {
    const epoch = patientContext.contextEpoch
    const res = await billingApi.listCharges(workQueueParams())
    if (epoch !== patientContext.contextEpoch) return res
    workQueueRows.value = extractRows(res)
    return res
  }

  function loadWorkQueue() {
    return cmd.load(fetchWorkQueue, includeRecent.value ? '全部近期账单已刷新' : '全院待缴费工作队列已刷新')
  }

  async function selectChargeRow(row: Record<string, unknown>) {
    const chargeId = String(row.charge_item_id || row.charge_id || row.id || '')
    const encounterId = String(row.encounter_id || '')
    const patientId = String(row.patient_id || '')
    const amount = String(row.total_amount || row.amount || '')
    if (!chargeId) return
    const snapshot = await patientContext.selectPatient({
      encounterId: encounterId || undefined, patientId: patientId || undefined,
    })
    if (!snapshot) return
    await nextTick()
    settleChargeForm.value = { charge_id: chargeId, encounter_id: encounterId, patient_id: patientId, amount }
    settleForm.value.encounter_id = encounterId
    settleForm.value.total_amount = amount || '0.00'
    insForm.value.encounter_id = encounterId
    chargeForm.value.encounter_id = encounterId
    depositForm.value.patient_id = patientId
    depositForm.value.encounter_id = encounterId
    depositQuery.value.patient_id = patientId
    depositQuery.value.encounter_id = encounterId
    refundForm.value.charge_item_id = chargeId
    refundForm.value.amount = amount
  }

  function settleSelectedCharge() {
    const form = settleChargeForm.value
    if (!form.charge_id) return
    return cmd.run(async () => {
      const res = await billingApi.chargeAction(form.charge_id, 'settle', {
        encounter_id: form.encounter_id,
        patient_id: form.patient_id,
        amount: form.amount,
      })
      await fetchWorkQueue()
      if (form.encounter_id) {
        try {
          await billingApi.getEncounterState(form.encounter_id)
        } catch {
        }
      }
      await patientContext.refreshCurrent()
      return res
    }, '收费结算已完成')
  }

  function loadCatalog() {
    return cmd.load(async () => {
      const res = await billingApi.listCatalog()
      catalogRows.value = extractRows(res)
      return res
    }, '收费目录已加载')
  }

  function quotePrice() {
    return cmd.run(() => billingApi.price({ catalog_code: priceForm.value.catalog_code, qty: priceForm.value.qty }), '目录价计算完成')
  }

  function createCharge() {
    return cmd.run(() => billingApi.createCharge({ ...chargeForm.value }), '费用已入账')
  }

  function loadCharges() {
    return cmd.load(async () => {
      const epoch = patientContext.contextEpoch
      const params: Record<string, unknown> = {}
      if (chargeQuery.value.encounter_id.trim()) params.encounter_id = chargeQuery.value.encounter_id.trim()
      if (chargeQuery.value.status.trim()) params.status = chargeQuery.value.status.trim()
      const res = await billingApi.listCharges(params)
      if (epoch !== patientContext.contextEpoch) return res
      chargeRows.value = extractRows(res)
      return res
    }, '费用列表已刷新')
  }

  function requestRefund() {
    return cmd.run(() => billingApi.requestRefund({ ...refundForm.value }), '退款申请已提交')
  }

  function loadRefunds() {
    return cmd.load(async () => {
      const epoch = patientContext.contextEpoch
      const res = await billingApi.listRefunds({ encounter_id: refundQuery.value.encounter_id })
      if (epoch !== patientContext.contextEpoch) return res
      refundRows.value = extractRows(res)
      return res
    }, '退款列表已刷新')
  }

  function refundAction(refundId: string, action: 'submit' | 'query' | 'reconcile' | 'release') {
    const payload: Record<string, unknown> = { reason: refundForm.value.reason }
    const channel = refundChannel.value
    if (channel.channel_status.trim()) payload.channel_status = channel.channel_status.trim()
    if (channel.channel_refund_no.trim()) payload.channel_refund_no = channel.channel_refund_no.trim()
    if (channel.channel_amount.trim()) payload.amount = channel.channel_amount.trim()
    if (channel.signature.trim()) payload.signature = channel.signature.trim()
    if (channel.timestamp.trim()) payload.timestamp = channel.timestamp.trim()
    return cmd.run(() => billingApi.refundAction(refundId, action, payload), '退款渠道操作已提交')
  }

  function validateEligibility() {
    return cmd.run(() => billingApi.validateEligibility({ ...insForm.value }), '医保资格校验完成')
  }

  function submitSettlement() {
    return cmd.run(() => billingApi.submitSettlement({ ...settleForm.value }), '医保结算已提交')
  }

  function loadSettlements() {
    return cmd.load(async () => {
      const epoch = patientContext.contextEpoch
      const res = await billingApi.listSettlements({ encounter_id: settleForm.value.encounter_id })
      if (epoch !== patientContext.contextEpoch) return res
      settlementRows.value = extractRows(res)
      return res
    }, '结算单列表已刷新')
  }

  function runSettlementAction() {
    const form = settleAction.value
    const action = form.action === 'callback' ? 'callback' : 'reconcile'
    const payload: Record<string, unknown> = {
      status: form.channel_status.trim(),
      channel_status: form.channel_status.trim(),
    }
    if (form.channel_trade_no.trim()) payload.channel_trade_no = form.channel_trade_no.trim()
    if (form.channel_amount.trim()) {
      payload.actual_amount = form.channel_amount.trim()
      payload.channel_amount = form.channel_amount.trim()
    }
    if (form.callback_no.trim()) payload.callback_no = form.callback_no.trim()
    if (form.signature.trim()) payload.signature = form.signature.trim()
    if (form.timestamp.trim()) payload.timestamp = form.timestamp.trim()
    return cmd.run(() => billingApi.settlementAction(form.settle_no, action, payload), '结算渠道对账/回调已提交')
  }

  function depositCredit() { return cmd.run(() => billingApi.depositCredit({ ...depositForm.value }), '预交金已入账') }
  function depositDebit() { return cmd.run(() => billingApi.depositDebit({ ...depositForm.value }), '预交金扣减已提交') }
  function depositBalance() {
    const epoch = patientContext.contextEpoch
    const params: Record<string, unknown> = {}
    if (depositQuery.value.patient_id.trim()) params.patient_id = depositQuery.value.patient_id.trim()
    if (depositQuery.value.encounter_id.trim()) params.encounter_id = depositQuery.value.encounter_id.trim()
    return cmd.load(async () => {
      const res = await billingApi.depositBalance(params)
      if (epoch !== patientContext.contextEpoch) return res
      return res
    }, '预交金余额已查询')
  }

  function openShift() { return cmd.run(() => billingApi.openShift({ ...shiftForm.value }), '班次已开班') }
  function closeShift() {
    return cmd.run(() => billingApi.closeShift(closeForm.value.shift_id, {
      counted_cash: closeForm.value.counted_cash,
      variance_reason: closeForm.value.variance_reason,
    }), '班次封账已提交')
  }
  function reconcileShift() { return cmd.run(() => billingApi.reconcileShift(closeForm.value.shift_id), '班次对账完成') }
  function sealDailyClose() { return cmd.run(() => billingApi.sealDailyClose({ ...dailyForm.value }), '日结封账完成') }
  function loadDailyClose() {
    return cmd.load(() => billingApi.listDailyClose(dailyForm.value.business_date ? { business_date: dailyForm.value.business_date } : {}), '日结记录已加载')
  }

  useRealtimeRefresh(
    ['ORDER_ACTIVATED', 'ORDER_STOPPED', 'ORDER_DISCONTINUED', 'ORDER_CANCELLED', 'CHARGE_*', 'REFUND_*'],
    () => {
      void fetchWorkQueue().catch(() => undefined)
      void patientContext.refreshCurrent()
      if (tab.value === 'charges') void loadCharges()
    },
  )

  onMounted(() => {
    void loadWorkQueue()
    if (tab.value === 'overview') void refreshSummary()
    if (tab.value === 'charges') {
      void loadCatalog()
      void loadCharges()
    }
  })

  return {
    tab, cmd, patientContext, workQueueRows, queueStatus, includeRecent, settleChargeForm,
    catalogRows, chargeRows, refundRows, settlementRows,
    priceForm, chargeForm, chargeQuery, refundForm, refundQuery, insForm,
    settleForm, settleAction, refundChannel, depositForm, depositQuery,
    shiftForm, closeForm, dailyForm,
    emForm, regForm, encounterMode, slots, selectedSlotId, holdId, holdExpiresAt,
    registrationResult, cancelForm, matchRegister, querySlots, holdSelectedSlot,
    confirmRegistration, cancelRegistration,
    refreshSummary, loadWorkQueue, selectChargeRow, settleSelectedCharge,
    loadCatalog, quotePrice, createCharge, loadCharges, requestRefund, loadRefunds,
    refundAction, validateEligibility, submitSettlement, loadSettlements,
    runSettlementAction, depositCredit, depositDebit, depositBalance,
    openShift, closeShift, reconcileShift, sealDailyClose, loadDailyClose,
  }
}
