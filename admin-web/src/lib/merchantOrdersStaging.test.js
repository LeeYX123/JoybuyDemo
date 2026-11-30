// 订单详情「暂存 + 统一提交 + 未保存拦截」的组件级自测（需求 05 A2-12 / A2-15 / A2-16）。
// 纯规则由 src/lib/nodeTimes.test.js 覆盖；这里只验交互链路：
//   1) 暂存即拦倒挂时间，非法值不写入（不出现「未保存」标记）；
//   2) 合法改动打「未保存」标记；
//   3) 有暂存时点【关闭】弹「当前有修改未保存，是否要保存？」且默认焦点在【取消】；
//   4) 没有任何修改时关闭不弹提示。
import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const apiRequest = vi.fn()
const adminWrite = vi.fn()

vi.mock('@/lib/api', () => ({ apiRequest: (...args) => apiRequest(...args) }))
vi.mock('@/composables/useAdminApi', () => ({ adminWrite: (...args) => adminWrite(...args) }))
vi.mock('@/composables/useToast', () => ({
  useToast: () => ({ notify: () => null, toasts: { value: [] }, dismiss: () => {} }),
}))
vi.mock('vue-router', async () => {
  const actual = await vi.importActual('vue-router')
  return { ...actual, useRouter: () => ({ push: vi.fn() }), onBeforeRouteLeave: () => {} }
})

import MerchantOrdersView from '@/views/MerchantOrdersView.vue'

const ROW = {
  id: 'JYO20261130000001',
  order_id: 'JYO20261130000000',
  merchant: { id: 'JYM0000000001', name: '测试商家' },
  state: 'SHIPPED',
  status: 'SHIPPED',
  progress: 1,
  items_total: '10.00',
  cost_total: '5.00',
  profit: '5.00',
  settled: false,
  created_at: '2026-11-30T10:00:00+08:00',
}

const ORDER = {
  ...ROW,
  buyer: { name: '买家' },
  payment_method: 'BALANCE',
  recipient_region: 'US',
  shipped_at: '2026-11-30T18:00:00+08:00',
  node_times: [
    '2026-11-30T20:00:00+08:00',
    '2026-11-30T21:00:00+08:00',
    null,
    null,
    null,
    null,
    null,
    null,
  ],
  items: [],
  payments: [],
  refunds: [],
  shipments: [],
}

let currentOrder = ORDER

function mockApi() {
  apiRequest.mockImplementation(async (path) => {
    if (path.startsWith('/merchant-orders?')) {
      return { items: [ROW], total: 1, page: 1, page_size: 20, has_next: false }
    }
    return { order: JSON.parse(JSON.stringify(currentOrder)) }
  })
}

function setOrder(patch) {
  currentOrder = { ...ORDER, ...patch }
}

async function mountWithDetail() {
  // attachTo：默认焦点落在【取消】的断言需要元素挂在 document 上。
  const wrapper = mount(MerchantOrdersView, { attachTo: document.body })
  await flushPromises()
  const detailButton = wrapper.findAll('button').find((button) => button.text() === '详情')
  await detailButton.trigger('click')
  await flushPromises()
  return wrapper
}

function nodeEditButtons(wrapper) {
  return wrapper.findAll('button').filter((button) => button.text().includes('修改时间'))
}

function editorInput(wrapper) {
  return wrapper.find('input[type="datetime-local"]')
}

function hasGuard(wrapper) {
  return wrapper.text().includes('当前有修改未保存，是否要保存？')
}

