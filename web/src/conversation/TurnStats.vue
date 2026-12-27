<script setup>
import { Check } from 'lucide-vue-next'
defineProps({ stats: Object })
</script>

<template>
  <p class="activity stats" data-testid="stats">
    <Check />已完成
    <template v-if="stats">
      <span>用时 {{ (stats.elapsed_ms / 1000).toFixed(2) }} 秒</span>
      <span v-if="stats.input_tokens != null && stats.output_tokens != null">
        {{ stats.input_tokens + stats.output_tokens }} Token（输入 {{ stats.input_tokens }} · 输出 {{ stats.output_tokens }}）
      </span>
      <span v-else>未返回 Token 用量</span>
      <span v-if="stats.output_tokens" title="本轮模型请求总用时除以总输出 Token 数，含摘要和首字等待">
        平均 {{ (stats.elapsed_ms / stats.output_tokens).toFixed(1) }} 毫秒/输出 Token
      </span>
    </template>
  </p>
</template>
