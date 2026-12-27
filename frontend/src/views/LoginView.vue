<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { authApi, type DemoAccount } from '@/api/auth'
import { errorMessage } from '@/utils/format'
import { ROLE_LABELS, isRoleCode } from '@/router/access'
import { useSessionStore } from '@/stores/session'
import { resolvePostLoginTarget } from '@/router'

const router = useRouter()
const route = useRoute()
const session = useSessionStore()

const username = ref('')
const password = ref('')
const submitting = ref(false)
const error = ref('')
const demoMode = ref(false)
const accounts = ref<DemoAccount[]>([])

onMounted(async () => {
  try {
    const result = await authApi.demoAccounts()
    if (result.demo_mode && Array.isArray(result.accounts)) {
      accounts.value = result.accounts
      demoMode.value = result.accounts.length > 0
    }
  } catch {
    demoMode.value = false
  }
})

function roleName(role: string): string {
  return isRoleCode(role) ? ROLE_LABELS[role] : role
}

function fillDemo(account: DemoAccount): void {
  username.value = account.username
  password.value = account.demo_password
  error.value = ''
}

async function submit(): Promise<void> {
  if (submitting.value) return
  error.value = ''
  if (!username.value.trim() || !password.value) {
    error.value = '请输入账号与口令'
    return
  }
  const passwordInput = password.value
  password.value = ''
  submitting.value = true
  try {
    await session.login(username.value, passwordInput)
    if (!session.role) throw new Error('登录响应缺少岗位角色')
    const target = resolvePostLoginTarget(
      route.query.returnUrl,
      session.role,
      session.allowedRoutes,
      session.homeRoute,
    )
    await router.replace(target)
  } catch (err) {
    error.value = errorMessage(err)
  } finally {
    submitting.value = false
  }
}

function goPublic(path: string): void {
  void router.push(path)
}
</script>

<template>
  <div style="max-width: 520px; margin: 40px auto; padding: 0 12px;">
    <h1 class="page-title" style="font-size: 18px;">dawnHIS 登录</h1>

    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon class="mb8" />

    <el-form label-width="64px" size="small" @submit.prevent="submit">
      <el-form-item label="账号">
        <el-input v-model="username" autocomplete="username" placeholder="请输入账号" @keyup.enter="submit" />
      </el-form-item>
      <el-form-item label="口令">
        <el-input
          v-model="password"
          type="password"
          show-password
          autocomplete="current-password"
          placeholder="请输入口令"
          @keyup.enter="submit"
        />
      </el-form-item>
      <el-form-item>
        <el-button type="primary" size="small" :loading="submitting" :disabled="submitting" @click="submit">
          登录
        </el-button>
      </el-form-item>
    </el-form>

    <template v-if="demoMode">
      <el-divider content-position="left">演示账号</el-divider>
      <el-space wrap>
        <el-button
          v-for="account in accounts"
          :key="account.username"
          size="small"
          :disabled="submitting"
          @click="fillDemo(account)"
        >
          {{ roleName(account.role) }} · {{ account.username }}
        </el-button>
      </el-space>
    </template>

    <el-divider content-position="left">自助终端</el-divider>
    <el-space wrap>
      <el-button size="small" @click="goPublic('/kiosk/register')">自助挂号机</el-button>
      <el-button size="small" @click="goPublic('/screens/queue')">候诊大屏</el-button>
      <el-button size="small" @click="goPublic('/screens/pharmacy')">取药大屏</el-button>
    </el-space>
  </div>
</template>
