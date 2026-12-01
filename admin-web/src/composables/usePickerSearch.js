// A-02：可搜索下拉框（AppPicker）+【查询】按钮的统一提交入口。
//
// 缺陷根因：查询按钮读的是「已提交值」（AppPicker 的 v-model，通常是实体 ID），
// 而用户输入只写进了下拉候选 → 点【查询】看起来完全没反应。
// 本 composable 把提交收敛成一处：
//   - readTyped：读输入框当前关键字（AppPicker 暴露的 getQuery）；
//   - applyTyped：把关键字写回页面的筛选状态（原样写，不做去空格等预处理，A-01/G-05）；
//   - run：发请求（通常是 load(true)）；
//   - searching：查询期间为 true，连点只发一次（按钮同时置灰）。
// 选中下拉候选项时不走这里——AppPicker 的 change 事件本身就已经带上了选中值。
import { ref } from 'vue'

export function usePickerSearch({ readTyped, applyTyped, run }) {
  const searching = ref(false)

  async function submit() {
    if (searching.value) return
    searching.value = true
    try {
      const typed = readTyped ? readTyped() : null
      if (typed !== null && typed !== undefined) applyTyped?.(typed)
      await run()
    } finally {
      searching.value = false
    }
  }

  return { searching, submit }
}
