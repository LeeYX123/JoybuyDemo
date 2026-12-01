import { describe, expect, it } from 'vitest'

// 迭代文档07 批2 冒烟：只验证改动过的页面/组件能被 Vite 正常编译与求值
// （SFC 语法、import 路径、顶层 await 的 Nuxt 垫片），不做渲染断言。
describe('iteration 07 batch 2 modules compile', () => {
  it('loads every touched surface', async () => {
    const modules = await Promise.all([
      import('../pages/auth/forgot-password.vue'),
      import('../pages/account/apply-shop.vue'),
      import('../pages/account/messages.vue'),
      import('../pages/account/orders/index.vue'),
      import('../pages/account/orders/[id].vue'),
      import('../components/ui/PasswordField.vue'),
      import('../components/ui/SkeletonList.vue'),
      import('../components/account/ChangePasswordModal.vue'),
      import('../components/AuthForm.vue'),
      import('../components/mobile/MobileMessages.vue'),
      import('../composables/useAsyncState'),
      import('../composables/useLocale'),
      import('../composables/useBuyerAuth'),
      import('../utils/password'),
      import('../utils/shopPhone'),
      import('../utils/addressText'),
      import('../utils/formCopy'),
    ])
    expect(modules.every((mod) => mod && (mod.default || Object.keys(mod).length > 0))).toBe(true)
  })
})
