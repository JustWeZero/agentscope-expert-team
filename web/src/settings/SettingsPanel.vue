<script setup>
import { computed, onMounted, ref } from 'vue'
import { Pencil, Plus, Settings2, Trash2, X } from 'lucide-vue-next'

const props = defineProps({ request: Function, disabled: Boolean, remaining: Number })
const emit = defineEmits(['expired', 'mode', 'insert'])
const dialog = ref()
const settings = ref(null)
const picking = ref(false)
const scope = ref('personal')
const editor = ref(null)
const unsaved = ref(null)
const pending = ref(false)
const error = ref('')
const notice = ref('')
const labels = { personal: '个人提示词', preset: '平台预置' }
const visible = computed(() => settings.value?.prompts.filter(item => item.scope === scope.value) || [])
const writable = computed(() => scope.value === 'personal' || settings.value?.manage_presets)

async function load() {
  const current = await props.request('settings')
  emit('mode', current.send_mode)
  if (dialog.value?.open) settings.value = current
}

async function run(action) {
  if (pending.value) return
  pending.value = true
  error.value = notice.value = ''
  try {
    await action()
  } catch (e) {
    if (['unauthenticated', 'forbidden', 'session_required'].includes(e.code)) {
      dialog.value?.close()
      emit('expired')
      return
    }
    if (['preset_forbidden', 'not_found'].includes(e.code)) {
      if (editor.value) unsaved.value = { name: editor.value.name, body: editor.value.body }
      settings.value = editor.value = null
      try {
        await load()
      } catch {
        error.value = '权限或列表已变化。请重新打开设置，检查保存结果。'
        return
      }
    }
    error.value = e.code ? e.message : '暂时无法连接，请重新打开设置核对结果。'
  } finally {
    pending.value = false
  }
}

function open(picker = false) {
  picking.value = picker
  scope.value = 'personal'
  settings.value = editor.value = unsaved.value = null
  dialog.value.showModal()
  run(load)
}

function changeMode(event) {
  const send_mode = event.target.value
  event.target.value = settings.value.send_mode
  run(async () => {
    const result = await props.request('settings', { send_mode }, null, 'PATCH')
    settings.value.send_mode = result.send_mode
    emit('mode', result.send_mode)
    notice.value = '已保存发送方式。'
  })
}

function edit(item) {
  editor.value = item ? { ...item } : { name: '', body: '' }
  unsaved.value = null
  error.value = notice.value = ''
}

function save() {
  const { prompt_id, name, body } = editor.value
  const data = { name: name.trim(), body }
  run(async () => {
    const saved = prompt_id
      ? await props.request('settings/prompts/' + prompt_id, data, null, 'PATCH')
      : await props.request('settings/prompts', { ...data, scope: scope.value })
    settings.value.prompts = [saved, ...settings.value.prompts.filter(p => p.prompt_id !== saved.prompt_id)]
    editor.value = null
    notice.value = scope.value === 'personal' ? '已保存个人提示词。' : '已保存平台预置提示词。'
  })
}

function remove(item) {
  if (!confirm('确定删除' + labels[scope.value] + '“' + item.name + '”？')) return
  run(async () => {
    await props.request('settings/prompts/' + item.prompt_id, null, null, 'DELETE')
    settings.value.prompts = settings.value.prompts.filter(p => p.prompt_id !== item.prompt_id)
    notice.value = '已删除提示词。'
  })
}

function insert(item) {
  if (item.body.length > props.remaining) {
    error.value = '插入后将超过 32000 字符，请先缩短草稿。'
    return
  }
  dialog.value.close()
  emit('insert', item.body)
}

onMounted(() => run(load))
defineExpose({ open })
</script>

