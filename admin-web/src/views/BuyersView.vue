<script setup>
import { computed, onMounted, reactive, ref } from 'vue'

import AppDrawer from '@/components/AppDrawer.vue'
import AppModal from '@/components/AppModal.vue'
import AppPager from '@/components/AppPager.vue'
import AppPicker from '@/components/AppPicker.vue'
import EmptyState from '@/components/EmptyState.vue'
import { adminWrite } from '@/composables/useAdminApi'
import { usePickerSearch } from '@/composables/usePickerSearch'
import { useRefreshOnFocus } from '@/composables/useRefreshOnFocus'
import { useStaffAuth } from '@/composables/useStaffAuth'
import { apiRequest } from '@/lib/api'

// C2-01 配套（拍板 10）：客服侧补救路径——重置用户密码，仅超级管理员可见可用。
const { session } = useStaffAuth()
const isSuperAdmin = computed(() =>
  (session.value?.staff?.roles || []).includes('platform_admin'),
)

const quickReset = reactive({
  open: false,
  row: null,
  note: '',
  busy: false,
  error: '',
  result: '',
})

const state = reactive({
  q: '',
  whitelisted: '',
  status: '',
  page: 1,
  items: [],
  meta: { total: 0, page_size: 20, has_next: false },
  loading: false,
  error: '',
  notice: '',
})

// 2026-11-28 可搜索下拉框：筛选改为选用户（用户名/邮箱/手机号/编号均可搜），
// 选中即按该用户编号（JYU）过滤。
function fetchBuyerFilterOptions(q) {
  return apiRequest(`/buyers/accounts?q=${encodeURIComponent(q)}`)
}

const detail = ref(null)
const detailLoading = ref(false)

// 2026-11-27 用户端管理【编辑】：两列弹窗 + 底部独立【重设密码】区域。
const editorOpen = ref(false)
const editorBusy = ref(false)
const editorError = ref('')
const editorId = ref('')
const editorOriginal = ref(null)
const editor = reactive({
  display_name: '',
  email: '',
  phone_e164: '',
  payment_enabled: true,
  balance: '0.00',
  purchase_whitelisted: true,
  status: 'ACTIVE',
  note: '',
})

const reset = reactive({ password: '', confirm: '' })
const resetBusy = ref(false)
const resetError = ref('')
const resetNotice = ref('')
const generatedPassword = ref('')

// 批次 5（2026-12-03）：列表/详情都以服务端 `BuyerAccount.display_name` 为唯一来源
// （后端 _buyer_payload 直接读该列，无快照、无缓存）。这里再补上「页面停留期间」
// 的同步：切回标签页 / 窗口重新获得焦点时静默重拉一次，买家在购物端改名后
// 不需要手动 F5 才能看到新用户名（与【评价管理】同一套 useRefreshOnFocus）。
// ``silent=true`` 时不置 loading（避免表头按钮闪「查询中…」）。
async function load(resetPage = false, { silent = false } = {}) {
  if (resetPage) state.page = 1
  if (!silent) state.loading = true
  state.error = ''
  try {
    const params = new URLSearchParams({ page: String(state.page) })
    if (state.whitelisted) params.set('whitelisted', state.whitelisted)
    if (state.status) params.set('status', state.status)
    // A-01：关键字原样上送（归一化由后端统一处理）。
    if (state.q) params.set('q', state.q)
    const payload = await apiRequest(`/buyers/accounts?${params}`)
    state.items = payload.items
    state.meta = payload
  } catch (error) {
    state.error = error.message
  } finally {
    state.loading = false
  }
}

// 弹窗/抽屉开着时不重拉，避免打断正在输入的编辑表单。
useRefreshOnFocus(() => load(false, { silent: true }), {
  shouldSkip: () => Boolean(editorOpen.value || quickReset.open || detailLoading.value),
})

async function openDetail(row) {
  detail.value = null
  detailLoading.value = true
  try {
    const payload = await apiRequest(`/buyers/accounts/${row.id}`)
    detail.value = payload.buyer
  } catch (error) {
    state.error = error.message
  } finally {
    detailLoading.value = false
  }
}

