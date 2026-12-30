import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

// 自定义端口与 start.ps1 / 后端保持一致：
// NF_FRONTEND_PORT 前端端口，NF_API_PORT 后端端口（代理目标）
// 无 @types/node 依赖：经 globalThis 读取环境变量
const env = (globalThis as any).process?.env ?? {}
const frontendPort = Number(env.NF_FRONTEND_PORT || 5173)
const apiPort = Number(env.NF_API_PORT || 8010)

export default defineConfig({
  base: '/',
  plugins: [vue()],
  build: {
    outDir: 'dist',
    chunkSizeWarningLimit: 4096,
  },
  server: {
    port: frontendPort,
    host: '127.0.0.1',
    proxy: {
      '/api': {
        target: `http://127.0.0.1:${apiPort}`,
        changeOrigin: true,
      },
    },
  },
  preview: {
    port: frontendPort,
    host: '127.0.0.1',
    proxy: {
      '/api': {
        target: `http://127.0.0.1:${apiPort}`,
        changeOrigin: true,
      },
    },
  },
})
