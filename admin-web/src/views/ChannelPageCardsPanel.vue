<script setup>
import { computed, onMounted, reactive, ref } from 'vue'

import AppModal from '@/components/AppModal.vue'
import EmptyState from '@/components/EmptyState.vue'
import ImageLightbox from '@/components/ImageLightbox.vue'
import ImageUploader from '@/components/ImageUploader.vue'
import { adminWrite } from '@/composables/useAdminApi'
import { apiRequest } from '@/lib/api'

// 频道页活动卡片（13.2）：/minihome/<channel_code> 品类卡下方的活动卡片，
// 与首页活动卡片/频道页 banner 不是一个模型/接口，这里是同一管理页里的独立子面板。
// 跳转链接按 13.8 规则存原值：http(s)://、//、www. 开头视为外链原样跳转，
// 否则视为站内路径（判定在购物端消费 helper）。

const LINK_RULE_HINT =
  '以 http(s):// 或 www. 开头按外链原样跳转，否则视为站内路径（如 /c/electronics）。'

// 布局是**组级**属性（后端 layout 字段）：同一频道的同一个 group_index 下
// 所有卡片共用一个值；一组卡片可以从 1 张到多张，组内再按 sort_order 排序。
const LAYOUT_OPTIONS = [
  { value: 'row2', label: '两列大卡（620×200）', short: '两列大卡' },
  { value: 'row3', label: '一行三张', short: '一行三张' },
  { value: 'row3_scroll', label: '一屏三张可滑动', short: '一屏三张可滑动' },
]
// grid2x2 只是历史兼容值：仅当当前值就是它时才补进下拉，避免编辑历史卡片时
// 下拉没有可选项而变成空白。
const LEGACY_LAYOUT_OPTIONS = [
  { value: 'grid2x2', label: '两列两行（历史）', short: '两列两行（历史）' },
]
const ALL_LAYOUT_OPTIONS = [...LAYOUT_OPTIONS, ...LEGACY_LAYOUT_OPTIONS]
const DEFAULT_LAYOUT = 'row3'

function layoutLabel(value, { short = false } = {}) {
  const option = ALL_LAYOUT_OPTIONS.find((item) => item.value === value)
  if (!option) return value
  return short ? option.short : option.label
}

const state = reactive({
  channels: [],
  channelCode: '',
  items: [],
  pages: [],
  loading: true,
  error: '',
  notice: '',
})

const editorOpen = ref(false)
const editorBusy = ref(false)
const editorError = ref('')
const editorId = ref('')
const editor = reactive({
  image: '',
  linkUrl: '',
  activityPage: '',
  sortOrder: '',
  groupIndex: '0',
  isActive: true,
  layout: DEFAULT_LAYOUT,
})

const removeTarget = ref(null)
const removing = ref(false)
const movingId = ref('')

const currentChannel = computed(
  () => state.channels.find((item) => item.channel_code === state.channelCode) || null,
)
const channelLabel = computed(() => {
  const channel = currentChannel.value
  if (!channel) return ''
  return channel.name_zh ? `${channel.name_zh}（${channel.name}）` : channel.name
})
// 列表已按 group_index、sort_order 升序返回（后端排序），这里再聚成「组」
// 用于分节展示，同时给顶部组概览提供数据（不需要额外接口）。
const groups = computed(() => {
  const map = new Map()
  for (const row of state.items) {
    const groupIndex = Number.isInteger(row.group_index) ? row.group_index : 0
    let group = map.get(groupIndex)
    if (!group) {
      group = { groupIndex, layout: row.layout || DEFAULT_LAYOUT, rows: [], activeCount: 0 }
      map.set(groupIndex, group)
    }
    group.rows.push(row)
    if (row.is_active) group.activeCount += 1
  }
  return [...map.values()].sort((a, b) => a.groupIndex - b.groupIndex)
})

// 面板顶部组概览：`共 2 组：组#0 一行三张(3) / 组#1 两列大卡(2)`。
// 张数按**启用卡**统计，与购物端实际渲染的卡片数一致；停用卡只在组标题里注明。
const groupSummary = computed(() => {
  if (!groups.value.length) return '共 0 组'
  const parts = groups.value.map(
    (group) =>
      `组#${group.groupIndex} ${layoutLabel(group.layout, { short: true })}(${group.activeCount})`,
  )
  return `共 ${groups.value.length} 组：${parts.join(' / ')}`
})

