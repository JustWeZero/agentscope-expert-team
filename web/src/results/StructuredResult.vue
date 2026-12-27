<script setup>
import { computed } from 'vue'
const props = defineProps({ kind: String, text: String })
const data = computed(() => {
  if (!['table', 'bar'].includes(props.kind)) return
  try {
    const doc = JSON.parse(props.text)
    if (doc?.version === 1 && doc.kind === props.kind && Array.isArray(doc.columns) && Array.isArray(doc.rows)
      && doc.rows.every(row => Array.isArray(row) && row.length === doc.columns.length)) return doc
  } catch { return }
})
const bars = computed(() => {
  if (data.value?.kind !== 'bar') return
  const values = data.value.rows.map(row => row[1])
  if (!values.every(Number.isFinite)) return
  const low = Math.min(0, ...values)
  const high = Math.max(0, ...values)
  const width = high - low || 1
  return data.value.rows.map(([label, value]) => ({
    label, value, left: 100 * (Math.min(0, value) - low) / width, width: 100 * Math.abs(value) / width,
  }))
})
</script>

<template>
  <figure v-if="bars">
    <figcaption>{{ data.columns.join(' · ') }}</figcaption>
    <div v-for="(row, i) in bars" :key="i" class="bar">
      <span>{{ row.label }}</span>
      <div class="axis"><i :class="{ negative: row.value < 0 }" :style="{ left: row.left + '%', width: row.width + '%' }" /></div>
      <strong>{{ row.value }}</strong>
    </div>
  </figure>
  <div class="table-wrap" v-else-if="data?.kind === 'table'">
    <table aria-label="成果数据">
      <thead><tr><th v-for="(c, i) in data.columns" :key="i" scope="col">{{ c }}</th></tr></thead>
      <tbody><tr v-for="(row, i) in data.rows" :key="i"><td v-for="(c, j) in row" :key="j">{{ c ?? '—' }}</td></tr></tbody>
    </table>
  </div>
  <pre v-else>{{ text }}</pre>
</template>

<style scoped>
figure, pre, .table-wrap { margin: 16px 0; background: #f5f8f7; border-radius: 12px; padding: 18px; }
pre { white-space: pre-wrap; word-break: break-word; font: 14px/1.7 ui-monospace, monospace; }
figcaption { margin-bottom: 16px; color: var(--secondary); }
.bar { display: grid; align-items: center; grid-template-columns: minmax(64px, 20%) 1fr minmax(48px, auto); gap: 12px; }
.bar + .bar { margin-top: 12px; }
.bar strong { font-variant-numeric: tabular-nums; text-align: right; }
.axis { height: 18px; position: relative; background: #e7eeec; border-radius: 4px; }
i { position: absolute; inset-block: 0; border-radius: 4px; background: var(--accent); }
.negative { background: #bc5d32; }
.table-wrap { overflow-x: auto; padding: 0; }
table { width: 100%; border-collapse: collapse; text-align: left; }
th, td { padding: 12px 16px; min-width: 96px; border-bottom: 1px solid var(--border); }
th { background: #e2f1ec; }
tbody tr:last-child td { border: 0; }
</style>
