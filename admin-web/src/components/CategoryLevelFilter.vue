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
  <div class="category-level-filter">
    <div class="field">
      <span class="field__label">一级分类</span>
      <select aria-label="一级分类" :value="parent" @change="onParentChange">
        <option value="">全部</option>
        <option v-for="item in parentOptions" :key="item.id" :value="item.id">
          {{ categoryLabel(item) }}
        </option>
      </select>
    </div>
    <div class="field">
      <span class="field__label">二级分类</span>
      <select
        aria-label="二级分类"
        :value="child"
        :disabled="!parent"
        @change="onChildChange"
      >
        <option value="">{{ parent ? '全部' : '请先选择一级分类' }}</option>
        <option v-for="item in childOptions" :key="item.id" :value="item.id">
          {{ categoryLabel(item) }}
        </option>
      </select>
    </div>
  </div>
</template>

<style scoped>
.category-level-filter {
  display: flex;
  align-items: flex-end;
  gap: 8px;
  flex-wrap: wrap;
}

.category-level-filter .field {
  margin: 0;
}

.category-level-filter select {
  min-width: 150px;
  max-width: 220px;
}
</style>
