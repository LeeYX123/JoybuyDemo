import { createRouter, createWebHistory } from 'vue-router'

import { useStaffAuth } from '@/composables/useStaffAuth'

import BuyersView from '@/views/BuyersView.vue'
import CatalogView from '@/views/CatalogView.vue'
import CmsView from '@/views/CmsView.vue'
import CrawlersView from '@/views/CrawlersView.vue'
import LoginView from '@/views/LoginView.vue'
import NotFoundView from '@/views/NotFoundView.vue'
import ReviewsView from '@/views/ReviewsView.vue'

// 默认落地页：进入第一个有权限的模块（A01「登录后进入第一个有权限模块」）。
const LANDING_CANDIDATES = [
  { path: '/merchants', module: 'merchants' },
  // A-06：只授「用户端管理」的账号必须能落到 /buyers（按菜单顺序排在商家管理之后）。
  { path: '/buyers', module: 'buyers' },
  { path: '/products', module: 'catalog.pool' },
  { path: '/listings', module: 'catalog.listings' },
  { path: '/orders', module: 'orders' },
  { path: '/auto-orders', module: 'orders' },
  { path: '/finance', module: 'finance' },
  { path: '/deposits', module: 'deposits' },
  { path: '/aftersales', module: 'aftersales' },
  { path: '/activities', module: 'activities' },
  { path: '/notifications', module: 'notifications' },
  { path: '/growth', module: 'merchants.growth' },
  { path: '/staff', module: 'staff.roles' },
  { path: '/audit-logs', module: 'audit.logs' },
  { path: '/crawlers', module: 'crawler.jobs' },
]

