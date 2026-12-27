<script setup>
defineProps({ row: Object })
const count = value => value == null ? '未知' : value.toLocaleString('zh-CN')
</script>

<template>
  <dl class="counts" aria-label="词元明细">
    <div><dt>输入</dt><dd>{{ count(row.input_tokens) }}</dd></div>
    <div><dt>其中缓存</dt><dd>{{ count(row.cached_tokens) }}</dd></div>
    <div><dt>输出</dt><dd>{{ count(row.output_tokens) }}</dd></div>
    <div><dt>其中推理</dt><dd>{{ count(row.reasoning_tokens) }}</dd></div>
  </dl>
</template>

<style scoped>
.counts { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); margin: 0; gap: 10px; }
dt { color: var(--secondary); font-size: 13px; }
dd { margin: 4px 0 0; font-size: 16px; font-weight: 550; overflow-wrap: anywhere; }
@media (max-width: 380px) { .counts { grid-template-columns: repeat(2, minmax(0, 1fr)) } }
</style>
