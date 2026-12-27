<script setup lang="ts">
import { useNurseStation } from '@/composables/useNurseStation'
import { pretty, text } from '@/utils/format'
import PatientBanner from '@/components/PatientBanner.vue'
import DualSignDialog from './components/DualSignDialog.vue'

const {
  tab, cmd, patientContext, session, mars, skinTests, specimens, criticals, approvals, plans, planQueue,
  marQuery, skinQuery, specimenQuery, specimenForm,
  skinOrderForm, skinRecordForm, gateForm, dualVisible, dualSkinTestId, dualResult, dualVersion,
  overrideForm, overrideQuery, adminForm, prnForm, triageForm,
  refreshSummary, loadMars, loadSkinTests, loadSpecimens, loadCriticals, loadPlans, loadPlanQueue,
  loadEncountersForTriage, selectMarsRow, selectPlanRow, selectPlanQueueRow, selectSkinTestRow, selectSpecimenRow,
  submitTriage, collectSpecimen, orderSkinTest, recordSkinResult, openDualSign,
  onDualSuccess, onDualUnauthorized, checkGate, applyApprovalNo, loadApprovals,
  executeAdministration, checkPrn,
} = useNurseStation()
</script>

<template>
  <div>
    <h2 class="page-title">dawnHIS 护士站</h2>
    <PatientBanner />
    <el-alert v-if="cmd.error.value" :title="cmd.error.value" type="error" :closable="false" show-icon class="mb8" />
    <el-alert v-if="cmd.message.value" :title="cmd.message.value" type="success" :closable="false" class="mb8" />
    <pre v-if="cmd.result.value" class="json-box mono">{{ pretty(cmd.result.value) }}</pre>

    <el-tabs v-model="tab" size="small">
      <el-tab-pane label="护理概览" name="overview">
        <el-button size="small" :loading="cmd.busy.value" @click="refreshSummary">刷新护理概览</el-button>
      </el-tab-pane>

      <el-tab-pane label="护理执行任务" name="tasks">
        <el-form :inline="true" size="small">
          <el-form-item label="医嘱 ID"><el-input v-model="marQuery.order_id" style="width: 210px" /></el-form-item>
          <el-form-item label="计划 ID"><el-input v-model="marQuery.plan_id" style="width: 210px" /></el-form-item>
          <el-form-item>
            <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="loadMars">刷新给药任务</el-button>
          </el-form-item>
          <el-form-item label="患者 ID"><el-input v-model="skinQuery.patient_id" style="width: 210px" /></el-form-item>
          <el-form-item>
            <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="loadSkinTests">刷新皮试任务</el-button>
          </el-form-item>
          <el-form-item label="标本状态">
            <el-input v-model="specimenQuery.status" style="width: 100px" />
            <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="loadSpecimens">刷新标本任务</el-button>
          </el-form-item>
          <el-form-item>
            <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="loadEncountersForTriage">病区就诊上下文</el-button>
          </el-form-item>
        </el-form>
        <el-divider content-position="left">急诊预检分诊</el-divider>
        <el-form :inline="true" size="small">
          <el-form-item label="急诊就诊 ID"><el-input v-model="triageForm.encounter_id" style="width: 240px" /></el-form-item>
          <el-form-item label="分诊级别">
            <el-select v-model="triageForm.level" style="width: 100px">
              <el-option v-for="lv in ['1', '2', '3', '4', '5']" :key="lv" :label="`${lv} 级`" :value="lv" />
            </el-select>
          </el-form-item>
          <el-form-item label="主诉"><el-input v-model="triageForm.chief_complaint" style="width: 180px" /></el-form-item>
          <el-form-item label="GCS"><el-input v-model="triageForm.gcs" style="width: 60px" /></el-form-item>
          <el-form-item label="SpO2"><el-input v-model="triageForm.spo2" style="width: 60px" /></el-form-item>
          <el-form-item label="SBP"><el-input v-model="triageForm.sbp" style="width: 60px" /></el-form-item>
          <el-form-item label="DBP"><el-input v-model="triageForm.dbp" style="width: 60px" /></el-form-item>
          <el-form-item label="HR"><el-input v-model="triageForm.hr" style="width: 60px" /></el-form-item>
          <el-form-item label="RR"><el-input v-model="triageForm.rr" style="width: 60px" /></el-form-item>
          <el-form-item label="体温"><el-input v-model="triageForm.temp" style="width: 65px" /></el-form-item>
          <el-form-item label="疼痛"><el-input v-model="triageForm.pain" style="width: 55px" /></el-form-item>
          <el-form-item>
            <el-button type="primary" size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value || patientContext.loading" @click="submitTriage">
              提交急诊分诊
            </el-button>
          </el-form-item>
        </el-form>
        <el-table :data="mars" size="small" border max-height="140">
          <el-table-column label="给药记录 ID" width="200"><template #default="{ row }">{{ text(row.mar_id || row.id) }}</template></el-table-column>
          <el-table-column label="医嘱 ID" width="200"><template #default="{ row }">{{ text(row.order_id) }}</template></el-table-column>
          <el-table-column label="计划 ID" width="200"><template #default="{ row }">{{ text(row.plan_id) }}</template></el-table-column>
          <el-table-column label="状态" width="90"><template #default="{ row }">{{ text(row.status) }}</template></el-table-column>
          <el-table-column label="选中" width="90">
            <template #default="{ row }">
              <el-button size="small" @click="selectMarsRow(row)">锁定患者</el-button>
            </template>
          </el-table-column>
        </el-table>
        <el-divider content-position="left">待执行给药计划队列</el-divider>
        <el-space wrap class="mb8">
          <el-button size="small" :loading="cmd.loading.value" :disabled="cmd.loading.value || patientContext.loading" @click="loadPlanQueue">
            刷新病区待执行计划队列
          </el-button>
        </el-space>
        <el-table :data="planQueue" size="small" border max-height="150" class="mb8" empty-text="暂无待执行给药计划">
          <el-table-column label="计划 ID" width="215"><template #default="{ row }">{{ text(row.plan_id || row.id) }}</template></el-table-column>
          <el-table-column label="医嘱 ID" width="215"><template #default="{ row }">{{ text(row.order_id) }}</template></el-table-column>
          <el-table-column label="患者 ID" width="215"><template #default="{ row }">{{ text(row.patient_id) }}</template></el-table-column>
          <el-table-column label="药码" width="110"><template #default="{ row }">{{ text(row.drug_code) }}</template></el-table-column>
          <el-table-column label="剂量" width="80"><template #default="{ row }">{{ text(row.dose) }}</template></el-table-column>
          <el-table-column label="计划时点" min-width="170"><template #default="{ row }">{{ text(row.scheduled_at || row.planned_at) }}</template></el-table-column>
          <el-table-column label="状态" width="90"><template #default="{ row }">{{ text(row.status) }}</template></el-table-column>
          <el-table-column label="操作" width="120">
            <template #default="{ row }">
              <el-button size="small" @click="selectPlanQueueRow(row)">锁定并回填</el-button>
            </template>
          </el-table-column>
        </el-table>
        <el-divider content-position="left">待执行给药计划</el-divider>
        <el-space wrap class="mb8">
          <el-button size="small" :loading="cmd.loading.value" :disabled="cmd.loading.value || patientContext.loading || !adminForm.order_id" @click="loadPlans">
            加载所选医嘱执行计划
          </el-button>
          <span class="muted">当前医嘱 ID {{ text(adminForm.order_id, '-') }}</span>
        </el-space>
        <el-table :data="plans" size="small" border max-height="120" class="mb8" empty-text="暂无待执行给药计划">
          <el-table-column label="计划 ID" width="215"><template #default="{ row }">{{ text(row.plan_id || row.id) }}</template></el-table-column>
          <el-table-column label="医嘱 ID" width="215"><template #default="{ row }">{{ text(row.order_id) }}</template></el-table-column>
          <el-table-column label="计划时点" min-width="170"><template #default="{ row }">{{ text(row.planned_at) }}</template></el-table-column>
          <el-table-column label="状态" width="95"><template #default="{ row }">{{ text(row.status) }}</template></el-table-column>
          <el-table-column label="版本" width="65"><template #default="{ row }">{{ text(row.version) }}</template></el-table-column>
          <el-table-column label="选中" width="80">
            <template #default="{ row }">
              <el-button size="small" @click="selectPlanRow(row)">选中</el-button>
            </template>
          </el-table-column>
        </el-table>
        <el-table :data="skinTests" size="small" border max-height="140" class="mt8">
          <el-table-column label="皮试 ID" width="200"><template #default="{ row }">{{ text(row.skin_test_id || row.id) }}</template></el-table-column>
          <el-table-column label="药码" width="100"><template #default="{ row }">{{ text(row.drug_code) }}</template></el-table-column>
          <el-table-column label="结果" width="90"><template #default="{ row }">{{ text(row.result) }}</template></el-table-column>
          <el-table-column label="状态" width="100"><template #default="{ row }">{{ text(row.status) }}</template></el-table-column>
          <el-table-column label="有效至" min-width="150"><template #default="{ row }">{{ text(row.valid_until) }}</template></el-table-column>
          <el-table-column label="选中" width="90">
            <template #default="{ row }">
              <el-button size="small" @click="selectSkinTestRow(row)">锁定患者</el-button>
            </template>
          </el-table-column>
        </el-table>
        <el-form :inline="true" size="small" class="mt8">
          <el-form-item label="标本 ID"><el-input v-model="specimenForm.specimen_id" style="width: 210px" /></el-form-item>
          <el-form-item label="条码"><el-input v-model="specimenForm.barcode" style="width: 130px" /></el-form-item>
          <el-form-item label="患者 ID"><el-input v-model="specimenForm.patient_id" readonly style="width: 210px" /></el-form-item>
          <el-form-item label="就诊 ID"><el-input v-model="specimenForm.encounter_id" readonly style="width: 210px" /></el-form-item>
          <el-form-item>
            <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="collectSpecimen">标本采集</el-button>
          </el-form-item>
        </el-form>
        <el-table :data="specimens" size="small" border max-height="120">
          <el-table-column label="标本 ID" width="200"><template #default="{ row }">{{ text(row.specimen_id || row.id) }}</template></el-table-column>
          <el-table-column label="条码" width="130"><template #default="{ row }">{{ text(row.barcode) }}</template></el-table-column>
          <el-table-column label="状态" width="100"><template #default="{ row }">{{ text(row.status) }}</template></el-table-column>
          <el-table-column label="版本" width="65"><template #default="{ row }">{{ text(row.version) }}</template></el-table-column>
          <el-table-column label="选中" width="90">
            <template #default="{ row }">
              <el-button size="small" @click="selectSpecimenRow(row)">锁定患者</el-button>
            </template>
          </el-table-column>
        </el-table>
        <el-divider content-position="left">待跟进危急值</el-divider>
        <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="loadCriticals">刷新危急值</el-button>
        <el-table :data="criticals" size="small" border max-height="120" class="mt8">
          <el-table-column label="递送 ID" width="220"><template #default="{ row }">{{ text(row.delivery_id || row.id) }}</template></el-table-column>
          <el-table-column label="项目" width="110"><template #default="{ row }">{{ text(row.item_code) }}</template></el-table-column>
          <el-table-column label="状态" width="110"><template #default="{ row }">{{ text(row.status) }}</template></el-table-column>
          <el-table-column label="可确认" width="80"><template #default="{ row }">{{ row.can_ack ? '仅医师可确认' : '只读' }}</template></el-table-column>
        </el-table>
      </el-tab-pane>

      <el-tab-pane label="给药、皮试双签与独立审批" name="medication">
        <el-divider content-position="left">皮试与双签</el-divider>
        <el-form :inline="true" size="small">
          <el-form-item label="医嘱 ID"><el-input v-model="skinOrderForm.order_id" style="width: 200px" /></el-form-item>
          <el-form-item label="计划 ID"><el-input v-model="skinOrderForm.plan_id" style="width: 200px" /></el-form-item>
          <el-form-item label="药码"><el-input v-model="skinOrderForm.drug_code" style="width: 90px" /></el-form-item>
          <el-form-item>
            <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="orderSkinTest">开立皮试任务</el-button>
          </el-form-item>
        </el-form>
        <el-form :inline="true" size="small">
          <el-form-item label="皮试 ID"><el-input v-model="skinRecordForm.skin_test_id" style="width: 200px" /></el-form-item>
          <el-form-item label="结果">
            <el-select v-model="skinRecordForm.result" style="width: 110px">
              <el-option label="NEGATIVE" value="NEGATIVE" />
              <el-option label="POSITIVE" value="POSITIVE" />
            </el-select>
          </el-form-item>
          <el-form-item label="批号"><el-input v-model="skinRecordForm.batch_no" style="width: 100px" /></el-form-item>
          <el-form-item>
            <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="recordSkinResult">录入结果</el-button>
            <el-button type="warning" size="small" :disabled="cmd.busy.value || patientContext.loading" @click="openDualSign">双签</el-button>
          </el-form-item>
        </el-form>
        <el-form :inline="true" size="small">
          <el-form-item label="医嘱 ID"><el-input v-model="gateForm.order_id" style="width: 200px" /></el-form-item>
          <el-form-item label="计划 ID"><el-input v-model="gateForm.plan_id" style="width: 200px" /></el-form-item>
          <el-form-item label="患者 ID"><el-input v-model="gateForm.patient_id" style="width: 200px" /></el-form-item>
          <el-form-item label="药码"><el-input v-model="gateForm.drug_code" style="width: 90px" /></el-form-item>
          <el-form-item>
            <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="checkGate">皮试硬闸校验</el-button>
          </el-form-item>
        </el-form>

        <el-divider content-position="left">独立审批令牌</el-divider>
        <el-form :inline="true" size="small">
          <el-form-item label="已有审批号"><el-input v-model="overrideForm.approval_no" style="width: 180px" /></el-form-item>
          <el-form-item label="类型"><el-select v-model="overrideForm.override_type" style="width: 180px"><el-option label="WINDOW_OVERRIDE" value="WINDOW_OVERRIDE" /><el-option label="MIN_INTERVAL_OVERRIDE" value="MIN_INTERVAL_OVERRIDE" /></el-select></el-form-item>
          <el-form-item><el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="applyApprovalNo">填入给药审批号</el-button></el-form-item>
        </el-form>
        <el-space>
          <el-input v-model="overrideQuery.order_id" size="small" placeholder="按医嘱查审批令牌" style="width: 210px" />
          <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="loadApprovals">刷新审批令牌</el-button>
        </el-space>
        <el-table :data="approvals" size="small" border max-height="120" class="mt8">
          <el-table-column label="审批号" width="150"><template #default="{ row }">{{ text(row.approval_no) }}</template></el-table-column>
          <el-table-column label="状态" width="100"><template #default="{ row }">{{ text(row.status) }}</template></el-table-column>
          <el-table-column label="类型" width="160"><template #default="{ row }">{{ text(row.override_type) }}</template></el-table-column>
          <el-table-column label="版本" width="70"><template #default="{ row }">{{ text(row.version) }}</template></el-table-column>
          <el-table-column label="操作"><template #default="{ row }"><el-button size="small" @click="overrideForm.approval_no = String(row.approval_no || ''); overrideForm.override_type = String(row.override_type || 'WINDOW_OVERRIDE')">选中</el-button></template></el-table-column>
        </el-table>

        <el-divider content-position="left">给药执行与 PRN</el-divider>
        <el-form :inline="true" size="small">
          <el-form-item label="计划 ID"><el-input v-model="adminForm.plan_id" style="width: 200px" /></el-form-item>
          <el-form-item label="医嘱 ID"><el-input v-model="adminForm.order_id" style="width: 200px" /></el-form-item>
          <el-form-item label="患者 ID"><el-input v-model="adminForm.patient_id" style="width: 200px" /></el-form-item>
          <el-form-item label="就诊 ID"><el-input v-model="adminForm.encounter_id" readonly style="width: 200px" /></el-form-item>
          <el-form-item label="腕带号"><el-input v-model="adminForm.patient_no" style="width: 140px" /></el-form-item>
          <el-form-item label="序号"><el-input v-model="adminForm.admin_seq" style="width: 55px" /></el-form-item>
          <el-form-item label="剂量"><el-input v-model="adminForm.dose_given" style="width: 70px" /></el-form-item>
          <el-form-item label="途径"><el-input v-model="adminForm.route" style="width: 60px" /></el-form-item>
          <el-form-item label="批号"><el-input v-model="adminForm.batch_no" style="width: 100px" /></el-form-item>
          <el-form-item label="适应证码"><el-input v-model="adminForm.indication_code" style="width: 90px" /></el-form-item>
          <el-form-item label="审批号"><el-input v-model="adminForm.approval_no" style="width: 130px" /></el-form-item>
          <el-form-item>
            <el-button type="primary" size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value || patientContext.loading" @click="executeAdministration">
              执行给药
            </el-button>
          </el-form-item>
        </el-form>
        <el-form :inline="true" size="small">
          <el-form-item label="PRN 医嘱 ID"><el-input v-model="prnForm.order_id" style="width: 200px" /></el-form-item>
          <el-form-item label="计划 ID"><el-input v-model="prnForm.plan_id" style="width: 200px" /></el-form-item>
          <el-form-item label="适应证码"><el-input v-model="prnForm.indication_code" style="width: 110px" /></el-form-item>
          <el-form-item>
            <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="checkPrn">校验 PRN 资格</el-button>
          </el-form-item>
        </el-form>
      </el-tab-pane>
    </el-tabs>

    <DualSignDialog
      v-model="dualVisible"
      :skin-test-id="dualSkinTestId"
      :result="dualResult"
      :expected-version="dualVersion"
      :current-username="session.user?.username"
      :context-loading="patientContext.loading"
      @success="onDualSuccess"
      @unauthorized="onDualUnauthorized"
    />
  </div>
</template>