// 新增卡片默认落在最后一组（没有卡片时为 0 组）。
const maxGroupIndex = computed(() =>
  groups.value.length ? groups.value[groups.value.length - 1].groupIndex : 0,
)

function groupLayout(groupIndex) {
  return groups.value.find((group) => group.groupIndex === groupIndex)?.layout || DEFAULT_LAYOUT
}

// 下拉选项：历史值 grid2x2 只在当前就是它时出现（否则历史卡片编辑时下拉变空）。
const editorLayoutOptions = computed(() => {
  const options = [...LAYOUT_OPTIONS]
  if (editor.layout === 'grid2x2') options.push(...LEGACY_LAYOUT_OPTIONS)
  return options
})

// 改组序号时布局跟随目标组（后端换组未指定布局也是这个语义）；
// 目标组还不存在时保留当前选择，等于在为新组定布局。
function syncLayoutWithGroup() {
  const groupIndex = Number.parseInt(editor.groupIndex, 10)
  if (!Number.isInteger(groupIndex)) return
  const target = groups.value.find((group) => group.groupIndex === groupIndex)
  if (target) editor.layout = target.layout
}

async function loadChannels() {
  state.error = ''
  try {
    const payload = await apiRequest('/channel-page-cards/channels')
    state.channels = payload.items || []
    if (!state.channelCode && state.channels.length) {
      state.channelCode = state.channels[0].channel_code
    }
  } catch (error) {
    state.error = error.message
  }
}

// 落地页选项（ADR-0002）：绑定的活动页/店铺页，购物端跳转用站内路径。
async function loadPages() {
  try {
    const payload = await apiRequest('/activity-pages/options')
    state.pages = payload.items || []
  } catch {
    state.pages = []
  }
}

async function load() {
  if (!state.channelCode) {
    state.items = []
    state.loading = false
    return
  }
  state.loading = true
  state.error = ''
  try {
    const payload = await apiRequest(
      `/channel-page-cards?channel_code=${encodeURIComponent(state.channelCode)}`,
    )
    state.items = payload.items || []
  } catch (error) {
    state.error = error.message
  } finally {
    state.loading = false
  }
}

function selectChannel() {
  state.notice = ''
  load()
}

function openCreate() {
  editorId.value = ''
  editor.image = ''
  editor.linkUrl = ''
  editor.activityPage = ''
  editor.sortOrder = ''
  editor.isActive = true
  // 新增时默认落在最后一组，布局沿用该组（新组则由这里选定的布局决定）。
  editor.groupIndex = String(maxGroupIndex.value)
  editor.layout = groupLayout(maxGroupIndex.value)
  editorError.value = ''
  editorOpen.value = true
}

function openEdit(row) {
  editorId.value = row.id
  editor.image = row.image_url || ''
  editor.linkUrl = row.link_url || ''
  editor.activityPage = row.activity_page?.id || ''
  editor.sortOrder = String(row.sort_order ?? '')
  editor.groupIndex = String(row.group_index ?? 0)
  editor.isActive = Boolean(row.is_active)
  editor.layout = row.layout || DEFAULT_LAYOUT
  editorError.value = ''
  editorOpen.value = true
}

function closeEditor() {
  if (editorBusy.value) return
  editorOpen.value = false
}

