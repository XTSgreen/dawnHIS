<script setup lang="ts">
import { onBeforeUnmount, ref, watch } from 'vue'
import { ApiError } from '@/api/http'
import { ordersApi } from '@/api/clinical'
import { errorMessage } from '@/utils/format'

const props = defineProps<{
  modelValue: boolean
  skinTestId: string
  result: string
  expectedVersion?: number | null
  currentUsername?: string
  contextLoading?: boolean
  title?: string
}>()

const emit = defineEmits<{
  (event: 'update:modelValue', value: boolean): void
  (event: 'success', payload: Record<string, unknown>): void
  (event: 'unauthorized', message: string): void
}>()

const secondSigner = ref('')
const secondPassword = ref('')
const busy = ref(false)
const error = ref('')

function clearSecrets(): void {
  secondSigner.value = ''
  secondPassword.value = ''
}

watch(
  () => props.modelValue,
  (visible) => {
    clearSecrets()
    error.value = ''
    busy.value = false
    if (visible) error.value = ''
  },
)

onBeforeUnmount(clearSecrets)

function close(): void {
  clearSecrets()
  error.value = ''
  emit('update:modelValue', false)
}

function onVisibleChange(visible: boolean): void {
  if (!visible) close()
}

async function submit(): Promise<void> {
  if (busy.value || props.contextLoading) return
  error.value = ''
  const signer = secondSigner.value.trim()
  const password = secondPassword.value
  const normalizedResult = props.result.trim().toUpperCase()
  if (!props.skinTestId.trim()) {
    error.value = '缺少皮试记录 ID'
    return
  }
  if (!signer || !password) {
    error.value = '请输入第二签署人账号与独立认证口令'
    return
  }
  if (props.currentUsername && signer !== props.currentUsername) {
    error.value = '请使用当前登录账号本人完成认证'
    return
  }
  if (normalizedResult !== 'NEGATIVE' && normalizedResult !== 'POSITIVE') {
    error.value = '皮试结构化结果必须为 NEGATIVE 或 POSITIVE'
    return
  }
  clearSecrets()
  busy.value = true
  try {
    const version = props.expectedVersion ?? null
    const payload: Record<string, unknown> = { result: normalizedResult, password }
    if (version !== null) payload.expected_version = version
    const response = await ordersApi.dualSignSkinTest(
      props.skinTestId.trim(),
      payload,
      version !== null ? { ifMatch: version } : undefined,
    )
    emit('success', response)
    emit('update:modelValue', false)
  } catch (err) {
    error.value = errorMessage(err)
    if (err instanceof ApiError && (err.status === 401 || err.status === 403)) {
      emit('unauthorized', error.value)
    }
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <el-dialog
    :model-value="modelValue"
    :title="title || '皮试双签'"
    width="480px"
    :close-on-click-modal="false"
    :close-on-press-escape="false"
    append-to-body
    @update:model-value="onVisibleChange"
  >
    <el-descriptions :column="1" border size="small" class="mb8">
      <el-descriptions-item label="皮试记录 ID">{{ skinTestId || '-' }}</el-descriptions-item>
      <el-descriptions-item label="结构化结果">{{ result || '-' }}</el-descriptions-item>
      <el-descriptions-item label="期望版本">{{ expectedVersion ?? '未指定' }}</el-descriptions-item>
    </el-descriptions>
    <el-alert v-if="error" :title="error" type="error" :closable="false" class="mb8" />
    <el-form label-width="100px" size="small" @submit.prevent="submit">
      <el-form-item label="第二签署人">
        <el-input v-model="secondSigner" autocomplete="off" placeholder="当前登录账号本人" />
      </el-form-item>
      <el-form-item label="独立认证口令">
        <el-input v-model="secondPassword" type="password" show-password autocomplete="off" placeholder="口令" />
      </el-form-item>
      <el-form-item>
        <el-button type="primary" size="small" :loading="busy" :disabled="busy || contextLoading" @click="submit">完成双签</el-button>
        <el-button size="small" :disabled="busy" @click="close">取消</el-button>
      </el-form-item>
    </el-form>
  </el-dialog>
</template>
