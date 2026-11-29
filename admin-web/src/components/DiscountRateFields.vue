<script setup>
// 折扣 / 活动商品折扣的共享输入区（文档 04 M05 v1.1）。
//
// 入驻审核弹窗与「编辑商家」弹窗都用这一个组件：标签、必填标记、提示文案、
// 校验错误展示完全一致（校验函数在 @/lib/discountRate）。
// 语义是「成本价减免百分比」：折扣 20 → 成本价 = 零售价 × 80%，顾客价不变。
const props = defineProps({
  discount: { type: String, default: '' },
  activity: { type: String, default: '' },
  discountError: { type: String, default: '' },
  activityError: { type: String, default: '' },
  idPrefix: { type: String, default: 'discount' },
})

const emit = defineEmits(['update:discount', 'update:activity'])
</script>

<template>
  <div class="field">
    <label :for="`${props.idPrefix}-rate`">折扣（%，必填，成本价减免）</label>
    <input
      :id="`${props.idPrefix}-rate`"
      :value="props.discount"
      type="number"
      step="0.01"
      min="0.01"
      max="100"
      placeholder="如 20（成本价 = 零售价 × 80%）"
      @input="emit('update:discount', $event.target.value)"
    />
    <span v-if="props.discountError" class="field__error">{{ props.discountError }}</span>
    <span class="field__hint">
      必填，取值范围 0 &lt; 折扣 ≤ 100（两位小数）。成本价 = 零售价 × (1 − 折扣%)，
      顾客看到的零售价不变。例：零售 3599、折扣 20% → 3599 × 80% = 2879.20。
    </span>
  </div>
  <div class="field">
    <label :for="`${props.idPrefix}-activity`">活动商品折扣（%，必填，成本价减免）</label>
    <input
      :id="`${props.idPrefix}-activity`"
      :value="props.activity"
      type="number"
      step="0.01"
      min="0.01"
      max="100"
      placeholder="如 30（活动商品成本价 = 零售价 × 70%）"
      @input="emit('update:activity', $event.target.value)"
    />
    <span v-if="props.activityError" class="field__error">{{ props.activityError }}</span>
    <span class="field__hint">
      必填，取值范围 0 &lt; 折扣 ≤ 100。仅对活动商品生效，优先于普通折扣，同一套公式。
    </span>
  </div>
</template>