async function saveCard() {
  editorBusy.value = true
  editorError.value = ''
  const groupIndexText = String(editor.groupIndex ?? '').trim()
  const body = {
    channel_code: state.channelCode,
    // 组序号必填；清空时按 0 组提交（非法值由后端返回 GROUP_INDEX_INVALID）。
    group_index: groupIndexText === '' ? 0 : groupIndexText,
    image_url: editor.image,
    link_url: editor.linkUrl,
    // 绑定落地页（ADR-0002）：选了页就跳站内 /active/<id>、/store/<id>，
    // link_url 保留作溯源；清空 = 解除绑定走 13.8 链接规则。
    activity_page: editor.activityPage || '',
    is_active: editor.isActive,
    layout: editor.layout,
  }
  // 新增时留空 = 后端追加到该组末尾；编辑时必须带上当前值。
  if (editorId.value || editor.sortOrder !== '') {
    body.sort_order = editor.sortOrder
  }
  try {
    if (editorId.value) {
      await adminWrite(`/channel-page-cards/${editorId.value}`, body, 'PATCH')
      state.notice = '活动卡片已更新（布局同步到该组所有卡片），购物端频道页即时生效。'
    } else {
      await adminWrite('/channel-page-cards', body)
      state.notice = '活动卡片已新增。'
    }
    editorOpen.value = false
    await load()
  } catch (error) {
    editorError.value = error.message
  } finally {
    editorBusy.value = false
  }
}

function askRemove(row) {
  removeTarget.value = row
  removing.value = false
}

function closeRemove() {
  if (removing.value) return
  removeTarget.value = null
}

async function confirmRemove() {
  if (!removeTarget.value) return
  removing.value = true
  try {
    await adminWrite(`/channel-page-cards/${removeTarget.value.id}`, null, 'DELETE')
    state.notice = '已删除该活动卡片。'
    removeTarget.value = null
    await load()
  } catch (error) {
    state.error = error.message
    removeTarget.value = null
  } finally {
    removing.value = false
  }
}

async function move(row, direction) {
  movingId.value = row.id
  state.error = ''
  try {
    await adminWrite(`/channel-page-cards/${row.id}/actions`, {
      action: 'move',
      direction,
    })
    await load()
  } catch (error) {
    state.error = error.message
  } finally {
    movingId.value = ''
  }
}

async function toggle(row) {
  state.error = ''
  try {
    await adminWrite(`/channel-page-cards/${row.id}/actions`, { action: 'toggle' })
    await load()
  } catch (error) {
    state.error = error.message
  }
}

// A2-10 / X2-02：品类页卡片图点击放大。
const box = reactive({ open: false, images: [], index: 0 })
function openLightbox(images, index = 0) {
  const list = (Array.isArray(images) ? images : [images])
    .map((url) => String(url || '').trim())
    .filter(Boolean)
  if (!list.length) return
  Object.assign(box, { open: true, images: list, index })
}

onMounted(async () => {
  await loadChannels()
  await loadPages()
  await load()
})
</script>

