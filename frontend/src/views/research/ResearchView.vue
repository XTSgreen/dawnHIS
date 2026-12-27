<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { gatewayApi, researchApi } from '@/api/governance'
import { useCommand } from '@/composables/useCommand'
import { useSessionStore } from '@/stores/session'
import { extractRows, pretty, text } from '@/utils/format'

type TabKey = 'overview' | 'cohort' | 'export'
const route = useRoute()
const session = useSessionStore()
const canApprove = computed(() => session.role === 'sys_admin' || session.role === 'sec_auditor')
const sectionToTab: Record<string, TabKey> = { home: 'overview', cohorts: 'cohort', timeline: 'export' }
const tab = ref<TabKey>(sectionToTab[String(route.meta.section ?? 'home')] ?? 'overview')
watch(() => route.meta.section, (section) => {
  tab.value = sectionToTab[String(section ?? 'home')] ?? 'overview'
})

const cmd = useCommand()
const cohorts = ref<Record<string, unknown>[]>([])
const exportsRows = ref<Record<string, unknown>[]>([])

const cohortForm = ref({
  name: '慢病研究队列',
  natural_language: "age >= 60 AND department_code = 'CARD' AND diagnosis_code = 'I10'",
  confirmed: false,
})
const previewForm = ref({ cohort_id: '', threshold: 5, grouping: 'department_code' })
const exportForm = ref({
  cohort_id: '',
  fields: 'sex,age_group,diagnosis_code,visit_date',
  format: 'CSV',
  purpose: 'RESEARCH',
  legal_basis: 'ETHICS_APPROVAL',
  deident_policy_version: 'DEIDENT_V1',
})
const approveForm = ref({ export_id: '', decision: 'APPROVE', reason: '', password: '' })
const executeExportId = ref('')
const downloadForm = ref({ export_id: '', token: '' })

function refreshSummary() { return cmd.load(() => gatewayApi.summary(), '科研概览已刷新') }

function buildCohort() {
  return cmd.run(async () => {
    const res = await gatewayApi.researchNlCohort({
      name: cohortForm.value.name,
      natural_language: cohortForm.value.natural_language,
      confirmed: cohortForm.value.confirmed,
    })
    const cohortId = res.cohort_id ?? res.id
    if (typeof cohortId === 'string') {
      previewForm.value.cohort_id = cohortId
      exportForm.value.cohort_id ||= cohortId
    }
    return res
  }, '队列已构建')
}

function previewCohort() {
  const cohortId = previewForm.value.cohort_id.trim()
  if (!cohortId) return cmd.run(() => Promise.reject(new Error('请先构建或填写队列 ID')))
  return cmd.run(() => researchApi.previewCohort({
    cohort_id: cohortId,
    threshold: Number(previewForm.value.threshold) || 5,
    grouping: previewForm.value.grouping,
  }), '小样本抑制预览已生成')
}

function loadCohorts() {
  return cmd.load(async () => {
    const res = await researchApi.listCohorts({})
    cohorts.value = extractRows(res)
    return res
  }, '科研队列已刷新')
}

function requestExport() {
  return cmd.run(async () => {
    const fields = exportForm.value.fields.split(',').map((item) => item.trim()).filter(Boolean)
    const res = await researchApi.requestExport({
      cohort_id: exportForm.value.cohort_id,
      fields,
      format: exportForm.value.format,
      purpose: exportForm.value.purpose,
      legal_basis: exportForm.value.legal_basis,
      deident_policy_version: exportForm.value.deident_policy_version,
    })
    const exportId = res.export_id ?? res.id
    if (typeof exportId === 'string') {
      approveForm.value.export_id ||= exportId
      executeExportId.value ||= exportId
      downloadForm.value.export_id ||= exportId
    }
    return res
  }, '导出申请已提交')
}

function loadExports() {
  return cmd.load(async () => {
    const res = await researchApi.listExports({})
    exportsRows.value = extractRows(res)
    return res
  }, '导出申请列表已刷新')
}

function approveExport() {
  if (!canApprove.value) return cmd.run(() => Promise.reject(new Error('仅 sys_admin / sec_auditor 可审批导出')), '审批决定已提交')
  const password = approveForm.value.password
  approveForm.value.password = ''
  return cmd.run(async () => {
    const res = await researchApi.approveExport(approveForm.value.export_id, {
      decision: approveForm.value.decision,
      reason: approveForm.value.reason,
      password,
    })
    const token = res.token ?? res.download_token
    if (typeof token === 'string' && token) downloadForm.value.token = token
    return res
  }, '审批决定已提交')
}

function executeExport() {
  return cmd.run(() => researchApi.executeExport(executeExportId.value.trim(), {}), '导出已执行')
}

