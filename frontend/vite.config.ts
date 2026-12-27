import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import { fileURLToPath, URL } from 'node:url'

// Dawn HIS v3.0 前端构建配置（洁净脚手架）
// 开发环境代理 /api/v3 与 /fhir 到 Django API，生产由 Nginx 反向代理与 SPA fallback。
export default defineConfig({
  plugins: [vue()],
  resolve: {
    alias: {
      '@': fileURLToPath(new URL('./src', import.meta.url)),
    },
  },
  server: {
    host: '0.0.0.0',
    port: 5173,
    strictPort: false,
    proxy: {
      '/api': {
        target: 'http://localhost:8000',
        changeOrigin: true,
      },
      '/fhir': {
        target: 'http://localhost:8000',
        changeOrigin: true,
      },
      '/sim': {
        target: 'http://localhost:8090',
        changeOrigin: true,
        rewrite: (path) => path.replace(/^\/sim/, ''),
      },
    },
  },
  build: {
    outDir: 'dist',
    emptyOutDir: true,
    sourcemap: false,
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (!id.includes('node_modules')) return undefined
          if (id.includes('/@element-plus/icons-vue/')) return 'element-icons'
          if (id.includes('/element-plus/')) return 'element-ui'
          if (
            id.includes('/axios/') ||
            id.includes('/follow-redirects/') ||
            id.includes('/form-data/') ||
            id.includes('/proxy-from-env/')
          ) {
            return 'http-vendor'
          }
          if (
            id.includes('/@vue/') ||
            id.includes('/vue/') ||
            id.includes('/vue-router/') ||
            id.includes('/pinia/')
          ) {
            return 'vue-vendor'
          }
          return 'vendor'
        },
      },
    },
  },
})
