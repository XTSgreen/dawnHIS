<script setup lang="ts">
import { useCashierBilling } from '@/composables/useCashierBilling'
import { pretty, text } from '@/utils/format'
import PatientBanner from '@/components/PatientBanner.vue'
import QueueTicketCheckinPanel from '@/components/QueueTicketCheckinPanel.vue'

const {
  tab, cmd, patientContext, workQueueRows, queueStatus, includeRecent, settleChargeForm,
  catalogRows, chargeRows, refundRows, settlementRows,
  priceForm, chargeForm, chargeQuery, refundForm, refundQuery, insForm,
  settleForm, settleAction, refundChannel, depositForm, depositQuery,
  shiftForm, closeForm, dailyForm,
  emForm, regForm, encounterMode, slots, selectedSlotId, holdId, holdExpiresAt,
  registrationResult, cancelForm,
  refreshSummary, loadWorkQueue, selectChargeRow, settleSelectedCharge,
  loadCatalog, quotePrice, createCharge, loadCharges, requestRefund, loadRefunds,
  refundAction, validateEligibility, submitSettlement, loadSettlements,
  runSettlementAction, depositCredit, depositDebit, depositBalance,
  openShift, closeShift, reconcileShift, sealDailyClose, loadDailyClose,
  matchRegister, querySlots, holdSelectedSlot, confirmRegistration, cancelRegistration,
} = useCashierBilling()
</script>