const router = createRouter({
  // 必须显式传 BASE_URL：createWebHistory() 不会自动跟随 vite --base。
  // 生产以 --base=/admin/ 构建时若漏传，路由会生成裸 /login 等路径，
  // 整页刷新/守卫重定向会落到 nginx 的 Nuxt 店面（404）。
  history: createWebHistory(import.meta.env.BASE_URL),
  routes: [
    {
      path: '/login',
      name: 'login',
      component: LoginView,
      meta: { title: '登录', public: true },
    },
    {
      path: '/',
      component: () => import('@/layouts/AdminLayout.vue'),
      children: [
        {
          path: '',
          name: 'home',
          redirect: () => {
            const { canView } = useStaffAuth()
            const target = LANDING_CANDIDATES.find((item) => canView(item.module))
            return target ? target.path : '/no-access'
          },
        },
        {
          path: 'no-access',
          name: 'no-access',
          component: NotFoundView,
          meta: { title: '暂无可用模块' },
        },
        {
          path: 'merchants',
          name: 'merchants',
          component: () => import('@/views/MerchantsView.vue'),
          meta: { title: '商家管理', module: 'merchants' },
        },
        {
          path: 'products',
          name: 'products',
          component: () => import('@/views/ProductPoolView.vue'),
          meta: { title: '商品池管理', module: 'catalog.pool' },
        },
        {
          path: 'listings',
          name: 'listings',
          component: () => import('@/views/MerchantListingsView.vue'),
          meta: { title: '商家商品管理', module: 'catalog.listings' },
        },
        {
          path: 'orders',
          name: 'orders',
          component: () => import('@/views/MerchantOrdersView.vue'),
          meta: { title: '订单管理', module: 'orders' },
        },
        {
          path: 'auto-orders',
          name: 'auto-orders',
          component: () => import('@/views/AutoOrdersView.vue'),
          meta: { title: '一键下单', module: 'orders' },
        },
        {
          path: 'finance',
          name: 'finance',
          component: () => import('@/views/FinanceView.vue'),
          meta: { title: '资金审核', module: 'finance' },
        },
        {
          path: 'deposits',
          name: 'deposits',
          component: () => import('@/views/DepositsView.vue'),
          meta: { title: '保证金管理', module: 'deposits' },
        },
        {
          path: 'aftersales',
          name: 'aftersales',
          component: () => import('@/views/AfterSalesView.vue'),
          meta: { title: '售后处理', module: 'aftersales' },
        },
        {
          path: 'activities',
          name: 'activities',
          component: () => import('@/views/ActivitiesView.vue'),
          meta: { title: '平台活动与推荐返佣', module: 'activities' },
        },
        {
          path: 'activity-products',
          name: 'activity-products',
          component: () => import('@/views/ActivityProductsView.vue'),
          meta: { title: '活动商品管理', module: 'catalog.pool' },
        },
        {
          path: 'campaign-cards',
          name: 'campaign-cards',
          component: () => import('@/views/CampaignCardsView.vue'),
          meta: { title: '活动卡片', module: 'cms.campaign' },
        },
        {
          // 2026-11-25：真站活动页 / 店铺页的本地复刻配置（首页推荐卡落地页）。
          path: 'activity-pages',
          name: 'activity-pages',
          component: () => import('@/views/ActivityPagesView.vue'),
          meta: { title: '活动页 / 店铺页', module: 'cms.campaign' },
        },
        {
          // A-09（2026-12-02）：【首页轮播图】模块下线。侧栏入口已移除，旧书签/直链
          // 也不可达：beforeEnter 跳到首个有权限模块（与 support 同一做法）。
          // BannersView.vue 与 Banner 数据保留，恢复时把 component 指回组件并删掉
          // 该 beforeEnter 即可。
          path: 'banners',
          name: 'banners',
          beforeEnter: async () => {
            const { loaded, loadSession, canView } = useStaffAuth()
            if (!loaded.value) await loadSession()
            const target = LANDING_CANDIDATES.find((item) => canView(item.module))
            return target ? target.path : '/no-access'
          },
        },
        {
          path: 'notifications',
          name: 'notifications',
          component: () => import('@/views/NotificationsView.vue'),
          meta: { title: '平台通知推送', module: 'notifications' },
        },
        {
          // 2026-11-28 用户要求：平台管理端暂不开放【客服中心】。
          // 侧边导航已隐藏，旧书签/直链也不可达：beforeEnter 先确保会话已载入，
          // 再跳到第一个有权限的模块（与登录落地一致）。SupportView.vue 代码
          // 保留，恢复时把 component 指回组件并删掉该 beforeEnter 即可。
          path: 'support',
          name: 'support',
          beforeEnter: async () => {
            const { loaded, loadSession, canView } = useStaffAuth()
            if (!loaded.value) await loadSession()
            const target = LANDING_CANDIDATES.find((item) => canView(item.module))
            return target ? target.path : '/no-access'
          },
        },
        {
          path: 'growth',
          name: 'growth',
          component: () => import('@/views/GrowthView.vue'),
          meta: { title: '商家关注与曝光', module: 'merchants.growth' },
        },
        {
          path: 'staff',
          name: 'staff',
          component: () => import('@/views/StaffAccountsView.vue'),
          meta: { title: '账号与权限', module: 'staff.roles' },
        },
        {
          path: 'audit-logs',
          name: 'audit-logs',
          component: () => import('@/views/AuditLogsView.vue'),
          meta: { title: '操作日志', module: 'audit.logs' },
        },
        {
          path: 'catalog',
          name: 'catalog',
          component: CatalogView,
          meta: { title: '商品目录', module: 'catalog.products' },
        },
        {
          path: 'reviews',
          name: 'reviews',
          component: ReviewsView,
          meta: { title: '评价管理', module: 'catalog.products' },
        },
        {
          path: 'crawlers',
          name: 'crawlers',
          component: CrawlersView,
          meta: { title: '爬虫任务', module: 'crawler.jobs' },
        },
        {
          path: 'cms',
          name: 'cms',
          component: CmsView,
          meta: { title: '内容管理', module: 'catalog.products' },
        },
        {
          path: 'buyers',
          name: 'buyers',
          component: BuyersView,
          // A-06：模块码与权限码/菜单统一为 buyers（原为 staff.roles 导致
          // 「只给用户端管理」的账号被守卫拒绝、回落到商家管理）。
          meta: { title: '用户端管理', module: 'buyers' },
        },
      ],
    },
    {
      path: '/:pathMatch(.*)*',
      name: 'not-found',
      component: NotFoundView,
      meta: { title: '页面不存在' },
    },
  ],
  scrollBehavior: () => ({ top: 0 }),
})

router.beforeEach(async (to) => {
  const { isAuthenticated, loaded, loadSession, canView, blockedReason } = useStaffAuth()
  if (to.meta.public) return true
  if (!loaded.value) await loadSession()
  if (!isAuthenticated.value) {
    const query = { next: to.fullPath }
    // 2026-11-29：商家端会话（零平台权限）不再落到「暂无可用模块」，
    // 带原因跳登录页，由 LoginView 提示换用平台账号。
    if (blockedReason.value) query.reason = blockedReason.value
    return { name: 'login', query }
  }
  // RBAC parity with the API: the menu hides unauthorized sections and the
  // guard blocks direct URL access (the API still 403s as the backstop).
  if (to.meta.module && !canView(to.meta.module)) {
    return { name: 'home' }
  }
  return true
})

router.afterEach((to) => {
  document.title = `${to.meta.title || '管理平台'} · Joybuy`
})

export default router
