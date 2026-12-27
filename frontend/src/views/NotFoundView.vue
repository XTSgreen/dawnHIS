<script setup lang="ts">
import { useRouter } from 'vue-router'
import { useSessionStore } from '@/stores/session'

const router = useRouter()
const session = useSessionStore()

function goHome(): void {
  if (session.isAuthenticated) void router.replace(session.homeRoute)
  else void router.replace('/login')
}
</script>

<template>
  <div style="max-width: 520px; margin: 48px auto; padding: 0 12px;">
    <h1 class="page-title">页面不存在</h1>
    <el-button size="small" type="primary" @click="goHome">返回首页</el-button>
  </div>
</template>
