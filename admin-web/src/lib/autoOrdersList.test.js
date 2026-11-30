// 一键下单任务列表：创建时间倒序 + 新增【创建时间】列 + 订单号列只展示子订单号（A2-03 / A2-04 / X2-01）。
import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const apiRequest = vi.fn()

vi.mock('@/lib/api', () => ({ apiRequest: (...args) => apiRequest(...args) }))
vi.mock('@/composables/useAdminApi', () => ({ adminWrite: vi.fn() }))

import AutoOrdersView from '@/views/AutoOrdersView.vue'

function task(patch = {}) {
  return {
    id: 'AOT1',
    buyer: { id: 'JYU1', name: '买家A', balance: '0.00' },
    merchant: { id: 'JYM1', name: '商家A' },
    items: [],
    item_count: 1,
    quantity_total: 1,
    total: '10.00',
    recipient_name: '张三',
    recipient_address: 'Some street 1',
    product_title: '商品A',
    specification: {},
    quantity: 1,
    unit_price: '10.00',
    payment_method: 'BALANCE',
    trigger_at: '2026-12-01T10:00:00+08:00',
    status: 'EXECUTED',
    failure_reason: '',
    executed_order_id: 'JYO_PARENT_1',
    executed_at: '2026-12-01T10:00:00+08:00',
    child_order_nos: ['JYO_CHILD_1', 'JYO_CHILD_2'],
    created_at: '2026-11-30T09:00:00+08:00',
    ...patch,
  }
}

async function mountList(items) {
  apiRequest.mockImplementation(async (path) => {
    if (path.startsWith('/auto-orders?')) {
      return { items, total: items.length, page: 1, page_size: 20, has_next: false }
    }
    return { items: [], total: 0, page: 1, page_size: 20, has_next: false }
  })
  const wrapper = mount(AutoOrdersView, { attachTo: document.body })
  await flushPromises()
  return wrapper
}

describe('AutoOrdersView 列表排序与单号展示', () => {
  beforeEach(() => {
    apiRequest.mockReset()
  })

  it('默认创建时间倒序，且新增创建时间列', async () => {
    const older = task({ id: 'AOT_OLD', created_at: '2026-11-28T09:00:00+08:00' })
    const newer = task({ id: 'AOT_NEW', created_at: '2026-11-30T18:00:00+08:00' })
    const wrapper = await mountList([older, newer])

    const headers = wrapper.findAll('th').map((th) => th.text())
    expect(headers).toContain('创建时间')

    // 最新创建的任务排在最前。
    const rows = wrapper.findAll('tbody tr')
    expect(rows[0].text()).toContain('2026-11-30 18:00')
    expect(rows[1].text()).toContain('2026-11-28 09:00')
    wrapper.unmount()
  })

  it('订单号列只展示子订单编号，不展示父订单号', async () => {
    const wrapper = await mountList([task()])
    const text = wrapper.find('tbody').text()
    expect(text).toContain('JYO_CHILD_1')
    expect(text).toContain('JYO_CHILD_2')
    expect(text).not.toContain('JYO_PARENT_1')
    wrapper.unmount()
  })

  it('未执行任务订单号列显示「—」', async () => {
    const wrapper = await mountList([
      task({
        id: 'AOT_PENDING',
        status: 'PENDING',
        child_order_nos: [],
        executed_order_id: null,
        executed_at: null,
      }),
    ])
    const cells = wrapper.findAll('tbody tr td')
    const orderCell = cells.find((cell) => cell.text().trim() === '—')
    expect(orderCell).toBeTruthy()
    wrapper.unmount()
  })
})
