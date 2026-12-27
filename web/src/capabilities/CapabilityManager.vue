<script setup>
import { Package, RefreshCw, X } from 'lucide-vue-next'
import { ref } from 'vue'

const props = defineProps({ request: Function, disabled: Boolean })
const emit = defineEmits(['expired'])
const base = 'settings/capabilities'
const dialog = ref()
const packages = ref(null)
const method = ref('bundle')
const file = ref(null)
const endpoint = ref('')
const label = ref('')
const credential = ref('')
const preview = ref(null)
const refreshing = ref(null)
const selected = ref([])
const pending = ref(false)
const error = ref('')
const notice = ref('')

async function load() {
  packages.value = (await props.request(base)).packages
}

async function run(work) {
  if (pending.value) return
  pending.value = true
  error.value = notice.value = ''
  try {
    await work()
  } catch (e) {
    if (['unauthenticated', 'forbidden', 'session_required'].includes(e.code)) {
      dialog.value?.close()
      emit('expired')
      return
    }
    if (['package_changed', 'not_found', 'source_changed'].includes(e.code)) preview.value = null
    error.value = e.message || '暂时无法处理能力包。'
  } finally {
    pending.value = false
  }
}

function resetForm(item = null) {
  refreshing.value = item
  method.value = item?.endpoint ? 'remote' : 'bundle'
  endpoint.value = item?.endpoint || ''
  label.value = item?.name || ''
  credential.value = item?.credential_variable || ''
  preview.value = file.value = null
  selected.value = []
}

function open() {
  packages.value = null
  resetForm()
  dialog.value.showModal()
  run(load)
}

function choose(next) {
  method.value = next
  preview.value = file.value = null
}

async function content() {
  if (!file.value || file.value.size > 256 * 1024) throw new Error('请选择不超过 256 KiB 的离线能力包。')
  const bytes = new Uint8Array(await file.value.arrayBuffer())
  let raw = ''
  for (let offset = 0; offset < bytes.length; offset += 8192) {
    raw += String.fromCharCode(...bytes.subarray(offset, offset + 8192))
  }
  return btoa(raw)
}

function inspectSource() {
  preview.value = null
  run(async () => {
    const body = method.value === 'bundle' ? { content: await content() } : { endpoint: endpoint.value.trim() }
    preview.value = await props.request(base + '/preview/' + method.value, body)
    if (method.value === 'remote') {
      const prior = refreshing.value?.tools || []
      selected.value = preview.value.tools.map(tool => {
        const current = prior.find(item => item.name === tool.name)
        return {
          name: tool.name, description: tool.description, include: !prior.length || !!current,
          fields: current?.fields.join(', ') || '', load: current?.load || 'lazy',
        }
      })
    }
  })
}

function install() {
  run(async () => {
    const { fingerprint } = preview.value
    const body = method.value === 'bundle'
      ? { content: await content(), fingerprint }
      : {
        name: label.value.trim(), endpoint: endpoint.value.trim(), fingerprint,
        credential_variable: credential.value.trim() || null,
        selected: selected.value.filter(tool => tool.include).map(tool => ({
          name: tool.name, load: tool.load,
          fields: tool.fields.split(',').map(value => value.trim()).filter(Boolean),
        })),
      }
    if (refreshing.value) {
      await props.request(
        base + '/' + refreshing.value.package_id + '/' + method.value + '?revision=' + refreshing.value.revision,
        body, null, 'PUT',
      )
      resetForm()
      await load()
      notice.value = '已刷新。请发布版本后使用。'
    } else {
      await props.request(base + '/' + method.value, body)
      resetForm()
      await load()
      notice.value = '已安装能力包。'
    }
  })
}

function publish(item) {
  run(async () => {
    await props.request(base + '/' + item.package_id + '/publish', { revision: item.revision })
    await load()
    notice.value = '已发布能力包。'
  })
}

function toggle(item) {
  run(async () => {
    await props.request(base + '/' + item.package_id, {
      revision: item.revision, enabled: !item.enabled,
    }, null, 'PATCH')
    await load()
    notice.value = item.enabled ? '已停用能力包。' : '已启用。请发布新版本后使用。'
  })
}

function remove(item) {
  if (!confirm('移除能力包“' + item.name + '”？')) return
  run(async () => {
    await props.request(base + '/' + item.package_id + '?revision=' + item.revision, null, null, 'DELETE')
    await load()
    notice.value = '已移除能力包。'
  })
}
</script>

