<script setup>
// 管理端统一空态组件（需求文档05 S2-15 / X2-03）。
// 四态分明：empty（无数据）/ filtered（筛选后无结果）/ error（加载失败）/
// loading 由调用方自行渲染骨架，不要用本组件冒充。
// 用法：<EmptyState variant="filtered" @action="clearFilters" />
defineProps({
  variant: {
    type: String,
    default: 'empty', // empty | filtered | error
  },
  // 覆盖默认文案时传，例如「还没有提现申请」
  title: { type: String, default: '' },
  description: { type: String, default: '' },
  actionText: { type: String, default: '' },
  compact: { type: Boolean, default: false },
})
const emit = defineEmits(['action'])

const DEFAULTS = {
  empty: { title: '暂无数据', description: '', action: '' },
  filtered: { title: '没有符合条件的数据', description: '换个筛选条件试试。', action: '清除筛选' },
  error: { title: '加载失败', description: '请稍后重试。', action: '重新加载' },
}

function text(kind) {
  return DEFAULTS[kind] || DEFAULTS.empty
}
</script>

<template>
  <div class="empty-state" :class="{ 'empty-state--compact': compact }" :data-variant="variant">
    <svg class="empty-state__icon" viewBox="0 0 64 64" aria-hidden="true">
      <rect x="8" y="18" width="48" height="30" rx="6" fill="none" stroke="currentColor" stroke-width="2" />
      <path d="M8 30h12l4 6h16l4-6h12" fill="none" stroke="currentColor" stroke-width="2" />
      <path
        v-if="variant === 'error'"
        d="M32 22v10"
        stroke="currentColor"
        stroke-width="2.4"
        stroke-linecap="round"
      />
      <circle v-if="variant === 'error'" cx="32" cy="38" r="1.6" fill="currentColor" />
    </svg>
    <p class="empty-state__title">{{ title || text(variant).title }}</p>
    <p v-if="description || text(variant).description" class="empty-state__desc">
      {{ description || text(variant).description }}
    </p>
    <button
      v-if="actionText || text(variant).action"
      type="button"
      class="empty-state__action"
      @click="emit('action')"
    >
      {{ actionText || text(variant).action }}
    </button>
  </div>
</template>

<style scoped>
.empty-state {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 6px;
  padding: 44px 16px;
  text-align: center;
  color: var(--muted, #78869a);
}

.empty-state--compact {
  padding: 22px 12px;
}

.empty-state__icon {
  width: 54px;
  height: 54px;
  color: #c3cddd;
}

.empty-state__title {
  margin: 4px 0 0;
  font-size: 14px;
  font-weight: 600;
  color: var(--ink, #18263b);
}

.empty-state__desc {
  margin: 0;
  font-size: 12px;
  color: var(--muted, #78869a);
}

.empty-state__action {
  margin-top: 8px;
  padding: 6px 14px;
  border: 1px solid var(--border, #e2e8f0);
  border-radius: 6px;
  background: #fff;
  color: var(--ink, #18263b);
  font-size: 12px;
  cursor: pointer;
}

.empty-state__action:hover {
  border-color: var(--primary, #2563eb);
  color: var(--primary, #2563eb);
}
</style>
