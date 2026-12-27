<script setup lang="ts">
import { usePharmacy } from '@/composables/usePharmacy'
import { pretty, text } from '@/utils/format'
import PatientBanner from '@/components/PatientBanner.vue'

const {
  tab, cmd, patientContext, pendingOrders, returnsRows, recallRows, dispenseRows,
  reviewForm, dispenseForm, returnsQuery, returnForm, returnActionForm,
  recallForm, recallActionForm,
  refreshSummary, loadPendingOrders, selectOrder, reviewOrder, dispenseWithGate,
  loadOrderDispenses, loadReturns, requestReturn, runReturnAction,
  loadRecalls, createRecall, runRecallAction,
} = usePharmacy()
</script>

<template>
  <div>
    <h2 class="page-title">dawnHIS 药房</h2>
    <PatientBanner />
    <el-alert v-if="cmd.error.value" :title="cmd.error.value" type="error" :closable="false" show-icon class="mb8" />
    <el-alert v-if="cmd.message.value" :title="cmd.message.value" type="success" :closable="false" class="mb8" />
    <pre v-if="cmd.result.value" class="json-box mono">{{ pretty(cmd.result.value) }}</pre>

    <el-tabs v-model="tab" size="small">
      <el-tab-pane label="药房概览" name="overview">
        <el-button size="small" :loading="cmd.busy.value" @click="refreshSummary">刷新药房概览</el-button>
      </el-tab-pane>

      <el-tab-pane label="处方审方" name="review">
        <el-space wrap class="mb8">
          <el-button size="small" :loading="cmd.loading.value" :disabled="cmd.loading.value || patientContext.loading" @click="loadPendingOrders">
            刷新待审处方队列
          </el-button>
        </el-space>
        <el-table :data="pendingOrders" size="small" border max-height="140" class="mb8">
          <el-table-column label="医嘱 ID" width="220"><template #default="{ row }">{{ text(row.order_id || row.id) }}</template></el-table-column>
          <el-table-column label="就诊 ID" width="220"><template #default="{ row }">{{ text(row.encounter_id) }}</template></el-table-column>
          <el-table-column label="药码" width="100"><template #default="{ row }">{{ text(row.drug_code) }}</template></el-table-column>
          <el-table-column label="状态" width="100"><template #default="{ row }">{{ text(row.status) }}</template></el-table-column>
          <el-table-column label="版本" width="70"><template #default="{ row }">{{ text(row.version) }}</template></el-table-column>
          <el-table-column label="选中" width="80">
            <template #default="{ row }">
              <el-button size="small" @click="selectOrder(row)">选中</el-button>
            </template>
          </el-table-column>
        </el-table>
        <el-form :inline="true" size="small">
          <el-form-item label="医嘱 ID"><el-input v-model="reviewForm.order_id" style="width: 220px" /></el-form-item>
          <el-form-item label="就诊 ID"><el-input v-model="reviewForm.encounter_id" readonly style="width: 220px" /></el-form-item>
          <el-form-item label="患者 ID"><el-input v-model="reviewForm.patient_id" readonly style="width: 220px" /></el-form-item>
          <el-form-item label="结论">
            <el-select v-model="reviewForm.decision" style="width: 120px">
              <el-option label="通过 APPROVED" value="APPROVED" />
              <el-option label="退回 REJECTED" value="REJECTED" />
            </el-select>
          </el-form-item>
          <el-form-item label="审方意见"><el-input v-model="reviewForm.opinion" style="width: 200px" /></el-form-item>
          <el-form-item label="版本"><el-input v-model="reviewForm.expected_version" style="width: 80px" /></el-form-item>
          <el-form-item>
            <el-button type="primary" size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value || patientContext.loading" @click="reviewOrder">
              提交审方结论
            </el-button>
          </el-form-item>
        </el-form>
      </el-tab-pane>

      <el-tab-pane label="发药与库存" name="dispense">
        <el-space wrap class="mb8">
          <el-button size="small" :loading="cmd.loading.value" :disabled="cmd.loading.value || patientContext.loading" @click="loadPendingOrders">
            刷新待审处方队列
          </el-button>
          <el-button size="small" :disabled="cmd.loading.value || patientContext.loading" @click="loadOrderDispenses">查询发药单</el-button>
        </el-space>
        <el-table :data="pendingOrders" size="small" border max-height="110" class="mb8">
          <el-table-column label="医嘱 ID" width="220"><template #default="{ row }">{{ text(row.order_id || row.id) }}</template></el-table-column>
          <el-table-column label="就诊 ID" width="220"><template #default="{ row }">{{ text(row.encounter_id) }}</template></el-table-column>
          <el-table-column label="药码" width="100"><template #default="{ row }">{{ text(row.drug_code) }}</template></el-table-column>
          <el-table-column label="版本" width="70"><template #default="{ row }">{{ text(row.version) }}</template></el-table-column>
          <el-table-column label="选中" width="80">
            <template #default="{ row }">
              <el-button size="small" @click="selectOrder(row)">选中</el-button>
            </template>
          </el-table-column>
        </el-table>
        <el-form :inline="true" size="small">
          <el-form-item label="医嘱 ID"><el-input v-model="dispenseForm.order_id" style="width: 220px" /></el-form-item>
          <el-form-item label="库房 ID"><el-input v-model="dispenseForm.warehouse_id" style="width: 140px" /></el-form-item>
          <el-form-item label="数量"><el-input v-model="dispenseForm.qty"  style="width: 90px" /></el-form-item>
          <el-form-item label="就诊 ID"><el-input v-model="dispenseForm.encounter_id" style="width: 220px" /></el-form-item>
          <el-form-item label="患者 ID"><el-input v-model="dispenseForm.patient_id" readonly style="width: 220px" /></el-form-item>
          <el-form-item>
            <el-button type="primary" size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value || patientContext.loading" @click="dispenseWithGate">
              发药
            </el-button>
          </el-form-item>
        </el-form>
        <el-table :data="dispenseRows" size="small" border max-height="150">
          <el-table-column label="发药单 ID" width="220"><template #default="{ row }">{{ text(row.dispense_id || row.id) }}</template></el-table-column>
          <el-table-column label="发药行 ID" width="220"><template #default="{ row }">{{ text(row.line_id) }}</template></el-table-column>
          <el-table-column label="状态" width="110"><template #default="{ row }">{{ text(row.status) }}</template></el-table-column>
          <el-table-column label="库房" width="140"><template #default="{ row }">{{ text(row.line_warehouse_id || row.warehouse_id) }}</template></el-table-column>
          <el-table-column label="批次" width="120"><template #default="{ row }">{{ text(row.batch_no) }}</template></el-table-column>
          <el-table-column label="数量" width="90"><template #default="{ row }">{{ text(row.qty) }}</template></el-table-column>
          <el-table-column label="版本" width="70"><template #default="{ row }">{{ text(row.version) }}</template></el-table-column>
        </el-table>
      </el-tab-pane>

      <el-tab-pane label="精确批次退药" name="returns">
        <el-space wrap>
          <el-input v-model="returnsQuery.dispense_line_id" size="small" placeholder="按发药行 ID 查询退药" style="width: 230px" />
          <el-button size="small" :loading="cmd.loading.value" :disabled="cmd.loading.value || patientContext.loading" @click="loadReturns">刷新退药单</el-button>
        </el-space>
        <el-table :data="returnsRows" size="small" border max-height="140" class="mt8">
          <el-table-column label="退药单 ID" width="220"><template #default="{ row }">{{ text(row.return_id || row.id) }}</template></el-table-column>
          <el-table-column label="发药行" width="220"><template #default="{ row }">{{ text(row.dispense_line_id) }}</template></el-table-column>
          <el-table-column label="申请数量" width="90"><template #default="{ row }">{{ text(row.requested_qty) }}</template></el-table-column>
          <el-table-column label="状态" width="120"><template #default="{ row }">{{ text(row.status) }}</template></el-table-column>
          <el-table-column label="版本" width="70"><template #default="{ row }">{{ text(row.version) }}</template></el-table-column>
          <el-table-column label="选中">
            <template #default="{ row }">
              <el-button size="small" @click="returnActionForm.return_id = String(row.return_id || row.id); returnActionForm.expected_version = String(row.version ?? '')">选中</el-button>
            </template>
          </el-table-column>
        </el-table>
        <el-form :inline="true" size="small" class="mt8">
          <el-form-item label="发药行 ID"><el-input v-model="returnForm.dispense_line_id" style="width: 220px" /></el-form-item>
          <el-form-item label="申请数量"><el-input v-model="returnForm.requested_qty" style="width: 80px" /></el-form-item>
          <el-form-item label="原因码"><el-input v-model="returnForm.reason_code" style="width: 140px" /></el-form-item>
          <el-form-item label="说明"><el-input v-model="returnForm.description" style="width: 140px" /></el-form-item>
          <el-form-item>
            <el-button type="primary" size="small" :disabled="cmd.busy.value || patientContext.loading" @click="requestReturn">申请退药</el-button>
          </el-form-item>
        </el-form>
        <el-form :inline="true" size="small">
          <el-form-item label="退药单 ID"><el-input v-model="returnActionForm.return_id" style="width: 220px" /></el-form-item>
          <el-form-item label="动作">
            <el-select v-model="returnActionForm.action" style="width: 130px">
              <el-option label="接收 receive" value="receive" />
              <el-option label="回补 restock" value="restock" />
              <el-option label="取消 cancel" value="cancel" />
            </el-select>
          </el-form-item>
          <el-form-item label="接收数量"><el-input v-model="returnActionForm.received_qty" style="width: 80px" /></el-form-item>
          <el-form-item label="质量处置"><el-input v-model="returnActionForm.quality_disposition" style="width: 120px" /></el-form-item>
          <el-form-item label="回补去向">
            <el-select v-model="returnActionForm.target_disposition" style="width: 210px">
              <el-option label="自动" value="" />
              <el-option label="回补库存" value="RESTOCKABLE" />
              <el-option label="报废" value="SCRAP" />
            </el-select>
          </el-form-item>
          <el-form-item label="原因"><el-input v-model="returnActionForm.reason" style="width: 120px" /></el-form-item>
          <el-form-item label="版本"><el-input v-model="returnActionForm.expected_version" style="width: 70px" /></el-form-item>
          <el-form-item>
            <el-button size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value || patientContext.loading" @click="runReturnAction">提交退药动作</el-button>
          </el-form-item>
        </el-form>
      </el-tab-pane>

      <el-tab-pane label="批次召回闭环" name="recall">
        <el-form :inline="true" size="small">
          <el-form-item label="药码"><el-input v-model="recallForm.drug_code" style="width: 100px" /></el-form-item>
          <el-form-item label="批号"><el-input v-model="recallForm.batch_no" style="width: 110px" /></el-form-item>
          <el-form-item label="库房 ID"><el-input v-model="recallForm.warehouse_id" style="width: 130px" /></el-form-item>
          <el-form-item label="批号 ID"><el-input v-model="recallForm.batch_id" style="width: 220px" /></el-form-item>
          <el-form-item label="召回级别"><el-input v-model="recallForm.recall_level" style="width: 100px" /></el-form-item>
          <el-form-item label="原因码"><el-input v-model="recallForm.reason_code" style="width: 130px" /></el-form-item>
          <el-form-item label="来源引用"><el-input v-model="recallForm.source_ref" style="width: 130px" /></el-form-item>
          <el-form-item>
            <el-button type="primary" size="small" :disabled="cmd.busy.value || patientContext.loading" @click="createRecall">创建召回</el-button>
            <el-button size="small" :loading="cmd.loading.value" :disabled="cmd.loading.value || patientContext.loading" @click="loadRecalls">刷新召回</el-button>
          </el-form-item>
        </el-form>
        <el-table :data="recallRows" size="small" border max-height="140">
          <el-table-column label="召回 ID" width="220"><template #default="{ row }">{{ text(row.recall_id || row.id) }}</template></el-table-column>
          <el-table-column label="药码" width="90"><template #default="{ row }">{{ text(row.drug_code) }}</template></el-table-column>
          <el-table-column label="批号" width="100"><template #default="{ row }">{{ text(row.batch_no) }}</template></el-table-column>
          <el-table-column label="库房" width="120"><template #default="{ row }">{{ text(row.warehouse_id) }}</template></el-table-column>
          <el-table-column label="批号 ID" width="220"><template #default="{ row }">{{ text(row.batch_id) }}</template></el-table-column>
          <el-table-column label="状态" width="110"><template #default="{ row }">{{ text(row.status) }}</template></el-table-column>
          <el-table-column label="版本" width="70"><template #default="{ row }">{{ text(row.version) }}</template></el-table-column>
          <el-table-column label="选中">
            <template #default="{ row }">
              <el-button size="small" @click="recallActionForm.recall_id = String(row.recall_id || row.id); recallActionForm.expected_version = String(row.version ?? '')">选中</el-button>
            </template>
          </el-table-column>
        </el-table>
        <el-form :inline="true" size="small" class="mt8">
          <el-form-item label="召回 ID"><el-input v-model="recallActionForm.recall_id" style="width: 220px" /></el-form-item>
          <el-form-item label="动作">
            <el-select v-model="recallActionForm.action" style="width: 135px">
              <el-option label="发布 issue" value="issue" />
              <el-option label="通知 notice" value="notice" />
              <el-option label="退药 return" value="return" />
              <el-option label="关闭 close" value="close" />
            </el-select>
          </el-form-item>
          <el-form-item label="通知对象类型"><el-input v-model="recallActionForm.recipient_type" style="width: 100px" /></el-form-item>
          <el-form-item label="通知对象"><el-input v-model="recallActionForm.recipient_ref" style="width: 150px" /></el-form-item>
          <el-form-item label="发药行"><el-input v-model="recallActionForm.dispense_line_id" style="width: 210px" /></el-form-item>
          <el-form-item label="数量"><el-input v-model="recallActionForm.qty" style="width: 70px" /></el-form-item>
          <el-form-item label="处置"><el-input v-model="recallActionForm.disposition" style="width: 100px" /></el-form-item>
          <el-form-item label="版本"><el-input v-model="recallActionForm.expected_version" style="width: 70px" /></el-form-item>
          <el-form-item>
            <el-button size="small" :loading="cmd.busy.value" :disabled="cmd.busy.value || patientContext.loading" @click="runRecallAction">提交召回动作</el-button>
          </el-form-item>
        </el-form>
      </el-tab-pane>
    </el-tabs>
  </div>
</template>
