// 批次 U（需求 17.5）：真站 Joybuy customer-service 分类页「Checkout & Payments」结构。
// 来源：2026-11-20 Playwright 实测真站 customer-service 的 Checkout & Payments 分类页
// （EN 完整 DOM/截图/样式 → var/customer_service_20261120/cs_pay_en.html、measurement.md）；
// ZH 文案来自同日真站存档 var/footer_help_20261120/cat_pay_zh.json。
// 结构与字号实测见 var/customer_service_20261120/measurement.md，渲染见
// components/CustomerServicePage.vue。
// 本页替换规则（需求 16.5 帮助中心口径）：联系行真站邮箱 → Joybuyfumi@gmail.com；
// 本页可见内容无真站域名网址、无区域类表述需要替换（16.5 第一条规则不适用）。
// 批次 S 的移动 help 文章聚合正文已整体移除（不再有 blocks 字段）。
import { translations as localizedContent } from './payment-and-invoice.i18n.js'
export const paymentAndInvoicePage = {
  slug: 'payment-and-invoice',
  title: { en: 'Payment and Invoice', zh: '支付和发票' },
  // 多语内容（ja/ko/de/fr/nl）
  localized: localizedContent,
  // 文档 04 C11：本页右侧【24/7 客服】整块（标题 + 搜索 + 在线咨询）移除，
  // 主栏独占整行。用数据开关控制而不是在组件里写死 slug，退货页不受影响。
  hideServiceAside: true,
  customerService: {
    // 真站面包屑当前项 = 标题卡文案（EN Checkout & Payments / ZH 下单支付）。
    category: { en: 'Checkout & Payments', zh: '下单支付' },
    // slug = 真站文章详情 URL（/help/<slug>），详情页正文见 ./csArticles.js（批次 0am）。
    articles: [
      { en: 'Payment Methods', zh: '支付方式', slug: 'payment-methods' },
      {
        en: 'How do I add or update my payment method?',
        zh: '如何添加或更新我的付款方式？',
        slug: 'update-payment',
      },
      {
        en: 'Where can I find and download my invoice?',
        zh: '我可以在哪里找到并下载我的发票？',
        slug: 'download-invoice',
      },
      {
        en: 'How do I apply a coupon or promo code?',
        zh: '如何使用优惠券或促销代码？',
        slug: 'apply-coupon',
      },
      {
        en: 'Why was my payment declined?',
        zh: '我的付款为什么被拒绝了？',
        slug: 'payment-declined',
      },
    ],
    // 文档 04 C12：「类目查询」下方只保留【退货与退款】（其余条目全部移除）；
    // 唯一保留项保留 slug，点击正常跳转 /pages/returns-and-refunds。
    categories: [{ en: 'Returns & Refunds', zh: '退货与退款', slug: 'returns-and-refunds' }],
  },
}
