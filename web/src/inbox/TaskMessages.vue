<script setup>
import { ref } from 'vue'
import { ArrowRight, Mail, RefreshCw, Send, X } from 'lucide-vue-next'
import WorkspaceName from '../login/WorkspaceName.vue'
import MessageList from './MessageList.vue'
import { label, token } from './messages'
import { useMessages } from './useMessages'

const props = defineProps({ space: Object, root: String, request: Function, disabled: Boolean })
const emit = defineEmits(['expired'])
const dialog = ref()
const tabs = { inbox: '收件箱', send: '发送消息', subscriptions: '订阅' }
const { tab, messages, cursors, next, filter, targets, more, subscriptions, busy, error, status,
  sourceKey, recipientKey, recipientMode, kind, text, reply, pending, source, recipient, destinations, body,
  open, close, refresh, loadMore, filterBy, turnPage, switchTab, changeSource, respond, send, mark, subscribe, remove
} = useMessages(props, emit, dialog)
</script>

<template>
  <button class="space" :disabled="disabled" aria-haspopup="dialog" @click="open"><Mail />任务消息</button>
  <Teleport to="body">
    <dialog class="agent-center message-center" ref="dialog" aria-labelledby="messages-title" @cancel.prevent="close()">
      <header class="agent-heading">
        <div class="agent-heading-title">
          <h2 id="messages-title">任务消息</h2>
          <div class="agent-scope"><WorkspaceName :space="space" /></div>
        </div>
        <button aria-label="刷新任务消息" :disabled="busy" @click="refresh"><RefreshCw :class="{ spinner: busy }" /></button>
        <button aria-label="关闭任务消息" :disabled="busy" @click="close()"><X /></button>
      </header>
      <div class="segments">
        <button v-for="(title, name) in tabs" :key="name" :aria-pressed="tab === name"
          :disabled="busy || !!pending" @click="switchTab(name)">{{ title }}</button>
      </div>
      <p v-if="error" class="error" role="alert">{{ error }}</p>
      <p v-else-if="status" class="notice" role="status">{{ status }}</p>
      <div class="agent-body" :aria-busy="busy">
        <template v-if="tab === 'inbox'">
          <label class="first">查看收发记录
            <select :value="filter" :disabled="busy" @change="filterBy($event.target.value)">
              <option value="">当前空间的全部任务</option>
              <option v-for="row in targets" :key="row.root_id" :value="row.root_id" :disabled="!row.available">
                #{{ row.root_id }} · {{ row.name }}
              </option>
            </select>
          </label>
          <MessageList :messages="messages" :request="request" :busy="busy" @mark="mark" @respond="respond"
            @expired="close(true); emit('expired')" />
          <div v-if="next || cursors.length > 1" class="line">
            <button :disabled="busy || cursors.length === 1" @click="turnPage(false)">上一页</button>
            <span>第 {{ cursors.length }} 页</span>
            <button :disabled="busy || !next" @click="turnPage(true)">下一页</button>
          </div>
        </template>
        <template v-else>
          <p v-if="!busy && !error && !targets.length" class="explanation">暂无可用任务。请先在对话页发起任务。</p>
          <div v-if="tab === 'send' && kind === 'reply'" class="response">
            <h3>回复请求 #{{ reply.id }}</h3>
            <p>发自 {{ label(reply.recipient) }}</p>
            <p>送至 {{ label(reply.source) }}</p>
            <p class="explanation">此回复只关联原请求，不会代替用户补答。</p>
            <button :disabled="busy || !!pending" @click="kind = 'request'; reply = undefined; recipientKey = ''">取消关联</button>
          </div>
          <template v-else>
            <label class="first">来源任务
              <select :disabled="busy || !!pending" :value="sourceKey" @change="changeSource($event.target.value)">
                <option value="">选择来源任务</option>
                <option v-for="row in targets" :key="row.root_id" :value="token(row)" :disabled="!row.available">
                  #{{ row.root_id }} · {{ row.name }}{{ row.available ? '' : ' · 不可用' }}
                </option>
              </select>
            </label>
            <p v-if="source" class="explanation">{{ label(source) }}</p>
            <label v-if="tab === 'send'">发送方式
              <select v-model="kind" :disabled="busy || !!pending">
                <option value="request">定向请求</option>
                <option value="publish">发布给订阅者</option>
              </select>
            </label>
            <template v-if="tab === 'subscriptions' || kind === 'request'">
              <label>接收任务
                <select v-model="recipientKey" :disabled="busy || !!pending || !source?.available">
                  <option value="">选择接收任务</option>
                  <option v-for="row in destinations" :key="row.root_id" :value="token(row)" :disabled="!row.available">
                    #{{ row.root_id }} · {{ row.name }}{{ row.available ? '' : ' · 不可用' }}
                  </option>
                </select>
              </label>
              <p v-if="recipient" class="explanation">{{ label(recipient) }}</p>
            </template>
          </template>
          <p v-if="!pending && !busy && ((sourceKey && !source?.available) || (recipientKey && !recipient?.available))"
            class="explanation stale" role="alert">原任务或尝试已变化，请核对任务后重新选择。</p>
          <form v-if="tab === 'send'" @submit.prevent="send">
            <label>消息内容
              <textarea v-model="text" rows="5" maxlength="32000" required :readonly="busy || !!pending" />
            </label>
            <p class="explanation">消息不会创建任务依赖。用户待答问题请在对话页处理。</p>
            <div class="line">
              <span>{{ text.length }} / 32000</span>
              <button class="solid" :disabled="busy || (!body && !pending)">
                <Send />{{ pending ? '按原键重试' : kind === 'reply' ? '发送回复' : kind === 'request' ? '发送请求' : '发布消息' }}
              </button>
            </div>
          </form>
          <template v-else>
            <label>投递方式
              <select v-model="recipientMode" :disabled="busy">
                <option value="passive">仅收取消息</option>
                <option value="follow">开启跟进</option>
              </select>
            </label>
            <p class="explanation">接收任务默认只收取消息。开启跟进后，系统会合并完成通知，已读消息不会再次触发跟进。</p>
            <div class="line">
              <button class="solid" :disabled="busy || !source?.available || !recipient?.available" @click="subscribe()">
                <ArrowRight />保存订阅
              </button>
            </div>
            <h3>接收此任务消息的订阅者</h3>
            <p v-if="!source" class="explanation">选择来源任务后可查看订阅。</p>
            <p v-else-if="!subscriptions.length && !busy" class="explanation">尚无订阅者。</p>
            <div class="subscriber" v-for="row in subscriptions" :key="token(row.recipient)" :data-recipient="row.recipient.root_id">
              <p>{{ label(row.recipient) }}</p>
              <div class="line">
                <strong>{{ row.mode === 'passive' ? '仅收取消息' : '已开启跟进' }}</strong>
                <button :disabled="busy" @click="subscribe(row.recipient, row.mode === 'passive' ? 'follow' : 'passive')">
                  {{ row.mode === 'passive' ? '开启跟进' : '改为仅收取' }}
                </button>
                <button :disabled="busy" @click="remove(row)">取消订阅</button>
              </div>
            </div>
          </template>
        </template>
        <button v-if="more" :disabled="busy" @click="loadMore">更多任务</button>
      </div>
    </dialog>
  </Teleport>
</template>

<style scoped>
.message-center { width: min(756px, 94vw); height: min(746px, 92dvh); }
.segments { margin: 16px var(--pad) 0; }
.agent-body { font-size: 14px; overflow-wrap: anywhere; line-height: 1.55; }
.first { margin-top: 0; }
.notice { background-color: #e8f7ef; color: #08634f; font-size: 14px; margin: 14px var(--pad) 0; padding: 10px 14px; border-radius: 10px; }
.line { display: flex; align-items: center; flex-wrap: wrap; gap: 6px; justify-content: flex-end; margin-top: 14px; }
.line span, .line strong { color: var(--secondary); margin-right: auto; font-size: 13px; }
.line button, .response button { color: var(--accent); }
.line button.solid { color: white; }
h3 { margin-top: 24px; }
.subscriber { padding: 12px 0; border-bottom: 1px solid var(--border); }
.subscriber .line { margin-top: 4px; }
.subscriber p, .response p { margin: 6px 0; }
@media (max-width: 590px) { .message-center { width: 100%; height: 100dvh; } }
</style>
