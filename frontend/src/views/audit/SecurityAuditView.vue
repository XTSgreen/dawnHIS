<script setup lang="ts">
import { onMounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { gatewayApi, researchApi, securityApi } from '@/api/governance'
import { useCommand } from '@/composables/useCommand'
import { extractRows, pretty, text } from '@/utils/format'

type TabKey = 'overview' | 'audit' | 'chain' | 'breakglass' | 'research'
const route = useRoute()
const sectionToTab: Record<string, TabKey> = { home: 'overview', audit: 'audit', chain: 'chain' }
const tab = ref<TabKey>(sectionToTab[String(route.meta.section ?? 'home')] ?? 'overview')
watch(() => route.meta.section, (section) => {
  tab.value = sectionToTab[String(section ?? 'home')] ?? 'overview'
})

const cmd = useCommand()
const grants = ref<Record<string, unknown>[]>([])
const exportRows = ref<Record<string, unknown>[]>([])
const approveForm = ref({ export_id: '', decision: 'APPROVE', reason: '', password: '' })
const verifyForm = ref({ chain_id: 'DEFAULT', from_seq: 1, to_seq: '' })
const headForm = ref({ chain_id: 'DEFAULT' })
const bgFilter = ref('')
const revokeReasons = ref<Record<string, string>>({})

function refreshSummary() {
  return cmd.load(async () => {
    const [summary, head] = await Promise.all([gatewayApi.summary(), securityApi.auditHead({ chain_id: 'DEFAULT' })])
    return { summary, head }
  }, '安全审计概览已刷新')
}

function verifyChain() {
  const params: Record<string, unknown> = { chain_id: verifyForm.value.chain_id || 'DEFAULT', from_seq: Number(verifyForm.value.from_seq) || 1 }
  if (verifyForm.value.to_seq !== '') params.to_seq = Number(verifyForm.value.to_seq)
  return cmd.load(() => securityApi.auditVerify(params), '哈希链校验完成')
}

function loadHead() {
  return cmd.load(() => securityApi.auditHead({ chain_id: headForm.value.chain_id || 'DEFAULT' }), '审计链头已加载')
}

function loadActiveGrants() {
  return cmd.load(async () => {
    const res = await securityApi.breakGlassActive(bgFilter.value.trim() ? { patient_ref: bgFilter.value.trim() } : {})
    grants.value = Array.isArray(res.grants) ? (res.grants as Record<string, unknown>[]) : extractRows(res)
    return res
  }, '破窗调阅授权已刷新')
}

function grantUuid(row: Record<string, unknown>): string {
  const raw = row.grant_id ?? row.session_id ?? row.id ?? ''
  return String(raw || '').trim()
}

function revokeGrant(grantId: string) {
  if (!grantId) return cmd.run(() => Promise.reject(new Error('缺少破窗授权 grant_id UUID')), '破窗授权已撤销并留痕')
  return cmd.run(async () => {
    const res = await securityApi.breakGlassRevoke(grantId, { reason: revokeReasons.value[grantId] ?? '' })
    const list = await securityApi.breakGlassActive(bgFilter.value.trim() ? { patient_ref: bgFilter.value.trim() } : {})
    grants.value = Array.isArray(list.grants) ? (list.grants as Record<string, unknown>[]) : extractRows(list)
    return res
  }, '破窗授权已撤销并留痕')
}

function loadExports() {
  return cmd.load(async () => {
    const res = await researchApi.listExports({})
    exportRows.value = extractRows(res)
    return res
  }, '科研导出申请列表已刷新')
}

function approveExport() {
  const password = approveForm.value.password
  approveForm.value.password = ''
  return cmd.run(() => researchApi.approveExport(approveForm.value.export_id, {
    decision: approveForm.value.decision,
    reason: approveForm.value.reason,
    password,
  }), '审批决定已提交')
}

onMounted(() => {
  if (tab.value === 'overview') void refreshSummary()
  if (tab.value === 'audit') void verifyChain()
  if (tab.value === 'chain') void loadHead()
  if (tab.value === 'breakglass') void loadActiveGrants()
  if (tab.value === 'research') void loadExports()
})
</script>

<template>
  <div>
    <h2 class="page-title">dawnHIS 安全审计</h2>
    <el-alert v-if="cmd.error.value" :title="cmd.error.value" type="error" :closable="false" show-icon class="mb8" />
    <el-alert v-if="cmd.message.value" :title="cmd.message.value" type="success" :closable="false" class="mb8" />
    <pre v-if="cmd.result.value" class="json-box mono">{{ pretty(cmd.result.value) }}</pre>

    <el-tabs v-model="tab" size="small">
      <el-tab-pane label="审计概览" name="overview">
        <el-button size="small" :loading="cmd.busy.value" @click="refreshSummary">刷新概览</el-button>
      </el-tab-pane>

      <el-tab-pane label="审计哈希链校验" name="audit">
        <el-form :inline="true" size="small">
          <el-form-item label="链标识"><el-input v-model="verifyForm.chain_id" style="width: 130px" /></el-form-item>
          <el-form-item label="起始序号"><el-input v-model.number="verifyForm.from_seq" style="width: 90px" /></el-form-item>
          <el-form-item label="结束序号"><el-input v-model="verifyForm.to_seq" placeholder="可选" style="width: 90px" /></el-form-item>
          <el-form-item>
            <el-button type="primary" size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value" @click="verifyChain">
              验证哈希链
            </el-button>
          </el-form-item>
        </el-form>
      </el-tab-pane>

      <el-tab-pane label="审计链头" name="chain">
        <el-form :inline="true" size="small">
          <el-form-item label="链标识"><el-input v-model="headForm.chain_id" style="width: 130px" /></el-form-item>
          <el-form-item>
            <el-button type="primary" size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value" @click="loadHead">
              查询链头
            </el-button>
          </el-form-item>
        </el-form>
      </el-tab-pane>

      <el-tab-pane label="破窗调阅监管" name="breakglass">
        <el-form :inline="true" size="small">
          <el-form-item label="患者引用"><el-input v-model="bgFilter" placeholder="患者引用" style="width: 200px" /></el-form-item>
          <el-form-item>
            <el-button type="primary" size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value" @click="loadActiveGrants">
              刷新生效授权
            </el-button>
          </el-form-item>
        </el-form>
        <el-table :data="grants" size="small" border>
          <el-table-column label="授权 UUID" width="230"><template #default="{ row }">{{ text(grantUuid(row)) }}</template></el-table-column>
          <el-table-column label="授权号" width="130"><template #default="{ row }">{{ text(row.grant_no) }}</template></el-table-column>
          <el-table-column label="操作人" width="150"><template #default="{ row }">{{ text(row.actor_id) }}</template></el-table-column>
          <el-table-column label="患者引用" width="150"><template #default="{ row }">{{ text(row.patient_ref) }}</template></el-table-column>
          <el-table-column label="原因" min-width="140"><template #default="{ row }">{{ text(row.reason) }}</template></el-table-column>
          <el-table-column label="状态" width="90"><template #default="{ row }">{{ text(row.status) }}</template></el-table-column>
          <el-table-column label="到期时间" min-width="170"><template #default="{ row }">{{ text(row.expires_at) }}</template></el-table-column>
          <el-table-column label="撤销原因与操作" min-width="230">
            <template #default="{ row }">
              <el-input v-model="revokeReasons[grantUuid(row)]" size="small" placeholder="撤销原因" />
              <el-button
                size="small"
                type="danger"
                class="mt8"
                :loading="cmd.busy.value"
                :disabled="cmd.busy.value || row.status !== 'ACTIVE' || !grantUuid(row)"
                @click="revokeGrant(grantUuid(row))"
              >
                撤销授权
              </el-button>
            </template>
          </el-table-column>
        </el-table>
      </el-tab-pane>

      <el-tab-pane label="科研导出审批" name="research">
        <el-space wrap class="mb8">
          <el-button size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value" @click="loadExports">刷新导出申请</el-button>
        </el-space>
        <el-table :data="exportRows" size="small" border max-height="160">
          <el-table-column label="导出 ID" width="230"><template #default="{ row }">{{ text(row.export_id || row.id) }}</template></el-table-column>
          <el-table-column label="状态" width="130"><template #default="{ row }">{{ text(row.status) }}</template></el-table-column>
          <el-table-column label="格式" width="80"><template #default="{ row }">{{ text(row.format) }}</template></el-table-column>
          <el-table-column label="版本" width="70"><template #default="{ row }">{{ text(row.version) }}</template></el-table-column>
          <el-table-column label="选择"><template #default="{ row }"><el-button size="small" @click="approveForm.export_id = String(row.export_id || row.id)">选中</el-button></template></el-table-column>
        </el-table>
        <el-form :inline="true" size="small" class="mt8">
          <el-form-item label="导出 ID"><el-input v-model="approveForm.export_id" style="width: 230px" /></el-form-item>
          <el-form-item label="决定">
            <el-select v-model="approveForm.decision" style="width: 120px">
              <el-option label="批准 APPROVE" value="APPROVE" />
              <el-option label="拒绝 REJECT" value="REJECT" />
            </el-select>
          </el-form-item>
          <el-form-item label="审批意见"><el-input v-model="approveForm.reason" style="width: 150px" /></el-form-item>
          <el-form-item label="重认证口令"><el-input v-model="approveForm.password" type="password" show-password autocomplete="off" style="width: 130px" /></el-form-item>
          <el-form-item><el-button size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value" @click="approveExport">提交审批</el-button></el-form-item>
        </el-form>
      </el-tab-pane>
    </el-tabs>
  </div>
</template>
