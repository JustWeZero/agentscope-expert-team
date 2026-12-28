<script setup>
import { nextTick, ref } from 'vue'
import { Copy, Ellipsis, Pencil, Trash2 } from 'lucide-vue-next'

const props = defineProps({ item: Object, request: Function, disabled: Boolean })
const emit = defineEmits(['changed', 'expired'])
const popup = ref(null)
const modal = ref(null)
const field = ref(null)
const title = ref('')
const removing = ref(false)
const busy = ref(false)
const error = ref('')
const preview = ref(null)
const checking = ref(false)
const copyStatus = ref('')
let generation = 0

function show(event) {
  const box = event.currentTarget.getBoundingClientRect()
  const panel = popup.value
  panel.style.left = Math.max(8, box.right - 142) + 'px'
  panel.style.top = (box.bottom + 110 < innerHeight ? box.bottom + 3 : box.top - 104) + 'px'
  panel.togglePopover()
}

async function edit(remove) {
  popup.value.hidePopover()
  removing.value = remove
  preview.value = null
  copyStatus.value = ''
  title.value = props.item.title
  error.value = ''
  await nextTick()
  modal.value.showModal()
  field.value?.select()
  if (remove) readPreview()
}

async function readPreview() {
  const id = props.item.conversation_id
  const current = ++generation
  checking.value = true
  try {
    const { pending_count, verification_ids, deletion_notice, pending_operations } = await props.request('conversations/' + id)
    if (current !== generation) return
    preview.value = { count: pending_count, ids: verification_ids.join('\n'), notice: deletion_notice, operations: pending_operations }
    error.value = ''
  } catch (e) {
    if (current !== generation) return
    if (['unauthenticated', 'forbidden'].includes(e.code)) return emit('expired')
    if (e.code === 'not_found') return emit('changed', { id, removed: true })
    error.value = '暂时无法获取未决写入笔数和核实标识。'
  } finally {
    if (current === generation) checking.value = false
  }
}

async function copy() {
  try {
    await navigator.clipboard.writeText(preview.value.ids)
    copyStatus.value = '已复制核实标识。'
  } catch {
    field.value?.select()
    copyStatus.value = '请手动复制选中的核实标识。'
  }
}

async function save() {
  if (busy.value || (!removing.value && !title.value.trim())) return
  const id = props.item.conversation_id
  busy.value = true
  try {
    await props.request('conversations/' + id, removing.value ? null : { title: title.value.trim() },
      null, removing.value ? 'DELETE' : 'PATCH')
    modal.value.close()
    emit('changed', { id, removed: removing.value })
  } catch (e) {
    if (['unauthenticated', 'forbidden'].includes(e.code)) return emit('expired')
    if (e.code === 'not_found') return emit('changed', { id, removed: true })
    error.value = e.code ? e.message : '操作结果未确认，请刷新查看。'
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <button class="more" aria-label="对话操作" aria-haspopup="true" title="对话操作"
    :disabled="disabled" @click="show"><Ellipsis /></button>
  <div ref="popup" class="actions" popover="auto">
    <button @click="edit(false)"><Pencil />重命名</button>
    <button class="danger" @click="edit(true)"><Trash2 />删除</button>
  </div>
  <Teleport to="body">
    <dialog ref="modal" class="edit-chat" :aria-label="removing ? '删除对话' : '重命名对话'"
      @close="generation++" @cancel="busy && $event.preventDefault()">
      <form @submit.prevent="save">
        <h2>{{ removing ? '删除对话？' : '重命名对话' }}</h2>
        <template v-if="removing">
          <p>将删除“{{ item.title }}”的所有问答，并停止正在生成的内容。删除后无法从历史中恢复。</p>
          <template v-if="preview">
            <p><strong>当前有 {{ preview.count }} 笔未决写入。</strong>{{ preview.notice }}</p>
            <ul v-if="preview.operations?.length" class="pending">
              <li v-for="item in preview.operations" :key="item.operation_id">
                操作 #{{ item.operation_id }} · {{ item.responsible }} · {{ item.query_ref ? '可按原号核实' : '无核实标识' }}
                <code v-if="preview.operations.length > 1 && item.query_ref">{{ item.query_ref }}</code>
                <span v-if="item.tracking === 'stopped'"> · 已停止跟踪</span>
              </li>
            </ul>
            <template v-if="preview.ids">
              <label>核实标识<textarea ref="field" :value="preview.ids" readonly rows="2" @focus="$event.target.select()" /></label>
              <button type="button" class="copy" @click="copy"><Copy :size="16" />复制核实标识</button>
              <span role="status">{{ copyStatus }}</span>
            </template>
            <p v-if="preview.count" class="tip">删除时会重新核对未决写入，期间新增的操作也会纳入。</p>
          </template>
          <p v-else>删除不会撤销远端操作。
            <span v-if="checking" role="status">正在查看未决写入…</span>
            <button v-else type="button" class="copy" @click="readPreview">重新查看</button>
          </p>
        </template>
        <label v-else>对话标题<input ref="field" v-model="title" required maxlength="80" :disabled="busy" /></label>
        <p v-if="error" class="error" role="alert">{{ error }}</p>
        <div class="buttons">
          <button type="button" :disabled="busy" @click="modal.close()">取消</button>
          <button type="submit" :class="{ remove: removing }" :disabled="busy || (!removing && !title.trim())">
            {{ removing ? '确认删除' : '保存' }}
          </button>
        </div>
      </form>
    </dialog>
  </Teleport>
</template>

<style scoped>
.signed nav .more { width: 34px; height: 34px; padding: 8px; flex: none; justify-content: center; color: #49645e; }
.signed nav .more:hover { background: #d6e8e2; }
.actions, .edit-chat { border-radius: 14px; border: 1px solid #dce5e3; box-shadow: 0 8px 24px #1d403521; color: #183732; }
.actions { position: fixed; inset: auto; margin: 0; width: 142px; padding: 5px; }
.signed nav .actions button { padding: 10px; }
.signed nav .danger { color: #b1342f; }
.edit-chat { padding: 24px; width: min(400px, 92vw); overflow-wrap: anywhere; }
.edit-chat::backdrop { background: #0f2f3260; }
form, h2 { margin: 0; }
h2 { font-size: 18px; }
p { margin-top: 14px; font-size: 14px; line-height: 1.7; }
label { display: grid; grid-template-columns: minmax(0,1fr); gap: 8px; font-size: 14px; }
textarea { color: inherit; border-radius: 8px; border: 1px solid var(--border); padding: 8px; resize: vertical; }
.pending { max-height: 24dvh; overflow: auto; padding: 10px 12px; border-radius: 8px; list-style: none; background: #f2f7f5; font-size: 13px; line-height: 1.7; }
.pending code { display: block; font-size: 12px; }
.tip { color: #784810; font-size: 13px; }
.copy, [role=status] { color: var(--accent); font-size: 13px; }
.copy { gap: 6px; padding: 7px 0; }
input { border-radius: 8px; border: 1px solid var(--border); height: 42px; }
input:focus { outline: 2px solid var(--accent); }
.buttons { display: flex; justify-content: end; gap: 10px; margin-top: 22px; }
.buttons button { padding: 9px 18px; font-size: 14px; background: #edf4f1; }
.buttons button[type=submit] { background: var(--accent); color: white; }
.buttons button.remove { background: #b1342f; }
</style>
