<script setup>
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { ArrowLeft, CircleAlert, LoaderCircle, Network, Plus, RefreshCw, X } from 'lucide-vue-next'
import WorkspaceName from '../login/WorkspaceName.vue'
import Directory from './Directory.vue'
import Editor from './Editor.vue'
import Permissions from './Permissions.vue'
import Distribution from '../presets/Distribution.vue'
import TrialPanel from '../trials/TrialPanel.vue'
import Compare from '../agent-editor/Compare.vue'
import { emptyDraft, findOption, kinds, origins, permissions, version } from './definition'
import './agents.css'

const props = defineProps({ space: Object, request: Function, disabled: Boolean })
const emit = defineEmits(['expired', 'changed'])
const dialog = ref()
const catalog = ref()
const draft = ref()
const item = ref()
const pending = ref('')
const error = ref('')
const notice = ref('')
const conflict = ref(false)
const remote = ref()
const releases = ref()
const preview = ref()
const saved = ref('')
const filters = ref({ query: '', origin: '', kind: '' })
const current = computed(() => draft.value && JSON.stringify(draft.value.content))
const dirty = computed(() => draft.value && saved.value !== current.value)
const heading = computed(() => draft.value ? (draft.value.id ? '编辑草稿' : '新建智能体')
  : item.value ? '智能体详情' : '智能体中心')
const selected = computed(() => item.value && findOption(catalog.value.options.candidates, item.value))
let createKey, etag, timer, attempted

watch([current, pending, conflict, saved], () => {
  clearTimeout(timer)
  if (!draft.value?.id || pending.value || conflict.value || !dirty.value || attempted === current.value) return
  timer = setTimeout(() => {
    if (!draft.value.content.name.trim() || dialog.value.querySelector('.agent-editor :invalid')
      || permissions(draft.value.content, catalog.value.options).unavailable) return
    save(true)
  }, 900)
})
onBeforeUnmount(() => clearTimeout(timer))

function reset() {
  item.value = draft.value = createKey = etag = null
  releases.value = preview.value = remote.value = attempted = null
  error.value = notice.value = ''
  conflict.value = false
}

function leave(close) {
  if (pending.value || (dirty.value && !confirm('离开后将丢弃未保存的修改，确认离开？'))) return
  reset()
  if (close) {
    dialog.value.close()
    catalog.value = null
    filters.value = { query: '', origin: '', kind: '' }
  } else focus('input[type=search]')
}

async function focus(selector) {
  await nextTick()
  dialog.value?.querySelector(selector)?.focus()
}

async function perform(action, fn) {
  if (pending.value) return
  pending.value = action
  error.value = notice.value = ''
  try {
    await fn()
  } catch (e) {
    if (['unauthenticated', 'forbidden', 'session_required', 'recovery'].includes(e.code)) {
      reset()
      catalog.value = null
      dialog.value.close()
      emit('expired')
    } else if (['draft_changed', 'if_match_required'].includes(e.code)) {
      conflict.value = true
      error.value = '草稿已在别处更新。已保留本地稿，自动保存已暂停。'
    } else if (e.code === 'not_found') {
      reset()
      catalog.value = null
      error.value = '当前空间已无法访问这份草稿，请刷新目录。'
    } else {
      error.value = e.request_id ? e.message : ['save', 'autosave', 'publish', 'disable', 'restore'].includes(action)
        ? '未能确认操作结果，请核对最新记录后再试。' : '暂时无法加载，请重试。'
    }
  } finally {
    pending.value = ''
  }
}

async function load() {
  catalog.value = await props.request('agents')
}

function open() {
  dialog.value.showModal()
  perform('load', load)
}

function create() {
  reset()
  draft.value = emptyDraft(filters.value.kind || 'native')
  saved.value = JSON.stringify(draft.value.content)
  focus('input[name=name]')
}

function accept({ data, etag: tag }) {
  if (!tag || tag.startsWith('W/')) throw new Error()
  draft.value = data
  saved.value = JSON.stringify(data.content)
  etag = tag
  conflict.value = false
  remote.value = preview.value = attempted = null
}

function readDraft(id) {
  return props.request('agents/' + id + '/draft', null, null, 'GET', { withETag: true })
}

function compare() {
  perform('compare', async () => {
    remote.value = await readDraft(draft.value.id)
    await focus('.differences input, .differences button')
  })
}

function merge(content) {
  accept(remote.value)
  draft.value.content = content
  notice.value = '已采用最新稿'
}

async function detail(row) {
  if (dirty.value && !confirm('加载最新版本将丢弃本地修改，确认继续？')) return
  if (!row.can_edit && row.status === 'published') {
    item.value = row
    return
  }
  await perform('detail', async () => {
    accept(await readDraft(row.id))
  })
  focus('input[name=name]')
}

