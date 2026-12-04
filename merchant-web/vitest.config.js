import { fileURLToPath, URL } from 'node:url'

import { defineConfig } from 'vitest/config'

// 商家端目前只有 folio 经典脚本，唯一可单测的纯函数模块是 src/folio/datetime.js
// （docs/datetime-format.md 的 canonical 实现）。这里只给它建一个 node 环境测试入口，
// 不引入 vue/happy-dom（商家端没有 Vue 组件单测）。
export default defineConfig({
  root: fileURLToPath(new URL('.', import.meta.url)),
  test: {
    environment: 'node',
    include: ['tests/**/*.test.js'],
  },
})
