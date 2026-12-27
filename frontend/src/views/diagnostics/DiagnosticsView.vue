<script setup lang="ts">
import { useDiagnostics } from '@/composables/useDiagnostics'
import { pretty, text } from '@/utils/format'
import PatientBanner from '@/components/PatientBanner.vue'

const {
  tab, cmd, patientContext, specimens, labReports, imagingReports, criticals,
  specimenQuery, specimenApply, specimenAction, labQuery, labCreate,
  imagingQuery, imagingCreate, reportAction, criticalQuery,
  deliverForm, ackForm, selectedCriticalCanAck,
  refreshSummary, loadSpecimens, applySpecimen, runSpecimenAction,
  loadLabReports, createLabReport, loadImagingReports, createImagingReport,
  runReportAction, loadCriticals, selectSpecimenRow, selectLabReportRow,
  selectImagingReportRow, selectCriticalRow, deliverCritical, acknowledgeCritical,
} = useDiagnostics()
</script>

<template>
  <div>
    <h2 class="page-title">dawnHIS 医技</h2>
    <PatientBanner />
    <el-alert v-if="cmd.error.value" :title="cmd.error.value" type="error" :closable="false" show-icon class="mb8" />
    <el-alert v-if="cmd.message.value" :title="cmd.message.value" type="success" :closable="false" class="mb8" />
    <pre v-if="cmd.result.value" class="json-box mono">{{ pretty(cmd.result.value) }}</pre>

    <el-tabs v-model="tab" size="small">
      <el-tab-pane label="医技概览" name="overview">
        <el-button size="small" :loading="cmd.busy.value" @click="refreshSummary">刷新医技概览</el-button>
      </el-tab-pane>

      <el-tab-pane label="标本" name="specimen">
        <el-space wrap class="mb8">
          <el-button size="small" @click="specimenQuery.status = ''; loadSpecimens()">全部标本</el-button>
          <el-button size="small" @click="specimenQuery.status = 'IN_TRANSIT'; loadSpecimens()">在途待签收</el-button>
          <el-button size="small" @click="specimenQuery.status = 'REJECTED'; loadSpecimens()">拒收隔离队列</el-button>
          <el-input v-model="specimenQuery.status" size="small" placeholder="状态" style="width: 110px" />
          <el-input v-model="specimenQuery.barcode" size="small" placeholder="条码" style="width: 130px" />
          <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="loadSpecimens">刷新标本</el-button>
        </el-space>
        <el-table :data="specimens" size="small" border max-height="140" class="mt8">
          <el-table-column label="标本 ID" width="220"><template #default="{ row }">{{ text(row.specimen_id || row.id) }}</template></el-table-column>
          <el-table-column label="条码" width="130"><template #default="{ row }">{{ text(row.barcode) }}</template></el-table-column>
          <el-table-column label="状态" width="120"><template #default="{ row }">{{ text(row.status) }}</template></el-table-column>
          <el-table-column label="版本" width="70"><template #default="{ row }">{{ text(row.version) }}</template></el-table-column>
          <el-table-column label="选中" width="95">
            <template #default="{ row }">
              <el-button size="small" @click="selectSpecimenRow(row)">锁定患者</el-button>
            </template>
          </el-table-column>
        </el-table>
        <el-form :inline="true" size="small" class="mt8">
          <el-form-item label="申请医嘱 ID"><el-input v-model="specimenApply.order_id" style="width: 205px" /></el-form-item>
          <el-form-item label="患者 ID"><el-input v-model="specimenApply.patient_id" style="width: 205px" /></el-form-item>
          <el-form-item label="就诊 ID"><el-input v-model="specimenApply.encounter_id" readonly style="width: 205px" /></el-form-item>
          <el-form-item label="项目码"><el-input v-model="specimenApply.item_codes" placeholder="项目码" style="width: 130px" /></el-form-item>
          <el-form-item label="条码"><el-input v-model="specimenApply.barcode" style="width: 110px" /></el-form-item>
          <el-form-item>
            <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="applySpecimen">申请标本</el-button>
          </el-form-item>
        </el-form>
        <el-form :inline="true" size="small">
          <el-form-item label="标本 ID"><el-input v-model="specimenAction.specimen_id" style="width: 220px" /></el-form-item>
          <el-form-item label="动作">
            <el-select v-model="specimenAction.action" style="width: 120px">
              <el-option label="签收 receive" value="receive" />
              <el-option label="拒收 reject" value="reject" />
              <el-option label="重采 recollect" value="recollect" />
              <el-option label="采集 collect" value="collect" />
              <el-option label="交接 handover" value="handover" />
              <el-option label="消耗 consume" value="consume" />
              <el-option label="处置 dispose" value="dispose" />
              <el-option label="取消 cancel" value="cancel" />
            </el-select>
          </el-form-item>
          <el-form-item label="条码"><el-input v-model="specimenAction.barcode" style="width: 110px" /></el-form-item>
          <el-form-item label="原因码"><el-input v-model="specimenAction.reason_code" style="width: 100px" /></el-form-item>
          <el-form-item label="原因说明"><el-input v-model="specimenAction.reason_text" style="width: 120px" /></el-form-item>
          <el-form-item label="新条码"><el-input v-model="specimenAction.new_barcode" style="width: 110px" /></el-form-item>
          <el-form-item label="版本"><el-input v-model="specimenAction.expected_version" style="width: 70px" /></el-form-item>
          <el-form-item>
            <el-button size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value || patientContext.loading" @click="runSpecimenAction">提交标本动作</el-button>
          </el-form-item>
        </el-form>
      </el-tab-pane>

      <el-tab-pane label="检验报告" name="lis">
        <el-space wrap>
          <el-input v-model="labQuery.status" size="small" placeholder="报告状态" style="width: 110px" />
          <el-input v-model="labQuery.patient_id" size="small" placeholder="患者 ID" style="width: 210px" />
          <el-input v-model="labQuery.encounter_id" size="small" placeholder="就诊 ID" style="width: 210px" />
          <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="loadLabReports">刷新检验报告</el-button>
        </el-space>
        <el-table :data="labReports" size="small" border max-height="140" class="mt8">
          <el-table-column label="报告 ID" width="220"><template #default="{ row }">{{ text(row.report_id || row.id) }}</template></el-table-column>
          <el-table-column label="状态" width="120"><template #default="{ row }">{{ text(row.status) }}</template></el-table-column>
          <el-table-column label="版本" width="70"><template #default="{ row }">{{ text(row.version) }}</template></el-table-column>
          <el-table-column label="当前版本" width="90"><template #default="{ row }">{{ text(row.is_current) }}</template></el-table-column>
          <el-table-column label="选中" width="95">
            <template #default="{ row }">
              <el-button size="small" @click="selectLabReportRow(row)">锁定患者</el-button>
            </template>
          </el-table-column>
        </el-table>
        <el-form :inline="true" size="small" class="mt8">
          <el-form-item label="标本 ID"><el-input v-model="labCreate.specimen_id" style="width: 220px" /></el-form-item>
          <el-form-item label="结果 JSON"><el-input v-model="labCreate.result_json" type="textarea" :rows="2" style="width: 340px" /></el-form-item>
          <el-form-item>
            <el-button type="primary" size="small" :disabled="cmd.busy.value || patientContext.loading" @click="createLabReport">创建检验草稿</el-button>
          </el-form-item>
        </el-form>
        <el-form :inline="true" size="small">
          <el-form-item label="报告 ID"><el-input v-model="reportAction.report_id" style="width: 220px" /></el-form-item>
          <el-form-item label="动作">
            <el-select v-model="reportAction.action" style="width: 125px">
              <el-option label="审核 verify" value="verify" />
              <el-option label="发布 release" value="release" />
              <el-option label="修订 amend" value="amend" />
            </el-select>
          </el-form-item>
          <el-form-item label="版本"><el-input v-model="reportAction.expected_version" style="width: 70px" /></el-form-item>
          <el-form-item label="意见"><el-input v-model="reportAction.opinion" style="width: 120px" /></el-form-item>
          <el-form-item label="修订原因"><el-input v-model="reportAction.change_reason" style="width: 120px" /></el-form-item>
          <el-form-item label="修订 JSON"><el-input v-model="reportAction.content_json" type="textarea" :rows="2" style="width: 220px" /></el-form-item>
          <el-form-item>
            <el-button size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value || patientContext.loading" @click="runReportAction('lab')">提交检验报告动作</el-button>
          </el-form-item>
        </el-form>
      </el-tab-pane>

      <el-tab-pane label="影像报告" name="pacs">
        <el-space wrap>
          <el-input v-model="imagingQuery.status" size="small" placeholder="报告状态" style="width: 110px" />
          <el-input v-model="imagingQuery.patient_id" size="small" placeholder="患者 ID" style="width: 210px" />
          <el-input v-model="imagingQuery.encounter_id" size="small" placeholder="就诊 ID" style="width: 210px" />
          <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="loadImagingReports">刷新影像报告</el-button>
        </el-space>
        <el-table :data="imagingReports" size="small" border max-height="140" class="mt8">
          <el-table-column label="报告 ID" width="220"><template #default="{ row }">{{ text(row.report_id || row.id) }}</template></el-table-column>
          <el-table-column label="检查号" width="130"><template #default="{ row }">{{ text(row.accession_no) }}</template></el-table-column>
          <el-table-column label="状态" width="120"><template #default="{ row }">{{ text(row.status) }}</template></el-table-column>
          <el-table-column label="版本" width="70"><template #default="{ row }">{{ text(row.version) }}</template></el-table-column>
          <el-table-column label="选中" width="95">
            <template #default="{ row }">
              <el-button size="small" @click="selectImagingReportRow(row)">锁定患者</el-button>
            </template>
          </el-table-column>
        </el-table>
        <el-form :inline="true" size="small" class="mt8">
          <el-form-item label="检查医嘱 ID"><el-input v-model="imagingCreate.order_id" style="width: 220px" /></el-form-item>
          <el-form-item label="检查号"><el-input v-model="imagingCreate.accession_no" style="width: 130px" /></el-form-item>
          <el-form-item label="报告 JSON"><el-input v-model="imagingCreate.report_json" type="textarea" :rows="2" style="width: 320px" /></el-form-item>
          <el-form-item>
            <el-button type="primary" size="small" :disabled="cmd.busy.value || patientContext.loading" @click="createImagingReport">创建影像草稿</el-button>
          </el-form-item>
        </el-form>
      </el-tab-pane>

      <el-tab-pane label="危急值" name="critical">
        <el-space wrap>
          <el-input v-model="criticalQuery.status" size="small" placeholder="状态" style="width: 110px" />
          <el-input v-model="criticalQuery.encounter_id" size="small" placeholder="就诊 ID" style="width: 210px" />
          <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="loadCriticals">刷新危急值</el-button>
        </el-space>
        <el-table :data="criticals" size="small" border max-height="170" class="mt8">
          <el-table-column label="递送 ID" width="220"><template #default="{ row }">{{ text(row.delivery_id || row.id) }}</template></el-table-column>
          <el-table-column label="项目" width="110"><template #default="{ row }">{{ text(row.item_code) }}</template></el-table-column>
          <el-table-column label="状态" width="110"><template #default="{ row }">{{ text(row.status) }}</template></el-table-column>
          <el-table-column label="版本" width="70"><template #default="{ row }">{{ text(row.version) }}</template></el-table-column>
          <el-table-column label="确认医师" width="220"><template #default="{ row }">{{ text(row.acked_by) }}</template></el-table-column>
          <el-table-column label="选中" width="185">
            <template #default="{ row }">
              <el-button size="small" @click="selectCriticalRow(row)">锁定患者</el-button>
              <el-tag v-if="row.can_ack === true" size="small" type="danger" effect="plain">医师可确认</el-tag>
            </template>
          </el-table-column>
        </el-table>
        <el-form :inline="true" size="small" class="mt8">
          <el-form-item label="递送 ID"><el-input v-model="deliverForm.delivery_id" style="width: 220px" /></el-form-item>
          <el-form-item label="目标医师 ID"><el-input v-model="deliverForm.target_doctor_id" style="width: 220px" /></el-form-item>
          <el-form-item label="通道"><el-input v-model="deliverForm.channel" style="width: 80px" /></el-form-item>
          <el-form-item label="消息"><el-input v-model="deliverForm.message" style="width: 150px" /></el-form-item>
          <el-form-item>
            <el-button type="primary" size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value || patientContext.loading" @click="deliverCritical">
              记录送达
            </el-button>
          </el-form-item>
        </el-form>
        <el-form :inline="true" size="small" class="mt8">
          <el-form-item label="递送 ID"><el-input v-model="ackForm.delivery_id" style="width: 220px" /></el-form-item>
          <el-form-item label="确认意见"><el-input v-model="ackForm.opinion" style="width: 170px" /></el-form-item>
          <el-form-item label="医师口令"><el-input v-model="ackForm.password" type="password" show-password autocomplete="off" style="width: 130px" /></el-form-item>
          <el-form-item label="版本"><el-input v-model="ackForm.expected_version" style="width: 70px" /></el-form-item>
          <el-form-item>
            <el-button v-if="selectedCriticalCanAck" type="primary" size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value || patientContext.loading" @click="acknowledgeCritical">
              医师确认危急值
            </el-button>
            <span v-else class="muted">当前无可确认危急值</span>
          </el-form-item>
        </el-form>
      </el-tab-pane>
    </el-tabs>
  </div>
</template>
