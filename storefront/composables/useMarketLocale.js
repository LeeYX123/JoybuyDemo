import { computed } from 'vue'
import { useCookie } from '#imports'

import { useLocale } from './useLocale'

export const MARKET_OPTIONS = [
  {
    code: 'BE',
    name: 'Belgium',
    defaultLocale: 'nl-BE',
    locales: [
      { code: 'nl-BE', name: 'Nederlands' },
      { code: 'fr-BE', name: 'Français' },
      { code: 'de-BE', name: 'Deutsch' },
    ],
  },
  {
    code: 'DE',
    name: 'Germany',
    defaultLocale: 'de-DE',
    locales: [{ code: 'de-DE', name: 'Deutsch' }],
  },
  {
    code: 'FR',
    name: 'France',
    defaultLocale: 'fr-FR',
    locales: [{ code: 'fr-FR', name: 'Français' }],
  },
  {
    code: 'NL',
    name: 'Netherlands',
    defaultLocale: 'nl-NL',
    locales: [{ code: 'nl-NL', name: 'Nederlands' }],
  },
  {
    code: 'LU',
    name: 'Luxembourg',
    defaultLocale: 'lb-LU',
    locales: [
      { code: 'lb-LU', name: 'Lëtzebuergesch' },
      { code: 'fr-LU', name: 'Français' },
      { code: 'de-LU', name: 'Deutsch' },
    ],
  },
  {
    code: 'GB',
    name: 'United Kingdom',
    defaultLocale: 'en-GB',
    // 需求 13.5-4：语言下拉按真站清单补齐德/法/荷（真站 countryLang 键集
    // zh_CN/fr_FR/de_DE/nl_NL + en；词典批次 N 补齐，缺词由 useLocale 回退英语）。
    locales: [
      { code: 'en-GB', name: 'English' },
      { code: 'zh-CN', name: '中文（简体）' },
      { code: 'de-DE', name: 'Deutsch' },
      { code: 'fr-FR', name: 'Français' },
      { code: 'nl-NL', name: 'Nederlands' },
      // 2026-11-28：按用户要求补齐日语/韩语（真站同序，置 nl 之后）。
      { code: 'ja-JP', name: '日本語' },
      { code: 'ko-KR', name: '한국어' },
    ],
  },
]

// 迭代文档05 C2-09：语言选择器只展示中文、英文两项，其余语言**隐藏但不删除**
// （MARKET_OPTIONS 与 locales/messages.js 的资源全部保留）。翻译补齐后只需把
// code 加回本数组即可放开，不用改任何组件。
export const VISIBLE_LOCALE_CODES = ['en-GB', 'zh-CN']

export function useMarketLocale() {
  const marketCookie = useCookie('joybuy-market', {
    default: () => 'GB',
    maxAge: 60 * 60 * 24 * 365,
    sameSite: 'lax',
  })
  const { localeCode, setLocale } = useLocale()

  const market = computed(() =>
    MARKET_OPTIONS.some((item) => item.code === marketCookie.value) ? marketCookie.value : 'GB',
  )
  const marketOption = computed(
    () => MARKET_OPTIONS.find((item) => item.code === market.value) || MARKET_OPTIONS.at(-1),
  )
  // C2-09：下拉数据源唯一出口——头部、登录页、手机账号页、手机语言页都读它，
  // 因此白名单外语言不会出现在任何入口。市场默认语言不在白名单时（如 DE 市场
  // 只有 de-DE），退回「该市场默认语言」一项，保证下拉永不为空、不报错。
  const availableLocales = computed(() => {
    const all = marketOption.value.locales
    const visible = all.filter((item) => VISIBLE_LOCALE_CODES.includes(item.code))
    if (visible.length) return visible
    const fallback = all.find((item) => item.code === marketOption.value.defaultLocale)
    return fallback ? [fallback] : all.slice(0, 1)
  })

  function setMarket(value) {
    const selected = MARKET_OPTIONS.find((item) => item.code === value)
    if (!selected) return
    marketCookie.value = selected.code
    if (!selected.locales.some((item) => item.code === localeCode.value)) {
      setLocale(selected.defaultLocale)
    }
  }

  /**
   * 语言下拉（顶栏 `#locale-select`、活动页头部 `header-locale`、手机语言页）统一入口。
   *
   * 购物端口径：**切换语言 = 整体切换（整页刷新）**——全站商品/店铺/活动数据由
   * `useFetch` 取，只有少数把 locale 放进 key，靠响应式切不干净（PDP 标题/规格/
   * 详情仍是旧语言）。因此默认 `{ reload: true }`；登录页下拉传
   * `{ reload: false }`（那里没有商品数据，刷新只会丢掉用户已填的账号密码）。
   */
  function setMarketLocale(value, options = {}) {
    if (!availableLocales.value.some((item) => item.code === value)) return
    setLocale(value, { reload: true, ...options })
  }

  // 选择器显示值：cookie 里残留隐藏语言（如 ja-JP）时，回落到可见项（英文优先），
  // 保证下拉永远有选中态、不报错（C2-09「URL 带其他语言参数不报错」）。
  const selectorLocaleCode = computed(() => {
    const list = availableLocales.value
    if (list.some((item) => item.code === localeCode.value)) return localeCode.value
    const fallback = list.find((item) => item.code === 'en-GB') || list[0]
    return fallback ? fallback.code : 'en-GB'
  })

  const apiQuery = computed(() => ({ market: market.value, locale: localeCode.value }))
  return {
    market,
    marketOption,
    localeCode,
    selectorLocaleCode,
    availableLocales,
    apiQuery,
    setMarket,
    setMarketLocale,
  }
}
