<script setup>
import { computed, onBeforeUnmount, ref, useId } from 'vue'
import { ChartNoAxesCombined, Download, FileText, RefreshCw, X } from 'lucide-vue-next'
import { matchesReference, pinnedResult } from '../delivery/sources'
import MemoryPanel from '../memory/MemoryPanel.vue'
import StructuredResult from './StructuredResult.vue'
import { size, stamp } from '../files/useFiles'

const props = defineProps({ request: Function, root: String, reference: Object })
const titleId = props.reference ? 'message-result-' + useId() : 'result-title-' + props.root
const emit = defineEmits(['expired'])
const dialog = ref()
const items = ref([])
const item = ref()
const text = ref('')
const busy = ref(false)
const error = ref('')
const raw = ref(false)
const base = computed(() => 'tasks/' + props.root + '/results')
const path = result => base.value + '/' + result.artifact_id + '/' + result.version
let serial = 0

function clear() {
  serial++
  item.value = undefined
  items.value = []
  error.value = text.value = ''
  busy.value = raw.value = false
  window.removeEventListener('focus', refresh)
}
onBeforeUnmount(clear)

async function run(action) {
  const token = ++serial
  busy.value = true
  error.value = ''
  const valid = () => token === serial && dialog.value?.open
  try {
    await action(valid)
  } catch (e) {
    if (!valid()) return
    item.value = undefined
    items.value = []
    text.value = ''
    if (['unauthenticated', 'forbidden'].includes(e.code)) {
      dialog.value.close()
      emit('expired')
    } else if (e.name === 'TimeoutError') {
      error.value = '核对来源与权限超时，请点击右上角「刷新成果」重试。'
    } else error.value = e.code ? e.message : '无法读取成果，请重新核对访问权限。'
  } finally {
    if (valid()) busy.value = false
  }
}

function refresh() {
  if (busy.value) return
  read(item.value?.artifact_id)
}

function read(id) {
  run(async valid => {
    item.value = undefined
    text.value = ''
    raw.value = false
    const list = (await props.request(base.value)).items
    if (!valid()) return
    const ref = props.reference
    items.value = ref ? list.filter(row => props.root === ref.root_id && matchesReference(row, ref)) : list
    const selected = id ? items.value.find(row => row.artifact_id === id) : items.value[0]
    if (!selected) {
      error.value = ref ? '引用版本已不可用，请核对来源与授权。' : '此任务暂无可查看的成果，请检查来源与授权。'
      return
    }
    const body = selected.inline ?? (await props.request(path(selected) + '/content', null, null, 'GET', { as: 'text' })).text
    if (!valid()) return
    text.value = body
    item.value = pinnedResult(selected, ref)
  })
}

function open() {
  dialog.value.showModal()
  window.addEventListener('focus', refresh)
  read()
}

function save(file) {
  run(async valid => {
    const source = item.value
    const target = file ? 'files/' + props.root + '/' + file.file_id + '/' + file.version : path(source)
    const blob = await props.request(target + '/download', null, null, 'GET', { as: 'blob' })
    if (!valid()) return
    const link = document.createElement('a')
    link.download = file?.name ?? 'result-' + source.artifact_id + '-v' + source.version + '.txt'
    link.href = URL.createObjectURL(blob)
    link.click()
    setTimeout(() => URL.revokeObjectURL(link.href), 1000)
  })
}
</script>

<template>
  <button class="result-open" @click="open"><ChartNoAxesCombined />{{ reference ? '查看所引成果' : '成果与来源' }}</button>
  <Teleport to="body">
    <dialog ref="dialog" class="agent-center result-panel" :aria-labelledby="titleId" @close="clear">
      <header class="agent-heading">
        <div class="agent-heading-title"><h2 :id="titleId">成果与来源</h2><div class="agent-scope">根任务 #{{ root }}</div></div>
        <button aria-label="刷新成果" :disabled="busy" @click="refresh"><RefreshCw :class="{ spinner: busy }" /></button>
        <button aria-label="关闭成果" @click="dialog.close()"><X /></button>
      </header>
      <div class="result-content">
        <label v-if="items.length > 1">本次成果
          <select :value="item?.artifact_id" :disabled="busy" @change="read($event.target.value)">
            <option v-for="row in items" :key="row.artifact_id" :value="row.artifact_id">{{ row.tool || '最终答复' }} · 事件 #{{ row.artifact_id }}</option>
          </select>
        </label>
        <p v-if="error" role="alert" class="error">{{ error }}</p>
        <p v-else-if="busy && !item" role="status">正在核对来源与权限…</p>
        <template v-if="item">
          <div class="result-title">
            <h3>{{ item.tool || '最终答复' }} · 第 {{ item.version }} 版</h3>
            <span :class="{ failed: item.verification === 'error' }">{{ item.verification === 'error' ? '调用失败' : '未核实' }}</span>
            <button v-if="item.kind !== 'text'" @click="raw = !raw">{{ raw ? '查看图表' : '查看原文' }}</button>
            <button :disabled="busy" @click="save()"><Download />导出原文</button>
          </div>
          <StructuredResult :kind="raw ? 'text' : item.kind" :text="text" />
          <MemoryPanel v-if="item.verification !== 'error' && text.trim()" :source="item" :long="Array.from(text).length > 4096"
            :root="root" :request="request" @expired="emit('expired')" />
          <h3>来源</h3>
          <p>{{ item.producer }} · 发布版 {{ item.resource_version }} · {{ stamp(item.created_at) }} · {{ size(item.size_bytes) }}</p>
          <p>修订 {{ item.revision_no }} · 任务 #{{ item.task_id }} · 尝试 {{ item.attempt_no }} · 事件 #{{ item.artifact_id }}</p>
          <button v-for="file in item.files" :key="file.file_id + '/' + file.version" :disabled="busy" @click="save(file)">
            <FileText /><span>{{ file.name }}</span><small>第 {{ file.version }} 版</small><Download />
          </button>
        </template>
      </div>
    </dialog>
  </Teleport>
</template>

<style scoped>
.result-open { color: var(--secondary); font-size: 13px; padding: 6px 0; }
.result-open svg { width: 16px; }
.result-panel { width: min(780px, 96vw); height: min(720px, 92dvh); }
.result-content { padding: 12px var(--pad) 24px; overflow-y: auto; font-size: 14px; line-height: 1.6; overflow-wrap: anywhere; }
.result-content > label { margin: 4px 0 16px; }
.result-title { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; }
.result-title span { padding: 3px 9px; border-radius: 12px; color: #7d5600; background: #fff1cd; font-size: 13px; margin-right: auto; }
.result-title span.failed { background: #ffede9; color: #9a321e; }
.result-content p { margin: 8px 0; color: var(--secondary); }
.result-content > button span { min-width: 0; overflow-wrap: anywhere; }
.result-content > button small { white-space: nowrap; }
</style>
