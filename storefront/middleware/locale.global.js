// 迭代文档07 C-11：`?lang=fr` 这类显式语言参数落到 cookie（SSR 与客户端都生效）。
//
// 优先级链是「cookie（本机最近一次显式选择）> 账号 last_locale > 默认 en」（2026-12-02
// 修正，见 useLocale.resolveLocaleCode），?lang= 属于用户**显式选择**，落到 cookie
// 后立即生效；已登录时 setLocale 还会把选择写回账号字段（C-02 契约
// POST /api/v1/account/locale），下一次登录/换设备仍回到该语言。
//
// 安全边界：只接受已知语言代码（fr / fr-FR / FR 等由 normalizeLocaleCode 归一化），
// 未知值一律忽略——不写 cookie、不报错、不回落成别的语言。
import { normalizeLocaleCode, useLocale } from '../composables/useLocale'

export default defineNuxtRouteMiddleware((to) => {
  const raw = Array.isArray(to.query.lang) ? to.query.lang[0] : to.query.lang
  const code = normalizeLocaleCode(raw)
  if (!code) return

  const { localeCode, setLocale } = useLocale()
  if (code === localeCode.value) return
  setLocale(code)
})
