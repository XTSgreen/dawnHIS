import { computed, onScopeDispose, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { errorMessage } from '@/utils/format'
import { usePatientContextStore } from '@/stores/patientContext'
import { useSessionStore } from '@/stores/session'
import {
  applyMicroPluginDraft, createMicroPlugin, generateMicroPlugin, listMicroPlugins,
  previewMicroPlugin, promoteMicroPlugin, runClinicalMicroPlugin, tripMicroPlugin,
} from '@/api/microPlugins'
import type {
  MicroPlugin, MicroPluginApplyDraftPayload, MicroPluginApplyResult, MicroPluginGenerateDraft,
  MicroPluginPreview, MicroPluginRunResult,
} from '@/api/microPlugins'
export interface MicroPluginPreviewView { pluginId: string; title: string; data: MicroPluginPreview }
export interface MicroPluginClinicalRun {
  pluginId: string; pluginName: string; epoch: number; echo: string
  encounterId: string; patientId: string; runId: string; pluginVersion: number
  result: MicroPluginRunResult
}
export function useMicroPlugins() {
  const patientCtx = usePatientContextStore()
  const session = useSessionStore()
  const plugins = ref<MicroPlugin[]>([]), selectedPluginId = ref('')
  const previewView = ref<MicroPluginPreviewView | null>(null)
  const generatedDraft = ref<MicroPluginGenerateDraft | null>(null)
  const clinicalRun = ref<MicroPluginClinicalRun | null>(null)
  const error = ref('')
  const loadingList = ref(false), generating = ref(false), saving = ref(false)
  const previewing = ref(false), running = ref(false), applying = ref(false)
  const tripping = ref(false), promoting = ref(false)
  let runToken = 0, applyToken = 0
  const selectedPlugin = computed<MicroPlugin | null>(() =>
    plugins.value.find((item) => item.plugin_id === selectedPluginId.value) ?? null)

  function reportError(err: unknown): void { error.value = errorMessage(err); ElMessage.error(error.value) }
  function clearClinicalRun(): void {
    runToken += 1; applyToken += 1
    clinicalRun.value = null; running.value = false; applying.value = false
  }

  watch(
    () => [patientCtx.contextEpoch, patientCtx.activeEncounterId, patientCtx.activePatientId, patientCtx.loading],
    () => { clearClinicalRun() },
    { flush: 'sync' },
  )
  watch(selectedPluginId, (nextId) => {
    clearClinicalRun()
    if (previewView.value?.pluginId && previewView.value.pluginId !== nextId) previewView.value = null
  })
  onScopeDispose(() => {
    clearClinicalRun()
    previewView.value = null
  })

  const canApplyDraft = computed<boolean>(() => {
    const plugin = selectedPlugin.value, run = clinicalRun.value
    return Boolean(
      patientCtx.isLocked && !patientCtx.loading && patientCtx.activeEncounterId
      && plugin && plugin.status === 'ACTIVE' && run && run.pluginId === plugin.plugin_id
      && run.runId && run.pluginVersion === Number(plugin.version)
      && run.epoch === patientCtx.contextEpoch && run.echo === String(patientCtx.contextEpoch)
      && run.result.context_epoch_echo === String(patientCtx.contextEpoch)
      && run.encounterId === patientCtx.activeEncounterId && !running.value)
  })
  async function loadPlugins(): Promise<void> {
    loadingList.value = true; error.value = ''
    try {
      const list = await listMicroPlugins()
      plugins.value = Array.isArray(list) ? list : []
      const activeRun = clinicalRun.value
      if (activeRun) {
        const current = plugins.value.find((item) => item.plugin_id === activeRun.pluginId)
        if (!current || Number(current.version) !== activeRun.pluginVersion
          || current.status !== 'ACTIVE') clearClinicalRun()
      }
      const stillVisible = plugins.value.some((item) => item.plugin_id === selectedPluginId.value)
      if (!stillVisible) selectedPluginId.value = plugins.value[0]?.plugin_id ?? ''
    } catch (err) { reportError(err) } finally { loadingList.value = false }
  }

  function selectPlugin(pluginId: string): void {
    if (selectedPluginId.value !== pluginId) selectedPluginId.value = pluginId
  }
  async function previewSelected(): Promise<MicroPluginPreview | null> {
    const plugin = selectedPlugin.value
    if (!plugin) return null
    const pluginId = plugin.plugin_id
    previewing.value = true; error.value = ''
    try {
      const data = await previewMicroPlugin(pluginId)
      if (selectedPluginId.value !== pluginId) return null
      previewView.value = { pluginId, title: plugin.name, data }
      ElMessage.success('样例试跑完成')
      return data
    } catch (err) { reportError(err); return null } finally { previewing.value = false }
  }

  async function generateDraft(prompt: string): Promise<MicroPluginGenerateDraft | null> {
    const text = prompt.trim()
    if (!text) { ElMessage.warning('请输入自然语言临床需求'); return null }
    generating.value = true; error.value = ''
    try {
      const draft = await generateMicroPlugin({
        prompt: text, department_code: session.terminalSession?.departmentCode || '',
      })
      generatedDraft.value = draft
      previewView.value = draft.synthetic_preview
        ? { pluginId: '', title: draft.name, data: draft.synthetic_preview } : null
      ElMessage.success('候选插件已生成')
      return draft
    } catch (err) { reportError(err); return null } finally { generating.value = false }
  }

  async function saveGeneratedDraft(): Promise<MicroPlugin | null> {
    const draft = generatedDraft.value
    if (!draft) { ElMessage.warning('请先生成 AI 候选插件'); return null }
    saving.value = true; error.value = ''
    try {
      const created = await createMicroPlugin({
        plugin_key: draft.plugin_key, name: draft.name, description: draft.description,
        department_code: draft.department_code, dsl_json: draft.dsl_json,
        prompt_summary: draft.prompt_summary,
      })
      await loadPlugins()
      if (draft.synthetic_preview) {
        previewView.value = { pluginId: created.plugin_id, title: created.name, data: draft.synthetic_preview }
      }
      selectedPluginId.value = created.plugin_id; generatedDraft.value = null
      ElMessage.success('已保存为私有微插件')
      return created
    } catch (err) { reportError(err); return null } finally { saving.value = false }
  }

  async function runSelected(): Promise<MicroPluginRunResult | null> {
    const plugin = selectedPlugin.value
    if (!plugin) return null
    if (plugin.status !== 'ACTIVE') { ElMessage.warning('微插件已熔断或停用，禁止执行'); return null }
    if (!patientCtx.isLocked || patientCtx.loading || !patientCtx.activeEncounterId) {
      ElMessage.warning('请先锁定包含就诊的患者上下文后再运行'); return null
    }
    const epoch = patientCtx.contextEpoch, encounterId = patientCtx.activeEncounterId
    const patientId = patientCtx.activePatientId, pluginId = plugin.plugin_id, token = ++runToken
    clinicalRun.value = null; running.value = true; error.value = ''
    try {
      const result = await runClinicalMicroPlugin(pluginId, {
        encounter_id: encounterId, ...(patientId ? { patient_id: patientId } : {}),
        context_epoch: String(epoch),
      })
      if (token !== runToken || patientCtx.contextEpoch !== epoch || patientCtx.loading
        || !patientCtx.isLocked || patientCtx.activeEncounterId !== encounterId) return null
      if (String(result.context_epoch_echo ?? '') !== String(epoch)) {
        error.value = '患者上下文已变化，已丢弃运行结果'
        ElMessage.warning(error.value); return null
      }
      const resolvedEncounter = String(result.encounter_id || encounterId)
      if (resolvedEncounter !== patientCtx.activeEncounterId) return null
      const runId = String(result.run_id || ''), pluginVersion = Number(result.plugin_version)
      if (!runId || !Number.isInteger(pluginVersion) || pluginVersion <= 0) {
        error.value = '运行结果无效，已丢弃'
        ElMessage.warning(error.value); return null
      }
      clinicalRun.value = {
        pluginId, pluginName: plugin.name, epoch, echo: String(result.context_epoch_echo),
        encounterId: resolvedEncounter, patientId: String(result.patient_id || patientId || ''),
        runId, pluginVersion, result,
      }
      ElMessage.success('运行完成')
      return result
    } catch (err) {
      if (token === runToken && patientCtx.contextEpoch === epoch) reportError(err)
      return null
    } finally { if (token === runToken) running.value = false }
  }

  async function applyDraft(
    actionType: 'note_draft' | 'order_prefill', overrides: Record<string, unknown> = {},
  ): Promise<MicroPluginApplyResult | undefined> {
    const plugin = selectedPlugin.value, run = clinicalRun.value
    if (!plugin || !run || !canApplyDraft.value) {
      ElMessage.warning('患者上下文已变化，无法应用草稿')
      return undefined
    }
    const epoch = patientCtx.contextEpoch, encounterId = run.encounterId
    const runId = run.runId, pluginVersion = run.pluginVersion
    const suggestion = (run.result.draft_suggestions || []).find((item) => String(item.action_type) === actionType)
    const templateParams = suggestion && typeof suggestion.params === 'object' && suggestion.params
      ? { ...(suggestion.params as Record<string, unknown>) } : {}
    const draftId = suggestion ? String(suggestion.id || suggestion.key || '') : ''
    const payload: MicroPluginApplyDraftPayload = {
      encounter_id: encounterId, ...(run.patientId ? { patient_id: run.patientId } : {}),
      action_type: actionType,
      ...(draftId ? { draft_id: draftId } : {}),
      ...(Object.keys(templateParams).length ? { params: templateParams } : {}), ...overrides,
      expected_version: pluginVersion, plugin_version: pluginVersion, run_id: runId,
    }
    const token = ++applyToken; applying.value = true; error.value = ''
    try {
      const res = await applyMicroPluginDraft(plugin.plugin_id, payload)
      if (token !== applyToken || patientCtx.contextEpoch !== epoch
        || patientCtx.activeEncounterId !== encounterId || !patientCtx.isLocked
        || patientCtx.loading || clinicalRun.value?.runId !== runId
        || (run.patientId && String(patientCtx.activePatientId || '') !== run.patientId)) {
        return undefined
      }
      ElMessage.success(actionType === 'note_draft'
        ? '病历草稿已生成' : '医嘱草稿已预填')
      return res
    } catch (err) {
      if (token === applyToken && patientCtx.contextEpoch === epoch) reportError(err)
      return undefined
    } finally { if (token === applyToken) applying.value = false }
  }

  async function tripSelected(reason = '医师手动熔断'): Promise<MicroPlugin | null> {
    const plugin = selectedPlugin.value
    if (!plugin) return null
    tripping.value = true; error.value = ''
    try {
      const updated = await tripMicroPlugin(plugin.plugin_id, reason)
      plugins.value = plugins.value.map((item) => item.plugin_id === updated.plugin_id ? updated : item)
      if (clinicalRun.value?.pluginId === updated.plugin_id) clearClinicalRun()
      ElMessage.success('微插件已熔断'); return updated
    } catch (err) { reportError(err); return null } finally { tripping.value = false }
  }

  async function promoteSelected(targetScope: 'DEPT_SHARED' | 'HOSPITAL_APPROVED'): Promise<MicroPlugin | null> {
    const plugin = selectedPlugin.value
    if (!plugin) return null
    promoting.value = true; error.value = ''
    try {
      const updated = await promoteMicroPlugin(plugin.plugin_id, targetScope, {
        expected_version: Number(plugin.version),
        ...(plugin.dsl_hash ? { expected_dsl_hash: plugin.dsl_hash } : {}),
      })
      plugins.value = plugins.value.map((item) => item.plugin_id === updated.plugin_id ? updated : item)
      ElMessage.success(`微插件范围已升级为 ${updated.scope_level}`); return updated
    } catch (err) { reportError(err); return null } finally { promoting.value = false }
  }

  return {
    plugins, selectedPluginId, selectedPlugin, previewView, generatedDraft, clinicalRun, error,
    loadingList, generating, saving, previewing, running, applying, tripping, promoting,
    canApplyDraft, loadPlugins, selectPlugin, previewSelected, generateDraft,
    saveGeneratedDraft, runSelected, applyDraft, tripSelected, promoteSelected, clearClinicalRun,
  }
}
