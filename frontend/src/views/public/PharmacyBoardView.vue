<script setup lang="ts">
import { usePublicBoard } from '@/composables/usePublicBoard'

const board = usePublicBoard('pharmacy')
</script>

<template>
  <div style="padding: 12px 16px;">
    <div class="flex-between mb8">
      <h1 class="page-title" style="font-size: 18px; margin: 0;">dawnHIS 取药大屏</h1>
      <el-space>
        <el-tag size="small" :type="board.connection.value === 'OPEN' ? 'success' : 'info'" effect="plain">
          {{ board.connectionLabel.value }}
        </el-tag>
        <span class="muted">业务日期 {{ board.board.value?.date || '-' }} · 取药条目 {{ board.rows.value.length }} 条</span>
      </el-space>
    </div>
    <el-alert
      v-if="board.error.value"
      :title="board.error.value"
      type="error"
      :closable="false"
      show-icon
      class="mb8"
    />
    <el-alert
      v-if="board.offline.value"
      title="离线待机中"
      type="warning"
      :closable="false"
      class="mb8"
    />
    <el-table :data="board.rows.value" size="small" border :empty-text="board.offline.value ? '离线待机' : '暂无取药叫号'">
      <el-table-column prop="display_seq" label="序号" width="80" />
      <el-table-column prop="no" label="取药号" width="140" />
      <el-table-column prop="department_code" label="药房代码" width="130" />
      <el-table-column prop="room_or_window" label="取药窗口" min-width="160" />
      <el-table-column prop="status" label="状态" width="120" />
      <el-table-column prop="called_at" label="呼叫时间" min-width="190" />
    </el-table>
  </div>
</template>
