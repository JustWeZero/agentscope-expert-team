<script setup>
import { computed } from 'vue'
const props = defineProps({ context: Object, limit: Number })
const capacity = computed(() => props.context?.limit ?? props.limit)
const used = computed(() => props.context ? props.context.used : 0)
const percent = computed(() => capacity.value && used.value != null
  ? Math.round(1000 * used.value / capacity.value) / 10 : null)
const fmt = n => n == null ? '未知' : n.toLocaleString('en-US')
</script>

<template>
  <div data-testid="context" class="meter" :class="{ full: percent >= 70 }"
    title="占用按最近一次成功答复的输入与输出计算。累计为供应商已报告的用量。输入达到 40% 后后台整理历史，60% 优先处理，70% 可在推理前压缩。原文保留。">
    <span class="window">
      <svg aria-hidden="true" viewBox="0 0 20 20">
        <circle cx="10" cy="10" r="8" stroke="#dfeae6" />
        <circle v-if="percent != null" cx="10" cy="10" r="8" pathLength="100"
          :stroke-dasharray="Math.min(percent,100) + ' 100'" stroke="currentColor" />
      </svg>
      上下文 {{ fmt(used) }} / {{ fmt(capacity) }} Token
      <b v-if="percent != null">{{ percent }}%</b>
    </span>
    <span v-if="context && context.cumulative == null">累计用量未知</span>
    <span v-else>累计{{ context?.partial ? '已知' : '' }} {{ fmt(context?.cumulative ?? 0) }} Token</span>
    <span v-if="context?.compressing">正在压缩上下文…</span>
    <span v-else-if="percent >= 70">续问时自动压缩</span>
    <span v-else-if="context?.compressions">已压缩上下文 · 原文保留</span>
  </div>
</template>

<style scoped>
.meter, .window { display: flex; gap: 6px; align-items: center; }
.meter { color: #526e68; font-size: 12px; padding: 0 5px; gap: 5px 14px; font-variant-numeric: tabular-nums; flex-wrap: wrap; }
.window { margin-right: auto; }
svg { flex: none; width: 16px; height: 16px; stroke-width: 3px; fill: none; transform: rotate(-90deg); }
svg, b { color: var(--accent); }
.full svg, .full b { color: #97600c; }
@media (max-width: 480px) { .meter { font-size: 11px; padding: 0; gap: 4px 8px; } }
</style>
