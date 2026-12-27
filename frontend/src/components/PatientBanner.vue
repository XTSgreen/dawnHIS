<script setup lang="ts">
import { computed } from 'vue'
import { usePatientContextStore } from '@/stores/patientContext'
import { text } from '@/utils/format'

const patientContext = usePatientContextStore()

const patient = computed(() => patientContext.current?.patient ?? null)
const encounter = computed(() => patientContext.current?.encounter ?? null)
const alerts = computed(() => patientContext.current?.alerts ?? null)
const workflow = computed(() => patientContext.current?.workflow ?? null)
const allergies = computed(() => alerts.value?.allergies ?? [])
const skinTests = computed(() => alerts.value?.skin_tests ?? [])
const unackedCount = computed(() => alerts.value?.unacked_critical_count ?? 0)

function skinTagType(result?: string, status?: string): 'danger' | 'success' | 'warning' | 'info' {
  const value = String(result || status || '').toUpperCase()
  if (value === 'POSITIVE') return 'danger'
  if (value === 'NEGATIVE' || value === 'COMPLETED') return 'success'
  if (value === 'PENDING' || value === 'ORDERED') return 'warning'
  return 'info'
}
</script>

<template>
  <el-card shadow="never" class="mb8" :body-style="{ padding: '8px 12px' }">
    <div v-if="patientContext.loading" class="flex-between">
      <span class="muted">正在切换患者...</span>
      <el-tag size="small" type="warning">切换中</el-tag>
    </div>

    <div v-else-if="!patientContext.isLocked" class="flex-between">
      <span class="muted">
        {{ patientContext.error || '未锁定患者' }}
      </span>
      <el-tag size="small" :type="patientContext.error ? 'danger' : 'info'" effect="plain">
        {{ patientContext.error ? '加载失败' : '未锁定' }}
      </el-tag>
    </div>

    <template v-else>
      <div class="flex-row">
        <el-tag size="small" type="primary" effect="dark">已锁定患者</el-tag>
        <strong>{{ text(patient?.name) }}</strong>
        <span>{{ text(patient?.sex) }} · {{ text(patient?.age_display) }}</span>
        <el-tag size="small" effect="plain">MRN {{ text(patient?.mrn) }}</el-tag>
        <el-tag size="small" effect="plain">{{ text(encounter?.encounter_type) }} / {{ text(encounter?.status) }}</el-tag>
        <el-tag size="small" effect="plain">
          {{ text(encounter?.department_name || encounter?.department_code) }}
        </el-tag>
        <el-tag v-if="encounter?.bed_code" size="small" type="success" effect="plain">
          床位 {{ encounter.bed_code }}
        </el-tag>
      </div>

      <div
        v-if="!patientContext.minimalScope && patientContext.current"
        class="flex-row mt8"
      >
        <el-tag
          v-for="(allergy, index) in allergies"
          :key="String(allergy.allergy_id || allergy.id || index)"
          size="small"
          type="danger"
          effect="dark"
        >
          过敏 {{ text(allergy.display || allergy.code) }}
          <template v-if="allergy.severity"> · {{ allergy.severity }}</template>
        </el-tag>
        <el-tag v-if="allergies.length === 0" size="small" type="success" effect="plain">无已知过敏</el-tag>
        <el-tag
          v-for="(skin, index) in skinTests"
          :key="String(skin.skin_test_id || skin.drug_code || index)"
          size="small"
          :type="skinTagType(skin.result, skin.status)"
          effect="plain"
        >
          皮试 {{ text(skin.drug_code) }} {{ text(skin.result || skin.status) }}
          <template v-if="skin.expires_at || skin.valid_until">
            · 有效至 {{ text(skin.expires_at || skin.valid_until).slice(0, 10) }}
          </template>
        </el-tag>
        <el-tag v-if="unackedCount > 0" size="small" type="danger" effect="dark">
          未确认危急值 {{ unackedCount }}
        </el-tag>
        <el-tag v-else size="small" type="success" effect="plain">无未确认危急值</el-tag>
      </div>
      <div v-else-if="patientContext.minimalScope && patientContext.current" class="flex-row mt8">
        <el-tag size="small" type="info" effect="plain">最小信息</el-tag>
      </div>

      <div class="flex-row mt8">
        <el-tag size="small" effect="plain">待审医嘱 {{ workflow?.pending_review_orders ?? 0 }}</el-tag>
        <el-tag size="small" effect="plain">在效医嘱 {{ workflow?.active_orders ?? 0 }}</el-tag>
        <el-tag size="small" effect="plain">待缴账单 {{ workflow?.unpaid_charges ?? 0 }}</el-tag>
        <el-tag size="small" effect="plain">待发药 {{ workflow?.pending_dispenses ?? 0 }}</el-tag>
        <el-tag size="small" effect="plain">待执行计划 {{ workflow?.pending_schedules ?? 0 }}</el-tag>
        <el-tag size="small" effect="plain">待处理标本 {{ workflow?.pending_specimens ?? 0 }}</el-tag>
        <el-button
          size="small"
          :loading="patientContext.loading"
          :disabled="patientContext.loading"
          @click="patientContext.refreshCurrent()"
        >
          刷新上下文
        </el-button>
        <el-button size="small" type="warning" plain @click="patientContext.clearContext()">
          切换/清空患者
        </el-button>
        <el-tag v-if="patientContext.error" size="small" type="danger">{{ patientContext.error }}</el-tag>
      </div>
    </template>
  </el-card>
</template>
