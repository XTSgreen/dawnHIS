<script setup lang="ts">
import { useRoute, useRouter } from 'vue-router'
import { useSessionStore } from '@/stores/session'

const route = useRoute()
const router = useRouter()
const session = useSessionStore()

function goHome(): void {
  if (session.isAuthenticated) void router.replace(session.homeRoute)
  else void router.replace('/login')
}

async function relogin(): Promise<void> {
  await session.logout()
  await router.replace('/login')
}
</script>

<template>
  <div style="max-width: 520px; margin: 48px auto; padding: 0 12px;">
    <h1 class="page-title">403 无权限</h1>
    <el-descriptions :column="1" border size="small">
      <el-descriptions-item label="当前账号">{{ session.user?.username || '-' }}</el-descriptions-item>
      <el-descriptions-item label="当前角色">{{ session.roleLabel || '-' }}</el-descriptions-item>
      <el-descriptions-item label="请求路径">{{ route.fullPath }}</el-descriptions-item>
    </el-descriptions>
    <el-space class="mt8">
      <el-button size="small" type="primary" @click="goHome">返回我的工作台</el-button>
      <el-button size="small" @click="relogin">退出并重新登录</el-button>
    </el-space>
  </div>
</template>
