// 提现审核详情三个状态时间节点的组件级自测（需求 05 A2-06）。
// 覆盖：三节点齐全 / 缺失显示「—」/ 打回不展示第 3 节点且第 2 节点带原因 /
//       转账失败时第 3 节点显示失败与原因、无到账时间。
import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const apiRequest = vi.fn()

vi.mock('@/lib/api', () => ({ apiRequest: (...args) => apiRequest(...args) }))
vi.mock('@/composables/useAdminApi', () => ({ adminWrite: vi.fn() }))

import FinanceView from '@/views/FinanceView.vue'

function withdrawal(patch = {}) {
  return {
    id: 'WD20261130001',
    withdrawal_no: 'WD20261130000001',
    merchant: { id: 'JYM0000000001', name: '测试商家' },
    method: 'BANK',
    currency: 'USD',
    amount: '100.00',
    fee: '0.00',
    net_amount: '100.00',
    state: 'PAID',
    bank: { name: '测试银行', account: '000123', holder: '张三', branch: '', code: '' },
    chain: null,
    reference: '',
    reason: '',
    returned: false,
    approved_at: '2026-11-30T10:30:00+08:00',
    paid_at: '2026-11-30T12:00:00+08:00',
    created_at: '2026-11-30T10:00:00+08:00',
    ...patch,
  }
}

async function openWith(row) {
  apiRequest.mockImplementation(async (path) => {
    if (path.startsWith('/finance/withdrawals/counts')) return { pending: 1, transferring: 0 }
    if (path.startsWith('/finance/summary')) {
      return { summary: { pending_withdrawal_count: 1, pending_withdrawal_amount: '100.00' } }
    }
    if (path.startsWith('/finance/withdrawals')) {
      return { items: [row], total: 1, page: 1, page_size: 20, has_next: false }
    }
    return { items: [], total: 0, page: 1, page_size: 20, has_next: false }
  })
  const wrapper = mount(FinanceView, { attachTo: document.body })
  await flushPromises()
  const detailButton = wrapper.findAll('button').find((button) => button.text() === '详情')
  await detailButton.trigger('click')
  await flushPromises()
  return wrapper
}

function nodeRows(wrapper) {
  return wrapper.findAll('.node-item').map((item) => item.text().replace(/\s+/g, ' ').trim())
}

describe('FinanceView 提现详情状态时间节点', () => {
  beforeEach(() => {
    apiRequest.mockReset()
  })

  it('申请号统一展示 withdrawal_no（与商家端一致）', async () => {
    const wrapper = await openWith(withdrawal())
    expect(wrapper.text()).toContain('WD20261130000001')
    wrapper.unmount()
  })

  it('正式契约：直接渲染后端 nodes（转账失败时第 3 节点改名「转账失败」+ 原因）', async () => {
    const wrapper = await openWith(
      withdrawal({
        state: 'FAILED',
        paid_at: null,
        review_status: 'PASSED',
        transfer_status: 'FAILED',
        review_reason: '银行退回',
        nodes: [
          { code: 'APPLIED', label: '商家申请', time: '2026-11-30T10:00:00+08:00', state: 'done', note: null },
          { code: 'APPROVED', label: '审核通过', time: '2026-11-30T10:30:00+08:00', state: 'done', note: null },
          { code: 'PAID', label: '转账成功（已到账）', time: null, state: 'failed', note: '银行退回' },
        ],
      }),
    )
    const rows = nodeRows(wrapper)
    expect(rows).toHaveLength(3)
    expect(rows[1]).toContain('审核通过')
    expect(rows[2]).toContain('转账失败')
    expect(rows[2]).toContain('银行退回')
    expect(rows[2]).toContain('—')
    wrapper.unmount()
  })

  it('已完成提现：三个节点时间齐全', async () => {
    const wrapper = await openWith(withdrawal())
    const rows = nodeRows(wrapper)
    expect(rows[0]).toContain('商家申请')
    expect(rows[0]).toContain('2026-11-30 10:00')
    expect(rows[1]).toContain('审核通过')
    expect(rows[1]).toContain('2026-11-30 10:30')
    expect(rows[2]).toContain('转账成功（已到账）')
    expect(rows[2]).toContain('2026-11-30 12:00')
    wrapper.unmount()
  })

  it('待审核提现：缺失节点显示「—」而不是隐藏或 1970', async () => {
    const wrapper = await openWith(
      withdrawal({ state: 'PENDING', approved_at: null, paid_at: null }),
    )
    const rows = nodeRows(wrapper)
    expect(rows).toHaveLength(3)
    // 未审核时节点槽位保留、label 沿用后端口径「审核通过」，时间显示「—」。
    expect(rows[1]).toContain('审核通过')
    expect(rows[1]).toContain('—')
    expect(rows[2]).toContain('—')
    expect(wrapper.text()).not.toContain('1970')
    wrapper.unmount()
  })

  it('打回：只展示两个节点，第 2 节点显示已打回与原因', async () => {
    const wrapper = await openWith(
      withdrawal({ state: 'REJECTED', approved_at: null, paid_at: null, reason: '账户信息不符' }),
    )
    const rows = nodeRows(wrapper)
    expect(rows).toHaveLength(2)
    expect(rows[1]).toContain('已打回')
    expect(rows[1]).toContain('账户信息不符')
    expect(wrapper.text()).not.toContain('转账成功（已到账）')
    wrapper.unmount()
  })

  it('转账失败：第 3 节点显示失败与原因、无到账时间', async () => {
    const wrapper = await openWith(
      withdrawal({ state: 'FAILED', paid_at: null, reason: '银行退回' }),
    )
    const rows = nodeRows(wrapper)
    expect(rows[2]).toContain('转账失败')
    expect(rows[2]).toContain('银行退回')
    expect(rows[2]).toContain('—')
    wrapper.unmount()
  })
})