async function toggleStatus(row) {
  try {
    await adminWrite(`/buyers/accounts/${row.id}/profile`, {
      action: row.enabled ? 'disable' : 'enable',
    })
    await load()
  } catch (error) {
    state.error = error.message
  }
}

// 迭代02：白名单就地加入/移出（原独立白名单模块已删除）。
async function toggleWhitelist(row) {
  try {
    await adminWrite(`/buyers/accounts/${row.id}/whitelist`, {
      action: row.whitelisted ? 'remove' : 'add',
    })
    await load()
  } catch (error) {
    state.error = error.message
  }
}

function openEditor(source) {
  editorId.value = source.id
  editorOriginal.value = {
    display_name: source.display_name || '',
    email: source.email || '',
    phone_e164: source.phone || '',
    payment_enabled: Boolean(source.payment_enabled),
    balance: String(source.balance ?? '0.00'),
    purchase_whitelisted: Boolean(source.whitelisted),
    status: source.enabled ? 'ACTIVE' : 'DISABLED',
  }
  Object.assign(editor, { ...editorOriginal.value, note: '' })
  Object.assign(reset, { password: '', confirm: '' })
  editorError.value = ''
  resetError.value = ''
  resetNotice.value = ''
  generatedPassword.value = ''
  editorOpen.value = true
}

function closeEditor() {
  editorOpen.value = false
  editorBusy.value = false
  resetBusy.value = false
}

// 只提交真正改过的字段：既避免无意义写入，也让「只有 buyers.manage」的
// 账号不会因为带上未变的余额/白名单而被 whitelist.manage 拦下（403）。
function buildEditPayload() {
  const original = editorOriginal.value || {}
  const payload = {}
  if (editor.display_name !== original.display_name) payload.display_name = editor.display_name
  if (editor.email !== original.email) payload.email = editor.email
  if (editor.phone_e164 !== original.phone_e164) payload.phone_e164 = editor.phone_e164
  if (editor.payment_enabled !== original.payment_enabled) {
    payload.payment_enabled = editor.payment_enabled
  }
  if (editor.purchase_whitelisted !== original.purchase_whitelisted) {
    payload.purchase_whitelisted = editor.purchase_whitelisted
  }
  if (editor.status !== original.status) payload.status = editor.status
  if (Number(editor.balance) !== Number(original.balance)) payload.balance = editor.balance
  if (editor.note.trim()) payload.note = editor.note.trim()
  return payload
}

async function saveEditor() {
  if (editor.balance === '' || Number.isNaN(Number(editor.balance))) {
    editorError.value = '余额必须是数字。'
    return
  }
  const payload = buildEditPayload()
  if (Object.keys(payload).length === 0) {
    closeEditor()
    state.notice = '未检测到修改。'
    return
  }
  editorBusy.value = true
  editorError.value = ''
  try {
    await adminWrite(`/buyers/accounts/${editorId.value}/edit`, payload)
    closeEditor()
    state.notice = '用户资料已保存。'
    await load()
    if (detail.value) await refreshDetail()
  } catch (error) {
    editorError.value = error.message
  } finally {
    editorBusy.value = false
  }
}

async function refreshDetail() {
  const id = detail.value?.id
  if (!id) return
  await openDetail({ id })
}

async function resetPassword(generate) {
  resetError.value = ''
  resetNotice.value = ''
  if (!generate) {
    if (reset.password.length < 8) {
      resetError.value = '新密码至少 8 位。'
      return
    }
    if (reset.password !== reset.confirm) {
      resetError.value = '两次输入的新密码不一致。'
      return
    }
  }
  resetBusy.value = true
  try {
    const payload = generate ? { generate: true } : { password: reset.password }
    if (editor.note.trim()) payload.note = editor.note.trim()
    const response = await adminWrite(`/buyers/accounts/${editorId.value}/reset-password`, payload)
    generatedPassword.value = response.generated_password || ''
    const revoked = Number(response.revoked_sessions) || 0
    resetNotice.value = revoked > 0 ? `密码已重设，${revoked} 个登录会话已失效。` : '密码已重设。'
    if (generatedPassword.value) {
      resetNotice.value += ' 请立即保存下方临时密码（只显示一次）。'
    }
    Object.assign(reset, { password: '', confirm: '' })
  } catch (error) {
    resetError.value = error.message
  } finally {
    resetBusy.value = false
  }
}

