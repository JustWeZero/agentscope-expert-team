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
    </template>
  </p>
</template>
