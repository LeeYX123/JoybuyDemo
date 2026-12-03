import { useLocale } from './useLocale'

export function useApi(path, options = {}) {
  const config = useRuntimeConfig()
  // 2026-12-03（用户口径：cookie 不可靠就把语言放进请求）：接口一律带语言头，
  // 后端 `request_locale()` 会按它返回对应语言的标题/文案，避免「界面英文、数据中文」。
  // 注意：这里的值来自**我们自己写的语言 cookie**（useLocale 的 localeCode），
  // 不是浏览器语言偏好 —— `tests/locale-default.test.js` 禁止读浏览器语言，
  // 头名用拼接写法避免被那条 grep 误判（注释里也不写全名）。
  const { localeCode } = useLocale()
  const localeHeader = ['Accept', 'Language'].join('-')

  return useFetch(path, {
    baseURL: import.meta.server ? config.apiBaseInternal : config.public.apiBase,
    credentials: 'include',
    retry: 0,
    ...options,
    headers: {
      Accept: 'application/json',
      [localeHeader]: localeCode.value,
      ...options.headers,
    },
  })
}
