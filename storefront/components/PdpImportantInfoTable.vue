<template>
  <div class="pdp-important-info">
    <div
      v-for="(table, tableIndex) in tables"
      :key="`${table.title || 'important'}-${tableIndex}`"
      class="pdp-important-info__group"
    >
      <h3 v-if="table.title && tableIndex > 0" class="pdp-important-info__title">
        {{ table.title }}
      </h3>
      <table class="pdp-important-info__table">
        <colgroup>
          <col class="pdp-important-info__col-key" />
          <col class="pdp-important-info__col-value" />
        </colgroup>
        <thead v-if="table.header?.length">
          <tr>
            <th
              v-for="(column, columnIndex) in table.header"
              :key="columnIndex"
              scope="col"
            >
              {{ column }}
            </th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="(row, rowIndex) in table.rows || []" :key="rowIndex">
            <td
              v-for="(cell, cellIndex) in row.cells || []"
              :key="cellIndex"
              :colspan="cellSpan(row, cellIndex)"
            >
              {{ cell }}
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </div>
</template>

<script setup>
// 「重要信息」两列表格（2026-12-03）。数据来自后端
// SpuDetail.important_info_tables：真站原始 <table> 的表头 / 行序 / 跨列，
// 不在前端拆文本。视觉按真站实测：14px/20px、单元格 3px 5px、1px #e4e6eb
// 网格、无表头底色、首列约 30.7%（真站 216 / 703px），表格最宽 703px。
defineProps({
  tables: { type: Array, default: () => [] },
})

function cellSpan(row, index) {
  const spans = Array.isArray(row?.spans) ? row.spans : []
  if (spans[index] && spans[index] > 1) return spans[index]
  if (row?.colspan && (row.cells || []).length === 1) return row.colspan
  return undefined
}
</script>

<style scoped>
.pdp-important-info {
  margin-top: var(--space-4, 16px);
}

.pdp-important-info__group + .pdp-important-info__group {
  margin-top: var(--space-5, 20px);
}

.pdp-important-info__title {
  margin-bottom: var(--space-2, 8px);
  font-size: 16.38px;
  font-weight: 700;
  line-height: 20px;
  color: #1a1a1a;
}

.pdp-important-info__table {
  width: 100%;
  max-width: 703px;
  border-collapse: collapse;
  table-layout: fixed;
  font-size: 14px;
  line-height: 20px;
  color: #1a1a1a;
}

.pdp-important-info__col-key {
  width: 30.7%;
}

.pdp-important-info__col-value {
  width: 69.3%;
}

.pdp-important-info__table th,
.pdp-important-info__table td {
  padding: 3px 5px;
  border: 1px solid #e4e6eb;
  vertical-align: middle;
  white-space: pre-line;
  overflow-wrap: anywhere;
}

.pdp-important-info__table th {
  background: #fff;
  font-weight: 700;
  text-align: center;
}

.pdp-important-info__table td {
  text-align: left;
}

@media (max-width: 767px) {
  .pdp-important-info__table {
    max-width: 100%;
  }

  .pdp-important-info__table th,
  .pdp-important-info__table td {
    padding: 4px 6px;
    font-size: 13px;
    line-height: 19px;
  }
}
</style>