<template>
  <div>
    <h2 class="page-title">dawnHIS 收费</h2>
    <PatientBanner />
    <el-alert v-if="cmd.error.value" :title="cmd.error.value" type="error" :closable="false" show-icon class="mb8" />
    <el-alert v-if="cmd.message.value" :title="cmd.message.value" type="success" :closable="false" class="mb8" />
    <pre v-if="cmd.result.value" class="json-box mono">{{ pretty(cmd.result.value) }}</pre>

    <el-divider content-position="left">待缴费工作队列</el-divider>
    <el-space wrap class="mb8">
      <el-select v-model="queueStatus" size="small" style="width: 215px" :disabled="includeRecent">
        <el-option label="待缴 DRAFT/UNPAID/PARTIAL" value="DRAFT,UNPAID,PARTIAL" />
        <el-option label="草稿 DRAFT" value="DRAFT" />
        <el-option label="部分缴 PARTIAL" value="PARTIAL" />
        <el-option label="未缴 UNPAID" value="UNPAID" />
      </el-select>
      <el-button size="small" :loading="cmd.loading.value" :disabled="cmd.loading.value || patientContext.loading" @click="loadWorkQueue">
        刷新待缴费队列
      </el-button>
      <el-checkbox v-model="includeRecent" size="small" @change="loadWorkQueue">全部近期账单</el-checkbox>
      <span class="muted">共 {{ workQueueRows.length }} 条</span>
    </el-space>
    <el-table :data="workQueueRows" size="small" border max-height="160" class="mb8" empty-text="暂无待缴费工作队列">
      <el-table-column label="操作" width="90">
        <template #default="{ row }">
          <el-button size="small" @click="selectChargeRow(row)">锁定患者</el-button>
        </template>
      </el-table-column>
      <el-table-column label="收费单 ID" width="215">
        <template #default="{ row }">{{ text(row.charge_item_id || row.charge_id || row.id) }}</template>
      </el-table-column>
      <el-table-column label="患者" width="120">
        <template #default="{ row }">{{ text(row.patient_display || row.patient_name) }}</template>
      </el-table-column>
      <el-table-column label="项目" width="110">
        <template #default="{ row }">{{ text(row.catalog_code) }}</template>
      </el-table-column>
      <el-table-column label="科室" width="80">
        <template #default="{ row }">{{ text(row.department_code) }}</template>
      </el-table-column>
      <el-table-column label="状态" width="95">
        <template #default="{ row }">{{ text(row.status) }}</template>
      </el-table-column>
      <el-table-column label="应收金额" width="95">
        <template #default="{ row }">{{ text(row.total_amount || row.amount) }}</template>
      </el-table-column>
      <el-table-column label="就诊 ID" min-width="215">
        <template #default="{ row }">{{ text(row.encounter_id) }}</template>
      </el-table-column>
    </el-table>
    <el-form :inline="true" size="small" class="mb8">
      <el-form-item label="收费单 ID">
        <el-input v-model="settleChargeForm.charge_id" style="width: 220px" readonly />
      </el-form-item>
      <el-form-item label="就诊 ID">
        <el-input v-model="settleChargeForm.encounter_id" style="width: 220px" readonly />
      </el-form-item>
      <el-form-item label="患者 ID">
        <el-input v-model="settleChargeForm.patient_id" style="width: 220px" readonly />
      </el-form-item>
      <el-form-item label="应收金额">
        <el-input v-model="settleChargeForm.amount" style="width: 90px" readonly />
      </el-form-item>
      <el-form-item>
        <el-button
          type="primary"
          size="small"
          :loading="cmd.busy.value"
          :disabled="cmd.busy.value || patientContext.loading || !settleChargeForm.charge_id"
          @click="settleSelectedCharge"
        >
          一键收费结算
        </el-button>
      </el-form-item>
    </el-form>

    <el-tabs v-model="tab" size="small">
      <el-tab-pane label="概览" name="overview">
        <el-space wrap class="mb8">
          <el-button size="small" :loading="cmd.busy.value" @click="refreshSummary">刷新收费概览</el-button>
          
        </el-space>
      </el-tab-pane>

      <el-tab-pane label="EMPI 建档挂号" name="registration">
        <el-form :inline="true" size="small">
          <el-form-item label="证件类型">
            <el-select v-model="emForm.id_type" style="width: 130px">
              <el-option label="NATIONAL_ID" value="NATIONAL_ID" />
              <el-option label="CN_ID" value="CN_ID" />
              <el-option label="PASSPORT" value="PASSPORT" />
              <el-option label="PHONE" value="PHONE" />
            </el-select>
          </el-form-item>
          <el-form-item label="签发方"><el-input v-model="emForm.issuer" style="width: 70px" /></el-form-item>
          <el-form-item label="证件号"><el-input v-model="emForm.id_no" style="width: 170px" /></el-form-item>
          <el-form-item label="姓名"><el-input v-model="emForm.name" style="width: 100px" /></el-form-item>
          <el-form-item label="出生日期"><el-input v-model="emForm.birth_date" placeholder="YYYY-MM-DD" style="width: 120px" /></el-form-item>
          <el-form-item label="性别"><el-input v-model="emForm.sex" style="width: 60px" /></el-form-item>
          <el-form-item label="科室"><el-input v-model="emForm.department_code" style="width: 100px" /></el-form-item>
          <el-form-item>
            <el-button type="primary" size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value || patientContext.loading" @click="matchRegister">
              EMPI 匹配/建档
            </el-button>
          </el-form-item>
        </el-form>
        <el-divider content-position="left">排班挂号</el-divider>
        <el-form :inline="true" size="small">
          <el-form-item label="患者 ID"><el-input v-model="regForm.patient_id" style="width: 240px" /></el-form-item>
          <el-form-item label="就诊类型">
            <el-select v-model="encounterMode" style="width: 150px">
              <el-option label="门诊 OUTPATIENT" value="OUTPATIENT" />
              <el-option label="急诊 EMERGENCY" value="EMERGENCY" />
            </el-select>
          </el-form-item>
          <el-form-item label="挂号科室"><el-input v-model="regForm.department_code" style="width: 100px" /></el-form-item>
          <el-form-item label="号源日期"><el-input v-model="regForm.slot_date" placeholder="YYYY-MM-DD" style="width: 120px" /></el-form-item>
          <el-form-item>
            <el-button size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value || patientContext.loading || !regForm.patient_id" @click="querySlots">
              查询可用排班号源
            </el-button>
            <el-button size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value || patientContext.loading || !selectedSlotId || Boolean(holdId)" @click="holdSelectedSlot">
              预占所选号源
            </el-button>
            <el-button type="primary" size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value || patientContext.loading || !holdId" @click="confirmRegistration">
              确认挂号
            </el-button>
          </el-form-item>
        </el-form>
        <el-table :data="slots" size="small" border max-height="150" empty-text="请先查询可用排班号源">
          <el-table-column label="号源 ID" width="230"><template #default="{ row }">{{ text(row.slot_id) }}</template></el-table-column>
          <el-table-column label="日期" width="100"><template #default="{ row }">{{ text(row.slot_date) }}</template></el-table-column>
          <el-table-column label="开始" min-width="165"><template #default="{ row }">{{ text(row.start_at) }}</template></el-table-column>
          <el-table-column label="结束" min-width="165"><template #default="{ row }">{{ text(row.end_at) }}</template></el-table-column>
          <el-table-column label="剩余" width="70"><template #default="{ row }">{{ text(row.remaining) }}</template></el-table-column>
          <el-table-column label="选择" width="90">
            <template #default="{ row }">
              <el-button size="small" :disabled="row.available === false || Boolean(holdId)" @click="selectedSlotId = String(row.slot_id)">选择</el-button>
            </template>
          </el-table-column>
        </el-table>
        <p v-if="holdId" class="muted mt8">已预占号源：{{ holdId }} · 有效期至 {{ holdExpiresAt || '-' }}</p>
        <el-descriptions v-if="registrationResult" :column="3" border size="small" class="mt8">
          <el-descriptions-item label="挂号单号">{{ text(registrationResult.registration_id) }}</el-descriptions-item>
          <el-descriptions-item label="候诊号">{{ text(registrationResult.ticket_no) }}</el-descriptions-item>
          <el-descriptions-item label="就诊 ID">{{ text(registrationResult.encounter_id) }}</el-descriptions-item>
        </el-descriptions>
        <el-alert v-if="registrationResult?.pending_triage" title="急诊挂号已生成急诊就诊并暂缓出票，请转急诊护理站完成预检分诊" type="warning" :closable="false" class="mt8" />
        <QueueTicketCheckinPanel :department-code="regForm.department_code" />
        <el-form :inline="true" size="small" class="mt8">
          <el-form-item label="挂号单 ID"><el-input v-model="cancelForm.registration_id" style="width: 240px" /></el-form-item>
          <el-form-item label="取消原因"><el-input v-model="cancelForm.reason" style="width: 160px" /></el-form-item>
          <el-form-item label="版本"><el-input v-model="cancelForm.expected_version" style="width: 80px" /></el-form-item>
          <el-form-item>
            <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="cancelRegistration">取消挂号</el-button>
          </el-form-item>
        </el-form>
      </el-tab-pane>

      <el-tab-pane label="收费目录与退费" name="charges">
        <el-space wrap>
          <el-button size="small" :loading="cmd.busy.value" @click="loadCatalog">加载收费目录</el-button>
          <el-input v-model="priceForm.catalog_code" size="small" placeholder="目录编码" style="width: 120px" />
          <el-input v-model="priceForm.qty" size="small" placeholder="数量" style="width: 70px" />
          <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="quotePrice">目录计价</el-button>
        </el-space>
        <el-table :data="catalogRows" size="small" border max-height="160" class="mt8">
          <el-table-column label="目录编码" width="140"><template #default="{ row }">{{ text(row.catalog_code || row.code) }}</template></el-table-column>
          <el-table-column label="名称" min-width="140"><template #default="{ row }">{{ text(row.name) }}</template></el-table-column>
          <el-table-column label="类别" width="100"><template #default="{ row }">{{ text(row.charge_kind) }}</template></el-table-column>
          <el-table-column label="单位" width="70"><template #default="{ row }">{{ text(row.unit) }}</template></el-table-column>
          <el-table-column label="单价" width="100"><template #default="{ row }">{{ text(row.unit_price) }}</template></el-table-column>
        </el-table>
        <el-form :inline="true" size="small" class="mt8">
          <el-form-item label="就诊 ID"><el-input v-model="chargeForm.encounter_id" style="width: 230px" /></el-form-item>
          <el-form-item label="来源类型"><el-input v-model="chargeForm.source_type" style="width: 100px" /></el-form-item>
          <el-form-item label="来源 ID"><el-input v-model="chargeForm.source_id" style="width: 230px" /></el-form-item>
          <el-form-item label="目录编码"><el-input v-model="chargeForm.catalog_code" style="width: 110px" /></el-form-item>
          <el-form-item label="数量"><el-input v-model="chargeForm.qty" style="width: 70px" /></el-form-item>
          <el-form-item>
            <el-button type="primary" size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value || patientContext.loading" @click="createCharge">收费入账</el-button>
          </el-form-item>
        </el-form>
        <el-space wrap>
          <el-input v-model="chargeQuery.encounter_id" size="small" placeholder="按就诊 ID 查询费用" style="width: 230px" />
          <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="loadCharges">查询费用</el-button>
        </el-space>
        <el-table :data="chargeRows" size="small" border max-height="160" class="mt8">
          <el-table-column label="费用 ID" width="230"><template #default="{ row }">{{ text(row.charge_item_id || row.charge_id || row.id) }}</template></el-table-column>
          <el-table-column label="项目" min-width="120"><template #default="{ row }">{{ text(row.catalog_code || row.catalog_name) }}</template></el-table-column>
          <el-table-column label="金额" width="90"><template #default="{ row }">{{ text(row.amount) }}</template></el-table-column>
          <el-table-column label="状态" width="110"><template #default="{ row }">{{ text(row.status) }}</template></el-table-column>
        </el-table>
        <el-form :inline="true" size="small" class="mt8">
          <el-form-item label="原费用 ID"><el-input v-model="refundForm.charge_item_id" style="width: 230px" /></el-form-item>
          <el-form-item label="退款金额"><el-input v-model="refundForm.amount" placeholder="金额" style="width: 100px" /></el-form-item>
          <el-form-item label="数量"><el-input v-model="refundForm.qty" style="width: 70px" /></el-form-item>
          <el-form-item label="原因"><el-input v-model="refundForm.reason" style="width: 130px" /></el-form-item>
          <el-form-item>
            <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="requestRefund">申请退费/部分退</el-button>
          </el-form-item>
        </el-form>
        <el-space wrap>
          <el-input v-model="refundQuery.encounter_id" size="small" placeholder="就诊 ID 查退款" style="width: 230px" />
          <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="loadRefunds">查询退款</el-button>
        </el-space>
        <el-form :inline="true" size="small" class="mt8">
          <el-form-item label="渠道状态"><el-input v-model="refundChannel.channel_status" style="width: 90px" /></el-form-item>
          <el-form-item label="渠道退款单号"><el-input v-model="refundChannel.channel_refund_no" style="width: 150px" /></el-form-item>
          <el-form-item label="渠道金额"><el-input v-model="refundChannel.channel_amount" style="width: 85px" /></el-form-item>
          <el-form-item label="渠道签名"><el-input v-model="refundChannel.signature" style="width: 170px" /></el-form-item>
          <el-form-item label="时间戳"><el-input v-model="refundChannel.timestamp" style="width: 100px" /></el-form-item>
        </el-form>
        <el-table :data="refundRows" size="small" border max-height="160" class="mt8">
          <el-table-column label="退款 ID" width="230"><template #default="{ row }">{{ text(row.refund_id || row.id) }}</template></el-table-column>
          <el-table-column label="金额" width="90"><template #default="{ row }">{{ text(row.amount) }}</template></el-table-column>
          <el-table-column label="状态" width="110"><template #default="{ row }">{{ text(row.status) }}</template></el-table-column>
          <el-table-column label="操作" width="210">
            <template #default="{ row }">
              <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="refundAction(String(row.refund_id || row.id), 'submit')">提交渠道</el-button>
              <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="refundAction(String(row.refund_id || row.id), 'query')">查询结果</el-button>
              <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="refundAction(String(row.refund_id || row.id), 'reconcile')">对账</el-button>
            </template>
          </el-table-column>
        </el-table>
      </el-tab-pane>

      <el-tab-pane label="医保结算对账" name="insurance">
        <el-form :inline="true" size="small">
          <el-form-item label="就诊 ID"><el-input v-model="insForm.encounter_id" style="width: 230px" /></el-form-item>
          <el-form-item label="医保号"><el-input v-model="insForm.insurance_no" style="width: 150px" /></el-form-item>
          <el-form-item>
            <el-button size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value || patientContext.loading" @click="validateEligibility">校验医保资格</el-button>
          </el-form-item>
        </el-form>
        <el-form :inline="true" size="small">
          <el-form-item label="就诊 ID"><el-input v-model="settleForm.encounter_id" style="width: 230px" /></el-form-item>
          <el-form-item label="结算号"><el-input v-model="settleForm.settle_no" placeholder="可选" style="width: 130px" /></el-form-item>
          <el-form-item label="总额"><el-input v-model="settleForm.total_amount" style="width: 85px" /></el-form-item>
          <el-form-item label="统筹"><el-input v-model="settleForm.fund_pay" style="width: 85px" /></el-form-item>
          <el-form-item label="个账"><el-input v-model="settleForm.personal_account_pay" style="width: 85px" /></el-form-item>
          <el-form-item label="自付"><el-input v-model="settleForm.self_pay" style="width: 85px" /></el-form-item>
          <el-form-item>
            <el-button type="primary" size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value || patientContext.loading" @click="submitSettlement">提交医保结算</el-button>
            <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="loadSettlements">查询结算单</el-button>
          </el-form-item>
        </el-form>
        <el-table :data="settlementRows" size="small" border max-height="150">
          <el-table-column label="结算号" width="180"><template #default="{ row }">{{ text(row.settle_no) }}</template></el-table-column>
          <el-table-column label="总额" width="90"><template #default="{ row }">{{ text(row.total_amount) }}</template></el-table-column>
          <el-table-column label="状态" width="120"><template #default="{ row }">{{ text(row.status) }}</template></el-table-column>
          <el-table-column label="外部请求号" min-width="160"><template #default="{ row }">{{ text(row.external_request_no) }}</template></el-table-column>
        </el-table>
        <el-form :inline="true" size="small" class="mt8">
          <el-form-item label="结算号"><el-input v-model="settleAction.settle_no" style="width: 180px" /></el-form-item>
          <el-form-item label="动作">
            <el-select v-model="settleAction.action" style="width: 120px">
              <el-option label="对账 reconcile" value="reconcile" />
              <el-option label="回调 callback" value="callback" />
            </el-select>
          </el-form-item>
          <el-form-item label="渠道状态"><el-input v-model="settleAction.channel_status" style="width: 100px" /></el-form-item>
          <el-form-item label="渠道流水号"><el-input v-model="settleAction.channel_trade_no" style="width: 150px" /></el-form-item>
          <el-form-item label="渠道金额"><el-input v-model="settleAction.channel_amount" style="width: 85px" /></el-form-item>
        </el-form>
        <el-form :inline="true" size="small">
          <el-form-item label="回调号"><el-input v-model="settleAction.callback_no" style="width: 140px" /></el-form-item>
          <el-form-item label="渠道签名"><el-input v-model="settleAction.signature" style="width: 170px" /></el-form-item>
          <el-form-item label="时间戳"><el-input v-model="settleAction.timestamp" style="width: 100px" /></el-form-item>
          <el-form-item>
            <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="runSettlementAction">提交对账/回调</el-button>
          </el-form-item>
        </el-form>
      </el-tab-pane>

      <el-tab-pane label="预交金" name="deposit">
        <el-form :inline="true" size="small">
          <el-form-item label="患者 ID"><el-input v-model="depositForm.patient_id" style="width: 230px" /></el-form-item>
          <el-form-item label="就诊 ID"><el-input v-model="depositForm.encounter_id" style="width: 230px" /></el-form-item>
          <el-form-item label="金额"><el-input v-model="depositForm.amount" placeholder="金额" style="width: 100px" /></el-form-item>
          <el-form-item label="渠道"><el-input v-model="depositForm.channel" style="width: 90px" /></el-form-item>
          <el-form-item label="渠道流水"><el-input v-model="depositForm.channel_txn_no" style="width: 140px" /></el-form-item>
          <el-form-item>
            <el-button type="primary" size="small" :disabled="cmd.busy.value || patientContext.loading" @click="depositCredit">预交金入账</el-button>
            <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="depositDebit">预交金扣减</el-button>
          </el-form-item>
        </el-form>
        <el-form :inline="true" size="small">
          <el-form-item label="查余额患者"><el-input v-model="depositQuery.patient_id" style="width: 230px" /></el-form-item>
          <el-form-item label="就诊 ID"><el-input v-model="depositQuery.encounter_id" style="width: 230px" /></el-form-item>
          <el-form-item>
            <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="depositBalance">查询余额</el-button>
          </el-form-item>
        </el-form>
      </el-tab-pane>

      <el-tab-pane label="班次与日结" name="shift">
        <el-form :inline="true" size="small">
          <el-form-item label="开班备用金"><el-input v-model="shiftForm.opening_float" style="width: 100px" /></el-form-item>
          <el-form-item>
            <el-button type="primary" size="small" :disabled="cmd.busy.value || patientContext.loading" @click="openShift">开班</el-button>
          </el-form-item>
        </el-form>
        <el-form :inline="true" size="small">
          <el-form-item label="班次 ID"><el-input v-model="closeForm.shift_id" style="width: 230px" /></el-form-item>
          <el-form-item label="实点现金"><el-input v-model="closeForm.counted_cash" style="width: 100px" /></el-form-item>
          <el-form-item label="差异原因"><el-input v-model="closeForm.variance_reason" style="width: 140px" /></el-form-item>
          <el-form-item>
            <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="closeShift">封账</el-button>
            <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="reconcileShift">对账</el-button>
          </el-form-item>
        </el-form>
        <el-form :inline="true" size="small">
          <el-form-item label="日结日期"><el-input v-model="dailyForm.business_date" placeholder="YYYY-MM-DD" style="width: 120px" /></el-form-item>
          <el-form-item label="机构"><el-input v-model="dailyForm.institution_id" style="width: 100px" /></el-form-item>
          <el-form-item>
            <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="sealDailyClose">日结封账</el-button>
            <el-button size="small" :disabled="cmd.busy.value || patientContext.loading" @click="loadDailyClose">查询日结</el-button>
          </el-form-item>
        </el-form>
      </el-tab-pane>
    </el-tabs>
  </div>
</template>
