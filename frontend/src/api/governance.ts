import { apiGet, apiPost, type RequestOptions } from './http'
import type { ApiRecord } from './clinical'

type Params = Record<string, unknown>
const enc = encodeURIComponent

export const gatewayApi = {
  summary(): Promise<ApiRecord> {
    return apiGet<ApiRecord>('/api/v3/gateway/workstation-summary')
  },
  workerTick(payload: ApiRecord = {}): Promise<ApiRecord> {
    return apiPost<ApiRecord>('/api/v3/gateway/worker/tick', payload)
  },
  aiInvoke(payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>('/api/v3/gateway/ai-invoke', payload)
  },
  researchNlCohort(payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>('/api/v3/gateway/research-nl-cohort', payload)
  },
}

export const aiApi = {
  listSlots(params: Params = {}): Promise<ApiRecord> {
    return apiGet<ApiRecord>('/api/v3/ai/slots', { params })
  },
  slotAction(slotKey: string, action: 'enable' | 'disable', payload: ApiRecord = {}): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/ai/slots/${enc(slotKey)}/${action}`, payload)
  },
  listInvocations(params: Params = {}): Promise<ApiRecord> {
    return apiGet<ApiRecord>('/api/v3/ai/invocations', { params })
  },
  confirmInvocation(invocationId: string, payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/ai/invocations/${enc(invocationId)}/confirm`, payload)
  },
  circuitDetail(slotKey: string): Promise<ApiRecord> {
    return apiGet<ApiRecord>(`/api/v3/ai/circuits/${enc(slotKey)}`)
  },
  circuitProbe(slotKey: string, payload: ApiRecord = {}): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/ai/circuits/${enc(slotKey)}/probe`, payload)
  },
  circuitRecover(slotKey: string, payload: ApiRecord = {}): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/ai/circuits/${enc(slotKey)}/recover`, {
      approved: true,
      ...payload,
    })
  },
}

export const twinApi = {
  snapshot(horizonMin = 60): Promise<ApiRecord> {
    return apiGet<ApiRecord>('/api/v3/twin/snapshot', { params: { horizon_min: horizonMin } })
  },
  listSimulations(limit = 20): Promise<ApiRecord> {
    return apiGet<ApiRecord>('/api/v3/twin/simulations', { params: { limit } })
  },
  submitSimulation(payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>('/api/v3/twin/simulations', payload)
  },
  runSimulation(simulationId: string, payload: ApiRecord = {}): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/twin/simulations/${enc(simulationId)}/run`, payload)
  },
  cancelSimulation(simulationId: string): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/twin/simulations/${enc(simulationId)}/cancel`)
  },
}

export const researchApi = {
  listCohorts(params: Params = {}): Promise<ApiRecord> {
    return apiGet<ApiRecord>('/api/v3/research/cohorts', { params })
  },
  previewCohort(params: Params): Promise<ApiRecord> {
    return apiGet<ApiRecord>('/api/v3/research/preview', { params })
  },
  listExports(params: Params = {}): Promise<ApiRecord> {
    return apiGet<ApiRecord>('/api/v3/research/exports', { params })
  },
  requestExport(payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>('/api/v3/research/exports', payload)
  },
  approveExport(exportId: string, payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/research/exports/${enc(exportId)}/approve`, payload)
  },
  executeExport(exportId: string, payload: ApiRecord = {}): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/research/exports/${enc(exportId)}/execute`, payload)
  },
  downloadExport(exportId: string, downloadToken: string): Promise<ApiRecord> {
    return apiPost<ApiRecord>(
      `/api/v3/research/exports/${enc(exportId)}/download`,
      { token: downloadToken },
      { headers: { 'X-Export-Token': downloadToken } },
    )
  },
  issueDownloadToken(exportId: string): Promise<ApiRecord> {
    return apiGet<ApiRecord>(`/api/v3/research/exports/${enc(exportId)}/download-token`)
  },
  purgeExports(payload: ApiRecord = {}): Promise<ApiRecord> {
    return apiPost<ApiRecord>('/api/v3/research/exports/purge', payload)
  },
}

export const securityApi = {
  auditHead(params: Params = {}): Promise<ApiRecord> {
    return apiGet<ApiRecord>('/api/v3/security/audit/head', { params })
  },
  auditVerify(params: Params): Promise<ApiRecord> {
    return apiGet<ApiRecord>('/api/v3/security/audit/verify', { params })
  },
  breakGlassActive(params: Params = {}): Promise<ApiRecord> {
    return apiGet<ApiRecord>('/api/v3/security/break-glass/active', { params })
  },
  breakGlassOpen(payload: ApiRecord): Promise<ApiRecord> {
    return apiPost<ApiRecord>('/api/v3/security/break-glass', payload)
  },
  breakGlassRevoke(grantId: string, payload: ApiRecord = {}): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/security/break-glass/${enc(grantId)}/revoke`, payload)
  },
}

export const governanceApi = {
  listSlots(params: Params = {}): Promise<ApiRecord> {
    return aiApi.listSlots(params)
  },
  slotAction(slotKey: string, action: 'enable' | 'disable', payload: ApiRecord = {}, options?: RequestOptions): Promise<ApiRecord> {
    return apiPost<ApiRecord>(`/api/v3/ai/slots/${enc(slotKey)}/${action}`, payload, options)
  },
}
