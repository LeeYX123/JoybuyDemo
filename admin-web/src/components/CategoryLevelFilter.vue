<script setup>
import { computed } from 'vue'

import { childCategoryOptions, parentCategoryOptions } from '@/lib/productPoolCategories'

// A-08：活动商品 / 全部商品两个 tab 共用的一级 + 二级分类联动筛选。
// 一级选「全部」时二级禁用（没有父类目就没有可选的子类目）。
const props = defineProps({
  categories: { type: Array, default: () => [] },
  parent: { type: String, default: '' },
  child: { type: String, default: '' },
})

const emit = defineEmits(['update:parent', 'update:child', 'change'])

const parentOptions = computed(() => parentCategoryOptions(props.categories))
const childOptions = computed(() => childCategoryOptions(props.categories, props.parent))

function categoryLabel(item) {
  return item.name_zh || item.name_en || item.name || item.id
}

function onParentChange(event) {
  const value = event.target.value
  emit('update:parent', value)
  // 换一级时必须清空二级，否则会带着旧一级的子类目去查新一级。
  emit('update:child', '')
  emit('change')
}

function onChildChange(event) {
  emit('update:child', event.target.value)
  emit('change')
}
</script>

<template>
  <!-- 2026-12-03：与【商品池管理】的两个品类下拉保持完全一致——不再套 .field
       （标签在上会抬高整行），直接作为 .toolbar 的 flex 子项，高度/宽度/间距
       全部沿用 admin.css 的 .toolbar select 规则。语义靠 aria-label + title。 -->
  <select
    class="category-level-filter__parent"
    aria-label="一级分类"
    title="先选一级分类，可直接查询该分类下全部商品"
    :value="parent"
    @change="onParentChange"
  >
    <option value="">全部品类</option>
    <option v-for="item in parentOptions" :key="item.id" :value="item.id">
      {{ categoryLabel(item) }}
    </option>
  </select>
  <select
    class="category-level-filter__child"
    aria-label="二级分类"
    title="可选：在已选一级分类下再按二级分类筛选"
    :value="child"
    :disabled="!parent || !childOptions.length"
    @change="onChildChange"
  >
    <option value="">{{ parent ? '全部' : '请先选择一级分类' }}</option>
    <option v-for="item in childOptions" :key="item.id" :value="item.id">
      {{ categoryLabel(item) }}
    </option>
  </select>
</template>

<style scoped>
/* 只约束自身：宽度与商品池同排下拉一致（160px 起），不覆盖 .toolbar select 的
   高度 / 内边距 / 字号，保证两个页面看起来是同一套控件。 */
.category-level-filter__parent,
.category-level-filter__child {
  min-width: 160px;
}
</style>