<template>
  <section>
    <p v-if="state.error" class="notice notice--error">{{ state.error }}</p>
    <p v-if="state.notice" class="notice notice--ok">{{ state.notice }}</p>

    <div class="card">
      <div class="card__body">
        <div class="channel-toolbar">
          <label class="channel-picker">
            <span class="field__label">频道</span>
            <select
              v-model="state.channelCode"
              :disabled="!state.channels.length"
              @change="selectChannel"
            >
              <option
                v-for="channel in state.channels"
                :key="channel.channel_code"
                :value="channel.channel_code"
              >
                {{ channel.name_zh ? `${channel.name_zh}（${channel.name}）` : channel.name }} ·
                {{ channel.channel_code }}
              </option>
            </select>
          </label>
          <div class="channel-toolbar__actions">
            <span class="tag tag--gray">{{ groupSummary }}</span>
            <span class="tag">{{ state.items.length }} 张</span>
            <button
              type="button"
              class="btn btn--primary"
              :disabled="!state.channelCode"
              @click="openCreate"
            >
              新增卡片
            </button>
          </div>
        </div>

        <EmptyState
          v-if="!state.channels.length"
          variant="empty"
          title="暂无可配置的频道"
          description="一级类目没有 minihome 频道映射。"
        />
        <p v-else-if="state.loading" class="inline-loading">加载中…</p>
        <div v-else-if="state.items.length" class="card-groups">
          <section v-for="group in groups" :key="group.groupIndex" class="card-group">
            <h3 class="card-group__head">
              组 #{{ group.groupIndex }} · {{ layoutLabel(group.layout) }} ·
              {{ group.activeCount }} 张
              <span v-if="group.rows.length > group.activeCount" class="card-group__inactive">
                （另有 {{ group.rows.length - group.activeCount }} 张停用）
              </span>
            </h3>
            <table class="data-table">
              <thead>
                <tr>
                  <th style="width: 200px">图片</th>
                  <th>落地页 / 跳转</th>
                  <th style="width: 90px">状态</th>
                  <th style="width: 90px">组内顺序</th>
                  <th class="actions-col">操作</th>
                </tr>
              </thead>
              <tbody>
                <tr
                  v-for="(row, index) in group.rows"
                  :key="row.id"
                  :class="{ 'row--off': !row.is_active }"
                >
                  <td>
                    <img
                      :src="row.image_url"
                      alt="卡片图"
                      class="card-thumb thumb--clickable"
                      @click="openLightbox([row.image_url])"
                    />
                  </td>
                  <td>
                    <div v-if="row.activity_page" class="page-cell">
                      <span
                        class="tag"
                        :class="row.activity_page.enabled ? 'tag--ok' : 'tag--warn'"
                      >
                        {{ row.activity_page.kind === 'STORE' ? '店铺页' : '活动页' }}
                      </span>
                      <span class="page-cell__title">
                        {{ row.activity_page.title }}
                        <span class="mono page-cell__id">{{ row.activity_page.external_id }}</span>
                      </span>
                      <span v-if="!row.activity_page.enabled" class="page-cell__warn">
                        页面已停用：点击会回退到频道列表页
                      </span>
                    </div>
                    <span v-else class="mono">{{ row.link_url || '—' }}</span>
                  </td>
                  <td>
                    <button
                      type="button"
                      class="tag"
                      :class="row.is_active ? 'tag--ok' : 'tag--warn'"
                      @click="toggle(row)"
                    >
                      {{ row.is_active ? '启用中' : '已停用' }}
                    </button>
                  </td>
                  <td class="num">{{ index + 1 }}</td>
                  <td class="actions-col">
                    <button
                      type="button"
                      class="btn btn--sm"
                      :disabled="index === 0 || movingId === row.id"
                      @click="move(row, 'up')"
                    >
                      上移
                    </button>
                    <button
                      type="button"
                      class="btn btn--sm"
                      :disabled="index === group.rows.length - 1 || movingId === row.id"
                      @click="move(row, 'down')"
                    >
                      下移
                    </button>
                    <button type="button" class="btn btn--sm" @click="openEdit(row)">编辑</button>
                    <button type="button" class="btn btn--sm btn--danger" @click="askRemove(row)">
                      删除
                    </button>
                  </td>
                </tr>
              </tbody>
            </table>
          </section>
        </div>
        <EmptyState
          v-else
          :variant="state.error ? 'error' : 'empty'"
          :title="state.error ? '' : '该频道还没有活动卡片'"
          description="频道页对应位置不会显示卡片区。"
          @action="load"
        />
      </div>
    </div>

    <AppModal
      :open="editorOpen"
      :title="editorId ? '编辑活动卡片' : '新增活动卡片'"
      confirm-text="保存"
      :busy="editorBusy"
      @cancel="closeEditor"
      @confirm="saveCard"
    >
      <p class="modal-lead">
        当前频道：<b>{{ channelLabel }}</b>
      </p>

      <ImageUploader
        v-model="editor.image"
        purpose="channel_page_card"
        :max-size-mb="2"
        label="卡片图"
        hint="建议与真站卡片比例一致的横图；仅支持本站上传（本地托管）。"
      />

      <div class="form-grid" style="margin-top: 12px">
        <label class="field">
          <span class="field__label">组序号</span>
          <input
            v-model="editor.groupIndex"
            type="number"
            min="0"
            max="99"
            step="1"
            placeholder="0"
            @change="syncLayoutWithGroup"
          />
          <span class="field__hint">
            从 0 开始；同组卡片聚在一起。填新组号即新建一组，布局随目标组。
          </span>
        </label>
        <label class="field">
          <span class="field__label">布局</span>
          <select v-model="editor.layout">
            <option v-for="option in editorLayoutOptions" :key="option.value" :value="option.value">
              {{ option.label }}
            </option>
          </select>
          <span class="field__hint">
            组级设置：保存后该组所有卡片统一使用此布局，不影响同频道其它组。
          </span>
        </label>
        <label class="field">
          <span class="field__label">落地页（推荐）</span>
          <select v-model="editor.activityPage">
            <option value="">不绑定（走下方跳转链接）</option>
            <option v-for="page in state.pages" :key="page.id" :value="page.id">
              {{ page.kind === 'STORE' ? '店铺页' : '活动页' }} · {{ page.title }}（{{
                page.external_id
              }}）
            </option>
          </select>
          <span class="field__hint">
            绑定后跳转站内 /active/&lt;id&gt;、/store/&lt;id&gt;；同一页面的重复卡只展示一张；
            页面停用时点击回退频道列表页。绑定后下方链接仅作留档。
          </span>
        </label>
        <label class="field">
          <span class="field__label">跳转链接（选填）</span>
          <input v-model="editor.linkUrl" type="text" placeholder="/c/electronics 或 https://…" />
          <span class="field__hint">{{ LINK_RULE_HINT }}未绑定落地页时生效；留空则卡片不可点。</span>
        </label>
        <label class="field">
          <span class="field__label">排序（选填）</span>
          <input
            v-model="editor.sortOrder"
            type="number"
            min="0"
            max="9999"
            placeholder="留空则排到组末"
          />
          <span class="field__hint">组内数字越小越靠前。</span>
        </label>
      </div>

      <label class="checkline" style="margin-top: 12px">
        <input v-model="editor.isActive" type="checkbox" /> 保存后立即启用
      </label>

      <p v-if="editorError" class="notice notice--error">{{ editorError }}</p>
    </AppModal>

    <AppModal
      :open="Boolean(removeTarget)"
      title="确认删除活动卡片"
      confirm-text="确认删除"
      :busy="removing"
      @cancel="closeRemove"
      @confirm="confirmRemove"
    >
      <p class="modal-lead">确定删除这张活动卡片？删除后该频道页立即少一张卡片，此操作不可撤销。</p>
    </AppModal>

    <!-- A2-10 / X2-02：卡片图放大查看 -->
    <ImageLightbox
      v-if="box.open"
      :images="box.images"
      :start-index="box.index"
      @close="box.open = false"
    />
  </section>
