<script setup>
import { computed, ref } from 'vue'
import { Files, X } from 'lucide-vue-next'

const props = defineProps({ task: Object, request: Function, disabled: Boolean })
const emit = defineEmits(['pin', 'expired', 'open'])
const dialog = ref()
const busy = ref(false)
const error = ref('')
const detail = ref()
const selected = ref([])
const checked = ref([])
let generation = 0
const finished = computed(() => !['active', 'waiting'].includes(props.task.state))
const fileKey = f => [f.file_id, f.version].join('/')
const artifacts = computed(() => detail.value?.items.filter(x => selected.value.includes(x.artifact_id)) || [])
const files = computed(() => {
  const unique = new Map()
  for (const item of artifacts.value) {
    for (const file of item.files) unique.set(fileKey(file), { ...file, owner: item.artifact_id })
  }
  return [...unique.values()].filter(f => checked.value.includes(fileKey(f)))
})

function close() {
  generation++
  detail.value = undefined
  selected.value = []
  checked.value = []
  busy.value = false
}

async function show() {
  const id = ++generation
  error.value = ''
  busy.value = true
  dialog.value.showModal()
  try {
    const data = await props.request('tasks/' + props.task.root_id + '/goal')
    if (id === generation && dialog.value?.open) detail.value = data
  } catch (e) {
    if (id !== generation) return
    if (['unauthenticated', 'forbidden'].includes(e.code)) emit('expired')
    else error.value = e.code ? e.message : '暂时无法读取来源，请稍后重试。'
  } finally {
    if (id === generation) busy.value = false
  }
}

function apply() {
  const sources = artifacts.value.map(({ artifact_id, version, task_id, attempt_no }) => ({
    artifact_id, version, task_id, attempt_no,
    files: files.value.filter(f => f.owner === artifact_id).map(({ file_id, version }) => ({ file_id, version })),
  }))
  emit('pin', { source_root_id: detail.value.root_id, source_revision_no: detail.value.revision_no, sources })
  dialog.value.close()
}
</script>

<template>
  <button class="insert goal-entry" type="button" :disabled="disabled || busy" @click="show">
    <Files />{{ task.state === 'partial' ? '补件另开' : task.state === 'cancelled' || task.state === 'failed' ? '另开任务' : finished ? '引用成果另开' : '查看目标来源' }}
  </button>
  <Teleport to="body">
    <dialog ref="dialog" class="chat-dialog" aria-labelledby="goal-title" @close="close">
      <header>
        <h2 id="goal-title">{{ finished ? detail?.items.length ? '选择已有成果' : '另开任务' : '目标来源' }}</h2>
        <button type="button" aria-label="关闭目标来源" @click="dialog.close()"><X /></button>
      </header>
      <p v-if="busy" role="status">正在核对授权和版本…</p>
      <p v-if="error" role="alert">{{ error }}</p>
      <section v-if="detail" class="sources">
        <h3>目标 #{{ detail.root_id }} · 修订 {{ detail.revision_no }}</h3>
        <template v-if="detail.source_root_id">
          <button type="button" class="insert" @click="emit('open', detail.source_root_id)">
            查看原目标 #{{ detail.source_root_id }} · 修订 {{ detail.source_revision_no }}
          </button>
          <p v-for="row of detail.inputs" :key="row.input_no">
            只读输入 {{ row.input_no }} · {{ row.name }} · 第 {{ row.file_version || row.version }} 版
          </p>
        </template>
        <p v-else-if="!detail.can_reopen">这是独立目标，没有引用其他目标的成果。</p>
        <p v-if="detail.pending" role="status">原目标有 {{ detail.pending }} 项写入待核实。请回到原记录核查，另开后不会重新提交。</p>
        <template v-if="detail.can_reopen">
          <p>将在本对话中新建独立实例。只把选中的固定版本和新材料交给它，原目标保持结束状态。</p>
          <p v-if="!detail.items.length">将使用新输入和新附件，不带入原任务内容。</p>
          <div v-for="row in detail.items" :key="row.artifact_id" class="source">
            <label>
              <input type="checkbox" v-model="selected" :value="row.artifact_id" />
              <span>{{ row.producer }} · {{ row.tool || '最终答复' }} · 第 {{ row.version }} 版
                <small>任务 #{{ row.task_id }} · 尝试 {{ row.attempt_no }} · 成果 #{{ row.artifact_id }}</small>
              </span>
            </label>
            <p v-if="row.inline">{{ row.inline.slice(0, 180) }}{{ row.inline.length > 180 ? '…' : '' }}</p>
            <label v-for="file in row.files" :key="fileKey(file)" class="file">
              <input type="checkbox" :disabled="!selected.includes(row.artifact_id)" v-model="checked" :value="fileKey(file)" />
              {{ file.name }} · 第 {{ file.version }} 版
            </label>
          </div>
          <p v-if="artifacts.length > 8 || files.length > 8" role="alert">每次最多选择八份成果和八份文件。</p>
        </template>
      </section>
      <footer v-if="detail?.can_reopen">
        <small>{{ artifacts.length }} 份成果 · {{ files.length }} 份文件</small>
        <button type="button" class="confirm" :disabled="disabled || artifacts.length > 8 || files.length > 8"
          @click="apply">{{ detail.items.length ? '添加到新目标' : '填写新任务' }}</button>
      </footer>
    </dialog>
  </Teleport>
</template>

<style scoped>
.goal-entry { margin: 8px 0; gap: 5px; }
.goal-entry svg { width: 16px; height: 16px; }
.sources { overflow-y: auto; min-height: 0; overflow-wrap: anywhere; }
.source { margin-top: 12px; padding: 13px; border: 1px solid var(--border); border-radius: 12px; }
.source:has(input:checked) { border-color: #80af9f; background: #f5faf8; }
.source label { display: flex; align-items: flex-start; justify-content: flex-start; gap: 9px; font-size: 14px; cursor: pointer; }
.sources, .source { width: 100%; box-sizing: border-box; }
.source label span { text-align: left; min-width: 0; }
.source input { width: 16px; height: 16px; margin: 2px 0; flex: none; accent-color: var(--accent); }
.source small { display: block; color: var(--secondary); margin-top: 3px; }
.source p, .file { margin: 10px 0 0 24px; }
footer { flex-wrap: wrap; justify-content: space-between; }
footer small { color: var(--secondary); }
</style>
