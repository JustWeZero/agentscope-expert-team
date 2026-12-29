<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { ChevronRight, Inbox, LoaderCircle, X } from 'lucide-vue-next'
import WorkspaceName from '../login/WorkspaceName.vue'
import { questionId } from './key.js'

const props = defineProps({
  request: Function, space: Object, principal: String, recent: Array, disabled: Boolean,
})
const emit = defineEmits(['select', 'expired'])
const modal = ref()
const questions = ref([])
const jobs = ref([])
const error = ref(false)
const loading = ref(false)
let generation = 0
const byRoot = computed(() => {
  const index = new Map()
  for (const job of jobs.value) {
    if (!index.has(job.root_id)) index.set(job.root_id, { expired: 0, ready: 0 })
    const counts = index.get(job.root_id)
    if (job.state === 'timed_out') counts.expired++
    if (job.state === 'succeeded') counts.ready++
  }
  return index
})

function clear() {
  generation++
  modal.value?.close()
  questions.value = []
  jobs.value = []
  error.value = false
  loading.value = false
}

async function refresh() {
  const id = ++generation
  loading.value = true
  try {
    const data = await props.request('questions')
    if (id !== generation) return
    error.value = false
    questions.value = data.questions.filter(q => q.recipient_id === props.principal)
    if (modal.value?.open && questions.value.length) {
      const roots = new Set(questions.value.map(q => q.root_id))
      const result = await props.request('jobs?waiting=true').catch(() => null)
      if (id === generation) jobs.value = result?.jobs.filter(job => roots.has(job.root_id)) || []
    }
  } catch (e) {
    if (id !== generation) return
    questions.value = []
    jobs.value = []
    if (['forbidden', 'unauthenticated', 'recovery'].includes(e.code)) emit('expired')
    else error.value = true
  } finally {
    if (id === generation) loading.value = false
  }
}

function show() {
  modal.value.showModal()
  refresh()
}

function select(item) {
  modal.value.close()
  emit('select', item)
}

onMounted(refresh)
onBeforeUnmount(clear)
defineExpose({ clear, refresh })
</script>

<template>
  <button class="inbox" type="button" aria-label="待补充信息" aria-haspopup="dialog" :disabled="disabled"
    title="待补充信息" @click="show">
    <Inbox aria-hidden="true" />待答<span v-if="questions.length" data-testid="pending-count">{{ questions.length }}</span>
  </button>
  <Teleport to="body">
    <dialog ref="modal" aria-label="待补充信息">
      <header>
        <h2>待补充信息</h2>
        <button type="button" aria-label="关闭待答列表" @click="modal.close()"><X /></button>
      </header>
      <WorkspaceName :space="space" />
      <p v-if="loading" role="status"><LoaderCircle class="spinner" />正在查看待答问题…</p>
      <p v-else-if="error" role="alert">暂时无法获取问题。<button @click="refresh">重试</button></p>
      <p v-else-if="!questions.length">这个空间暂无需要你回答的问题。</p>
      <ul v-else>
        <li v-for="q in questions" :key="questionId(q)">
          <button type="button" :disabled="disabled" @click="select(q)">
            <span><small>{{ recent.find(r => r.conversation_id === q.conversation_id)?.title || '返回原对话' }}</small>
              <strong v-if="q.expert">{{ q.expert }} · #{{ q.task_id }}</strong>
              {{ q.text }}
              <small v-if="byRoot.get(q.root_id)?.expired || byRoot.get(q.root_id)?.ready">
                已到期 {{ byRoot.get(q.root_id).expired }} 项 · 已保留成果 {{ byRoot.get(q.root_id).ready }} 项
              </small>
            </span>
            <ChevronRight aria-hidden="true" />
          </button>
        </li>
      </ul>
    </dialog>
  </Teleport>
</template>

<style scoped>
.inbox { margin-left: auto; color: var(--accent); gap: 5px; padding: 8px; font-size: 14px; }
.inbox span { background: var(--accent); color: white; border-radius: 1em; padding: 1px 6px; font-size: 12px; }
dialog { border: 1px solid var(--border); border-radius: 18px; width: min(92vw, 470px); padding: 22px; color: #183732; }
dialog::backdrop { background: #0f2f3260; }
header, p { display: flex; gap: 8px; align-items: center; }
header { justify-content: space-between; }
h2 { font-size: 19px; margin: 0; }
header button, p button { padding: 7px; color: var(--accent); }
dialog button:hover { background: #eef7f3; }
svg { height: 18px; width: 18px; flex-shrink: 0; }
.space-name, p { color: #496960; font-size: 14px; }
p, ul { margin: 20px 0 0; }
ul { padding: 0; overflow: auto; max-height: 60dvh; list-style-type: none; }
li { border-top: 1px solid #e5eeeb; }
li button { width: 100%; justify-content: space-between; padding: 12px 8px; text-align: left; font-size: 15px; line-height: 1.55; }
li span { overflow-wrap: anywhere; min-width: 0; }
strong { display: block; margin-block: 2px; font-size: 14px; }
small { display: block; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: #496960; margin-bottom: 4px; }
@media (max-width: 520px) { .inbox { padding: 6px; font-size: 13px; } .inbox svg { display: none; } }
</style>