const AUTH_PROVIDER_LABELS = { EMAIL: '邮箱', FACEBOOK: 'Facebook', GOOGLE: 'Google' }

// C2-01：列表级【重置密码】——二次确认 + 必填审计备注 + 仅超管。
function openQuickReset(row) {
  if (!row) return
  quickReset.open = true
  quickReset.row = row
  quickReset.note = ''
  quickReset.error = ''
  quickReset.result = ''
}

function closeQuickReset() {
  quickReset.open = false
  quickReset.busy = false
}

async function confirmQuickReset() {
  if (!quickReset.row) return
  quickReset.busy = true
  quickReset.error = ''
  quickReset.result = ''
  try {
    // 后端生成临时密码（明文只回一次），备注写入审计日志（BUYER_RESET_PASSWORD）。
    const response = await adminWrite(`/buyers/accounts/${quickReset.row.id}/reset-password`, {
      generate: true,
      note: quickReset.note.trim() || '客服协助重置密码',
    })
    const revoked = Number(response.revoked_sessions) || 0
    quickReset.result = response.generated_password
      ? `临时密码：${response.generated_password}（只显示一次，请立即告知用户）`
      : '密码已重置，请让用户使用新密码登录。'
    if (revoked > 0) quickReset.result += ` 已强制下线 ${revoked} 个登录会话。`
    await load()
  } catch (error) {
    quickReset.error = error.message
  } finally {
    quickReset.busy = false
  }
}

function formatTime(value) {
  return value ? value.replace('T', ' ').slice(0, 16) : '—'
}

function resetFilters() {
  state.q = ''
  buyerPicker.value?.reset()
  state.whitelisted = ''
  state.status = ''
  load(true)
}

// A-02：点【查询】一律以输入框当前值为准；选中候选由 change 立即查询；连点只发一次。
const buyerPicker = ref(null)
const { searching, submit: submitSearch } = usePickerSearch({
  readTyped: () => buyerPicker.value?.getQuery(),
  applyTyped: (text) => {
    // 选中候选后 getQuery 为空：不要用空串覆盖已选中的用户。
    if (text || !state.q) state.q = text
  },
  run: () => load(true),
})

const buyerHasFilters = computed(() => Boolean(state.q.trim() || state.whitelisted || state.status))

function goPage(page) {
  state.page = page
  load()
}

function closeDetail() {
  detail.value = null
  detailLoading.value = false
}

onMounted(load)
</script>

