<script setup>
import { FileText } from 'lucide-vue-next'
defineProps({ turn: Object })
defineEmits(['preview'])
</script>

<template>
  <div class="question">
    <p>{{ turn.message }}</p>
    <button v-for="file in turn.attachments" :key="file.file_id" type="button"
      :title="file.name" @click="$emit('preview', { ...file, root_id: turn.root_id })">
      <FileText /><span>{{ file.name }}</span><small>第 {{ file.version }} 版 · 查看</small>
    </button>
  </div>
</template>

<style scoped>
button { gap: 6px; color: #045d4e; font-size: 13px; text-align: left; line-height: 1.5; margin: 7px 0 0; padding: 6px; max-width: 100%; background: #ffffffba; }
button:hover { background: white; }
button span { min-width: 0; overflow-wrap: anywhere; }
small { flex: none; font-size: 12px; }
</style>
