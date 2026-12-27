<script setup>
defineProps({ space: Object, current: Boolean })
const names = { public: '公共空间', personal: '个人空间', shared: '共享空间' }
</script>

<template>
  <span class="space-name">
    <span :data-testid="current ? 'current-space' : undefined">{{ names[space.kind] }}</span>
    <span class="space-id">#{{ space.workspace_id }}</span>
  </span>
</template>

<style scoped>
.space-name { display: flex; flex-wrap: wrap; gap: 2px 7px; align-items: baseline; min-width: 0; }
.space-id { color: #496960; font-size: 13px; font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
</style>
