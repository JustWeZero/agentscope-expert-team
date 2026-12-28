<script setup>
import { scopes } from './definition'
defineProps({ summary: Object })
const labels = { text: '文本', image: '图片', audio: '音频', video: '视频' }
</script>

<template>
  <dl class="access-list">
    <template v-if="summary.purpose"><dt>用途</dt><dd>{{ summary.purpose }}</dd></template>
    <template v-if="summary.capabilities">
      <dt>可用能力</dt><dd>{{ summary.capabilities.join('、') || '未配置' }}</dd>
    </template>
    <template v-for="(title, key) in scopes" :key="key">
      <dt>{{ title }}</dt>
      <dd>{{ summary[key].map(value => key === 'modalities' ? labels[value] || value : value).join('、') || '无' }}</dd>
    </template>
  </dl>
</template>

<style scoped>
.access-list { margin: 0; display: grid; gap: 8px 14px; grid-template-columns: auto minmax(0, 1fr); font-size: 13px; line-height: 1.6; }
dt { color: var(--secondary); }
dd { overflow-wrap: anywhere; margin: 0; }
</style>