function triggerBrowserDownload(res: Record<string, unknown>) {
  const content = res.content ?? res.body ?? ''
  const payloadText = typeof content === 'string' ? content : JSON.stringify(content)
  const filename = String(res.filename || `export-${downloadForm.value.export_id || 'result'}.csv`)
  const contentType = String(res.content_type || 'text/csv; charset=utf-8')
  const blob = new Blob([payloadText], { type: contentType })
  const url = URL.createObjectURL(blob)
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = filename
  anchor.style.display = 'none'
  document.body.appendChild(anchor)
  anchor.click()
  document.body.removeChild(anchor)
  URL.revokeObjectURL(url)
}

function fetchDownloadToken() {
  const exportId = downloadForm.value.export_id.trim()
  return cmd.run(async () => {
    if (!exportId) throw new Error('请填写已就绪导出 ID')
    const res = await researchApi.issueDownloadToken(exportId)
    const token = res.token ?? res.download_token
    if (typeof token !== 'string' || !token) throw new Error('该导出尚未就绪，无法取得下载凭证')
    downloadForm.value.token = token
    return res
  }, '下载凭证已获取')
}

function downloadExport() {
  const exportId = downloadForm.value.export_id.trim()
  return cmd.run(async () => {
    if (!exportId) throw new Error('请填写导出 ID')
    let token = downloadForm.value.token.trim()
    if (!token) {
      const tokenRes = await researchApi.issueDownloadToken(exportId)
      const fresh = tokenRes.token ?? tokenRes.download_token
      if (typeof fresh !== 'string' || !fresh) throw new Error('请先对已就绪导出获取下载凭证')
      token = fresh
    }
    const res = await researchApi.downloadExport(exportId, token)
    downloadForm.value.token = ''
    triggerBrowserDownload(res)
    return res
  }, '下载完成')
}

function downloadReady(row: Record<string, unknown>) {
  downloadForm.value.export_id = String(row.export_id || row.id || '')
  downloadForm.value.token = ''
  return downloadExport()
}

function purgeExports() {
  if (!canApprove.value) return cmd.run(() => Promise.reject(new Error('仅 sys_admin / sec_auditor 可清理导出产物')), '过期导出产物已清理')
  return cmd.run(() => researchApi.purgeExports({}), '过期导出产物已清理')
}

onMounted(() => {
  if (tab.value === 'overview') void refreshSummary()
  if (tab.value === 'cohort') void loadCohorts()
  if (tab.value === 'export') void loadExports()
})
</script>

