<script setup>
import { computed, nextTick, ref } from 'vue'
import { ArrowLeft, CircleAlert, LoaderCircle, Network, Plus, RefreshCw, X } from 'lucide-vue-next'
import WorkspaceName from '../login/WorkspaceName.vue'
import Directory from './Directory.vue'
import Editor from './Editor.vue'
import Permissions from './Permissions.vue'
import Distribution from '../presets/Distribution.vue'
import TrialPanel from '../trials/TrialPanel.vue'
import { emptyDraft, findOption, kinds, origins, version } from './definition'
import './agents.css'

const props = defineProps({ space: Object, request: Function, disabled: Boolean })
const emit = defineEmits(['expired'])
const dialog = ref()
const catalog = ref()
const draft = ref()
const item = ref()
const pending = ref('')
const error = ref('')
const notice = ref('')
const conflict = ref(false)
const saved = ref('')
const filters = ref({ query: '', origin: '', kind: '' })
const dirty = computed(() => draft.value && saved.value !== JSON.stringify(draft.value.content))
const heading = computed(() => draft.value ? (draft.value.id ? '编辑草稿' : '新建智能体')
  : item.value ? '智能体详情' : '智能体中心')
const selected = computed(() => item.value && findOption(catalog.value.options.candidates, item.value))
let createKey, etag

function reset() {
  item.value = draft.value = createKey = etag = null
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
      error.value = '草稿已在别处更新。你的修改仍保留，请先复制需要的内容，再加载最新版本。'
    } else if (e.code === 'not_found') {
      reset()
      catalog.value = null
      error.value = '当前空间已无法访问这份草稿，请刷新目录。'
    } else {
      error.value = e.request_id ? e.message : action === 'save'
        ? '未能确认保存结果。重新打开目录核对草稿，或保留内容再试。' : '暂时无法加载，请重试。'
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
}

async function detail(row) {
  if (dirty.value && !confirm('加载最新版本将丢弃本地修改，确认继续？')) return
  if (!row.can_edit && row.status === 'published') {
    item.value = row
    return
  }
  await perform('detail', async () => {
    const response = await props.request('agents/' + row.id + '/draft', null, null, 'GET', { withETag: true })
    accept(response)
  })
  focus('input[name=name]')
}

function save() {
  perform('save', async () => {
    const { id, kind, content } = draft.value
    if (id) {
      accept(await props.request('agents/' + id + '/draft', content, null, 'PUT', { ifMatch: etag, withETag: true }))
    } else {
      const body = { kind, ...content }
      const signature = JSON.stringify(body)
      if (signature !== createKey?.signature) createKey = { signature, key: crypto.randomUUID() }
      const created = await props.request('agents', body, createKey.key)
      accept(await props.request('agents/' + created.id + '/draft', null, null, 'GET', { withETag: true }))
      createKey = null
    }
    notice.value = '已保存草稿'
    await load()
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
          :space="space" @expired="emit('expired')" @changed="perform('load', load)" />
        <button v-if="!draft && !item" aria-label="刷新目录" :disabled="!!pending" @click="perform('load', load)">
          <RefreshCw :class="{ spinner: pending === 'load' }" />
        </button>
        <button v-if="!draft && !item" class="solid" :disabled="!!pending || !catalog" @click="create"><Plus />新建智能体</button>
        <button aria-label="关闭智能体中心" :disabled="!!pending" @click="leave(true)"><X /></button>
      </header>
      <div v-if="error" role="alert" class="error">
        <CircleAlert aria-hidden="true" /><span>{{ error }}</span>
        <button v-if="conflict" :disabled="!!pending" @click="detail(draft)">加载最新版本</button>
      </div>
      <Editor v-if="draft" v-model="draft" :options="catalog.options" :busy="!!pending"
        :notice="notice" :dirty="dirty" :conflict="conflict" @save="save" @back="leave(false)" />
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
