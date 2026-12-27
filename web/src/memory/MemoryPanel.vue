<script setup>
import { computed, onBeforeUnmount, ref, useId } from 'vue'
import { BookOpen, Pencil, Plus, RefreshCw, Search, X } from 'lucide-vue-next'

const props = defineProps({ root: String, request: Function, source: Object, long: Boolean })
const emit = defineEmits(['expired'])
const dialog = ref()
const title = useId()
const role = ref()
const section = ref('notes')
const items = ref([])
const query = ref('')
const cursor = ref()
const pending = ref(false)
const error = ref('')
const notice = ref('')
const editor = ref()
const history = computed(() => section.value === 'history')
const base = computed(() => 'tasks/' + props.root + '/memory')
let generation = 0, receipt

function reset() {
  generation++
  editor.value = role.value = cursor.value = receipt = null
  items.value = []
  query.value = error.value = notice.value = ''
  pending.value = false
  section.value = 'notes'
  window.removeEventListener('focus', refresh)
}
onBeforeUnmount(reset)

async function perform(action) {
  if (pending.value) return
  const seq = ++generation
  const live = () => dialog.value?.open && seq === generation
  pending.value = true
  error.value = notice.value = ''
  try {
    await action(live)
  } catch (e) {
    if (!live()) return
    if (['unauthenticated', 'forbidden'].includes(e.code)) {
      dialog.value.close()
      emit('expired')
    } else {
      if (['not_found', 'memory_permission'].includes(e.code)) {
        role.value = editor.value = null
        items.value = []
      }
      error.value = e.code ? e.message : '无法确认结果，请刷新后核对。'
    }
  } finally {
    if (live()) pending.value = false
  }
}

async function load(live, more = false) {
  const args = new URLSearchParams({ limit: '10' })
  if (more) args.set(history.value ? 'before' : 'after', cursor.value)
  else {
    items.value = []
    cursor.value = null
  }
  if (!history.value && query.value.trim()) args.set('q', query.value.trim())
  const page = await props.request(base.value + (history.value ? '/history?' : '?') + args)
  if (live()) {
    items.value = more ? items.value.concat(page.items) : page.items
    cursor.value = page.next
  }
}

function edit(row) {
  editor.value = { key: row?.key || '', value: row?.value || '', expected_version: row?.version || 0 }
  notice.value = error.value = ''
  receipt = null
}

function open() {
  dialog.value.showModal()
  window.addEventListener('focus', refresh)
  refresh()
}

function refresh() {
  perform(async live => {
    items.value = []
    role.value = null
    const access = await props.request(base.value + '/access')
    if (!live()) return
    role.value = access
    if (props.source) {
      if (access.write && access.resource_id === props.source.resource_id) edit()
      else error.value = '来源角色未授权保存记忆。'
      return
    }
    if (access.read || access.history) {
      if (!access.read) section.value = 'history'
      if (!access.history) section.value = 'notes'
      await load(live)
      if (live() && editor.value?.expected_version) {
        const row = items.value.find(item => item.key === editor.value.key)
        if (row?.version !== editor.value.expected_version) editor.value = null
      }
    }
  })
}

function switchTo(next) {
  section.value = next
  editor.value = null
  query.value = ''
  perform(load)
}

function save() {
  perform(async live => {
    const body = props.source ? {
      key: editor.value.key, expected_version: 0,
      source: { artifact_id: props.source.artifact_id, version: props.source.version },
    } : { ...editor.value }
    const signature = JSON.stringify(body)
    if (receipt?.signature !== signature) receipt = { signature, key: crypto.randomUUID() }
    const saved = await props.request(base.value, body, receipt.key)
    if (!live()) return
    editor.value = receipt = null
    notice.value = '已保存个人记忆 · 第 ' + saved.version + ' 版'
    if (role.value.read && !props.source) {
      query.value = ''
      await load(live)
    }
  })
}
</script>