<template>
  <div>
    <h2 class="page-title">dawnHIS 科研</h2>
    <el-alert v-if="cmd.error.value" :title="cmd.error.value" type="error" :closable="false" show-icon class="mb8" />
    <el-alert v-if="cmd.message.value" :title="cmd.message.value" type="success" :closable="false" class="mb8" />
    <pre v-if="cmd.result.value" class="json-box mono">{{ pretty(cmd.result.value) }}</pre>

    <el-tabs v-model="tab" size="small">
      <el-tab-pane label="科研概览" name="overview">
        <el-button size="small" :loading="cmd.busy.value" @click="refreshSummary">刷新科研概览</el-button>
      </el-tab-pane>

      <el-tab-pane label="队列构建" name="cohort">
        <el-form label-width="96px" size="small">
          <el-form-item label="队列名称"><el-input v-model="cohortForm.name" style="width: 260px" /></el-form-item>
          <el-form-item label="队列描述">
            <el-input
              v-model="cohortForm.natural_language"
              type="textarea"
              :rows="2"
              placeholder="age >= 60 AND department_code = 'CARD' AND diagnosis_code = 'I10'"
            />
          </el-form-item>
          <el-form-item>
            <el-button type="primary" size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value" @click="buildCohort">
              构建队列
            </el-button>
          </el-form-item>
        </el-form>
        <el-form :inline="true" size="small">
          <el-form-item label="队列 ID"><el-input v-model="previewForm.cohort_id" style="width: 230px" /></el-form-item>
          <el-form-item label="小样本阈值"><el-input-number v-model="previewForm.threshold" :min="1" :max="100" size="small" /></el-form-item>
          <el-form-item label="分组字段"><el-input v-model="previewForm.grouping" style="width: 130px" /></el-form-item>
          <el-form-item>
            <el-button size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value" @click="previewCohort">
              小样本抑制预览
            </el-button>
            <el-button size="small" :disabled="cmd.busy.value" @click="loadCohorts">刷新队列列表</el-button>
          </el-form-item>
        </el-form>
        <el-table :data="cohorts" size="small" border max-height="150">
          <el-table-column label="队列 ID" width="220"><template #default="{ row }">{{ text(row.cohort_id || row.id) }}</template></el-table-column>
          <el-table-column label="名称" min-width="140"><template #default="{ row }">{{ text(row.name) }}</template></el-table-column>
          <el-table-column label="状态" width="100"><template #default="{ row }">{{ text(row.status) }}</template></el-table-column>
          <el-table-column label="版本" width="70"><template #default="{ row }">{{ text(row.version) }}</template></el-table-column>
          <el-table-column label="选择">
            <template #default="{ row }">
              <el-button size="small" @click="previewForm.cohort_id = String(row.cohort_id || row.id); exportForm.cohort_id = String(row.cohort_id || row.id)">选中</el-button>
            </template>
          </el-table-column>
        </el-table>
      </el-tab-pane>

      <el-tab-pane label="导出与下载" name="export">
        <el-form label-width="110px" size="small">
          <el-form-item label="队列 ID"><el-input v-model="exportForm.cohort_id" style="width: 230px" /></el-form-item>
          <el-form-item label="白名单字段">
            <el-input v-model="exportForm.fields" style="width: 420px" placeholder="sex,age_group,diagnosis_code,visit_date" />
          </el-form-item>
          <el-form-item label="格式/用途">
            <el-select v-model="exportForm.format" style="width: 100px; margin-right: 8px;">
              <el-option label="CSV" value="CSV" />
              <el-option label="JSON" value="JSON" />
            </el-select>
            <el-input v-model="exportForm.purpose" style="width: 130px; margin-right: 8px;" />
            <el-input v-model="exportForm.legal_basis" style="width: 170px; margin-right: 8px;" />
            <el-input v-model="exportForm.deident_policy_version" style="width: 130px;" />
          </el-form-item>
          <el-form-item>
            <el-button type="primary" size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value" @click="requestExport">
              提交导出申请
            </el-button>
            <el-button size="small" :disabled="cmd.busy.value" @click="loadExports">刷新导出列表</el-button>
          </el-form-item>
        </el-form>
        <el-table :data="exportsRows" size="small" border max-height="130">
          <el-table-column label="导出 ID" width="220"><template #default="{ row }">{{ text(row.export_id || row.id) }}</template></el-table-column>
          <el-table-column label="状态" width="130"><template #default="{ row }">{{ text(row.status) }}</template></el-table-column>
          <el-table-column label="格式" width="70"><template #default="{ row }">{{ text(row.format) }}</template></el-table-column>
          <el-table-column label="版本" width="70"><template #default="{ row }">{{ text(row.version) }}</template></el-table-column>
          <el-table-column label="操作" width="150">
            <template #default="{ row }">
              <el-button size="small" @click="approveForm.export_id = String(row.export_id || row.id); executeExportId = String(row.export_id || row.id); downloadForm.export_id = String(row.export_id || row.id)">选中</el-button>
              <el-button v-if="String(row.status || '').toUpperCase() === 'READY'" size="small" type="primary" :disabled="cmd.busy.value" @click="downloadReady(row)">凭证并下载</el-button>
            </template>
          </el-table-column>
        </el-table>
        <template v-if="canApprove">
          <el-divider content-position="left">双人审批</el-divider>
          <el-form :inline="true" size="small">
            <el-form-item label="导出 ID"><el-input v-model="approveForm.export_id" style="width: 220px" /></el-form-item>
            <el-form-item label="决定">
              <el-select v-model="approveForm.decision" style="width: 110px">
                <el-option label="批准 APPROVE" value="APPROVE" />
                <el-option label="拒绝 REJECT" value="REJECT" />
              </el-select>
            </el-form-item>
            <el-form-item label="审批意见"><el-input v-model="approveForm.reason" style="width: 140px" /></el-form-item>
            <el-form-item label="重认证口令">
              <el-input v-model="approveForm.password" type="password" show-password autocomplete="off" style="width: 130px" />
            </el-form-item>
            <el-form-item>
              <el-button size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value" @click="approveExport">提交审批</el-button>
            </el-form-item>
          </el-form>
        </template>
        <el-divider content-position="left">执行与下载</el-divider>
        <el-form :inline="true" size="small">
          <el-form-item label="导出 ID"><el-input v-model="executeExportId" style="width: 220px" /></el-form-item>
          <el-form-item>
            <el-button size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value" @click="executeExport">执行导出</el-button>
            <el-button v-if="canApprove" size="small" :disabled="cmd.busy.value" @click="purgeExports">清理过期产物</el-button>
          </el-form-item>
        </el-form>
        <el-form :inline="true" size="small">
          <el-form-item label="下载导出 ID"><el-input v-model="downloadForm.export_id" style="width: 220px" /></el-form-item>
          <el-form-item label="一次性令牌">
            <el-input v-model="downloadForm.token" type="password" show-password autocomplete="off" style="width: 240px" />
          </el-form-item>
          <el-form-item>
            <el-button size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value" @click="fetchDownloadToken">
              获取下载凭证
            </el-button>
            <el-button type="primary" size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value" @click="downloadExport">
              下载导出
            </el-button>
          </el-form-item>
        </el-form>
      </el-tab-pane>
    </el-tabs>
  </div>
</template>
