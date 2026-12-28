<script setup>
import { Braces, Pencil, Plus, Trash2, X } from 'lucide-vue-next'
import { computed, ref } from 'vue'

const props = defineProps({ request: Function, user: Object, disabled: Boolean })
const emit = defineEmits(['expired'])
const url = 'settings/variables'
const dialog = ref()
const inventory = ref(null)
const scope = ref('personal')
const editor = ref(null)
const value = ref('')
const pending = ref(false)
const error = ref('')
const notice = ref('')
const visible = computed(() => inventory.value?.variables.filter(item => item.scope === scope.value) || [])
const writable = computed(() => scope.value === 'personal' || inventory.value?.manage_presets)

function workspaceLabel(id) {
  const space = inventory.value?.workspaces.find(item => item.workspace_id === id)
  return space?.name || (space?.kind === 'public' ? '公共空间'
    : space?.kind === 'personal' ? '个人空间' : '当前空间')
}

function clearEditor() {
  editor.value = null
  value.value = ''
}

async function load() {
  inventory.value = await props.request(url)
}

async function run(action) {
  if (pending.value) return
  pending.value = true
  error.value = notice.value = ''
  try {
    await action()
  } catch (failure) {
    if (['unauthenticated', 'forbidden', 'session_required'].includes(failure.code)) {
      dialog.value?.close()
      emit('expired')
      return
    }
    if (['preset_forbidden', 'not_found', 'variable_changed'].includes(failure.code)) {
      clearEditor()
      inventory.value = null
      try { await load() } catch {}
    }
    error.value = failure.message || '暂时无法获取运行变量。'
  } finally {
    pending.value = false
  }
}

function open() {
  scope.value = 'personal'
  inventory.value = null
  clearEditor()
  dialog.value?.showModal()
  run(load)
}

function switchScope(next) {
  scope.value = next
  clearEditor()
  error.value = notice.value = ''
}

function edit(item) {
  value.value = ''
  editor.value = item
    ? { ...item, grants: item.grants.map(grant => ({ ...grant })) }
    : { name: '', grants: [{ workspace_id: props.user.workspace_id, host: '' }] }
}

function save() {
  const { variable_id, version, name, grants } = editor.value
  const body = {
    value: value.value,
    grants: grants.map(grant => ({ workspace_id: grant.workspace_id, host: grant.host.trim() })),
  }
  value.value = ''
  run(async () => {
    if (variable_id) {
      await props.request(url + '/' + variable_id, { ...body, version }, null, 'PATCH')
    } else {
      await props.request(url, { ...body, scope: scope.value, name: name.trim() })
    }
    clearEditor()
    await load()
    notice.value = variable_id ? '已轮换变量。' : '已保存变量。'
  })
}

function revoke(item, grant) {
  if (!confirm('撤销此主机授权？')) return
  const query = new URLSearchParams({ ...grant, version: item.version })
  run(async () => {
    await props.request(url + '/' + item.variable_id + '/grant?' + query, null, null, 'DELETE')
    await load()
    notice.value = '已撤销主机授权。'
  })
}

function remove(item) {
  if (!confirm('删除变量“' + item.name + '”？')) return
  run(async () => {
    await props.request(url + '/' + item.variable_id + '?version=' + item.version, null, null, 'DELETE')
    clearEditor()
    await load()
    notice.value = '已删除变量。'
  })
}
</script>

