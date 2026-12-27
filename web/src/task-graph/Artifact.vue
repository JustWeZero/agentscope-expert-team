<script setup>
import { computed, onBeforeUnmount, ref, useId } from 'vue'
import { ArrowLeft, Download, FileText } from 'lucide-vue-next'
import StructuredResult from '../results/StructuredResult.vue'

const props = defineProps({ labels: Object, request: Function, node: Object, attempt: Object, item: Object })
const emit = defineEmits(['expired'])
const id = useId()
const dialog = ref()
const file = computed(() => !!props.item.file_id)
const title = computed(() => (file.value ? props.item.name : props.labels.result + ' #' + props.item.ref)
  + ' · ' + props.labels.version + ' ' + props.item.version)
const busy = ref(false)
const text = ref('')
const meta = ref()
const error = ref(false)
let serial = 0

function clear() {
  serial++
  text.value = ''
  meta.value = undefined
  error.value = busy.value = false
  window.removeEventListener('focus', refresh)
}

onBeforeUnmount(clear)

async function read(download = false) {
  const key = ++serial
  const valid = () => key === serial && dialog.value?.open
  const { item, node, attempt } = props
  const root = node.root_id
  text.value = ''
  error.value = false
  meta.value = undefined
  busy.value = true
  try {
    let kind = 'text'
    let body
    let path
    if (item.file_id) {
      path = 'files/' + root + '/' + item.file_id + '/' + item.version
    } else {
      const base = 'tasks/' + root + '/results'
      const list = (await props.request(base)).items
      if (!valid()) return
      const result = list.find(row => row.artifact_id === item.ref && row.version === item.version
        && row.task_id === node.task_id && row.revision_no === attempt.revision_no && row.attempt_no === attempt.attempt_no)
      if (!result || item.root_id !== root) throw new Error()
      kind = result.kind
      body = result.inline
      path = base + '/' + item.ref + '/' + item.version
    }
    if (download) {
      const blob = await props.request(path + '/download', null, null, 'GET', { as: 'blob' })
      if (!valid()) return
      const link = document.createElement('a')
      link.download = item.name || 'result-' + item.ref + '-v' + item.version + '.txt'
      link.href = URL.createObjectURL(blob)
      link.click()
      setTimeout(() => URL.revokeObjectURL(link.href), 1000)
      dialog.value.close()
      return
    }
    const data = body != null ? { text: body } : await props.request(path + (file.value ? '/preview' : '/content'),
      null, null, 'GET', { as: 'text' })
    if (!valid()) return
    text.value = data.text
    meta.value = { kind, truncated: data.truncated }
  } catch (e) {
    if (!valid()) return
    error.value = true
    if (['unauthenticated', 'forbidden'].includes(e.code)) {
      dialog.value.close()
      emit('expired')
    }
  } finally {
    if (valid()) busy.value = false
  }
}

function refresh() {
  if (!busy.value) read()
}

function open() {
  dialog.value.showModal()
  window.addEventListener('focus', refresh)
  read()
}
</script>

<template>
  <button class="artifact" type="button" @click="open"><FileText />{{ title }}</button>
  <Teleport to="body">
    <dialog ref="dialog" class="agent-center graph-preview" :aria-labelledby="id" @close="clear">
      <header class="agent-heading">
        <button :aria-label="labels.back" @click="dialog.close()"><ArrowLeft />{{ labels.back }}</button>
        <div class="agent-heading-title"><h2 :id="id">{{ title }}</h2></div>
        <button :disabled="busy" :aria-label="labels.download" @click="read(true)"><Download /></button>
      </header>
      <div class="agent-body">
        <p v-if="busy" role="status">{{ labels.loading }}</p>
        <p v-else-if="error" role="alert">{{ labels.previewError }}</p>
        <template v-if="meta">
          <p v-if="meta.truncated" role="status">{{ labels.truncated }}</p>
          <StructuredResult :kind="meta.kind" :text="text" />
        </template>
      </div>
    </dialog>
  </Teleport>
</template>

<style scoped>
.artifact { text-align: left; color: var(--accent); max-width: 100%; overflow-wrap: anywhere; }
.graph-preview { max-width: 760px; max-height: 84dvh; }
.graph-preview h2 { font-size: 16px; overflow-wrap: anywhere; }
</style>
