import { apiGet, apiPost, type RequestOptions } from './http'

export type ApiRecord = Record<string, unknown>
type Params = Record<string, unknown>

const enc = encodeURIComponent

export const patientApi = {
  matchOrRegister(payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>('/api/v3/patient-resource/patients/match-or-register', payload)
  },
  getPatient(patientId: string): Promise<ApiRecord> {
    return apiGet<ApiRecord>(`/api/v3/patient-resource/patients/${enc(patientId)}`)
  },
  listEncounters(params: Params = {}): Promise<ApiRecord> {
    return apiGet<ApiRecord>('/api/v3/patient-resource/encounters', { params })
  },
  createEncounter(payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>('/api/v3/patient-resource/encounters', payload)
  },
  startEncounter(encounterId: string, payload: ApiRecord = {}, options?: RequestOptions): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/patient-resource/encounters/${enc(encounterId)}/start`, payload, options)
  },
  closeEncounter(encounterId: string, payload: ApiRecord = {}, options?: RequestOptions): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/patient-resource/encounters/${enc(encounterId)}/close`, payload, options)
  },
  triage(encounterId: string, payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/patient-resource/encounters/${enc(encounterId)}/triage`, payload)
  },
  listSchedules(params: Params = {}): Promise<ApiRecord> {
    return apiGet<ApiRecord>('/api/v3/patient-resource/schedules', { params })
  },
  publishSchedule(payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>('/api/v3/patient-resource/schedules', payload)
  },
  closeSchedule(scheduleId: string, payload: ApiRecord = {}, options?: RequestOptions): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/patient-resource/schedules/${enc(scheduleId)}/close`, payload, options)
  },
  availableSlots(params: Params = {}): Promise<ApiRecord> {
    return apiGet<ApiRecord>('/api/v3/patient-resource/slots/available', { params })
  },
  holdSlot(slotId: string, payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/patient-resource/slots/${enc(slotId)}/hold`, payload)
  },
  bookRegistration(payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>('/api/v3/patient-resource/registrations', payload)
  },
  cancelRegistration(registrationId: string, payload: ApiRecord = {}, options?: RequestOptions): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/patient-resource/registrations/${enc(registrationId)}/cancel`, payload, options)
  },
  listQueueTickets(params: Params = {}): Promise<ApiRecord> {
    return apiGet<ApiRecord>('/api/v3/patient-resource/queue/tickets', { params })
  },
  callNext(payload: Params = {}): Promise<ApiRecord> {
    return apiPost<ApiRecord>('/api/v3/patient-resource/queue/call-next', payload)
  },
  checkInTicket(ticketId: string, payload: Params = {}): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/patient-resource/queue/tickets/${enc(ticketId)}/check-in`, payload)
  },
  acceptTicket(ticketId: string, payload: ApiRecord = {}, options?: RequestOptions): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/patient-resource/queue/tickets/${enc(ticketId)}/accept`, payload, options)
  },
  skipTicket(ticketId: string, payload: ApiRecord = {}): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/patient-resource/queue/tickets/${enc(ticketId)}/skip`, payload)
  },
  requeueTicket(ticketId: string, payload: ApiRecord = {}): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/patient-resource/queue/tickets/${enc(ticketId)}/requeue`, payload)
  },
  completeTicket(ticketId: string, payload: ApiRecord = {}, options?: RequestOptions): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/patient-resource/queue/tickets/${enc(ticketId)}/complete`, payload, options)
  },
  activeOccupancy(params: Params = {}): Promise<ApiRecord> {
    return apiGet<ApiRecord>('/api/v3/patient-resource/active-occupancy', { params })
  },
  admitBed(payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>('/api/v3/patient-resource/occupancies/admit', payload)
  },
  transferBed(occupancyId: string, payload: ApiRecord, options?: RequestOptions): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/patient-resource/occupancies/${enc(occupancyId)}/transfer`, payload, options)
  },
  dischargeBed(occupancyId: string, payload: ApiRecord = {}, options?: RequestOptions): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/patient-resource/occupancies/${enc(occupancyId)}/discharge`, payload, options)
  },
  createRecall(payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>('/api/v3/patient-resource/recalls', payload)
  },
  listRecalls(params: Params = {}): Promise<ApiRecord> {
    return apiGet<ApiRecord>('/api/v3/patient-resource/recalls', { params })
  },
  admitRecall(recallId: string, payload: ApiRecord = {}): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/patient-resource/recalls/${enc(recallId)}/admit`, payload)
  },
}