<template>
  <section>
    <div class="page-intro">
      <div>
        <h1>用户端管理</h1>
        <p>查询商城注册用户、查看白名单标识与充值消费历史。买家余额与商家钱包是两套独立账户。</p>
      </div>
    </div>

    <div class="panel">
      <div class="toolbar">
        <AppPicker
          ref="buyerPicker"
          v-model="state.q"
          :fetcher="fetchBuyerFilterOptions"
          placeholder="选择用户（用户名 / 邮箱 / 手机号 / 编号）"
          @submit="submitSearch"
        />
        <select v-model="state.whitelisted" @change="load(true)">
          <option value="">全部账号</option>
          <option value="1">仅白名单</option>
          <option value="0">非白名单</option>
        </select>
        <select v-model="state.status" @change="load(true)">
          <option value="">全部状态</option>
          <option value="ACTIVE">启用</option>
          <option value="DISABLED">停用</option>
        </select>
        <button type="button" class="btn" :disabled="searching || state.loading" @click="submitSearch">
          {{ searching || state.loading ? '查询中…' : '查询' }}
        </button>
        <button type="button" class="btn" @click="resetFilters">重置</button>
      </div>

      <p v-if="state.error" class="notice notice--error" style="margin: 0 20px 14px">
        {{ state.error }}
      </p>
      <p v-if="state.notice" class="notice notice--ok" style="margin: 0 20px 14px">
        {{ state.notice }}
      </p>

      <div class="data-table-wrap">
        <table class="data-table">
          <thead>
            <tr>
              <th>账号</th>
              <th>登录渠道</th>
              <th>启用</th>
              <th>白名单</th>
              <th>余额</th>
              <th>支付权限</th>
              <th>注册时间</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in state.items" :key="row.id">
              <td>
                <b>{{ row.account || '—' }}</b>
                <span class="cell-sub">
                  <!-- 2026-11-27 全站编号改造：用户编号 JYU+10 位整号展示。 -->
                  {{ row.display_name ? `${row.display_name} · ` : '' }}{{ row.id }}
                </span>
              </td>
              <td>
                <span
                  class="tag"
                  :class="row.auth_provider === 'EMAIL' ? 'tag--gray' : 'tag--info'"
                >
                  {{ AUTH_PROVIDER_LABELS[row.auth_provider] || row.auth_provider }}
                </span>
              </td>
              <td>
                <span class="tag" :class="row.enabled ? 'tag--ok' : 'tag--danger'">
                  {{ row.enabled ? '启用' : '停用' }}
                </span>
              </td>
              <td>
                <span class="tag" :class="row.whitelisted ? 'tag--info' : 'tag--gray'">
                  {{ row.whitelisted ? '白名单' : '普通' }}
                </span>
              </td>
              <td class="num">$ {{ row.balance }}</td>
              <td>
                <span class="tag" :class="row.payment_enabled ? 'tag--ok' : 'tag--gray'">
                  {{ row.payment_permission || '—' }}
                </span>
              </td>
              <td>{{ formatTime(row.joined_at) }}</td>
              <td>
                <div class="row-actions">
                  <button type="button" class="btn btn--sm" @click="openDetail(row)">详情</button>
                  <!-- 2026-11-27：编辑资料 / 支付权限 / 余额 / 白名单 / 状态 + 重设密码。 -->
                  <button type="button" class="btn btn--sm" @click="openEditor(row)">编辑</button>
                  <!-- 迭代02：白名单就地操作（原独立白名单模块已并入本页）。 -->
                  <button
                    type="button"
                    class="btn btn--sm"
                    :class="row.whitelisted ? 'btn--danger' : 'btn--primary'"
                    @click="toggleWhitelist(row)"
                  >
                    {{ row.whitelisted ? '移出白名单' : '加入白名单' }}
                  </button>
                  <button type="button" class="btn btn--sm" @click="toggleStatus(row)">
                    {{ row.enabled ? '停用' : '启用' }}
                  </button>
                  <!-- C2-01 配套：重置用户密码（仅超管，二次确认 + 审计）。 -->
                  <button
                    v-if="isSuperAdmin"
                    type="button"
                    class="btn btn--sm btn--danger"
                    @click="openQuickReset(row)"
                  >
                    重置密码
                  </button>
                </div>
              </td>
            </tr>
            <tr v-if="!state.loading && state.items.length === 0">
              <td colspan="8">
                <EmptyState
                  :variant="state.error ? 'error' : buyerHasFilters ? 'filtered' : 'empty'"
                  :title="state.error || buyerHasFilters ? '' : '还没有注册用户。'"
                  @action="state.error ? load(true) : resetFilters()"
                />
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <AppPager
        :page="state.meta.page || 1"
        :page-size="state.meta.page_size || 20"
        :total="state.meta.total || 0"
        :has-next="state.meta.has_next"
        @change="goPage"
      />
    </div>

    <AppDrawer
      v-if="detail || detailLoading"
      :title="detail ? `用户详情 · ${detail.account}` : '用户详情'"
      wide
      @close="closeDetail"
    >
      <p v-if="detailLoading" class="inline-loading">加载中…</p>
      <template v-if="detail">
        <div class="form-actions" style="justify-content: flex-start; margin-top: 0">
          <button type="button" class="btn btn--primary" @click="openEditor(detail)">
            编辑用户
          </button>
        </div>
        <dl class="detail-grid">
          <div>
            <dt>用户 ID</dt>
            <dd>{{ detail.id }}</dd>
          </div>
          <div>
            <dt>账号</dt>
            <dd>{{ detail.account }}</dd>
          </div>
          <div>
            <dt>用户名</dt>
            <dd>{{ detail.display_name || '—' }}</dd>
          </div>
          <div>
            <dt>邮箱</dt>
            <dd>{{ detail.email || '—' }}</dd>
          </div>
          <div>
            <dt>手机号</dt>
            <dd>{{ detail.phone || '—' }}</dd>
          </div>
          <div>
            <dt>登录渠道</dt>
            <dd>{{ AUTH_PROVIDER_LABELS[detail.auth_provider] || detail.auth_provider }}</dd>
          </div>
          <div>
            <dt>支付权限</dt>
            <dd>{{ detail.payment_permission }}</dd>
          </div>
          <div>
            <dt>余额</dt>
            <dd>$ {{ detail.balance }}</dd>
          </div>
          <div>
            <dt>白名单</dt>
            <dd>{{ detail.whitelisted ? '是' : '否' }}</dd>
          </div>
          <div>
            <dt>状态</dt>
            <dd>{{ detail.enabled ? '启用' : '停用' }}</dd>
          </div>
          <div>
            <dt>注册时间</dt>
            <dd>{{ formatTime(detail.joined_at) }}</dd>
          </div>
        </dl>

        <h3 class="section-title">充值 / 消费明细</h3>
        <table v-if="detail.ledger?.length" class="data-table">
          <thead>
            <tr>
              <th>时间</th>
              <th>类型</th>
              <th>金额</th>
              <th>变动后</th>
              <th>关联子订单号</th>
              <th>备注</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="entry in detail.ledger" :key="entry.id">
              <td>{{ formatTime(entry.occurred_at) }}</td>
              <td>
                {{
                  entry.kind === 'RECHARGE'
                    ? '余额充值'
                    : entry.kind === 'PURCHASE'
                      ? '商城消费'
                      : '余额调整'
                }}
              </td>
              <td
                class="num"
                :style="{ color: Number(entry.amount) < 0 ? 'var(--red)' : 'var(--green)' }"
              >
                $ {{ entry.amount }}
              </td>
              <td class="num">$ {{ entry.balance_after }}</td>
              <td class="mono">
                <!-- X2-01：只展示子订单号，父订单号 order_id 不渲染（后端未给子单时显示「—」）。 -->
                {{ entry.merchant_order_no || entry.merchant_order_id || '—' }}
              </td>
              <td>{{ entry.note || '—' }}</td>
            </tr>
          </tbody>
        </table>
        <p v-else class="empty-state">暂无资金明细。</p>
      </template>
    </AppDrawer>

    <AppModal
      v-if="editorOpen"
      title="编辑用户"
      confirm-text="保存"
      :busy="editorBusy"
      @cancel="closeEditor"
      @confirm="saveEditor"
    >
      <p v-if="editorError" class="notice notice--error">{{ editorError }}</p>

      <div class="form-grid">
        <div class="field">
          <label for="buyer-name">用户名</label>
          <input id="buyer-name" v-model="editor.display_name" type="text" maxlength="32" />
          <span class="field__hint">最多 32 个字符；购物端展示昵称。</span>
        </div>
        <div class="field">
          <label for="buyer-email">邮箱</label>
          <input id="buyer-email" v-model="editor.email" type="email" autocomplete="off" />
        </div>
        <div class="field">
          <label for="buyer-phone">手机号</label>
          <input
            id="buyer-phone"
            v-model="editor.phone_e164"
            type="tel"
            placeholder="+447700900123"
          />
          <span class="field__hint">E.164 国际格式（含国家码）。</span>
        </div>
        <div class="field">
          <label for="buyer-payment">支付权限</label>
          <select id="buyer-payment" v-model="editor.payment_enabled">
            <option :value="true">允许</option>
            <option :value="false">已关闭</option>
          </select>
          <span class="field__hint">关闭后该账号无法下单支付。</span>
        </div>
        <div class="field">
          <label for="buyer-balance">余额</label>
          <input id="buyer-balance" v-model="editor.balance" type="number" step="0.01" min="0" />
          <span class="field__hint">保存后写入余额台账（按差额调整）。</span>
        </div>
        <div class="field">
          <label for="buyer-whitelist">白名单</label>
          <select id="buyer-whitelist" v-model="editor.purchase_whitelisted">
            <option :value="true">在白名单</option>
            <option :value="false">不在白名单</option>
          </select>
        </div>
        <div class="field">
          <label for="buyer-status">状态</label>
          <select id="buyer-status" v-model="editor.status">
            <option value="ACTIVE">启用</option>
            <option value="DISABLED">停用</option>
          </select>
        </div>
        <div class="field">
          <label for="buyer-note">备注</label>
          <input
            id="buyer-note"
            v-model="editor.note"
            type="text"
            maxlength="255"
            placeholder="写入审计日志"
          />
        </div>
      </div>

      <h3 class="section-title">重设密码</h3>
      <p v-if="resetError" class="notice notice--error">{{ resetError }}</p>
      <p v-if="resetNotice" class="notice notice--ok">{{ resetNotice }}</p>
      <div v-if="generatedPassword" class="field">
        <label for="buyer-generated">临时密码（只显示一次）</label>
        <input id="buyer-generated" :value="generatedPassword" type="text" readonly />
      </div>
      <div class="form-grid form-grid--tight">
        <div class="field">
          <label for="buyer-password">新密码</label>
          <input
            id="buyer-password"
            v-model="reset.password"
            type="password"
            autocomplete="new-password"
          />
          <span class="field__hint">至少 8 位；重设后该用户所有登录立即失效。</span>
        </div>
        <div class="field">
          <label for="buyer-password-confirm">确认新密码</label>
          <input
            id="buyer-password-confirm"
            v-model="reset.confirm"
            type="password"
            autocomplete="new-password"
          />
        </div>
      </div>
      <div class="form-actions">
        <button type="button" class="btn" :disabled="resetBusy" @click="resetPassword(false)">
          重设密码
        </button>
        <button
          type="button"
          class="btn btn--primary"
          :disabled="resetBusy"
          @click="resetPassword(true)"
        >
          自动生成并重设
        </button>
      </div>
    </AppModal>

    <!-- C2-01 配套：重置用户密码（仅超管；二次确认；备注写审计） -->
    <AppModal
      v-if="quickReset.open"
      title="重置用户密码"
      :confirm-text="quickReset.result ? '完成' : '确认重置'"
      :busy="quickReset.busy"
      @cancel="closeQuickReset"
      @confirm="quickReset.result ? closeQuickReset() : confirmQuickReset()"
    >
      <p class="notice notice--warn">
        将为用户「{{ quickReset.row?.account || '—' }}」重置登录密码，该用户所有已登录设备会立即失效。此操作会写入审计日志，且不可撤销。
      </p>
      <div v-if="!quickReset.result" class="field">
        <label for="buyer-reset-note">操作原因（写入审计日志）</label>
        <input
          id="buyer-reset-note"
          v-model="quickReset.note"
          type="text"
          maxlength="255"
          placeholder="例如：用户忘记密码，客服电话核实身份后重置"
        />
        <span class="field__hint">系统会生成一次性临时密码，关闭后不再显示，请当场告知用户。</span>
      </div>
      <p v-if="quickReset.error" class="notice notice--error">{{ quickReset.error }}</p>
      <p v-if="quickReset.result" class="notice notice--ok">{{ quickReset.result }}</p>
    </AppModal>
  </section>
</template>