function save(automatic = false) {
  if (conflict.value || !dirty.value) return
  perform(automatic ? 'autosave' : 'save', async () => {
    const { id, kind, content } = draft.value
    if (id) {
      attempted = current.value
      const result = await props.request('agents/' + id + '/draft', content, null, 'PUT', { ifMatch: etag, withETag: true })
      const edited = attempted !== current.value
      accept(result)
      if (edited) draft.value.content = content
    } else {
      const body = { kind, ...content }
      const signature = JSON.stringify(body)
      if (signature !== createKey?.signature) createKey = { signature, key: crypto.randomUUID() }
      const created = await props.request('agents', body, createKey.key)
      accept(await readDraft(created.id))
      createKey = null
    }
    notice.value = automatic ? '已自动保存' : '已保存草稿'
    await load()
  })
}

function release({ type, name, version }) {
  if (conflict.value || dirty.value) return
  perform(type, async () => {
    const agent = 'agents/' + draft.value.id
    const path = agent + '/releases'
    const options = { ifMatch: etag }
    if (type === 'preview') {
      preview.value = await props.request(agent + '/preview', {}, null, 'POST', options)
      return
    }
    if (type === 'disable') {
      await props.request(path + '/' + version + '/disable', {})
      notice.value = '已停用版本'
    } else if (type === 'publish' || type === 'restore') {
      const target = type === 'publish' ? path : path + '/' + version + '/restore'
      accept(await props.request(target, name ? { name } : {}, null, 'POST', { ...options, withETag: true }))
      notice.value = type === 'publish' ? '已发布版本' : '已还原为草稿'
    }
    if (type === 'publish' || type === 'disable') emit('changed')
    releases.value = null
    releases.value = (await props.request(path)).releases
    if (type !== 'history') await load()
  })
}
</script>

<template>
  <button class="space" :disabled="disabled" @click="open"><Network aria-hidden="true" />智能体中心</button>
  <Teleport to="body">
    <dialog ref="dialog" class="agent-center" aria-labelledby="agents-title" @cancel.prevent="leave(true)">
      <header class="agent-heading">
        <button v-if="draft || item" aria-label="返回智能体目录" :disabled="!!pending" @click="leave(false)"><ArrowLeft /></button>
        <div class="agent-heading-title">
          <h2 id="agents-title">{{ heading }}</h2>
          <div class="agent-scope"><WorkspaceName :space="space" />
            <span v-if="draft">仅本人可见</span><span v-else-if="item">{{ origins[item.origin] }} · 只读</span>
          </div>
        </div>
        <TrialPanel v-if="draft?.id && draft.kind === 'native'" :key="draft.id" :request="request"
          :draft="draft" :disabled="!!pending || dirty || conflict" @expired="emit('expired')" />
        <Distribution v-if="!draft && !item" :request="request" :disabled="!!pending || !catalog"
          :space="space" @expired="emit('expired')" @changed="emit('changed'); perform('load', load)" />
        <button v-if="!draft && !item" aria-label="刷新目录" :disabled="!!pending" @click="perform('load', load)">
          <RefreshCw :class="{ spinner: pending === 'load' }" />
        </button>
        <button v-if="!draft && !item" class="solid" :disabled="!!pending || !catalog" @click="create"><Plus />新建智能体</button>
        <button aria-label="关闭智能体中心" :disabled="!!pending" @click="leave(true)"><X /></button>
      </header>
      <div v-if="error || conflict" role="alert" class="error">
        <CircleAlert aria-hidden="true" /><span>{{ error || '已保留本地稿，自动保存已暂停。' }}</span>
        <button v-if="remote" @click="remote = null">返回编辑</button>
        <button v-else-if="conflict" :disabled="!!pending" @click="compare">比较修改</button>
        <button v-if="conflict" :disabled="!!pending" @click="detail(draft)">加载最新版本</button>
      </div>
      <div v-if="remote" class="agent-body">
        <h3>比较修订 {{ remote.data.revision }} 与本地稿</h3>
        <Compare :other="remote.data.content" :local="draft.content" :options="catalog.options"
          :base="JSON.parse(saved)" @merge="merge" />
      </div>
      <Editor v-if="draft" v-show="!remote" v-model="draft" :options="catalog.options" :pending="pending"
        :releases="releases" :preview="preview" @release="release"
        :notice="notice" :dirty="dirty" :conflict="conflict" @save="save()" @back="leave(false)" />
      <div v-else-if="item" class="agent-body released">
        <component :is="kinds[item.kind].icon" aria-hidden="true" />
        <h3>{{ item.name }}</h3>
        <p>{{ kinds[item.kind].name }} · {{ version(item) }} · 已发布</p>
        <Permissions v-if="selected" :summary="selected" />
      </div>
      <Directory v-else-if="catalog" v-model="filters" :items="catalog.items" :busy="!!pending" @select="detail" />
      <p v-else-if="pending" class="agent-empty" role="status"><LoaderCircle class="spinner" />正在加载目录…</p>
    </dialog>
  </Teleport>
</template>