export const emrApi = {
  saveNote(payload: ApiRecord, options?: RequestOptions): Promise<ApiRecord> {
    return apiPost<ApiRecord>('/api/v3/emr/notes', payload, options)
  },
  signNote(noteId: string, payload: ApiRecord, options?: RequestOptions): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/emr/notes/${enc(noteId)}/sign`, payload, options)
  },
  amendNote(noteId: string, payload: ApiRecord, options?: RequestOptions): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/emr/notes/${enc(noteId)}/amend`, payload, options)
  },
  verifyNote(noteId: string): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/emr/notes/${enc(noteId)}/verify`)
  },
  listNoteVersions(noteId: string, params: Params = {}): Promise<ApiRecord> {
    return apiGet<ApiRecord>(`/api/v3/emr/notes/${enc(noteId)}/versions`, { params })
  },
  requestConsult(payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>('/api/v3/emr/consults', payload)
  },
  listConsults(params: Params = {}): Promise<ApiRecord> {
    return apiGet<ApiRecord>('/api/v3/emr/consults', { params })
  },
  getConsult(consultId: string): Promise<ApiRecord> {
    return apiGet<ApiRecord>(`/api/v3/emr/consults/${enc(consultId)}`)
  },
  respondConsult(consultId: string, payload: ApiRecord, options?: RequestOptions): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/emr/consults/${enc(consultId)}/respond`, payload, options)
  },
  completeConsult(consultId: string, payload: ApiRecord, options?: RequestOptions): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/emr/consults/${enc(consultId)}/complete`, payload, options)
  },
  scanQc(payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>('/api/v3/emr/qc/scan', payload)
  },
  listDefects(params: Params = {}): Promise<ApiRecord> {
    return apiGet<ApiRecord>('/api/v3/emr/qc/defects', { params })
  },
  rectifyDefect(defectId: string, payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/emr/qc/defects/${enc(defectId)}/rectify`, payload)
  },
}

