<script setup>
import { MessageSquare } from 'lucide-vue-next'
import RecentActions from './RecentActions.vue'

defineProps({ recent: Array, current: String, disabled: Boolean, request: Function })
const emit = defineEmits(['navigate', 'changed', 'expired'])
</script>

<template>
  <div class="sidebar-scroll">
    <h2>最近对话</h2>
    <nav aria-label="最近对话">
      <p v-if="!recent.length" class="hint">还没有对话</p>
      <div v-for="item of recent" :key="item.conversation_id" class="recent-row"
        :class="{ current: item.conversation_id === current }">
        <button :disabled="disabled" :title="item.title" :aria-label="item.title"
          :aria-current="item.conversation_id === current ? 'page' : undefined"
          @click="emit('navigate', item.root_id, item.conversation_id)">
          <MessageSquare /><span>{{ item.title }}</span><i v-if="item.state === 'active'" aria-label="进行中" />
        </button>
        <RecentActions :item="item" :disabled="disabled" :request="request"
          @changed="emit('changed', $event)" @expired="emit('expired')" />
      </div>
    </nav>
    <div class="identity"><slot /></div>
  </div>
</template>

<style scoped>
.sidebar-scroll {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  overscroll-behavior: contain;
  scrollbar-width: thin;
  scrollbar-color: #b8cdc7 transparent;
  margin: 0 -10px;
  padding: 0 10px 8px;
}
.identity {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  border-top: 1px solid #dce6e3;
  margin-top: 16px;
  padding-top: 8px;
}
</style>
