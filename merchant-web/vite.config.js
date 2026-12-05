import { cpSync, mkdirSync } from 'node:fs'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

import vue from '@vitejs/plugin-vue'
import { defineConfig } from 'vite'

const here = dirname(fileURLToPath(import.meta.url))

// api.js 在运行时按 /src/folio/*.js 注入 classic 引擎脚本（base-1..3 + 桌面/手机壳），
// 这些路径是字符串不是 import，rollup 不会打包它们；构建后必须原样拷进 dist，
// 否则 dist 里的 index.html / mobile.html 会在注入引擎时 404（dev 下由 vite 静态服务）。
function copyFolioEngineScripts() {
  // 目标目录跟随实际 build.outDir（`vite build --outDir ../var/x` 也能拿到引擎脚本，
  // 否则只有默认 dist 才是完整的，验证/预览时会缺文件）。
  let outDirPath = resolve(here, 'dist')
  return {
    apply: 'build',
    configResolved(config) {
      outDirPath = resolve(config.root || here, config.build.outDir)
    },
    closeBundle() {
      const outDir = join(outDirPath, 'src/folio')
      mkdirSync(outDir, { recursive: true })
      for (const name of [
        'base-1.js',
        'base-2.js',
        'base-3.js',
        'base-4.js',
        // 迭代 07（S-08）：joybuy-ui.js 也是运行时注入的经典脚本（全屏图片查看器 /
        // 统一弹窗 / 空态），漏拷会让产线的聊天图片点开直接报
        // 「脚本加载失败: /src/folio/joybuy-ui.js」。
        'joybuy-ui.js',
        // 迭代 07（S-09）：chat-ws.js 由 boot-desktop.js 以 classic script 注入，
        // 漏拷会让产线 WS 连接脚本 404 → 静默退回 45s 轮询（实时能力消失）。
        'chat-ws.js',
        'merchant-desktop.js',
        'merchant-mobile.js',
      ]) {
        cpSync(join(here, 'src/folio', name), join(outDir, name))
      }
    },
  }
}

export default defineConfig({
  plugins: [vue(), copyFolioEngineScripts()],
  // 运行时注入的 /src/folio/*.js 不带 hash，用构建戳做 cache-bust（见 api.js folioScript）。
  define: { __FOLIO_BUILD__: JSON.stringify(Date.now().toString(36)) },
  resolve: {
    alias: {
      '@': fileURLToPath(new URL('./src', import.meta.url)),
    },
  },
  build: {
    rollupOptions: {
      // 多页入口：index.html = folio 静态稿桌面版（boot-desktop.js）；mobile.html = folio 静态稿手机版。
      input: {
        main: 'index.html',
        mobile: 'mobile.html',
      },
    },
  },
  server: {
    host: '127.0.0.1',
    port: 5174,
    proxy: {
      '/api': {
        target: 'http://127.0.0.1:8000',
        changeOrigin: true,
      },
      // 上传后的图片由后端 /media/ 前缀提供（生产由 Nginx 直接服务），
      // 开发环境必须代理过去，否则 <img src="/media/..."> 会 404。
      '/media': {
        target: 'http://127.0.0.1:8000',
        changeOrigin: true,
      },
    },
  },
  preview: {
    host: '127.0.0.1',
    port: 5174,
  },
})