<template>
  <button type="button" class="space" :disabled="disabled || pending" @click="open()">
    <Settings2 aria-hidden="true" />个人设置
  </button>
  <Teleport to="body">
    <dialog ref="dialog" aria-labelledby="settings-title" @cancel="pending && $event.preventDefault()"
      @close="settings = editor = unsaved = null">
      <header>
        <h2 id="settings-title">
          {{ editor ? (editor.prompt_id ? '编辑提示词' : '新建提示词') : picking ? '插入提示词' : '个人设置' }}
        </h2>
        <button type="button" aria-label="关闭窗口" :disabled="pending" @click="dialog.close()"><X /></button>
      </header>
      <p v-if="error" class="error" role="alert">{{ error }}</p>
      <p v-else-if="pending" class="hint" role="status">正在处理…</p>
      <p v-else-if="notice" class="saved" role="status">{{ notice }}</p>
      <button v-if="unsaved && settings" class="recover" :disabled="pending"
        @click="scope = 'personal'; edit(unsaved)">将未保存的内容另存为个人提示词</button>

      <form v-if="editor" @submit.prevent="save">
        <p class="hint">{{ scope === 'preset' ? '平台预置提示词对组织内所有成员可见。' : '个人提示词仅自己可见，可在各空间使用。' }}</p>
        <label for="prompt-name">名称</label>
        <input id="prompt-name" v-model="editor.name" required maxlength="60" :readonly="pending"
          autocomplete="off" placeholder="例如，整理会议纪要" />
        <label for="prompt-body">提示词内容<span>{{ editor.body.length }} / 8000</span></label>
        <textarea id="prompt-body" v-model="editor.body" required maxlength="8000" :readonly="pending"
          rows="7" placeholder="输入想要重复使用的要求…" />
        <footer>
          <button type="button" :disabled="pending" @click="editor = null; error = ''">取消</button>
          <button class="solid" :disabled="pending || !editor.name.trim() || !editor.body.trim()">保存提示词</button>
        </footer>
      </form>

      <template v-else-if="settings">
        <label v-if="!picking" class="mode">
          发送方式
          <select :value="settings.send_mode" :disabled="pending" @change="changeMode">
            <option value="enter">Enter 发送</option>
            <option value="ctrl_enter">Ctrl / ⌘ + Enter 发送</option>
          </select>
        </label>
        <nav>
          <button v-for="(label, value) in labels" :key="value" :aria-pressed="scope === value"
            :disabled="pending" @click="scope = value; error = notice = ''">{{ label }}</button>
          <button v-if="!picking && writable" class="add" :disabled="pending" @click="edit()">
            <Plus aria-hidden="true" />新建提示词
          </button>
        </nav>
        <p class="hint" v-if="picking">插入后可继续编辑，确认内容后再发送。</p>
        <p class="hint" v-else-if="scope === 'personal'">仅自己可见。在对话输入框选择“提示词”即可插入。</p>
        <p class="hint" v-else>组织成员都能使用，只有组织管理员可以修改。</p>
        <p v-if="!visible.length" class="empty">暂无{{ labels[scope] }}{{ scope === 'preset' ? '提示词' : '' }}</p>
        <ul>
          <li v-for="item in visible" :key="item.prompt_id">
            <div class="prompt">
              <strong>{{ item.name }}</strong>
              <p>{{ item.body }}</p>
            </div>
            <button v-if="picking" class="solid" :disabled="pending" @click="insert(item)">插入草稿</button>
            <template v-else-if="writable">
              <button :disabled="pending" :aria-label="'编辑' + item.name" title="编辑" @click="edit(item)">
                <Pencil aria-hidden="true" />
              </button>
              <button :disabled="pending" :aria-label="'删除' + item.name" title="删除" @click="remove(item)">
                <Trash2 aria-hidden="true" />
              </button>
            </template>
          </li>
        </ul>
      </template>
    </dialog>
  </Teleport>
</template>

<style scoped>
dialog {
  width: min(560px, calc(100% - 28px));
  max-height: calc(100dvh - 36px);
  color: inherit;
  border: none;
  border-radius: 18px;
  padding: clamp(18px, 4vw, 28px);
  box-shadow: 0 16px 68px #082f3045;
}
dialog::backdrop { background: #0b282d61; }
header, footer, nav, li { display: flex; align-items: center; gap: 6px; }
header { justify-content: space-between; }
h2 { margin: 0; font-size: 21px; }
dialog button { flex: none; padding: 8px 10px; font-size: 14px; min-height: 36px; gap: 4px; }
dialog button:hover:enabled, button[aria-pressed=true] { color: var(--accent); background: #eaf5f2; }
button[aria-pressed=true] { font-weight: 600; }
dialog button.solid { background: var(--accent); color: white; padding: 9px 16px; }
dialog button.solid:hover:enabled { background: #005c50; }
.saved, .hint, .prompt p { font-size: 14px; line-height: 1.6; margin-top: 12px; }
.saved, .add, .recover { color: var(--accent); }
.recover { margin-top: 8px; background: #eaf5f2; }
.mode { align-items: center; padding-bottom: 20px; border-bottom: 1px solid #dfe8e6; }
form { margin-top: 12px; }
select, input, textarea {
  padding: 10px 12px;
  border-radius: 10px;
  border: 1px solid var(--border);
  font: inherit;
  color: inherit;
  background: white;
}
select { font-size: 14px; max-width: 72%; }
input, textarea { width: 100%; }
textarea { resize: vertical; line-height: 1.6; }
input:focus-visible, textarea:focus-visible, select:focus-visible { outline: 2px solid var(--accent); }
nav { margin-top: 16px; flex-wrap: wrap; }
.add { margin-left: auto; }
.empty { padding: 34px 10px; text-align: center; color: var(--secondary); }
ul { padding: 0; margin-bottom: 0; }
li { border-top: 1px solid #e2ebe9; padding: 16px 0 10px; align-items: flex-start; }
.prompt { min-width: 0; flex: 1; overflow-wrap: anywhere; font-size: 15px; }
.prompt p { margin-top: 6px; white-space: pre-wrap; color: var(--secondary); max-height: 9em; overflow-y: auto; }
footer { margin-top: 18px; justify-content: flex-end; }
@media (max-width: 420px) {
  dialog button { padding-inline: 6px; }
  nav { gap: 2px; }
}
</style>
