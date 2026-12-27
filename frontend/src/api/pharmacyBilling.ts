import { apiGet, apiPost, type RequestOptions } from './http'
import type { ApiRecord } from './clinical'

type Params = Record<string, unknown>
const enc = encodeURIComponent

export const pharmacyApi = {
  dispenseWithBillingGate(payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>('/api/v3/gateway/dispense-with-billing-gate', payload)
  },
  getDispense(dispenseId: string): Promise<ApiRecord> {
    return apiGet<ApiRecord>(`/api/v3/orders-med/dispenses/${enc(dispenseId)}`)
  },
  listOrderDispenses(orderId: string): Promise<ApiRecord> {
    return apiGet<ApiRecord>(`/api/v3/orders-med/orders/${enc(orderId)}/dispenses`)
  },
  listReturns(params: Params = {}): Promise<ApiRecord> {
    return apiGet<ApiRecord>('/api/v3/orders-med/returns', { params })
  },
  requestReturn(payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>('/api/v3/orders-med/returns', payload)
  },
  receiveReturn(returnId: string, payload: ApiRecord = {}, options?: RequestOptions): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/orders-med/returns/${enc(returnId)}/receive`, payload, options)
  },
  restockReturn(returnId: string, payload: ApiRecord = {}, options?: RequestOptions): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/orders-med/returns/${enc(returnId)}/restock`, payload, options)
  },
  cancelReturn(returnId: string, payload: ApiRecord = {}, options?: RequestOptions): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/orders-med/returns/${enc(returnId)}/cancel`, payload, options)
  },
  listRecalls(params: Params = {}): Promise<ApiRecord> {
    return apiGet<ApiRecord>('/api/v3/orders-med/recalls', { params })
  },
  createRecall(payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>('/api/v3/orders-med/recalls', payload)
  },
  issueRecall(recallId: string, payload: ApiRecord = {}, options?: RequestOptions): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/orders-med/recalls/${enc(recallId)}/issue`, payload, options)
  },
  dispatchRecallNotice(recallId: string, payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/orders-med/recalls/${enc(recallId)}/notices`, payload)
  },
  executeRecallReturn(recallId: string, payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/orders-med/recalls/${enc(recallId)}/return`, payload)
  },
  closeRecall(recallId: string, payload: ApiRecord = {}, options?: RequestOptions): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/orders-med/recalls/${enc(recallId)}/close`, payload, options)
  },
}

export const billingApi = {
  listCatalog(): Promise<ApiRecord> {
    return apiGet<ApiRecord>('/api/v3/billing/catalog')
  },
  price(payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>('/api/v3/billing/pricing/price', payload)
  },
  createCharge(payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>('/api/v3/billing/charges', payload)
  },
  listCharges(params: Params = {}): Promise<ApiRecord> {
    return apiGet<ApiRecord>('/api/v3/billing/charges', { params })
  },
  chargeAction(chargeId: string, action: 'void' | 'settle', payload: ApiRecord = {}): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/billing/charges/${enc(chargeId)}/${action}`, payload)
  },
  getEncounterState(encounterId: string): Promise<ApiRecord> {
    return apiGet<ApiRecord>(`/api/v3/billing/encounters/${enc(encounterId)}/financial-state`)
  },
  recomputeEncounter(encounterId: string, payload: ApiRecord = {}): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/billing/encounters/${enc(encounterId)}/recompute`, payload)
  },
  validateEligibility(payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>('/api/v3/billing/insurance/eligibility/validate', payload)
  },
  listSettlements(params: Params = {}): Promise<ApiRecord> {
    return apiGet<ApiRecord>('/api/v3/billing/insurance/settlements', { params })
  },
  submitSettlement(payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>('/api/v3/billing/insurance/settlements', payload)
  },
  settlementAction(settleNo: string, action: 'callback' | 'reconcile', payload: ApiRecord = {}): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/billing/insurance/settlements/${enc(settleNo)}/${action}`, payload)
  },
  listRefunds(params: Params = {}): Promise<ApiRecord> {
    return apiGet<ApiRecord>('/api/v3/billing/refunds', { params })
  },
  requestRefund(payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>('/api/v3/billing/refunds', payload)
  },
  refundAction(refundId: string, action: 'submit' | 'query' | 'reconcile' | 'release', payload: ApiRecord = {}): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/billing/refunds/${enc(refundId)}/${action}`, payload)
  },
  depositCredit(payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>('/api/v3/billing/deposits/credit', payload)
  },
  depositDebit(payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>('/api/v3/billing/deposits/debit', payload)
  },
  depositAdjust(payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>('/api/v3/billing/deposits/adjust', payload)
  },
  depositBalance(params: Params = {}): Promise<ApiRecord> {
    return apiGet<ApiRecord>('/api/v3/billing/deposits/balance', { params })
  },
  openShift(payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>('/api/v3/billing/shifts/open', payload)
  },
  closeShift(shiftId: string, payload: ApiRecord = {}): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/billing/shifts/${enc(shiftId)}/close`, payload)
  },
  reconcileShift(shiftId: string, payload: ApiRecord = {}): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/billing/shifts/${enc(shiftId)}/reconcile`, payload)
  },
  lateAttribution(payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>('/api/v3/billing/shifts/late-attribution', payload)
  },
  shiftAdjustment(payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>('/api/v3/billing/shifts/adjustments', payload)
  },
  listDailyClose(params: Params = {}): Promise<ApiRecord> {
    return apiGet<ApiRecord>('/api/v3/billing/daily-close', { params })
  },
  sealDailyClose(payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>('/api/v3/billing/daily-close/seal', payload)
  },
}