<template>
  <button type="button" class="space" :disabled="disabled" @click="open">
    <Braces />运行变量
  </button>
  <Teleport to="body">
    <dialog ref="dialog" aria-labelledby="variables-title" @close="clearEditor" @cancel="pending && $event.preventDefault()">
      <header>
        <h2 id="variables-title">运行变量</h2>
        <button type="button" class="icon" aria-label="关闭运行变量" :disabled="pending" @click="dialog.close()"><X /></button>
      </header>
      <div class="sources">
        <nav aria-label="变量来源">
          <button type="button" :aria-pressed="scope === 'personal'" :disabled="pending" @click="switchScope('personal')">个人变量</button>
          <button type="button" :aria-pressed="scope === 'preset'" :disabled="pending" @click="switchScope('preset')">平台预置</button>
        </nav>
        <button v-if="inventory && writable && !editor" class="save" type="button" :disabled="pending" @click="edit()"><Plus />新增变量</button>
      </div>
      <p v-if="error" role="alert" class="error">{{ error }}</p>
      <p v-if="notice" role="status">{{ notice }}</p>
      <p v-if="!inventory && pending" role="status">正在加载变量…</p>
      <template v-if="inventory">
        <form v-if="editor" @submit.prevent="save">
          <label>变量名称
            <input v-model="editor.name" :disabled="pending || !!editor.variable_id"
              required maxlength="64" pattern="[A-Z_][A-Z0-9_]{0,63}" placeholder="SERVICE_TOKEN" />
          </label>
          <label>{{ editor.variable_id ? '新变量值' : '变量值' }}
            <input v-model="value" type="password" autocomplete="new-password" :disabled="pending" required maxlength="4096" />
          </label>
          <fieldset :disabled="pending">
            <legend>授权主机</legend>
            <div v-for="(grant, i) in editor.grants" :key="i" class="grant">
              <label v-if="scope === 'preset'">工作空间
                <select v-model="grant.workspace_id" required>
                  <option v-for="space in inventory.workspaces" :key="space.workspace_id" :value="space.workspace_id">
                    {{ workspaceLabel(space.workspace_id) }}
                  </option>
                </select>
              </label>
              <label>主机
                <input v-model="grant.host" required maxlength="253" placeholder="service.example" />
              </label>
              <button type="button" class="icon danger" :aria-label="'移除主机 ' + (i + 1)" :disabled="editor.grants.length === 1"
                @click="editor.grants.splice(i, 1)"><Trash2 /></button>
            </div>
            <button type="button" :disabled="editor.grants.length >= 32"
              @click="editor.grants.push({ workspace_id: user.workspace_id, host: '' })"><Plus />添加主机</button>
          </fieldset>
          <div class="actions">
            <button type="button" :disabled="pending" @click="clearEditor">取消</button>
            <button type="submit" class="save" :disabled="pending">{{ editor.variable_id ? '轮换变量' : '保存变量' }}</button>
          </div>
        </form>
        <p v-if="!visible.length && !editor" class="empty">此范围暂无变量。</p>
        <ul v-else-if="visible.length" class="variables">
          <li v-for="item in visible" :key="item.variable_id">
            <div class="item-heading">
              <strong>{{ item.name }}</strong><span>版本 {{ item.version }}</span>
              <button v-if="writable" type="button" class="icon" :aria-label="'轮换 ' + item.name" :disabled="pending" @click="edit(item)"><Pencil /></button>
              <button v-if="writable" type="button" class="icon danger" :aria-label="'删除 ' + item.name" :disabled="pending" @click="remove(item)"><Trash2 /></button>
            </div>
            <p v-if="!item.grants.length">尚无可用主机授权。</p>
            <ul v-else class="hosts">
              <li v-for="grant in item.grants" :key="grant.workspace_id + ':' + grant.host">
                <span>{{ grant.host }}</span>
                <span v-if="scope === 'preset' && inventory.manage_presets">{{ workspaceLabel(grant.workspace_id) }}</span>
                <button v-if="writable" class="danger" type="button" :disabled="pending" @click="revoke(item, grant)">撤销授权</button>
              </li>
            </ul>
          </li>
        </ul>
      </template>
      <button v-if="!inventory && !pending" type="button" @click="run(load)">重新加载</button>
    </dialog>
  </Teleport>
</template>