<template>
  <div>
    <button type="button" class="trigger" :disabled="disabled" @click="open"><Package />个人能力包</button>
    <dialog ref="dialog" aria-labelledby="packages-title" @close="resetForm()" @cancel="pending && $event.preventDefault()">
      <header>
        <h2 id="packages-title">个人能力包</h2>
        <button type="button" aria-label="关闭能力包" :disabled="pending" @click="dialog.close()"><X /></button>
      </header>
      <p v-if="error" role="alert" class="error">{{ error }}</p>
      <p v-if="notice" role="status">{{ notice }}</p>
      <p v-if="!packages && pending" role="status">正在加载能力包…</p>
      <section v-if="packages" aria-label="已安装能力包">
        <p v-if="!packages.length">尚未安装能力包。</p>
        <ul v-else class="packages">
          <li v-for="item in packages" :key="item.package_id">
            <div class="row">
              <strong>{{ item.name }}</strong>
              <span>{{ item.enabled ? (item.active_version ? '版本 ' + item.active_version : '待发布') : '已停用' }}</span>
            </div>
            <div class="row mcp-actions">
              <button type="button" :disabled="pending || !item.enabled" @click="publish(item)">发布</button>
              <button type="button" :disabled="pending" @click="toggle(item)">{{ item.enabled ? '停用' : '启用' }}</button>
              <button type="button" :disabled="pending" @click="resetForm(item)"><RefreshCw />刷新</button>
              <button type="button" :disabled="pending" @click="remove(item)">移除</button>
            </div>
          </li>
        </ul>
      </section>
      <section aria-label="导入能力包">
        <header>
          <h3>{{ refreshing ? '刷新 ' + refreshing.name : '导入能力包' }}</h3>
          <button v-if="refreshing" type="button" :disabled="pending" @click="resetForm()">取消刷新</button>
        </header>
        <nav aria-label="导入来源">
          <button type="button" :aria-pressed="method === 'bundle'" :disabled="pending" @click="choose('bundle')">离线包</button>
          <button type="button" :aria-pressed="method === 'remote'" :disabled="pending" @click="choose('remote')">MCP 服务</button>
        </nav>
        <form @submit.prevent="inspectSource">
          <label v-if="method === 'bundle'">ZIP 文件
            <input type="file" accept=".zip,application/zip" required :disabled="pending" @change="file = $event.target.files[0]; preview = null" />
          </label>
          <label v-else>已登记的 MCP 地址
            <input v-model="endpoint" type="url" placeholder="http://127.0.0.1:8765/mcp" required :disabled="pending" @input="preview = null" />
          </label>
          <button type="submit" :disabled="pending">预览</button>
        </form>
        <form v-if="preview" @submit.prevent="install">
          <template v-if="method === 'bundle'">
            <strong>{{ preview.name }}</strong>
            <p v-for="tool in preview.tools" :key="'tool ' + tool.name">{{ tool.name }} · {{ tool.description }}</p>
            <p v-for="skill in preview.skills" :key="'skill ' + skill.name">{{ skill.name }} · {{ skill.description }}</p>
          </template>
          <template v-else>
            <label>包名称<input v-model="label" required maxlength="60" :disabled="!!refreshing || pending" /></label>
            <label>凭据变量名称（可选）<input v-model="credential" pattern="[A-Z_][A-Z0-9_]{0,63}" maxlength="64" :disabled="pending" /></label>
            <fieldset v-for="tool in selected" :key="tool.name" :disabled="pending">
              <legend><label class="row"><input v-model="tool.include" type="checkbox" />{{ tool.name }}</label></legend>
              <p>{{ tool.description }}</p>
              <label>加载方式
                <select v-model="tool.load" :disabled="!tool.include">
                  <option value="lazy">按需</option><option value="preload">预加载</option>
                </select>
              </label>
              <label>允许返回的字段
                <input v-model="tool.fields" :disabled="!tool.include" placeholder="status, number" />
              </label>
            </fieldset>
          </template>
          <button type="submit" class="primary" :disabled="pending || (method === 'remote' && !selected.some(tool => tool.include))">
            {{ refreshing ? '保存刷新' : '安装能力包' }}
          </button>
        </form>
      </section>
    </dialog>
  </div>
</template>

<style scoped>
.trigger, .row, header { display: flex; align-items: center; gap: 8px; }
.trigger { justify-content: flex-start; width: 100%; }
svg { width: 17px; height: 17px; }
dialog { width: min(620px, calc(100vw - 28px)); max-height: calc(100dvh - 32px); padding: 20px; color: #15343b; border: 1px solid #c7d9da; border-radius: 14px; box-shadow: 0 22px 60px #15343b38; }
dialog::backdrop { background: #0b282d61; }
header { justify-content: space-between; }
dialog header h2 { margin: 0; font-size: 1.2rem; font-weight: 650; color: #15343b; }
h3 { margin: 8px 0; font-size: 1rem; }
section { margin-top: 12px; }
nav { display: flex; gap: 6px; border-bottom: 1px solid #d7e4e4; padding-bottom: 6px; margin-bottom: 8px; }
nav button[aria-pressed="true"], .primary { background: #17605f; color: #fff; border-color: #17605f; }
.packages { padding: 0; list-style: none; }
.packages li, fieldset { border: 1px solid #d7e4e4; border-radius: 8px; padding: 8px; margin: 6px 0; }
.packages strong { flex: 1; overflow-wrap: anywhere; }
.mcp-actions { flex-wrap: wrap; margin-top: 4px; }
form { display: grid; gap: 6px; }
form + form { margin-top: 10px; }
label { display: grid; gap: 4px; }
input:not([type="checkbox"]), select { width: 100%; min-width: 0; padding: 5px; border: 1px solid #c7d9da; border-radius: 6px; font: inherit; }
.error { color: #a0222d; }
</style>