<template>
  <button class="open-memory" @click="open"><BookOpen />{{ source ? '转为个人记忆' : '个人记忆与实例历史' }}</button>
  <Teleport to="body">
    <dialog ref="dialog" class="agent-center memory" :aria-labelledby="title" @close="reset">
      <header class="agent-heading">
        <div class="agent-heading-title">
          <h2 :id="title">{{ source ? '从成果保存个人记忆' : '个人记忆与实例历史' }}</h2>
          <div class="agent-scope" v-if="role">{{ role.name }} · 第 {{ role.version }} 版 · 实例 #{{ role.instance_id }}</div>
        </div>
        <button aria-label="刷新记忆" :disabled="pending" @click="refresh"><RefreshCw /></button>
        <button aria-label="关闭记忆" @click="dialog.close()"><X /></button>
      </header>
      <div class="agent-body">
        <p v-if="error" role="alert" class="error">{{ error }}</p>
        <p v-if="notice" role="status" class="saved">{{ notice }}</p>
        <template v-if="role">
          <p v-if="source" class="explanation">成果事件 #{{ source.artifact_id }} · 第 {{ source.version }} 版。仅在本空间内由你和该角色复用，失去来源权限后不可读取。{{ long ? '正文超过 4096 个字符，将保存前 4095 个字符、删节号和原版引用。' : '' }}</p>
          <template v-else>
            <div class="actions">
              <button :aria-pressed="!history" :disabled="pending || !role.read && !role.write" @click="switchTo('notes')">个人记忆</button>
              <button :aria-pressed="history" :disabled="pending || !role.history" @click="switchTo('history')">实例历史</button>
              <button v-if="!history && role.write && !editor" :disabled="pending" @click="edit()"><Plus />新增记忆</button>
            </div>
            <p class="explanation">{{ history ? '仅列出本实例已经交付的问答。' : '记忆只在本空间内由你和该角色复用。' }}</p>
            <p v-if="!role.read && !role.write && !role.history">此角色尚未授权记忆或实例历史工具。</p>
          </template>
          <form v-if="editor && role.write" class="edit" @submit.prevent="save">
            <label>记忆名称
              <input v-model="editor.key" required maxlength="64" autocomplete="off" :disabled="pending || !!editor.expected_version"
                pattern="[a-zA-Z0-9_\-]{1,64}" placeholder="英文字母、数字、下划线或连字符" />
            </label>
            <label v-if="!source">记忆内容
              <textarea v-model="editor.value" required maxlength="4096" rows="5" :disabled="pending"></textarea>
            </label>
            <div class="actions">
              <button class="solid" :disabled="pending || !editor.key || !source && !editor.value.trim()">保存记忆</button>
              <button v-if="!source" type="button" :disabled="pending" @click="editor = null">取消</button>
            </div>
          </form>
          <template v-else-if="!source">
            <form v-if="!history && role.read" class="actions" @submit.prevent="perform(load)">
              <input v-model="query" type="search" aria-label="搜索记忆" maxlength="256" placeholder="按名称或内容搜索" @input="cursor = null" />
              <button :disabled="pending"><Search />搜索</button>
            </form>
            <p v-if="!items.length && !pending && (history || role.read)">没有匹配的记录。</p>
            <article v-for="row of items" :key="row.key || row.event_id">
              <template v-if="history">
                <small>任务 #{{ row.root_id }} · 修订 {{ row.revision_no }} · 尝试 {{ row.attempt_no }}</small>
                <h3>{{ row.message }}</h3>
                <p>{{ row.answer }}</p>
              </template>
              <template v-else>
                <div class="actions">
                  <h3>{{ row.key }}</h3><small>第 {{ row.version }} 版</small>
                  <button v-if="role.write" :disabled="pending" :aria-label="'编辑记忆 ' + row.key" @click="edit(row)"><Pencil />编辑</button>
                </div>
                <p>{{ row.value }}</p>
                <small v-if="row.source">来源任务 #{{ row.source.root_id }} · 成果事件 #{{ row.source.artifact_id }} · 第 {{ row.source.version }} 版</small>
              </template>
            </article>
            <button v-if="cursor" :disabled="pending" @click="perform(live => load(live, true))">加载更多</button>
          </template>
        </template>
        <p role="status" v-if="pending">正在核对记录…</p>
      </div>
    </dialog>
  </Teleport>
</template>

<style scoped>
.open-memory { font-size: 13px; color: var(--secondary); padding: 6px 0; }
.open-memory svg { width: 16px; }
.memory { width: min(700px, 95vw); height: min(660px, 92dvh); }
.actions { display: flex; align-items: center; flex-wrap: wrap; gap: 6px; margin-block: 8px; }
.actions button[aria-pressed=true] { background: #e6f6f0; font-weight: 650; color: var(--accent); }
.actions button:last-child:not(:only-child):not([aria-pressed]) { margin-left: auto; }
.memory .actions input[type=search] { flex: 1; width: auto; min-width: 120px; margin: 0; }
article { border-top: 1px solid #deebe7; padding-block: 14px; }
article p { white-space: pre-wrap; overflow-wrap: anywhere; margin: 6px 0; line-height: 1.65; }
article small, .explanation { font-size: 13px; color: var(--secondary); }
.saved { color: var(--accent); }
</style>
