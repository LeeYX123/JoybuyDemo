// 批次 U（需求 17.5）：真站 Joybuy customer-service 分类页「Returns & Refunds」结构。
// 来源：2026-11-20 Playwright 实测真站 customer-service 的 Returns & Refunds 分类页
// （EN 完整 DOM/截图/样式 → var/customer_service_20261120/cs_returns_en.html、measurement.md）；
// ZH 文案来自同日真站存档 var/footer_help_20261120/cat_returns_zh.json。
// 结构与字号实测见 var/customer_service_20261120/measurement.md，渲染见
// components/CustomerServicePage.vue。
// 本页替换规则（需求 16.5 帮助中心口径）：联系行真站邮箱 → Joybuyfumi@gmail.com；
// 本页可见内容无真站域名网址、无区域类表述需要替换（16.5 第一条规则不适用）。
// 批次 S 的移动 help 文章聚合正文已整体移除（不再有 blocks 字段）。
import { translations as localizedContent } from './returns-and-refunds.i18n.js'
export const returnsAndRefundsPage = {
  slug: 'returns-and-refunds',
  title: { en: 'Returns and Refunds', zh: '退货和退款' },
  // 多语内容（ja/ko/de/fr/nl）
  localized: localizedContent,
  // 文档 04 C11/C12（2026-11-30 用户口径修正：这两条落到「退货与退款」页）：
  // 右侧【24/7 客服】整块移除，主栏独占整行。
  hideServiceAside: true,
  // 文档 05 C2-05（2026-12-01）：本页「类目查询（Browse by categories）」整块移除。
  // 04 C12 把该区块收到只剩【退货与退款】一项后，它变成"唯一选项=当前页自身"的原地
  // 打转链接（点 chip 只是重新渲染本页），属于该页多余模块；C2-05 要求只保留退货与
  // 退款相关内容并重排布局，故本页整块不渲染（支付和发票页仍照旧渲染）。
  // 数据侧同 04 C12 口径保留 categories 最小集，只是不再展示。
  hideBrowseCategories: true,
  customerService: {
    // 真站面包屑当前项 = 标题卡文案（EN Returns & Refunds / ZH 退货与退款）。
    category: { en: 'Returns & Refunds', zh: '退货与退款' },
    // slug = 真站文章详情 URL（/help/<slug>），详情页正文见 ./csArticles.js（批次 0am）。
    articles: [
      { en: 'Your Statutory Rights', zh: '法定撤销权', slug: 'statutory-rights' },
      { en: 'Our Return Policy', zh: '退货政策', slug: 'our-return-policy' },
      { en: 'Return Exceptions', zh: '不符合无理由退货的场景', slug: 'return-exceptions' },
      { en: 'Ineligible or Incorrect Returns', zh: '错误或不符合条件的退货', slug: 'wrong-return' },
      { en: 'Refund Timing and Amount', zh: '退款说明', slug: 'refunds-overview' },
      {
        en: 'How do I return an item for a refund?',
        zh: '如何申请退货退款？',
        slug: 'return-request',
      },
      {
        en: 'What is the return window for my order?',
        zh: '我的订单退货时限是多少？',
        slug: 'return-window',
      },
      { en: 'Can I change my return method?', zh: '我可以更改退货方式吗？', slug: 'return-method' },
      {
        en: 'How can I reschedule my return pickup?',
        zh: '如何重新预约退货取件时间？',
        slug: 'return-pickup-reschedule',
      },
      {
        en: 'Will I receive a full refund after return?',
        zh: '退货后我能收到全额退款吗？',
        slug: 'return-refund',
      },
      { en: 'Submit a Complaint', zh: '提交投诉', slug: 'submit-complaint' },
    ],
    // 文档 04 C12（2026-11-30 用户口径修正）：本页「类目查询」只保留【退货与退款】，
    // 其余条目（我的订单/配送/自提/安装回收/下单支付/促销/账户）全部移除。
    // 唯一保留项带 slug（指向本页），不留悬空锚点。
    categories: [{ en: 'Returns & Refunds', zh: '退货与退款', slug: 'returns-and-refunds' }],
  },
}
