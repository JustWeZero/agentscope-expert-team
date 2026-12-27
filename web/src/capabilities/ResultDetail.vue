<script setup>
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { ChevronLeft, ChevronRight, LoaderCircle } from 'lucide-vue-next'
import FileResult from './FileResult.vue'

const props = defineProps({ tool: Object, request: Function })
const emit = defineEmits(['denied'])
const source = computed(() => props.tool?.result_ref)
const page = ref(null)
const segment = ref()
const error = ref('')
const pending = ref(false)
const start = ref(1)
const limit = 4096
const end = computed(() => page.value ? page.value.offset + Array.from(page.value.text).length : 0)
let generation = 0

function clear() {
  generation++
  page.value = null
  pending.value = false
  error.value = ''
  start.value = 1
}

watch(source, clear)
onBeforeUnmount(clear)

async function read(offset) {
  if (pending.value || !source.value || !Number.isSafeInteger(offset)) return
  const { root_id, task_id, attempt_no, revision_no, version, ref } = source.value
  const query = new URLSearchParams({ task_id, attempt_no, revision_no, version, offset, limit })
  const id = ++generation
  pending.value = true
  error.value = ''
  try {
    const data = await props.request('tasks/' + root_id + '/results/' + ref + '?' + query)
    if (generation !== id) return
    if (data.version !== version) throw new Error()
    page.value = data
    start.value = data.offset + 1
    await nextTick()
    if (segment.value && generation === id) {
      segment.value.scrollTop = offset < 0 ? segment.value.scrollHeight : 0
      segment.value.scrollIntoView({ block: 'nearest' })
    }
  } catch (e) {
    if (generation !== id) return
    page.value = null
    if (e.code && !['unavailable', 'internal_error', 'invalid_input'].includes(e.code)) {
      emit('denied', source.value)
    } else {
      error.value = e.code === 'invalid_input' ? '请检查起始字符的位置。' : '暂时无法读取此版本，请稍后重试。'
    }
  } finally {
    if (generation === id) pending.value = false
  }
}
</script>

<template>
  <div class="result" data-testid="result-detail">
    <FileResult v-if="tool.name.startsWith('file_') && tool.structured" :name="tool.name" :result="tool.structured" />
    <template v-else-if="tool.detail">
      <h4>执行详情</h4>
      <pre tabindex="0">{{ tool.detail }}</pre>
    </template>
    <details v-if="tool.structured">
      <summary>结构化结果</summary>
      <pre tabindex="0">{{ JSON.stringify(tool.structured, null, 2) }}</pre>
    </details>
    <div v-if="source" class="segments">
      <h4>完整输出 · 第 {{ source.version }} 版</h4>
      <div class="commands">
        <button :disabled="pending" @click="read(0)">读取开头</button>
        <button :disabled="pending" @click="read(-limit)">读取尾段</button>
        <form @submit.prevent="read(start - 1)">
          <label>起始字符<input type="number" required min="1" v-model.number="start" :disabled="pending" /></label>
          <button :disabled="pending">定位</button>
        </form>
      </div>
      <p v-if="pending" role="status"><LoaderCircle class="spinner" />正在读取…</p>
      <p v-if="error" role="alert">{{ error }}</p>
      <template v-if="page">
        <div class="controls-row">
          <button :disabled="pending || !page.offset" @click="read(Math.max(0, page.offset - limit))"><ChevronLeft />上一段</button>
          <span>{{ page.total ? page.offset + 1 : 0 }}–{{ end }} / {{ page.total }} 字符</span>
          <button :disabled="pending || !page.has_more" @click="read(end)">下一段<ChevronRight /></button>
        </div>
        <pre ref="segment" tabindex="0" data-testid="result-segment">{{ page.text }}</pre>
      </template>
    </div>
  </div>
</template>

<style scoped>
.result { margin: 10px 0; color: #31524a; line-height: 1.6; }
h4, form, label, p { margin: 0; font-size: 13px; font-weight: 500; }
summary { cursor: pointer; color: var(--accent); }
pre { max-height: 30dvh; white-space: pre-wrap; overflow: auto; overflow-wrap: anywhere; font: 13px/1.6 ui-monospace, Consolas, monospace; padding: 10px; margin: 4px 0 10px; background: #f2f7f5; border-radius: 8px; }
.segments { margin-top: 10px; padding: 10px 12px; border: 1px solid #dae8e3; border-radius: 10px; }
.commands, .controls-row, form, label, p { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.commands, .controls-row { margin: 8px 0; }
.controls-row { font-size: 12px; justify-content: space-between; }
input { width: 95px; height: 32px; border-radius: 6px; font: inherit; border: 1px solid var(--border); padding-inline: 6px; }
button { color: var(--accent); background: #edf6f2; padding: 6px 9px; font-size: 13px; gap: 3px; }
button:hover:enabled { background: #dceee7; }
svg { width: 14px; height: 14px; }
[role=alert] { color: #a3402d; }
</style>
