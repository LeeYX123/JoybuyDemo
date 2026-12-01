<script setup>
// SearchInput（需求 07 A-02）：全站统一的「输入 + 查询」文本框。
//
// 缺陷背景：搜索框把「输入中的草稿」和「已提交的筛选值」混成一个字段时，
// 只要存在下拉候选，输入就只写候选、不写已提交值，点【查询】读到旧值 → 看起来没反应。
// 这里把两者拆开：
//   - draft：输入框当前内容，输入即写；
//   - modelValue：已提交值，只在回车 / 点【查询】/ 点清空时回写父组件并发 search 事件。
// 规则落地（A-02 第 1/2/4/5 条）：
//   1. 点【查询】一律用输入框当前值发请求，下拉候选不参与；
//   2. 回车与点【查询】等价；
//   4. loading 期间按钮禁用并显示「查询中…」，连点只发一次（同 tick 内也算一次）；
//   5. 清空输入后点【查询】= 以空值查询（父组件据此清掉该筛选项并拉第一页）。
// debounce > 0 时输入即防抖触发查询（用于「边输边搜」的卡片列表，不给按钮）。
import { onBeforeUnmount, ref, watch } from 'vue'

const props = defineProps({
  modelValue: { type: String, default: '' },
  placeholder: { type: String, default: '输入关键字搜索' },
  loading: { type: Boolean, default: false },
  buttonText: { type: String, default: '查询' },
  showButton: { type: Boolean, default: true },
  debounce: { type: Number, default: 0 },
  inputId: { type: String, default: '' },
  // 输入框宽度：工具条里给个上限，别把后面的按钮挤下去。
  inputStyle: { type: [String, Object], default: '' },
})

const emit = defineEmits(['update:modelValue', 'search', 'input'])

const draft = ref(props.modelValue || '')
const inputEl = ref(null)
let timer = null

// 父组件重置筛选（如【重置】按钮把 q 清空）时同步输入框；输入中的草稿不等它。
watch(
  () => props.modelValue,
  (value) => {
    if (value === draft.value) return
    draft.value = value || ''
  },
)

function clearTimer() {
  if (timer) {
    clearTimeout(timer)
    timer = null
  }
}

function fire() {
  const value = draft.value
  emit('update:modelValue', value)
  emit('search', value)
}

function submit() {
  clearTimer()
  if (props.loading) return
  fire()
}

function onInput(event) {
  draft.value = event.target.value
  emit('input', draft.value)
  if (props.debounce > 0) {
    clearTimer()
    timer = setTimeout(() => {
      timer = null
      if (props.loading) return
      fire()
    }, props.debounce)
  }
}

function clearDraft() {
  draft.value = ''
  emit('input', '')
  submit()
  inputEl.value?.focus()
}

// 选中下拉候选后回填输入框（A-02 第 3 条：回填 + 立即查询由父组件同一次调用完成）。
function setValue(value) {
  draft.value = value || ''
}

onBeforeUnmount(clearTimer)

defineExpose({ submit, clearDraft, setValue, focus: () => inputEl.value?.focus() })
</script>

<template>
  <div class="search-input">
    <div class="search-input__box">
      <input
        :id="inputId || undefined"
        ref="inputEl"
        type="text"
        :value="draft"
        :placeholder="placeholder"
        :style="inputStyle"
        autocomplete="off"
        @input="onInput"
        @keyup.enter="submit"
      />
      <button
        v-if="draft"
        type="button"
        class="search-input__clear"
        aria-label="清空搜索"
        @click="clearDraft"
      >
        ×
      </button>
    </div>
    <button
      v-if="showButton"
      type="button"
      class="btn"
      :disabled="loading"
      @click="submit"
    >
      {{ loading ? '查询中…' : buttonText }}
    </button>
  </div>
</template>

<style scoped>
.search-input {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}

/* 与 .toolbar input 同高（35px），圆角/边框沿用工具条风格。 */
.search-input__box {
  position: relative;
  display: flex;
  min-width: 220px;
  flex: 1 1 240px;
}

.search-input__box input {
  width: 100%;
  padding-right: 26px;
}

.search-input__clear {
  position: absolute;
  right: 6px;
  top: 50%;
  transform: translateY(-50%);
  padding: 0 2px;
  border: 0;
  background: none;
  color: #8493a9;
  font-size: 14px;
  line-height: 1;
  cursor: pointer;
}

.search-input__clear:hover {
  color: var(--red, #dc2638);
}
</style>
