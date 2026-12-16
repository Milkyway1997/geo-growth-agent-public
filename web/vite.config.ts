import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// 后端端口可用环境变量 GEO_API_PORT 修改（默认 8029；本机 8029 被占用时用）
const port = process.env.GEO_API_PORT || '8029'
export default defineConfig({
  plugins: [react()],
  server: { host: "127.0.0.1", port: 5299, strictPort: true, proxy: { '/api': `http://127.0.0.1:${port}` } },
})