<style scoped>
dialog {
  width: min(580px, calc(100% - 32px));
  max-height: calc(100dvh - 32px);
  padding: 24px;
  border: 0;
  border-radius: 18px;
  color: inherit;
  font-size: 14px;
  line-height: 1.5;
  overflow-wrap: anywhere;
  box-shadow: 0 16px 68px #082f3045;
}
dialog::backdrop { background: #0b282d61; }
header, .sources, nav, .item-heading, .actions, .hosts li { display: flex; align-items: center; gap: 8px; }
header, .sources { justify-content: space-between; }
h2 { margin: 0; font-size: 20px; }
.sources { flex-wrap: wrap; margin: 16px 0; }
nav { padding: 4px; border-radius: 10px; background: #edf5f2; gap: 4px; }
dialog button { gap: 6px; padding: 6px 12px; min-height: 36px; border-radius: 8px; }
dialog svg { width: 16px; height: 16px; }
button:hover:where(:enabled) { background: #edf5f2; color: var(--accent); }
button:disabled { cursor: default; opacity: .55; }
nav button { min-height: 32px; color: var(--secondary); }
nav button[aria-pressed="true"] { background: white; color: var(--accent); box-shadow: 0 1px 4px #15343b1a; font-weight: 600; }
.icon { flex: none; width: 36px; padding: 0; }
.save { color: white; background: var(--accent); font-weight: 600; }
.save:enabled:hover { color: white; background: #005c50; }
.danger { color: #a63227; }
.danger:enabled:hover { color: #902619; background: #fff1ed; }
.empty { text-align: center; padding: 24px 0; color: var(--secondary); }
.error, [role="status"] { margin: 0 0 12px; }
[role="status"], fieldset button { color: var(--accent); }
ul { margin: 0; padding: 0; list-style: none; }
.variables > li { padding: 12px 0; border-top: 1px solid #dfe8e6; }
.variables > li:last-child { padding-bottom: 0; }
.item-heading strong, .hosts li > span:first-child { flex: 1; }
.item-heading span, .hosts, li p { color: var(--secondary); font-size: 13px; }
.hosts li, li p { margin-top: 6px; }
.hosts span + span { max-width: 36%; font-size: 12px; }
.hosts button { flex: none; padding: 4px 6px; min-height: 32px; }
form { display: grid; gap: 14px; margin: 0 0 16px; }
label { display: grid; grid-template-columns: minmax(0, 1fr); gap: 6px; min-width: 0; margin: 0; font-size: 14px; }
input, select {
  width: 100%;
  min-width: 0;
  height: 38px;
  padding: 0 10px;
  border: 1px solid var(--border);
  border-radius: 8px;
  font: inherit;
  font-weight: 400;
  color: inherit;
  background: white;
}
input::placeholder { font-size: 14px; }
input:focus, select:focus { outline: 0; border-color: var(--accent); box-shadow: 0 0 0 3px #06756418; }
input:disabled, select:disabled { color: var(--secondary); background: #f3f7f6; }
fieldset { margin: 0; padding: 10px 12px; border: 1px solid #dfe8e6; border-radius: 10px; min-width: 0; }
legend { font-weight: 600; }
.grant { display: flex; align-items: end; gap: 8px; margin-bottom: 8px; }
.grant label { flex: 1; color: var(--secondary); font-size: 13px; font-weight: 400; }
.actions { justify-content: flex-end; }
.actions button:first-child { border: 1px solid var(--border); }
@media (max-width: 480px) {
  dialog { padding: 16px; }
  nav { flex: 1; }
  nav button { flex: 1; white-space: nowrap; padding-inline: 6px; }
  .grant { flex-wrap: wrap; }
  .grant label:first-child:not(:last-of-type) { flex-basis: 100%; }
  .item-heading { gap: 4px; }
  .hosts li { display: grid; grid-template-columns: minmax(0, 1fr) auto; row-gap: 2px; }
  .hosts span + span { grid-column: 1; max-width: none; }
  .hosts button { grid-area: 1 / 2 / span 2; }
}
</style>