describe('MerchantOrdersView 节点时间暂存与拦截', () => {
  beforeEach(() => {
    apiRequest.mockReset()
    adminWrite.mockReset()
    currentOrder = ORDER
    mockApi()
  })

  it('暂存时就拦住早于上一节点的时间，且不产生未保存标记', async () => {
    const wrapper = await mountWithDetail()
    // 第 3 个「修改时间」= 物流节点 B（已出库 21:00）。
    await nodeEditButtons(wrapper)[2].trigger('click')
    await editorInput(wrapper).setValue('2026-11-30T19:00')
    await flushPromises()

    expect(wrapper.text()).toContain('当前节点时间不能早于上一阶段节点的时间（待出库 2026-11-30 20:00）')
    expect(wrapper.find('.time-badge').exists()).toBe(false)
    // 非法值不暂存：选择器回退到原值，且仍然停留在编辑态等用户改。
    expect(editorInput(wrapper).element.value).toBe('2026-11-30T21:00')
    wrapper.unmount()
  })

  it('合法改动打未保存标记，关闭时弹三选项确认框且默认焦点在取消', async () => {
    const wrapper = await mountWithDetail()
    await nodeEditButtons(wrapper)[2].trigger('click')
    await editorInput(wrapper).setValue('2026-11-30T22:00')
    await flushPromises()
    expect(wrapper.find('.time-badge').exists()).toBe(true)
    expect(wrapper.text()).toContain('2026-11-30 22:00')

    const closeButton = wrapper.findAll('button').find((button) => button.text() === '关闭')
    await closeButton.trigger('click')
    await flushPromises()

    expect(hasGuard(wrapper)).toBe(true)
    const labels = wrapper
      .findAll('button')
      .map((button) => button.text())
      .filter((text) => ['保存', '不保存', '取消'].includes(text))
    expect(labels).toEqual(expect.arrayContaining(['保存', '不保存', '取消']))
    expect(document.activeElement?.textContent?.trim()).toBe('取消')

    // 选【取消】留在当前页，暂存值仍在。
    const cancel = wrapper.findAll('button').find((button) => button.text() === '取消')
    await cancel.trigger('click')
    await flushPromises()
    expect(hasGuard(wrapper)).toBe(false)
    expect(wrapper.text()).toContain('2026-11-30 22:00')
    wrapper.unmount()
  })

  it('没有任何修改时关闭详情不弹提示', async () => {
    const wrapper = await mountWithDetail()
    const closeButton = wrapper.findAll('button').find((button) => button.text() === '关闭')
    await closeButton.trigger('click')
    await flushPromises()

    expect(hasGuard(wrapper)).toBe(false)
    expect(wrapper.text()).not.toContain('物流进度')
    wrapper.unmount()
  })

  it('正式契约：node_time_fields 驱动禁用态、progress_update 驱动推进面板', async () => {
    setOrder({
      progress: 1,
      node_time_fields: {
        created_at: {
          value: '2026-11-30T10:00:00+08:00',
          editable: true,
          hint: '(仅已完成可改)',
          disabled_reason: null,
        },
        nodes: [
          { code: 'node_0', name: '待出库', occurred_at: '2026-11-30T20:00:00+08:00', editable: true, disabled_reason: null },
          { code: 'node_1', name: '已出库', occurred_at: '2026-11-30T21:00:00+08:00', editable: true, disabled_reason: null },
          { code: 'node_2', name: '已揽收', occurred_at: null, editable: false, disabled_reason: '节点尚未发生，不能设置时间' },
        ],
      },
      progress_update: {
        allowed: true,
        blocked_reason: null,
        current: { index: 1, label: '已出库' },
        next: { index: 2, label: '已揽收' },
        finished: false,
        finished_hint: null,
      },
    })
    const wrapper = await mountWithDetail()
    // 后端说可改 → 下单时间「修改时间」可用（不再靠 status 自行推导）。
    expect(nodeEditButtons(wrapper)[0].attributes('disabled')).toBeUndefined()
    // 未发生节点的禁用原因来自后端（hover title，不是可见文案）。
    expect(wrapper.findAll('.timeline__time')[2].attributes('title')).toBe(
      '节点尚未发生，不能设置时间',
    )
    expect(wrapper.find('#node-current').element.value).toBe('已出库')
    expect(wrapper.find('#node-select').findAll('option').map((o) => o.text())).toEqual(['已揽收'])
    wrapper.unmount()
  })

  it('已发货订单只允许推进到下一个节点（A2-14）', async () => {
    setOrder({ progress: 1 })
    const wrapper = await mountWithDetail()
    const select = wrapper.find('#node-select')
    // 当前节点=已出库 → 下拉里只有【已揽收】一项，不列 7 个节点。
    expect(select.findAll('option').map((option) => option.text())).toEqual(['已揽收'])
    expect(wrapper.find('#node-current').element.value).toBe('已出库')
    const advance = wrapper.findAll('button').find((button) => button.text() === '推进节点')
    expect(advance.attributes('disabled')).toBeUndefined()
    wrapper.unmount()
  })

  it('到【已签收】后下拉为空、按钮禁用并提示已到达最后一个节点（A2-14）', async () => {
    setOrder({ progress: 6 })
    const wrapper = await mountWithDetail()
    expect(wrapper.find('#node-select').findAll('option').map((option) => option.text())).toEqual([
      '—',
    ])
    const advance = wrapper.findAll('button').find((button) => button.text() === '推进节点')
    expect(advance.attributes('disabled')).toBeDefined()
    expect(wrapper.text()).toContain('已到达最后一个节点')
    wrapper.unmount()
  })

  it('未发货订单入口禁用并提示「仅已发货订单可更新进度」（A2-14）', async () => {
    setOrder({ status: 'PENDING', state: 'TO_SHIP', progress: -1 })
    const wrapper = await mountWithDetail()
    const advance = wrapper.findAll('button').find((button) => button.text() === '推进节点')
    expect(advance.attributes('disabled')).toBeDefined()
    expect(wrapper.text()).toContain('仅已发货订单可更新进度')
    wrapper.unmount()
  })

  it('非已完成订单的下单时间「修改时间」禁用', async () => {
    const wrapper = await mountWithDetail()
    const createdButton = nodeEditButtons(wrapper)[0]
    expect(createdButton.attributes('disabled')).toBeDefined()
    expect(createdButton.attributes('title')).toBe('仅已完成订单可修改下单时间')
    expect(wrapper.text()).toContain('(仅已完成可改)')
    wrapper.unmount()
  })
})
