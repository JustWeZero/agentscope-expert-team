<script setup>
import { nextTick, ref } from 'vue'
import { Ellipsis, Pencil, Trash2 } from 'lucide-vue-next'

const props = defineProps({ item: Object, request: Function, disabled: Boolean })
const emit = defineEmits(['changed', 'expired'])
const popup = ref(null)
const modal = ref(null)
const field = ref(null)
const title = ref('')
const removing = ref(false)
const busy = ref(false)
const error = ref('')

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
  title.value = props.item.title
  error.value = ''
  await nextTick()
  modal.value.showModal()
  field.value?.select()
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
      @cancel="busy && $event.preventDefault()">
      <form @submit.prevent="save">
        <h2>{{ removing ? '删除对话？' : '重命名对话' }}</h2>
        <p v-if="removing">将删除“{{ item.title }}”的所有问答，并停止正在生成的内容。删除后无法从历史中恢复。</p>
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
input { border-radius: 8px; border: 1px solid var(--border); height: 42px; }
input:focus { outline: 2px solid var(--accent); }
.buttons { display: flex; justify-content: end; gap: 10px; margin-top: 22px; }
.buttons button { padding: 9px 18px; font-size: 14px; background: #edf4f1; }
.buttons button[type=submit] { background: var(--accent); color: white; }
.buttons button.remove { background: #b1342f; }
</style>
