<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { ElMessageBox } from 'element-plus'
import MicroPluginWidgetRenderer from '@/components/MicroPluginWidgetRenderer.vue'
import { useMicroPlugins } from '@/composables/useMicroPlugins'
import { usePatientContextStore } from '@/stores/patientContext'
import { text } from '@/utils/format'

const props = defineProps<{ modelValue: boolean }>()
const emit = defineEmits<{
  (event: 'update:modelValue', value: boolean): void
  (event: 'draft-applied', payload: { actionType: string; pluginId: string; encounterId: string }): void
}>()

const patientCtx = usePatientContextStore()
const {
  plugins, selectedPluginId, selectedPlugin, previewView, generatedDraft, clinicalRun, error,
  loadingList, generating, saving, previewing, running, applying, tripping,
  canApplyDraft, loadPlugins, selectPlugin, previewSelected, generateDraft,
  saveGeneratedDraft, runSelected, applyDraft, tripSelected,
} = useMicroPlugins()

const activeTab = ref<'run' | 'generate'>('run')
const prompt = ref('监测住院患者血钾和BNP趋势，异常时提醒并起草病程草稿')
const orderPrefill = ref({ drug_code: '', dose: '', dose_unit: 'mg', route: 'PO', freq_code: 'QD' })

const patientLabel = computed(() => {
  const patient = patientCtx.patient
  return patient ? `${text(patient.name)} · MRN ${text(patient.mrn)}` : '未锁定患者'
})
const displayResult = computed(() => {
  if (clinicalRun.value) {
    return { title: `当前患者运行结果 · ${clinicalRun.value.pluginName}`, synthetic: false, data: clinicalRun.value.result }
  }
  if (previewView.value) {
    return { title: `样例试跑结果 · ${previewView.value.title}`, synthetic: true, data: previewView.value.data }
  }
  return null
})
const widgets = computed<Record<string, unknown>[]>(() => {
  const list = displayResult.value?.data.widgets
  return Array.isArray(list) ? list : []
})

function scopeText(scope: unknown): string { return String(scope || 'PRIVATE') }
function scopeTagType(scope: unknown): 'success' | 'warning' | 'info' {
  const value = scopeText(scope)
  if (value === 'HOSPITAL_APPROVED') return 'success'
  return value === 'DEPT_SHARED' ? 'warning' : 'info'
}
function statusTagType(status: unknown): 'success' | 'danger' {
  return String(status) === 'ACTIVE' ? 'success' : 'danger'
}

watch(() => props.modelValue, (open) => { if (open) void loadPlugins() }, { immediate: true })

async function handleGenerate(): Promise<void> {
  const draft = await generateDraft(prompt.value)
  if (draft) activeTab.value = 'generate'
}
async function handleSave(): Promise<void> {
  const created = await saveGeneratedDraft()
  if (created) activeTab.value = 'run'
}
async function handleApply(actionType: 'note_draft' | 'order_prefill'): Promise<void> {
  const run = clinicalRun.value
  if (!run) return
  const overrides = actionType === 'order_prefill' ? { ...orderPrefill.value } : {}
  const result = await applyDraft(actionType, overrides)
  if (!result) return
  emit('draft-applied', { actionType, pluginId: run.pluginId, encounterId: run.encounterId })
}
async function handleTrip(): Promise<void> {
  const plugin = selectedPlugin.value
  if (!plugin) return
  try {
    await ElMessageBox.confirm(
      `确认熔断微插件「${plugin.name}」？`,
      '熔断确认', { type: 'warning' },
    )
  } catch { return }
  await tripSelected('医师手动熔断')
}
</script>

