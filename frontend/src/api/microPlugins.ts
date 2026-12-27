import { apiGet, apiPost } from './http'

const enc = encodeURIComponent

export interface MicroPluginDsl {
  schema_version?: string; title?: string; summary?: string; department_scope?: string | string[]
  metrics?: Record<string, unknown>[]; alerts?: Record<string, unknown>[]; widgets?: Record<string, unknown>[]
  draft_templates?: Record<string, unknown>[]; [key: string]: unknown
}

export interface MicroPlugin {
  plugin_id: string; plugin_key: string; name: string; description: string
  scope_level: string; department_code: string; version: number; status: string
  dsl_json: MicroPluginDsl; dsl_hash?: string; prompt_summary?: string
  owner_name?: string; tripped_reason?: string; updated_at?: string
}

export interface MicroPluginPreview {
  used_synthetic_only?: boolean; synthetic_patient_id?: string; dsl_hash?: string
  plugin_id?: string; run_id?: string; duration_ms?: number
  metrics: Record<string, unknown>[]; alerts: Record<string, unknown>[]
  widgets: Record<string, unknown>[]; draft_suggestions: Record<string, unknown>[]
}

export interface MicroPluginRunResult extends MicroPluginPreview {
  plugin_version: number; scope_level?: string; patient_id?: string
  encounter_id?: string; context_epoch_echo?: string; run_id: string
}

export interface MicroPluginGenerateDraft {
  plugin_key: string; name: string; description: string; department_code: string
  dsl_json: MicroPluginDsl; synthetic_preview: MicroPluginPreview
  prompt_summary?: string; used_synthetic_only?: boolean
}

export interface MicroPluginGeneratePayload {
  prompt: string; department_code?: string; name?: string; plugin_key?: string
}

export interface MicroPluginCreatePayload {
  plugin_key: string; name: string; description?: string; department_code?: string
  dsl_json: MicroPluginDsl; prompt_summary?: string
}

export interface MicroPluginRunPayload {
  encounter_id: string; patient_id?: string; context_epoch: string
}

export interface MicroPluginApplyDraftPayload {
  encounter_id: string; patient_id?: string; action_type: 'note_draft' | 'order_prefill'
  run_id: string; plugin_version: number
  expected_version?: number; draft_id?: string; content_json?: Record<string, unknown>
  params?: Record<string, unknown>; [key: string]: unknown
}

export interface MicroPluginApplyResult {
  plugin_id: string; action_type: string; status: string; note_id?: string
  order_id?: string; result?: Record<string, unknown>; [key: string]: unknown
}

export function listMicroPlugins(): Promise<MicroPlugin[]> {
  return apiGet<MicroPlugin[]>('/api/v3/ai/plugins')
}

export function generateMicroPlugin(payload: MicroPluginGeneratePayload): Promise<MicroPluginGenerateDraft> {
  return apiPost<MicroPluginGenerateDraft>('/api/v3/ai/plugins/generate', payload)
}

export function createMicroPlugin(payload: MicroPluginCreatePayload): Promise<MicroPlugin> {
  return apiPost<MicroPlugin>('/api/v3/ai/plugins', payload)
}

export function previewMicroPlugin(pluginId: string): Promise<MicroPluginPreview> {
  return apiPost<MicroPluginPreview>(`/api/v3/ai/plugins/${enc(pluginId)}/preview`, {})
}

export function promoteMicroPlugin(
  pluginId: string, targetScope: string,
  options: { expected_version: number; expected_dsl_hash?: string },
): Promise<MicroPlugin> {
  return apiPost<MicroPlugin>(`/api/v3/ai/plugins/${enc(pluginId)}/promote`, {
    target_scope: targetScope,
    expected_version: options.expected_version,
    ...(options.expected_dsl_hash ? { expected_dsl_hash: options.expected_dsl_hash } : {}),
  })
}

export function tripMicroPlugin(pluginId: string, reason: string): Promise<MicroPlugin> {
  return apiPost<MicroPlugin>(`/api/v3/ai/plugins/${enc(pluginId)}/trip`, { reason })
}

export function runClinicalMicroPlugin(
  pluginId: string,
  payload: MicroPluginRunPayload,
): Promise<MicroPluginRunResult> {
  return apiPost<MicroPluginRunResult>(`/api/v3/gateway/plugins/${enc(pluginId)}/run`, payload)
}

export function applyMicroPluginDraft(
  pluginId: string,
  payload: MicroPluginApplyDraftPayload,
): Promise<MicroPluginApplyResult> {
  return apiPost<MicroPluginApplyResult>(`/api/v3/gateway/plugins/${enc(pluginId)}/apply-draft`, payload)
}