export const ordersApi = {
  listOrders(params: Params = {}): Promise<ApiRecord> {
    return apiGet<ApiRecord>('/api/v3/orders-med/orders', { params })
  },
  draftOrder(payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>('/api/v3/orders-med/orders', payload)
  },
  evaluateSafety(payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>('/api/v3/orders-med/orders/evaluate-safety', payload)
  },
  verifyOrder(orderId: string, payload: ApiRecord = {}, options?: RequestOptions): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/orders-med/orders/${enc(orderId)}/verify`, payload, options)
  },
  activateOrder(orderId: string, payload: ApiRecord = {}, options?: RequestOptions): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/orders-med/orders/${enc(orderId)}/activate`, payload, options)
  },
  discontinueOrder(orderId: string, payload: ApiRecord = {}, options?: RequestOptions): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/orders-med/orders/${enc(orderId)}/discontinue`, payload, options)
  },
  cancelOrder(orderId: string, payload: ApiRecord = {}, options?: RequestOptions): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/orders-med/orders/${enc(orderId)}/cancel`, payload, options)
  },
  reviewOrder(orderId: string, payload: ApiRecord = {}, options?: RequestOptions): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/orders-med/orders/${enc(orderId)}/review`, payload, options)
  },
  generatePlans(payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>('/api/v3/orders-med/plans/generate', payload)
  },
  listPlans(orderId: string, params: Params = {}): Promise<ApiRecord> {
    return apiGet<ApiRecord>(`/api/v3/orders-med/orders/${enc(orderId)}/plans`, { params })
  },
  listPlanWorkqueue(params: Params = {}): Promise<ApiRecord> {
    return apiGet<ApiRecord>('/api/v3/orders-med/plans', { params })
  },
  listSkinTests(params: Params = {}): Promise<ApiRecord> {
    return apiGet<ApiRecord>('/api/v3/orders-med/skin-tests', { params })
  },
  orderSkinTest(payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>('/api/v3/orders-med/skin-tests/order', payload)
  },
  recordSkinTest(skinTestId: string, payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/orders-med/skin-tests/${enc(skinTestId)}/record`, payload)
  },
  dualSignSkinTest(skinTestId: string, payload: ApiRecord, options?: RequestOptions): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/orders-med/skin-tests/${enc(skinTestId)}/dual-sign`, payload, options)
  },
  skinTestGate(payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>('/api/v3/orders-med/skin-tests/gate', payload)
  },
  listAdministrations(params: Params = {}): Promise<ApiRecord> {
    return apiGet<ApiRecord>('/api/v3/orders-med/medication-administrations', { params })
  },
  executeAdministration(payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>('/api/v3/orders-med/medication-administrations/execute', payload)
  },
  prnEligibility(payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>('/api/v3/orders-med/prn/eligibility', payload)
  },
  listOverrideApprovals(params: Params = {}): Promise<ApiRecord> {
    return apiGet<ApiRecord>('/api/v3/orders-med/override-approvals', { params })
  },
  issueOverrideApproval(payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>('/api/v3/orders-med/override-approvals', payload)
  },
  revokeOverrideApproval(approvalNo: string, payload: ApiRecord = {}, options?: RequestOptions): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/orders-med/override-approvals/${enc(approvalNo)}/revoke`, payload, options)
  },
}

export const diagnosticsApi = {
  listSpecimens(params: Params = {}): Promise<ApiRecord> {
    return apiGet<ApiRecord>('/api/v3/diagnostics/specimens', { params })
  },
  applySpecimen(payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>('/api/v3/diagnostics/specimens', payload)
  },
  specimenAction(specimenId: string, action: string, payload: ApiRecord = {}, options?: RequestOptions): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/diagnostics/specimens/${enc(specimenId)}/${enc(action)}`, payload, options)
  },
  listLabReports(params: Params = {}): Promise<ApiRecord> {
    return apiGet<ApiRecord>('/api/v3/diagnostics/reports/lab', { params })
  },
  listImagingReports(params: Params = {}): Promise<ApiRecord> {
    return apiGet<ApiRecord>('/api/v3/diagnostics/reports/imaging', { params })
  },
  createLabReport(payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>('/api/v3/diagnostics/reports/lab', payload)
  },
  createImagingReport(payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>('/api/v3/diagnostics/reports/imaging', payload)
  },
  reportAction(kind: 'lab' | 'imaging', reportId: string, action: string, payload: ApiRecord = {}, options?: RequestOptions): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/diagnostics/reports/${kind}/${enc(reportId)}/${enc(action)}`, payload, options)
  },
  listCriticals(params: Params = {}): Promise<ApiRecord> {
    return apiGet<ApiRecord>('/api/v3/diagnostics/critical-values', { params })
  },
  identifyCriticals(payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>('/api/v3/diagnostics/critical-values/identify', payload)
  },
  deliverCritical(deliveryId: string, payload: ApiRecord = {}): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/diagnostics/critical-values/${enc(deliveryId)}/deliver`, payload)
  },
  acknowledgeCritical(deliveryId: string, payload: ApiRecord, options?: RequestOptions): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/diagnostics/critical-values/${enc(deliveryId)}/acknowledge`, payload, options)
  },
  escalateCritical(deliveryId: string, payload: ApiRecord = {}): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/diagnostics/critical-values/${enc(deliveryId)}/escalate`, payload)
  },
  closeCritical(deliveryId: string, payload: ApiRecord = {}): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/diagnostics/critical-values/${enc(deliveryId)}/close`, payload)
  },
}
