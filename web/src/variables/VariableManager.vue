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
  <div class="variable-manager">
    <button type="button" class="variable-trigger" :disabled="disabled" @click="open">
      <Braces />运行变量
    </button>
    <dialog ref="dialog" aria-labelledby="variables-title" @close="clearEditor" @cancel="pending && $event.preventDefault()">
      <header>
        <h2 id="variables-title">运行变量</h2>
        <button type="button" class="icon" aria-label="关闭运行变量" :disabled="pending" @click="dialog.close()"><X /></button>
      </header>
      <nav aria-label="变量来源">
        <button type="button" :aria-pressed="scope === 'personal'" :disabled="pending" @click="switchScope('personal')">个人变量</button>
        <button type="button" :aria-pressed="scope === 'preset'" :disabled="pending" @click="switchScope('preset')">平台预置</button>
      </nav>
      <p v-if="error" role="alert" class="error">{{ error }}</p>
      <p v-if="notice" role="status">{{ notice }}</p>
      <p v-if="!inventory && pending" role="status">正在加载变量…</p>
      <template v-if="inventory">
        <button v-if="writable && !editor" class="add" type="button" :disabled="pending" @click="edit()"><Plus />新增变量</button>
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
              <button type="button" class="icon" :aria-label="'移除主机 ' + (i + 1)" :disabled="editor.grants.length === 1"
                @click="editor.grants.splice(i, 1)"><Trash2 /></button>
            </div>
            <button type="button" :disabled="editor.grants.length >= 32"
              @click="editor.grants.push({ workspace_id: user.workspace_id, host: '' })">添加主机</button>
          </fieldset>
          <div class="actions">
            <button type="button" :disabled="pending" @click="clearEditor">取消</button>
            <button type="submit" class="primary" :disabled="pending">{{ editor.variable_id ? '轮换变量' : '保存变量' }}</button>
          </div>
        </form>
        <p v-if="!visible.length && !editor">此范围暂无变量。</p>
        <ul v-else-if="visible.length" class="variables">
          <li v-for="item in visible" :key="item.variable_id">
            <div class="item-heading">
              <strong>{{ item.name }}</strong><span>版本 {{ item.version }}</span>
              <button v-if="writable" type="button" class="icon" :aria-label="'轮换 ' + item.name" :disabled="pending" @click="edit(item)"><Pencil /></button>
              <button v-if="writable" type="button" class="icon" :aria-label="'删除 ' + item.name" :disabled="pending" @click="remove(item)"><Trash2 /></button>
            </div>
            <p v-if="!item.grants.length">尚无可用主机授权。</p>
            <ul v-else class="hosts">
              <li v-for="grant in item.grants" :key="grant.workspace_id + ':' + grant.host">
                <span>{{ grant.host }}</span>
                <span v-if="scope === 'preset' && inventory.manage_presets">{{ workspaceLabel(grant.workspace_id) }}</span>
                <button v-if="writable" type="button" :disabled="pending" @click="revoke(item, grant)">撤销授权</button>
              </li>
            </ul>
          </li>
        </ul>
      </template>
      <button v-if="!inventory && !pending" type="button" @click="run(load)">重新加载</button>
    </dialog>
  </div>
</template>

<style scoped>
.variable-trigger { display: flex; gap: 8px; align-items: center; justify-content: flex-start; width: 100%; }
svg { width: 17px; height: 17px; flex: none; }
dialog { width: min(580px, calc(100vw - 28px)); max-height: calc(100dvh - 32px); padding: 20px; color: #15343b; border: 1px solid #c7d9da; border-radius: 14px; box-shadow: 0 22px 60px #15343b38; }
dialog::backdrop { background: #0b282d61; }
header, nav, .item-heading, .actions, .hosts li { display: flex; align-items: center; gap: 8px; }
header { justify-content: space-between; margin-bottom: 8px; }
dialog header h2 { margin: 0; font-size: 1.25rem; font-weight: 650; color: #15343b; }
nav { border-bottom: 1px solid #d7e4e4; padding-bottom: 8px; margin-bottom: 12px; }
button { gap: 6px; min-width: 0; }
.icon { display: inline-flex; padding: 6px; }
nav button[aria-pressed="true"], .primary { background: #17605f; color: #fff; border-color: #17605f; }
.add { display: inline-flex; align-items: center; }
.variables, .hosts { list-style: none; padding: 0; }
.variables > li, form { border: 1px solid #d7e4e4; border-radius: 10px; padding: 10px; margin-top: 8px; }
.item-heading { flex-wrap: wrap; }
.item-heading strong { flex: 1; overflow-wrap: anywhere; }
.item-heading span, .hosts span + span { color: #496a70; font-size: .85rem; }
.hosts li { margin-top: 6px; flex-wrap: wrap; }
.hosts li > span:first-child { flex: 1; overflow-wrap: anywhere; }
form { display: grid; gap: 10px; }
label { display: grid; gap: 4px; font-size: .86rem; }
input, select { width: 100%; min-width: 0; padding: 6px; border: 1px solid #c7d9da; border-radius: 6px; font: inherit; }
fieldset { padding: 8px; border: 1px solid #d7e4e4; border-radius: 6px; min-width: 0; }
.grant { display: flex; flex-wrap: wrap; align-items: end; gap: 6px; margin-bottom: 6px; }
.grant label { flex: 1 1 130px; }
.actions { justify-content: flex-end; }
.error { color: #a0222d; }
</style>
