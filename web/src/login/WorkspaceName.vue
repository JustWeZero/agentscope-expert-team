<script setup>
defineProps({ space: Object, current: Boolean })
const names = { public: '公共空间', personal: '个人空间', shared: '共享空间' }
</script>

<template>
  <span class="space-name">
    <span class="space-label" :title="space.name" :data-testid="current ? 'current-space' : undefined">
      {{ space.kind === 'shared' && space.name ? space.name : names[space.kind] }}
    </span>
    <span class="space-id">#{{ space.workspace_id }}</span>
  </span>
</template>

<style scoped>
.space-name { display: flex; gap: 7px; align-items: baseline; min-width: 0; max-width: 100%; }
.space-label { overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }
.space-id { flex-shrink: 0; }
.space-id { color: #496960; font-size: 13px; font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
</style>
