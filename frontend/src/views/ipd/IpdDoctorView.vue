<script setup lang="ts">
import { useIpdDoctor } from '@/composables/useIpdDoctor'
import { pretty, text } from '@/utils/format'
import PatientBanner from '@/components/PatientBanner.vue'

const {
  tab, cmd, patientContext, occupancies, recalls, orders, consults,
  occQuery, admitForm, transferForm, dischargeForm, recallForm, recallAdmitForm,
  noteForm, signForm, amendForm, overrideForm,
  consultQuery, consultCreate, consultRespond, consultComplete,
  orderForm, actionForm, closeForm, freqOptions, planRuleOptions,
  refreshSummary, loadOccupancy, selectOccupancy, admitBed, transferBed,
  dischargeBed, createRecall, loadRecalls, admitRecall,
  saveNote, signNote, amendNote,
  loadConsults, selectConsult, requestConsult, respondConsult, completeConsult,
  draftOrder, loadOrders, runOrderAction, issueOverrideApproval, closeEncounter,
} = useIpdDoctor()
</script>
<template>
  <div>
    <h2 class="page-title">dawnHIS 住院医生</h2>
    <PatientBanner />
    <el-alert v-if="cmd.error.value" :title="cmd.error.value" type="error" :closable="false" show-icon class="mb8" />
    <el-alert v-if="cmd.message.value" :title="cmd.message.value" type="success" :closable="false" class="mb8" />
    <pre v-if="cmd.result.value" class="json-box mono">{{ pretty(cmd.result.value) }}</pre>
    <el-tabs v-model="tab" size="small">
      <el-tab-pane label="住院概览" name="overview">
        <el-button size="small" :loading="cmd.busy.value" @click="refreshSummary">刷新住院概览</el-button>
      </el-tab-pane>
      <el-tab-pane label="病区床位入转离与召回" name="wards">
        <el-form :inline="true" size="small">
          <el-form-item label="患者 ID"><el-input v-model="occQuery.patient_id" style="width: 220px" /></el-form-item>
          <el-form-item label="床位 ID"><el-input v-model="occQuery.bed_id" style="width: 220px" /></el-form-item>
          <el-form-item label="就诊 ID"><el-input v-model="occQuery.encounter_id" style="width: 220px" /></el-form-item>
          <el-form-item label="科室"><el-input v-model="occQuery.department_code" style="width: 90px" /></el-form-item>
          <el-form-item label="病区"><el-input v-model="occQuery.ward_code" style="width: 90px" /></el-form-item>
          <el-form-item>
            <el-button size="small" :loading="cmd.loading.value" :disabled="cmd.loading.value || patientContext.loading" @click="loadOccupancy">查询在床占用</el-button>
            <el-button size="small" :disabled="cmd.loading.value || patientContext.loading" @click="loadRecalls">刷新召回</el-button>
          </el-form-item>
        </el-form>
        <el-table :data="occupancies" size="small" border max-height="140" class="mb8">
          <el-table-column label="占用 ID" width="220"><template #default="{ row }">{{ text(row.occupancy_id || row.id) }}</template></el-table-column>
          <el-table-column label="患者" width="220"><template #default="{ row }">{{ text(row.patient_id) }}</template></el-table-column>
          <el-table-column label="就诊" width="220"><template #default="{ row }">{{ text(row.encounter_id) }}</template></el-table-column>
          <el-table-column label="床位" width="220"><template #default="{ row }">{{ text(row.bed_id) }}</template></el-table-column>
          <el-table-column label="状态" width="100"><template #default="{ row }">{{ text(row.status) }}</template></el-table-column>
          <el-table-column label="选中" width="90">
            <template #default="{ row }">
              <el-button size="small" @click="selectOccupancy(row)">锁定患者</el-button>
            </template>
          </el-table-column>
        </el-table>
        <el-form :inline="true" size="small">
          <el-form-item label="入床患者"><el-input v-model="admitForm.patient_id" style="width: 220px" /></el-form-item>
          <el-form-item label="就诊 ID"><el-input v-model="admitForm.encounter_id" style="width: 220px" /></el-form-item>
          <el-form-item label="床位 ID"><el-input v-model="admitForm.bed_id" style="width: 220px" /></el-form-item>
          <el-form-item label="科室"><el-input v-model="admitForm.department_code" style="width: 90px" /></el-form-item>
          <el-form-item>
            <el-button type="primary" size="small" :disabled="cmd.busy.value || patientContext.loading" @click="admitBed">入床</el-button>
          </el-form-item>
        </el-form>
        <el-form :inline="true" size="small">
          <el-form-item label="占用 ID"><el-input v-model="transferForm.occupancy_id" style="width: 220px" /></el-form-item>
          <el-form-item label="目标床位"><el-input v-model="transferForm.target_bed_id" style="width: 220px" /></el-form-item>
          <el-form-item label="原因"><el-input v-model="transferForm.reason" style="width: 120px" /></el-form-item>
          <el-form-item label="版本"><el-input v-model="transferForm.expected_version" style="width: 75px" /></el-form-item>
          <el-form-item>
            <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="transferBed">转床</el-button>
          </el-form-item>
        </el-form>
        <el-form :inline="true" size="small">
          <el-form-item label="占用 ID"><el-input v-model="dischargeForm.occupancy_id" style="width: 220px" /></el-form-item>
          <el-form-item label="离院去向"><el-input v-model="dischargeForm.disposition" style="width: 90px" /></el-form-item>
          <el-form-item label="原因"><el-input v-model="dischargeForm.reason" style="width: 120px" /></el-form-item>
          <el-form-item label="版本"><el-input v-model="dischargeForm.expected_version" style="width: 75px" /></el-form-item>
          <el-form-item>
            <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="dischargeBed">床位离院</el-button>
          </el-form-item>
        </el-form>
        <el-form :inline="true" size="small">
          <el-form-item label="出院就诊 ID"><el-input v-model="recallForm.source_encounter_id" style="width: 220px" /></el-form-item>
          <el-form-item label="召回原因"><el-input v-model="recallForm.reason" style="width: 150px" /></el-form-item>
          <el-form-item label="类型"><el-input v-model="recallForm.recall_type" style="width: 100px" /></el-form-item>
          <el-form-item label="窗口天数"><el-input v-model="recallForm.window_days" style="width: 60px" /></el-form-item>
          <el-form-item>
            <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="createRecall">创建召回</el-button>
          </el-form-item>
        </el-form>
        <el-form :inline="true" size="small">
          <el-form-item label="召回 ID"><el-input v-model="recallAdmitForm.recall_id" style="width: 220px" /></el-form-item>
          <el-form-item label="新床位 ID"><el-input v-model="recallAdmitForm.bed_id" style="width: 220px" /></el-form-item>
          <el-form-item>
            <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="admitRecall">召回入院</el-button>
          </el-form-item>
        </el-form>
        <el-table :data="recalls" size="small" border max-height="150">
          <el-table-column label="召回 ID" width="220"><template #default="{ row }">{{ text(row.recall_id || row.id) }}</template></el-table-column>
          <el-table-column label="原就诊" width="220"><template #default="{ row }">{{ text(row.source_encounter_id) }}</template></el-table-column>
          <el-table-column label="状态" width="100"><template #default="{ row }">{{ text(row.status) }}</template></el-table-column>
          <el-table-column label="原因" min-width="120"><template #default="{ row }">{{ text(row.reason) }}</template></el-table-column>
        </el-table>
      </el-tab-pane>
      <el-tab-pane label="病历受控修订与会诊" name="notes">
        <el-form :inline="true" size="small">
          <el-form-item label="就诊 ID"><el-input v-model="noteForm.encounter_id" style="width: 220px" /></el-form-item>
          <el-form-item label="类型"><el-input v-model="noteForm.note_type" style="width: 110px" /></el-form-item>
          <el-form-item label="草稿版本"><el-input v-model="noteForm.expected_version" style="width: 75px" /></el-form-item>
          <el-form-item label="正文 JSON"><el-input v-model="noteForm.content_json" type="textarea" :rows="2" style="width: 330px" /></el-form-item>
          <el-form-item>
            <el-button type="primary" size="small" :disabled="cmd.busy.value || patientContext.loading" @click="saveNote">保存住院病历草稿</el-button>
          </el-form-item>
        </el-form>
        <el-form :inline="true" size="small">
          <el-form-item label="病历 ID"><el-input v-model="signForm.note_id" style="width: 220px" /></el-form-item>
          <el-form-item label="签署口令"><el-input v-model="signForm.password" type="password" show-password autocomplete="off" style="width: 120px" /></el-form-item>
          <el-form-item label="版本"><el-input v-model="signForm.expected_version" style="width: 70px" /></el-form-item>
          <el-form-item>
            <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="signNote">签署病历</el-button>
          </el-form-item>
        </el-form>
        <el-form :inline="true" size="small">
          <el-form-item label="病历 ID"><el-input v-model="amendForm.note_id" style="width: 220px" /></el-form-item>
          <el-form-item label="基线版本 ID"><el-input v-model="amendForm.base_version_id" style="width: 220px" /></el-form-item>
          <el-form-item label="原因码"><el-input v-model="amendForm.reason_code" style="width: 100px" /></el-form-item>
          <el-form-item label="原因说明"><el-input v-model="amendForm.reason_text" style="width: 150px" /></el-form-item>
          <el-form-item label="修订正文"><el-input v-model="amendForm.content_json" type="textarea" :rows="2" style="width: 300px" /></el-form-item>
          <el-form-item label="修订口令"><el-input v-model="amendForm.password" type="password" show-password autocomplete="off" style="width: 120px" /></el-form-item>
          <el-form-item label="版本"><el-input v-model="amendForm.expected_version" style="width: 75px" /></el-form-item>
          <el-form-item>
            <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="amendNote">提交受控修订</el-button>
          </el-form-item>
        </el-form>
        <el-divider content-position="left">会诊发起 / 应答 / 完成</el-divider>
        <el-form :inline="true" size="small">
          <el-form-item label="就诊 ID"><el-input v-model="consultCreate.encounter_id" style="width: 220px" /></el-form-item>
          <el-form-item label="会诊类型"><el-input v-model="consultCreate.consult_type" style="width: 90px" /></el-form-item>
          <el-form-item label="原因"><el-input v-model="consultCreate.reason" style="width: 150px" /></el-form-item>
          <el-form-item label="受邀医师 ID"><el-input v-model="consultCreate.invitee_ids" placeholder="逗号分隔" style="width: 220px" /></el-form-item>
          <el-form-item label="时限(分)"><el-input v-model="consultCreate.due_in_minutes" style="width: 60px" /></el-form-item>
          <el-form-item>
            <el-button type="primary" size="small" :disabled="cmd.busy.value || patientContext.loading" @click="requestConsult">发起会诊</el-button>
          </el-form-item>
        </el-form>
        <el-form :inline="true" size="small">
          <el-form-item label="就诊 ID"><el-input v-model="consultQuery.encounter_id" placeholder="就诊 ID" style="width: 220px" /></el-form-item>
          <el-form-item>
            <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="loadConsults">刷新会诊列表</el-button>
          </el-form-item>
        </el-form>
        <el-table :data="consults" size="small" border max-height="120" class="mb8">
          <el-table-column label="会诊 ID" width="220"><template #default="{ row }">{{ text(row.consult_id || row.id) }}</template></el-table-column>
          <el-table-column label="类型" width="100"><template #default="{ row }">{{ text(row.consult_type) }}</template></el-table-column>
          <el-table-column label="状态" width="110"><template #default="{ row }">{{ text(row.status) }}</template></el-table-column>
          <el-table-column label="版本" width="70"><template #default="{ row }">{{ text(row.version) }}</template></el-table-column>
          <el-table-column label="选中" width="80">
            <template #default="{ row }">
              <el-button size="small" @click="selectConsult(row)">选中</el-button>
            </template>
          </el-table-column>
        </el-table>
        <el-form :inline="true" size="small">
          <el-form-item label="会诊 ID"><el-input v-model="consultRespond.consult_id" style="width: 220px" /></el-form-item>
          <el-form-item label="应答">
            <el-select v-model="consultRespond.decision" style="width: 100px">
              <el-option label="接受 ACCEPT" value="ACCEPT" />
              <el-option label="拒绝 REJECT" value="REJECT" />
            </el-select>
          </el-form-item>
          <el-form-item label="意见"><el-input v-model="consultRespond.comment" style="width: 150px" /></el-form-item>
          <el-form-item label="版本"><el-input v-model="consultRespond.expected_version" style="width: 75px" /></el-form-item>
          <el-form-item>
            <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="respondConsult">提交应答</el-button>
          </el-form-item>
        </el-form>
        <el-form :inline="true" size="small">
          <el-form-item label="会诊 ID"><el-input v-model="consultComplete.consult_id" style="width: 220px" /></el-form-item>
          <el-form-item label="会诊结论"><el-input v-model="consultComplete.conclusion" style="width: 220px" /></el-form-item>
          <el-form-item label="版本"><el-input v-model="consultComplete.expected_version" style="width: 75px" /></el-form-item>
          <el-form-item>
            <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="completeConsult">完成会诊</el-button>
          </el-form-item>
        </el-form>
      </el-tab-pane>
      <el-tab-pane label="住院医嘱与最终离院" name="orders">
        <el-form :inline="true" size="small">
          <el-form-item label="就诊 ID"><el-input v-model="orderForm.encounter_id" style="width: 220px" /></el-form-item>
          <el-form-item label="药码"><el-input v-model="orderForm.drug_code" style="width: 90px" /></el-form-item>
          <el-form-item label="剂量"><el-input v-model="orderForm.dose" style="width: 60px" /></el-form-item>
          <el-form-item label="单位"><el-input v-model="orderForm.dose_unit" style="width: 60px" /></el-form-item>
          <el-form-item label="途径"><el-input v-model="orderForm.route" style="width: 60px" /></el-form-item>
          <el-form-item label="频次">
            <el-select v-model="orderForm.freq_code" style="width: 105px">
              <el-option v-for="freq in freqOptions" :key="freq" :label="freq" :value="freq" />
            </el-select>
          </el-form-item>
          <el-form-item label="日最大"><el-input v-model="orderForm.max_daily_dose" style="width: 70px" /></el-form-item>
          <el-form-item>
            <el-button type="primary" size="small" :disabled="cmd.busy.value || patientContext.loading" @click="draftOrder">保存住院医嘱草稿</el-button>
            <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="loadOrders">查询医嘱</el-button>
          </el-form-item>
        </el-form>
        <el-table :data="orders" size="small" border max-height="150">
          <el-table-column label="医嘱 ID" width="220"><template #default="{ row }">{{ text(row.order_id || row.id) }}</template></el-table-column>
          <el-table-column label="药码" width="90"><template #default="{ row }">{{ text(row.drug_code) }}</template></el-table-column>
          <el-table-column label="频次" width="80"><template #default="{ row }">{{ text(row.freq_code) }}</template></el-table-column>
          <el-table-column label="状态" width="110"><template #default="{ row }">{{ text(row.status) }}</template></el-table-column>
          <el-table-column label="版本" width="70"><template #default="{ row }">{{ text(row.version) }}</template></el-table-column>
          <el-table-column label="操作">
            <template #default="{ row }">
              <el-button size="small" @click="actionForm.order_id = String(row.order_id || row.id); actionForm.expected_version = String(row.version ?? '')">选中</el-button>
            </template>
          </el-table-column>
        </el-table>
        <el-form :inline="true" size="small" class="mt8">
          <el-form-item label="医嘱 ID"><el-input v-model="actionForm.order_id" style="width: 220px" /></el-form-item>
          <el-form-item label="动作">
            <el-select v-model="actionForm.action" style="width: 120px">
              <el-option label="核验 verify" value="verify" />
              <el-option label="生效 activate" value="activate" />
              <el-option label="停嘱 discontinue" value="discontinue" />
            </el-select>
          </el-form-item>
          <el-form-item label="版本"><el-input v-model="actionForm.expected_version" style="width: 70px" /></el-form-item>
          <el-form-item label="意见/原因"><el-input v-model="actionForm.opinion" style="width: 180px" /></el-form-item>
          <el-form-item>
            <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="runOrderAction">提交医嘱动作</el-button>
          </el-form-item>
        </el-form>
        <el-divider content-position="left">超窗/最小间隔审批</el-divider>
        <el-form :inline="true" size="small">
          <el-form-item label="患者 ID"><el-input v-model="overrideForm.patient_id" style="width: 180px" /></el-form-item>
          <el-form-item label="就诊 ID"><el-input v-model="overrideForm.encounter_id" style="width: 180px" /></el-form-item>
          <el-form-item label="医嘱 ID"><el-input v-model="overrideForm.order_id" style="width: 180px" /></el-form-item>
          <el-form-item label="计划 ID"><el-input v-model="overrideForm.plan_id" style="width: 180px" /></el-form-item>
          <el-form-item label="类型">
            <el-select v-model="overrideForm.override_type" style="width: 165px">
              <el-option label="WINDOW_OVERRIDE" value="WINDOW_OVERRIDE" />
              <el-option label="MIN_INTERVAL_OVERRIDE" value="MIN_INTERVAL_OVERRIDE" />
            </el-select>
          </el-form-item>
          <el-form-item label="原因码"><el-input v-model="overrideForm.reason_code" style="width: 110px" /></el-form-item>
          <el-form-item label="申请护士 ID"><el-input v-model="overrideForm.requester_id" style="width: 180px" /></el-form-item>
          <el-form-item label="医师口令"><el-input v-model="overrideForm.password" type="password" show-password autocomplete="off" style="width: 120px" /></el-form-item>
          <el-form-item>
            <el-button size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value || patientContext.loading" @click="issueOverrideApproval">签发审批令牌</el-button>
          </el-form-item>
        </el-form>
        <el-divider content-position="left">结束就诊</el-divider>
        <el-form :inline="true" size="small">
          <el-form-item label="就诊 ID"><el-input v-model="closeForm.encounter_id" style="width: 220px" /></el-form-item>
          <el-form-item label="离院原因"><el-input v-model="closeForm.reason" style="width: 180px" /></el-form-item>
          <el-form-item label="版本"><el-input v-model="closeForm.expected_version" style="width: 70px" /></el-form-item>
          <el-form-item>
            <el-button type="warning" size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value || patientContext.loading" @click="closeEncounter">
              结束住院就诊
            </el-button>
          </el-form-item>
        </el-form>
      </el-tab-pane>
    </el-tabs>
  </div>
</template>