</template>

<style scoped>
.thumb--clickable {
  cursor: zoom-in;
}

.channel-toolbar {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  margin-bottom: 12px;
}

.channel-picker {
  display: flex;
  flex-direction: column;
  gap: 6px;
  min-width: 320px;
}

.channel-picker select {
  min-height: 36px;
}

.channel-toolbar__actions {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

/* 组之间留明显间隔（同一频道多组时列表分段阅读）。 */
.card-group + .card-group {
  margin-top: 26px;
  padding-top: 20px;
  border-top: 1px solid var(--border);
}

.card-group__head {
  display: flex;
  align-items: center;
  margin: 0 0 8px;
  font-size: 13px;
  font-weight: 600;
  color: #203555;
}

.card-group__head::before {
  content: '';
  width: 3px;
  height: 13px;
  margin-right: 8px;
  border-radius: 2px;
  background: var(--primary);
}

/* 停用卡不参与前台渲染，张数之外单独用灰色小字注明。 */
.card-group__inactive {
  margin-left: 4px;
  font-size: 11px;
  font-weight: 400;
  color: #8493a9;
}

.card-thumb {
  display: block;
  width: 150px;
  height: 60px;
  object-fit: cover;
  border-radius: 4px;
  border: 1px solid var(--border);
  background: #fff;
}

.page-cell {
  display: flex;
  flex-direction: column;
  gap: 4px;
  align-items: flex-start;
}

.page-cell__title {
  display: block;
  line-height: 1.3;
}

.page-cell__id {
  display: block;
  font-size: 11px;
  color: #8493a9;
  word-break: break-all;
}

.page-cell__warn {
  font-size: 11px;
  color: #b25e02;
}

.row--off {
  opacity: 0.55;
}

.actions-col .btn + .btn {
  margin-left: 6px;
}
</style>