<template>
  <el-drawer
    :model-value="props.modelValue"
    title="临床微插件"
    size="720px"
    @update:model-value="emit('update:modelValue', $event)"
  >
    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon class="mb8" />
    <el-tabs v-model="activeTab">
      <el-tab-pane label="临床运行" name="run">
        <el-alert v-if="patientCtx.loading" title="患者上下文加载中" type="warning" :closable="false" show-icon class="mb8" />
        <el-alert v-else-if="!patientCtx.isLocked" title="尚未锁定患者" type="warning" :closable="false" show-icon class="mb8" />
        <el-alert v-else :title="`已锁定患者：${patientLabel} · 就诊 ${patientCtx.activeEncounterId}`" type="success" :closable="false" class="mb8" />

        <div class="flex-between mb8">
          <strong>可见微插件</strong>
          <el-button size="small" :loading="loadingList" @click="loadPlugins">刷新列表</el-button>
        </div>
        <el-table :data="plugins" size="small" border max-height="180">
          <el-table-column label="插件" min-width="190">
            <template #default="{ row }">
              <strong>{{ row.name }}</strong>
              <div class="muted">{{ row.plugin_key }}</div>
            </template>
          </el-table-column>
          <el-table-column label="范围" width="140">
            <template #default="{ row }">
              <el-tag size="small" :type="scopeTagType(row.scope_level)" effect="plain">{{ scopeText(row.scope_level) }}</el-tag>
            </template>
          </el-table-column>
          <el-table-column label="版本" width="70"><template #default="{ row }">v{{ row.version }}</template></el-table-column>
          <el-table-column label="状态" width="90">
            <template #default="{ row }">
              <el-tag size="small" :type="statusTagType(row.status)" effect="plain">{{ row.status }}</el-tag>
            </template>
          </el-table-column>
          <el-table-column label="操作" width="78">
            <template #default="{ row }">
              <el-button size="small" :disabled="row.plugin_id === selectedPluginId" @click="selectPlugin(String(row.plugin_id))">
                {{ row.plugin_id === selectedPluginId ? '已选' : '选中' }}
              </el-button>
            </template>
          </el-table-column>
        </el-table>

        <el-card v-if="selectedPlugin" shadow="never" class="mt8" :body-style="{ padding: '8px 12px' }">
          <div class="flex-between">
            <div>
              <strong>{{ selectedPlugin.name }}</strong>
              <span class="muted"> · v{{ selectedPlugin.version }} · {{ scopeText(selectedPlugin.scope_level) }}</span>
            </div>
            <el-space wrap>
              <el-button size="small" :loading="previewing" :disabled="previewing || running" @click="previewSelected">样例试跑</el-button>
              <el-button size="small" type="primary" :loading="running" :disabled="running || previewing || patientCtx.loading || !patientCtx.isLocked || !patientCtx.activeEncounterId || selectedPlugin.status === 'TRIPPED'" @click="runSelected">运行</el-button>
              <el-button size="small" type="danger" plain :loading="tripping" :disabled="tripping || selectedPlugin.status === 'TRIPPED'" @click="handleTrip">熔断</el-button>
            </el-space>
          </div>
          <p class="muted mt8">{{ selectedPlugin.description || selectedPlugin.prompt_summary }}</p>
          <p v-if="selectedPlugin.status === 'TRIPPED'" class="danger mt8">已熔断：{{ selectedPlugin.tripped_reason || '禁止执行' }}</p>
        </el-card>

        <template v-if="displayResult">
          <el-divider content-position="left">{{ displayResult.title }}</el-divider>
          <MicroPluginWidgetRenderer :widgets="widgets" />
          <el-alert v-if="clinicalRun && !canApplyDraft" class="mt8" type="warning" :closable="false" title="运行结果不可应用" />
          <div v-if="clinicalRun" class="mt8">
            <el-form inline size="small">
              <el-form-item label="预填药码"><el-input v-model="orderPrefill.drug_code" placeholder="药码" style="width: 130px" /></el-form-item>
              <el-form-item label="剂量"><el-input v-model="orderPrefill.dose" style="width: 80px" /></el-form-item>
              <el-form-item label="单位"><el-input v-model="orderPrefill.dose_unit" style="width: 65px" /></el-form-item>
            </el-form>
            <el-space wrap>
              <el-button size="small" type="primary" :loading="applying" :disabled="!canApplyDraft || applying" @click="handleApply('note_draft')">生成病历草稿</el-button>
              <el-button size="small" type="warning" plain :loading="applying" :disabled="!canApplyDraft || applying" @click="handleApply('order_prefill')">预填医嘱草稿</el-button>
            </el-space>
          </div>
        </template>
      </el-tab-pane>

      <el-tab-pane label="AI 生成微插件" name="generate">
        <el-input v-model="prompt" type="textarea" :rows="3" placeholder="描述要监测的指标与提醒规则" />
        <div class="mt8">
          <el-button type="primary" size="small" :loading="generating" :disabled="generating || !prompt.trim()" @click="handleGenerate">生成候选插件</el-button>
        </div>
        <template v-if="generatedDraft">
          <el-card shadow="never" class="mt8" :body-style="{ padding: '8px 12px' }">
            <div class="flex-row">
              <strong>{{ generatedDraft.name }}</strong>
              <el-tag size="small" effect="plain">{{ generatedDraft.plugin_key }}</el-tag>
              <el-tag size="small" type="info" effect="plain">PRIVATE</el-tag>
            </div>
            <p class="muted mt8">{{ generatedDraft.description }}</p>
            <p class="muted">{{ generatedDraft.prompt_summary }}</p>
          </el-card>
          <template v-if="generatedDraft.synthetic_preview">
            <el-divider content-position="left">样例试跑结果 · {{ generatedDraft.name }}</el-divider>
            <MicroPluginWidgetRenderer :widgets="generatedDraft.synthetic_preview.widgets" />
          </template>
          <div class="mt8">
            <el-button type="success" size="small" :loading="saving" :disabled="saving || generating" @click="handleSave">保存为私有微插件</el-button>
          </div>
        </template>
      </el-tab-pane>
    </el-tabs>
  </el-drawer>
</template>
