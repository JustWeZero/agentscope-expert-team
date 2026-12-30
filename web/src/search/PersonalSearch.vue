<script setup>
import { computed, nextTick, onBeforeUnmount, ref } from 'vue'
import { Search, X } from 'lucide-vue-next'

const props = defineProps({ request: Function, disabled: Boolean })
const emit = defineEmits(['select', 'expired'])
const dialog = ref()
const field = ref()
const text = ref('')
const items = ref([])
const before = ref(null)
const status = ref('')
const busy = ref(false)
const groups = computed(() => {
  const found = new Map()
  for (const item of items.value) {
    if (!found.has(item.conversation_id)) found.set(item.conversation_id, { ...item, hits: [] })
    found.get(item.conversation_id).hits.push(item)
  }
  return [...found.values()]
})
function highlight(snippet) {
  const term = text.value.trim()
  const index = snippet.toLowerCase().indexOf(term.toLowerCase())
  return index < 0 ? [snippet] : [
    snippet.slice(0, index), snippet.slice(index, index + term.length), snippet.slice(index + term.length),
  ]
}
const date = new Intl.DateTimeFormat('zh-CN', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' })
let generation = 0

function reset() {
  generation++
  items.value = []
  before.value = null
  status.value = ''
  busy.value = false
}
function close() {
  dialog.value?.close()
  text.value = ''
  reset()
}
async function show() {
  dialog.value.showModal()
  await nextTick()
  field.value.focus()
}
async function search(cursor = null) {
  if (!text.value.trim()) return
  if (!cursor) reset()
  const id = ++generation
  busy.value = true
  try {
    const result = await props.request('search', { text: text.value.trim(), before: cursor })
    if (id !== generation) return
    busy.value = false
    items.value.push(...result.items)
    before.value = result.before
    status.value = items.value.length ? '' : '没有找到匹配的对话'
  } catch (error) {
    if (id !== generation) return
    reset()
    if (['unauthenticated', 'forbidden', 'recovery'].includes(error.code)) {
      close()
      emit('expired')
    } else status.value = '搜索失败，请重试。'
  }
}
function select(item, latest = false) {
  close()
  emit('select', item.root_id, latest ? item.conversation_id : undefined, !latest)
}
defineExpose({ close })
onBeforeUnmount(reset)
</script>

<template>
  <button type="button" class="find" :disabled="disabled" @click="show"><Search />搜索对话</button>
  <Teleport to="body">
    <dialog ref="dialog" class="personal-search" aria-labelledby="search-title"
      @keydown.esc.stop.prevent="close" @cancel.prevent="close">
      <header>
        <h2 id="search-title">搜索对话</h2>
        <button type="button" aria-label="关闭搜索" @click="close"><X /></button>
      </header>
      <p>仅搜索当前空间中你已完成的对话。</p>
      <form @submit.prevent="search()">
        <input ref="field" v-model="text" type="search" maxlength="100" placeholder="标题、问题或答复"
          aria-label="搜索关键词" @input="reset" />
        <button :disabled="!text.trim() || busy">搜索</button>
      </form>
      <p v-if="items.length" role="status">{{ before ? '已显示 ' : '' }}{{ groups.length }} 段对话 · {{ items.length }} 处命中</p>
      <ul v-if="items.length" aria-label="匹配的对话">
        <li v-for="group of groups" :key="group.conversation_id">
          <button type="button" class="group" :disabled="disabled" @click="select(group, true)">
            <strong>{{ group.title }}</strong>
            <small>{{ group.hits.length }} 轮 · 打开最新</small>
          </button>
          <button v-for="item of group.hits" :key="item.root_id" type="button" :disabled="disabled" @click="select(item)">
            <span><template v-for="(part, i) in highlight(item.snippet)" :key="i"><mark v-if="i === 1">{{ part }}</mark><template v-else>{{ part }}</template></template></span>
            <small>任务 #{{ item.root_id }} <time v-if="item.time">{{ date.format(new Date(item.time)) }}</time></small>
          </button>
        </li>
      </ul>
      <p v-if="busy || status" role="status">{{ busy ? '正在搜索…' : status }}</p>
      <button v-else-if="before" type="button" @click="search(before)">加载更多</button>
    </dialog>
  </Teleport>
</template>

<style scoped>
.find { margin-top: 8px; justify-content: flex-start; padding: 10px 12px; color: #365551; font-size: 14px; }
.find:hover, li button:hover { background: #e3f1ed; }
svg { width: 18px; height: 18px; }
dialog { width: min(560px, 94vw); max-height: 84dvh; padding: 22px; border: 1px solid #d2e2dd; border-radius: 17px; color: #173e38; }
dialog::backdrop { background: #09282259; }
header, form { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
h2 { margin: 0; font-size: 19px; }
p, li span { color: #506863; font-size: 14px; }
p { margin-top: 8px; }
form { margin-top: 18px; }
input { flex: 1; min-width: 0; height: 42px; border: 1px solid #afc6bf; border-radius: 10px; }
input:focus { border-color: var(--accent); outline: 2px solid #d8f2eb; }
form button { padding: 10px 16px; background: var(--accent); color: white; }
ul { list-style: none; margin: 16px 0 0; padding: 0; }
li { border-top: 1px solid #dfebe7; }
li button { display: grid; width: 100%; justify-content: stretch; text-align: left; padding: 14px 10px; gap: 6px; }
strong { white-space: nowrap; text-overflow: ellipsis; overflow: hidden; }
li button { grid-template-columns: minmax(0,1fr); padding: 9px 10px; }
.group { grid-template-columns: minmax(0,1fr) auto; align-items: baseline; margin-top: 6px; }
small { color: #526b66; font-size: 12px; }
time { margin-left: 8px; }
mark { background: #cef2e7; color: #005448; font-weight: 600; }
li span { line-height: 1.55; overflow-wrap: anywhere; display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 2; overflow: hidden; }
</style>
