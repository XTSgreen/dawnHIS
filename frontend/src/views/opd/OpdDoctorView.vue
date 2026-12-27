<script setup lang="ts">
import { useOpdDoctor } from '@/composables/useOpdDoctor'
import { useRealtimeStore } from '@/stores/realtime'
import { pretty, text } from '@/utils/format'
import PatientBanner from '@/components/PatientBanner.vue'
import QueueTicketCheckinPanel from '@/components/QueueTicketCheckinPanel.vue'

const realtime = useRealtimeStore()
const {
  tab, cmd, patientContext, encounters, orders,
  departmentCode, callNextInput, roomId, encounterQuery,
  ticketId, leaseToken, ticketVersion, startEncounterId, startEncounterVersion,
  noteForm, signForm, amendForm, versionsForm, overrideForm,
  orderForm, actionForm, planForm, freqOptions, planRuleOptions,
  refreshSummary, callNext, acceptTicket, completeTicket, startEncounter, closeEncounter,
  loadEncounters, selectEncounter, selectQueueTicket, saveNote, signNote, amendNote, verifyNote, loadVersions,
  draftOrder, evaluateSafety, loadOrders, runOrderAction,
  issueOverrideApproval, applyIssuedApproval, generatePlans,
} = useOpdDoctor()
</script>
<template>
  <div>
    <h2 class="page-title">dawnHIS 门诊医生</h2>
    <PatientBanner />
    <el-alert v-if="cmd.error.value" :title="cmd.error.value" type="error" :closable="false" show-icon class="mb8" />
    <el-alert v-if="cmd.message.value" :title="cmd.message.value" type="success" :closable="false" class="mb8" />
    <pre v-if="cmd.result.value" class="json-box mono">{{ pretty(cmd.result.value) }}</pre>
    <el-tabs v-model="tab" size="small">
      <el-tab-pane label="门诊概览" name="overview">
        <el-button size="small" :loading="cmd.busy.value" @click="refreshSummary">刷新门诊概览</el-button>
      </el-tab-pane>
      <el-tab-pane label="候诊叫号接诊" name="clinic">
        <el-form :inline="true" size="small">
          <el-form-item label="诊室"><el-input v-model="roomId" style="width: 115px" /></el-form-item>
          <el-form-item label="科室"><el-input v-model="callNextInput" placeholder="科室" style="width: 130px" /></el-form-item>
          <el-form-item><el-button type="primary" size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value || patientContext.loading" @click="callNext">叫号下一位</el-button></el-form-item>
          <el-form-item label="候诊票 ID"><el-input v-model="ticketId" style="width: 230px" /></el-form-item>
          <el-form-item label="号票版本"><el-input v-model="ticketVersion" style="width: 80px" /></el-form-item>
          <el-form-item>
            <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="acceptTicket">接诊</el-button>
            <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="completeTicket">完成号票</el-button>
          </el-form-item>
          <el-form-item label="就诊 ID"><el-input v-model="startEncounterId" style="width: 230px" /></el-form-item>
          <el-form-item label="版本"><el-input v-model="startEncounterVersion" style="width: 80px" /></el-form-item>
          <el-form-item>
            <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="startEncounter">开始就诊</el-button>
            <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="closeEncounter">完结就诊</el-button>
          </el-form-item>
        </el-form>
        <QueueTicketCheckinPanel
          :department-code="callNextInput || departmentCode"
          selectable
          @select="selectQueueTicket"
        />
        <el-space wrap>
          <el-input v-model="encounterQuery" size="small" placeholder="按科室查就诊" style="width: 160px" />
          <el-button size="small" :disabled="cmd.loading.value || patientContext.loading" @click="loadEncounters">刷新就诊列表</el-button>
        </el-space>
        <el-table :data="encounters" size="small" border class="mt8">
          <el-table-column label="就诊 ID" width="230"><template #default="{ row }">{{ text(row.encounter_id || row.id) }}</template></el-table-column>
          <el-table-column label="患者 ID" width="230"><template #default="{ row }">{{ text(row.patient_id) }}</template></el-table-column>
          <el-table-column label="科室" width="100"><template #default="{ row }">{{ text(row.department_code) }}</template></el-table-column>
          <el-table-column label="状态" width="110"><template #default="{ row }">{{ text(row.status) }}</template></el-table-column>
          <el-table-column label="版本" width="70"><template #default="{ row }">{{ text(row.version) }}</template></el-table-column>
          <el-table-column label="操作" width="90"><template #default="{ row }"><el-button size="small" @click="selectEncounter(row)">锁定患者</el-button></template></el-table-column>
        </el-table>
      </el-tab-pane>
      <el-tab-pane label="病历草稿与签署" name="notes">
        <el-form label-width="88px" size="small">
          <el-form-item label="就诊 ID"><el-input v-model="noteForm.encounter_id" style="width: 230px" /></el-form-item>
          <el-form-item label="病历类型"><el-input v-model="noteForm.note_type" style="width: 130px" /></el-form-item>
          <el-form-item label="草稿版本"><el-input v-model="noteForm.expected_version" placeholder="版本号" style="width: 90px" /></el-form-item>
          <el-form-item label="结构化正文">
            <el-input v-model="noteForm.content_json" type="textarea" :rows="2" placeholder="JSON" />
          </el-form-item>
          <el-form-item>
            <el-button type="primary" size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value || patientContext.loading" @click="saveNote">保存草稿</el-button>
          </el-form-item>
        </el-form>
        <el-form :inline="true" size="small">
          <el-form-item label="病历 ID"><el-input v-model="signForm.note_id" style="width: 230px" /></el-form-item>
          <el-form-item label="签署口令"><el-input v-model="signForm.password" type="password" show-password autocomplete="off" style="width: 130px" /></el-form-item>
          <el-form-item label="版本"><el-input v-model="signForm.expected_version" style="width: 80px" /></el-form-item>
          <el-form-item>
            <el-button type="primary" size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value || patientContext.loading" @click="signNote">签署病历</el-button>
          </el-form-item>
        </el-form>
        <el-form label-width="88px" size="small">
          <el-form-item label="修订病历 ID"><el-input v-model="amendForm.note_id" style="width: 230px" /></el-form-item>
          <el-form-item label="基线版本 ID"><el-input v-model="amendForm.base_version_id" style="width: 230px" /></el-form-item>
          <el-form-item label="修订原因码"><el-input v-model="amendForm.reason_code" style="width: 130px" /></el-form-item>
          <el-form-item label="修订说明"><el-input v-model="amendForm.reason_text" style="width: 300px" /></el-form-item>
          <el-form-item label="修订正文"><el-input v-model="amendForm.content_json" type="textarea" :rows="2" placeholder="JSON" /></el-form-item>
          <el-form-item label="修订口令"><el-input v-model="amendForm.password" type="password" show-password autocomplete="off" style="width: 130px" /></el-form-item>
          <el-form-item label="版本"><el-input v-model="amendForm.expected_version" style="width: 80px" /></el-form-item>
          <el-form-item>
            <el-button size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value || patientContext.loading" @click="amendNote">提交受控修订</el-button>
          </el-form-item>
        </el-form>
        <el-form :inline="true" size="small">
          <el-form-item label="病历 ID"><el-input v-model="versionsForm.note_id" style="width: 230px" /></el-form-item>
          <el-form-item>
            <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="loadVersions">版本历史</el-button>
            <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="verifyNote">快照验签</el-button>
          </el-form-item>
        </el-form>
      </el-tab-pane>
      <el-tab-pane label="医嘱开立与危急值" name="orders">
        <el-alert
          v-if="realtime.unackedCriticals.length"
          :title="`当前有 ${realtime.unackedCriticals.length} 条未确认危急值`"
          type="error"
          :closable="false"
          class="mb8"
        />
        <el-form :inline="true" size="small">
          <el-form-item label="就诊 ID"><el-input v-model="orderForm.encounter_id" style="width: 230px" /></el-form-item>
          <el-form-item label="药码"><el-input v-model="orderForm.drug_code" style="width: 100px" /></el-form-item>
          <el-form-item label="剂量"><el-input v-model="orderForm.dose" style="width: 70px" /></el-form-item>
          <el-form-item label="单位"><el-input v-model="orderForm.dose_unit" style="width: 65px" /></el-form-item>
          <el-form-item label="途径"><el-input v-model="orderForm.route" style="width: 65px" /></el-form-item>
          <el-form-item label="频次">
            <el-select v-model="orderForm.freq_code" style="width: 105px">
              <el-option v-for="freq in freqOptions" :key="freq" :label="freq" :value="freq" />
            </el-select>
          </el-form-item>
          <el-form-item label="开始"><el-input v-model="orderForm.start_at" placeholder="ISO-8601" style="width: 170px" /></el-form-item>
          <el-form-item label="结束"><el-input v-model="orderForm.end_at" placeholder="ISO-8601" style="width: 170px" /></el-form-item>
          <el-form-item label="日最大剂量"><el-input v-model="orderForm.max_daily_dose" style="width: 80px" /></el-form-item>
          <el-form-item label="最小间隔(分)"><el-input v-model="orderForm.min_interval_minutes" style="width: 70px" /></el-form-item>
          <el-form-item label="适应证码"><el-input v-model="orderForm.indication_codes" placeholder="逗号分隔" style="width: 130px" /></el-form-item>
          <el-form-item label="授权数量"><el-input v-model="orderForm.authorized_qty" style="width: 80px" /></el-form-item>
          <el-form-item>
            <el-button type="primary" size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value || patientContext.loading" @click="draftOrder">保存医嘱草稿</el-button>
            <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="evaluateSafety">安全评估</el-button>
            <el-button size="small" :disabled="cmd.loading.value || patientContext.loading" @click="loadOrders">按就诊查医嘱</el-button>
          </el-form-item>
        </el-form>
        <el-table :data="orders" size="small" border max-height="150">
          <el-table-column label="医嘱 ID" width="230"><template #default="{ row }">{{ text(row.order_id || row.id) }}</template></el-table-column>
          <el-table-column label="药码" width="100"><template #default="{ row }">{{ text(row.drug_code) }}</template></el-table-column>
          <el-table-column label="剂量" width="90"><template #default="{ row }">{{ text(row.dose) }}{{ text(row.dose_unit, '') }}</template></el-table-column>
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
          <el-form-item label="医嘱 ID"><el-input v-model="actionForm.order_id" style="width: 230px" /></el-form-item>
          <el-form-item label="动作">
            <el-select v-model="actionForm.action" style="width: 115px">
              <el-option label="核验 verify" value="verify" />
              <el-option label="生效 activate" value="activate" />
              <el-option label="停嘱 discontinue" value="discontinue" />
              <el-option label="作废 cancel" value="cancel" />
            </el-select>
          </el-form-item>
          <el-form-item label="版本"><el-input v-model="actionForm.expected_version" style="width: 80px" /></el-form-item>
          <el-form-item label="意见/原因"><el-input v-model="actionForm.opinion" style="width: 170px" /></el-form-item>
          <el-form-item label="拦截理由"><el-input v-model="actionForm.warning_reason" style="width: 140px" /></el-form-item>
          <el-form-item label="审批令牌"><el-input v-model="actionForm.override_approval_no" style="width: 130px" /></el-form-item>
          <el-form-item>
            <el-button size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value || patientContext.loading" @click="runOrderAction">提交医嘱动作</el-button>
          </el-form-item>
        </el-form>
        <el-form :inline="true" size="small">
          <el-form-item label="排程医嘱 ID"><el-input v-model="planForm.order_id" style="width: 230px" /></el-form-item>
          <el-form-item label="规则">
            <el-select v-model="planForm.rule_type" style="width: 135px">
              <el-option v-for="rule in planRuleOptions" :key="rule" :label="rule" :value="rule" />
            </el-select>
          </el-form-item>
          <el-form-item label="时点"><el-input v-model="planForm.fixed_times" placeholder="08:00,20:00" style="width: 120px" /></el-form-item>
          <el-form-item>
            <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="generatePlans">生成执行计划</el-button>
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
          <el-form-item label="说明"><el-input v-model="overrideForm.reason_text" style="width: 130px" /></el-form-item>
          <el-form-item label="医师口令"><el-input v-model="overrideForm.password" type="password" show-password autocomplete="off" style="width: 120px" /></el-form-item>
          <el-form-item>
            <el-button size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value || patientContext.loading" @click="issueOverrideApproval">签发审批令牌</el-button>
            <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="applyIssuedApproval">回填审批号</el-button>
          </el-form-item>
        </el-form>
        <el-table v-if="realtime.unackedCriticals.length" :data="realtime.unackedCriticals" size="small" border class="mt8">
          <el-table-column prop="summary" label="未确认危急值" min-width="180" />
          <el-table-column prop="priority" label="级别" width="80" />
          <el-table-column prop="status" label="状态" width="90" />
          <el-table-column label="送达回执" width="90"><template #default="{ row }">{{ row.deliveredReceipt ? '已送达' : '待送达' }}</template></el-table-column>
        </el-table>
      </el-tab-pane>
    </el-tabs>
  </div>
</template>
