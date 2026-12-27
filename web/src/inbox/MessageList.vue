<script setup>
import { computed } from 'vue'
import { Check, MailOpen, Reply } from 'lucide-vue-next'
import Results from '../results/Results.vue'
import { stamp } from '../files/useFiles'
import { label, labels } from './messages'

const props = defineProps({ messages: Array, request: Function, busy: Boolean })
defineEmits(['respond', 'mark', 'expired'])
const replied = computed(() => new Set(props.messages.filter(item => item.in_reply_to).map(item => item.in_reply_to)))
</script>

<template>
  <div class="agent-empty" v-if="!busy && !messages.length">
    <MailOpen /><strong>暂无任务消息</strong>
    <span>可发送定向请求，或为任务添加订阅者。用户待答问题仍在对话页的“待答”中处理。</span>
  </div>
  <ol v-else class="messages" aria-label="任务消息列表">
    <li v-for="item in messages" :key="item.id" :data-message-id="item.id">
      <div class="summary">
        <strong>{{ labels[item.kind] }} #{{ item.id }}</strong>
        <span v-if="item.in_reply_to">回复请求 #{{ item.in_reply_to }}</span>
        <span v-if="item.follow_up_id">跟进 #{{ item.follow_up_id }}</span>
        <span v-if="item.read_at">已读</span><span class="unread" v-else>未读</span>
      </div>
      <p class="message-text" v-if="item.kind !== 'result'">{{ item.message }}</p>
      <template v-else-if="item.result_ref">
        <p>成果 #{{ item.result_ref.ref }} · 第 {{ item.result_ref.version }} 版</p>
        <Results :root="item.result_ref.root_id" :reference="item.result_ref" :request="request"
          @expired="$emit('expired')" />
      </template>
      <div class="route">
        <span>发自 {{ label(item.source) }}</span>
        <span>送至 {{ label(item.recipient) }}</span>
      </div>
      <div class="meta">
        <span>发送 {{ stamp(item.sent_at) }}</span>
        <span v-if="item.received_at">接收 {{ stamp(item.received_at) }}</span>
        <span v-if="item.read_at">已读 {{ stamp(item.read_at) }}</span>
      </div>
      <div class="actions">
        <button v-if="!item.read_at" :disabled="busy" @click="$emit('mark', item)"><Check />标为已读</button>
        <button v-if="item.kind === 'request' && !replied.has(item.id)" :disabled="busy" @click="$emit('respond', item)">
          <Reply />回复请求
        </button>
      </div>
    </li>
  </ol>
</template>

<style scoped>
.messages { list-style: none; padding: 0; margin: 12px 0; }
li { border-top: 1px solid var(--border); padding: 18px 0 10px; overflow-wrap: anywhere; }
.summary, .meta, .actions { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 14px; }
.summary { font-size: 14px; }
.summary strong { margin-right: auto; font-size: 15px; }
.unread { font-weight: 600; color: var(--accent); }
.unread::before { content: ''; display: inline-block; width: 7px; height: 7px; border-radius: 50%; background: var(--accent); margin-right: 6px; }
.route, .meta { color: var(--secondary); font-size: 13px; }
.route { display: grid; gap: 4px; }
.meta { margin-top: 8px; font-size: 12px; }
.actions { justify-content: flex-end; color: var(--accent); }
.actions button { margin-top: 6px; }
p { margin: 12px 0; line-height: 1.65; }
.message-text { white-space: pre-wrap; max-height: 30dvh; overflow-y: auto; }
</style>
