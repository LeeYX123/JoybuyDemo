<script setup>
// 迭代文档07 C-09：列表页首屏统一骨架屏。
//
// 用法（订单列表 / 消息列表 / 搜索结果 / 相关推荐都复用它）：
//   <SkeletonList v-if="pending" :rows="3" variant="order" />
//   <div v-else>…真实内容…</div>
//
// 设计约束：每一行有**固定行高 + 固定块尺寸**，骨架与真实卡片的占位高度一致，
// 数据回来后不产生布局跳动（先骨架后内容时页面不"抖"）。
const props = defineProps({
  // order：订单卡（标题行 + 图 + 两行文本）；product：商品卡（图 + 标题 + 价格）；
  // text：纯文本行（消息/通知）。
  variant: {
    type: String,
    default: 'order',
    validator: (value) => ['order', 'product', 'text'].includes(value),
  },
  rows: { type: Number, default: 3 },
  // 无障碍：默认隐藏（纯装饰），需要朗读时由调用方给 sr-only 文案。
  label: { type: String, default: '' },
})

const count = Array.from({ length: Math.max(1, props.rows) })
</script>

<template>
  <div
    class="skeleton-list"
    :class="`skeleton-list--${variant}`"
    aria-hidden="true"
    data-testid="skeleton-list"
  >
    <span v-if="label" class="visually-hidden">{{ label }}</span>
    <div v-for="(_, index) in count" :key="index" class="skeleton-row">
      <span v-if="variant !== 'text'" class="sk sk--thumb" />
      <span class="skeleton-row__body">
        <span class="sk sk--line sk--line-lg" />
        <span class="sk sk--line" />
        <span v-if="variant === 'order'" class="sk sk--line sk--line-sm" />
      </span>
      <span v-if="variant === 'product'" class="sk sk--price" />
    </div>
  </div>
</template>

<style scoped>
.skeleton-list {
  display: flex;
  flex-direction: column;
  gap: var(--space-3, 12px);
}

.skeleton-row {
  display: flex;
  gap: var(--space-3, 12px);
  /* 固定行高：与真实卡片一致，避免骨架 → 内容时跳动。 */
  min-height: 96px;
  padding: var(--space-3, 12px);
  border: 1px solid var(--colour-border-subtle, #f0f1f2);
  border-radius: var(--radius-md, 8px);
  background: var(--colour-surface, #fff);
}

.skeleton-list--text .skeleton-row {
  min-height: 56px;
}

.skeleton-list--product .skeleton-row {
  min-height: 132px;
}

.skeleton-row__body {
  display: flex;
  flex: 1;
  flex-direction: column;
  gap: 8px;
  min-width: 0;
  padding-top: 2px;
}

.sk {
  display: block;
  border-radius: var(--radius-sm, 4px);
  background: linear-gradient(
    100deg,
    var(--colour-surface-muted, #f5f6fa) 40%,
    var(--colour-border, #e5e7eb) 50%,
    var(--colour-surface-muted, #f5f6fa) 60%
  );
  background-size: 200% 100%;
  animation: skeleton-shimmer 1.4s ease infinite;
}

.sk--thumb {
  flex: none;
  width: 72px;
  height: 72px;
  border-radius: var(--radius-md, 8px);
}

.skeleton-list--product .sk--thumb {
  width: 96px;
  height: 96px;
}

.sk--line {
  width: 100%;
  height: 12px;
}

.sk--line-lg {
  width: 45%;
  height: 16px;
}

.sk--line-sm {
  width: 30%;
  height: 12px;
}

.sk--price {
  flex: none;
  align-self: flex-end;
  width: 56px;
  height: 18px;
}

@keyframes skeleton-shimmer {
  from {
    background-position: 120% 0;
  }

  to {
    background-position: -80% 0;
  }
}

@media (prefers-reduced-motion: reduce) {
  .sk {
    animation: none;
  }
}

.visually-hidden {
  position: absolute;
  width: 1px;
  height: 1px;
  overflow: hidden;
  clip: rect(0 0 0 0);
  white-space: nowrap;
}
</style>
