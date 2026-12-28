<script setup>
import { computed, nextTick, ref } from 'vue'
import { FileJson, FileArchive, Package, RefreshCw, Search, Server, X } from 'lucide-vue-next'
import McpConfig from './McpConfig.vue'
import { endpointError } from './mcpConfig'
import ToolPicker from './ToolPicker.vue'

const props = defineProps({ request: Function, disabled: Boolean })
const emit = defineEmits(['expired'])
const base = 'settings/capabilities'
const dialog = ref()
const packages = ref(null)
const query = ref('')
const view = ref('installed')
const refreshing = ref(null)
const file = ref(null)
const endpoint = ref('')
const label = ref('')
const origin = computed(() => endpointError(endpoint.value) ? '' : new URL(endpoint.value).origin)
const credentialNames = ref({})
const preview = ref(null)
const pending = ref(false)
const error = ref('')
const notice = ref('')
const visible = computed(() => {
  const term = query.value.trim().toLowerCase()
  return packages.value.filter(item =>
    [item.name, item.endpoint, ...item.tools.map(t => t.name), ...item.skills.map(s => s.name)]
      .some(value => value?.toLowerCase().includes(term)))
})
const duplicate = computed(() => !refreshing.value && packages.value?.some(item =>
  item.name === (view.value === 'bundle' ? preview.value?.name : label.value.trim())))
const included = computed(() => preview.value?.tools.filter(tool => tool.include) || [])

async function load() {
  packages.value = (await props.request(base)).packages
}

function reset(next, item = null) {
  view.value = next
  refreshing.value = item
  endpoint.value = item?.endpoint || ''
  label.value = item?.name || ''
  credentialNames.value = item?.credential_variable ? { [origin.value]: item.credential_variable } : {}
  preview.value = file.value = null
  query.value = error.value = notice.value = ''
  dialog.value?.scrollTo(0, 0)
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
    if (['package_changed', 'not_found'].includes(e.code)) {
      reset('installed')
      packages.value = null
    }
    if (e.code === 'source_changed') preview.value = null
    error.value = e.message || '暂时无法处理能力包。'
    await nextTick()
    dialog.value?.scrollTo(0, 0)
  } finally {
    pending.value = false
  }
}

function open() {
  packages.value = null
  reset('installed')
  dialog.value.showModal()
  run(async () => {
    await load()
    if (!packages.value.length) reset('bundle')
  })
}

function choose(server) {
  reset('remote')
  label.value = server.name
  endpoint.value = server.endpoint
}

function switchSource(next) {
  if (next !== view.value) reset(next, refreshing.value)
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
    if (view.value === 'bundle') {
      preview.value = await props.request(base + '/preview/bundle', { content: await content() })
      return
    }
    const address = endpoint.value.trim()
    const problem = endpointError(address)
    if (problem) throw new Error(problem)
    const result = await props.request(base + '/preview/remote', { endpoint: address })
    const prior = refreshing.value?.tools || []
    preview.value = {
      fingerprint: result.fingerprint,
      tools: result.tools.map(tool => {
        const current = prior.find(item => item.name === tool.name)
        return {
          ...tool, include: prior.length ? !!current : result.tools.length <= 32,
          fields: current?.fields.join(', ') || '', load: current?.load || 'lazy',
        }
      }),
    }
  })
}

function selection(tool) {
  const fields = tool.fields.split(/[,，]/).map(value => value.trim()).filter(Boolean)
  if (fields.length > 16 || fields.some(name => !/^[A-Za-z0-9_-]{1,64}$/.test(name)) || new Set(fields).size !== fields.length) {
    throw new Error(tool.name + ' 最多允许 16 个不同的字段，每个字段限 1 至 64 个字母、数字、下划线或短横线。')
  }
  return { name: tool.name, load: tool.load, fields }
}

function install() {
  run(async () => {
    const { fingerprint } = preview.value
    const body = view.value === 'bundle'
      ? { content: await content(), fingerprint }
      : {
        name: label.value.trim(), endpoint: endpoint.value.trim(), fingerprint,
        credential_variable: credentialNames.value[origin.value]?.trim() || null,
        selected: included.value.map(selection),
      }
    const item = refreshing.value
    if (item) {
      const updated = await props.request(
        base + '/' + item.package_id + '/' + view.value + '?revision=' + item.revision, body, null, 'PUT',
      )
      reset('installed')
      notice.value = updated.revision === item.revision ? '能力包内容没有变化。' : '已刷新。请发布新版本后使用。'
    } else {
      await props.request(base + '/' + view.value, body)
      reset('installed')
      notice.value = '已安装能力包。发布后即可在智能体中选用。'
    }
    await load()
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
  <button type="button" class="space" :disabled="disabled" @click="open"><Package />个人能力包</button>
  <Teleport to="body">
    <dialog ref="dialog" aria-labelledby="packages-title" @close="reset('installed')" @cancel="pending && $event.preventDefault()">
      <header>
        <h2 id="packages-title">个人能力包</h2>
        <button type="button" aria-label="关闭能力包" :disabled="pending" @click="dialog.close()"><X /></button>
      </header>
      <p v-if="error" role="alert" class="error">{{ error }}</p>
      <p v-if="notice" role="status" class="success">{{ notice }}</p>
      <template v-if="!packages">
        <p v-if="pending" role="status" class="empty">正在加载能力包…</p>
        <button v-else @click="run(load)">重新加载</button>
      </template>
      <template v-else>
        <div v-if="refreshing" class="refresh">
          <strong>刷新 {{ refreshing.name }}</strong>
          <button :disabled="pending" @click="reset('installed')">取消刷新</button>
        </div>
        <nav aria-label="能力包管理">
          <button v-if="!refreshing" :aria-pressed="view === 'installed'" :disabled="pending" @click="switchSource('installed')">
            <Package />已安装 {{ packages.length }}
          </button>
          <button :aria-pressed="view === 'bundle'" :disabled="pending" @click="switchSource('bundle')">
            <FileArchive />离线包
          </button>
          <button :aria-pressed="view === 'remote' || view === 'json'" :disabled="pending"
            @click="switchSource('remote')"><Server />MCP 服务</button>
        </nav>
        <section v-if="view === 'installed'" aria-label="已安装能力包">
          <div v-if="packages.length" class="search">
            <Search /><input v-model="query" type="search" aria-label="搜索能力包" placeholder="搜索包名称、地址、工具或技能" />
          </div>
          <p v-if="!packages.length" class="empty">尚未安装能力包。选择离线包或 MCP 服务开始导入。</p>
          <p v-else-if="!visible.length" class="empty">未找到匹配的能力包。</p>
          <ul v-else>
            <li v-for="item in visible" :key="item.package_id">
              <div class="heading">
                <component :is="item.endpoint ? Server : FileArchive" />
                <strong>{{ item.name }}</strong>
                <span class="badge" :class="{ off: !item.enabled, draft: item.enabled && !item.active_version }">
                  {{ item.enabled ? (item.active_version ? '版本 ' + item.active_version : '待发布') : '已停用' }}
                </span>
              </div>
              <p class="sub">{{ item.endpoint || '离线包' }}</p>
              <details>
                <summary>{{ item.tools.length }} 个工具 · {{ item.skills.length }} 项技能</summary>
                <p v-for="entry in [...item.tools, ...item.skills]" :key="entry.fingerprint">
                  <strong>{{ entry.name }}</strong> · {{ entry.load === 'lazy' ? '按需' : '预加载' }}
                  <span v-if="entry.fields"> · 返回字段 {{ entry.fields.join('、') || '无' }}</span>
                  <span class="sub">{{ entry.description }}</span>
                </p>
              </details>
              <div class="actions">
                <button v-if="item.enabled && !item.active_version" class="solid" :disabled="pending" @click="publish(item)">发布</button>
                <button :disabled="pending" @click="toggle(item)">{{ item.enabled ? '停用' : '启用' }}</button>
                <button :disabled="pending" @click="reset(item.endpoint && !item.skills.length ? 'remote' : 'bundle', item)">
                  <RefreshCw />刷新
                </button>
                <button class="danger" :disabled="pending" @click="remove(item)">移除</button>
              </div>
            </li>
          </ul>
        </section>
        <section v-else aria-label="导入能力包">
          <div v-if="view !== 'bundle'" class="method">
            <strong>{{ view === 'json' ? '从配置导入' : 'Streamable HTTP' }}</strong>
            <button v-if="!refreshing" :disabled="pending" @click="reset(view === 'json' ? 'remote' : 'json')">
              <FileJson />{{ view === 'json' ? '手动填写' : '导入 JSON' }}
            </button>
          </div>
          <p v-if="view === 'remote' && refreshing?.skills.length" class="error" role="alert">
            使用 MCP 服务刷新会替换原包中的技能。要保留技能，请选择离线包。
          </p>
          <McpConfig v-if="view === 'json'" :packages="packages" :disabled="pending" @choose="choose" />
          <template v-else>
            <form @submit.prevent="preview ? install() : inspectSource()">
              <template v-if="view === 'bundle'">
                <label>ZIP 文件
                  <input type="file" accept=".zip,application/zip" required :disabled="pending"
                    @change="file = $event.target.files[0]; preview = null; error = ''" />
                </label>
                <p class="sub">选择不超过 256 KiB 的离线能力包，预览后再安装。</p>
              </template>
              <template v-else>
                <label>已登记的 MCP 地址
                  <input v-model="endpoint" type="url" placeholder="https://tools.example.com/mcp" required
                    maxlength="1024" :disabled="pending" @input="preview = null; error = ''" />
                </label>
                <p class="sub">请使用管理员已登记的地址。预览只读取工具定义，不执行工具。</p>
                <div class="pair">
                  <label>包名称<input v-model="label" :required="!!preview" maxlength="60" placeholder="例如，订单查询" :disabled="!!refreshing || pending" /></label>
                  <label>凭据变量名称（可选）
                    <input v-model="credentialNames[origin]" pattern="[A-Z_][A-Z0-9_]{0,63}" maxlength="64"
                      :disabled="pending || !origin" placeholder="SERVICE_TOKEN" autocomplete="off" />
                  </label>
                </div>
                <p class="sub">需要鉴权时，填写已授权给该主机的运行变量名。请勿粘贴密钥。</p>
              </template>
              <footer v-if="!preview">
                <button class="solid" :disabled="pending">{{ pending ? '正在预览…' : '预览' }}</button>
              </footer>
              <div v-else-if="view === 'bundle'" class="contents">
                <strong>{{ preview.name }}</strong>
                <p v-for="tool in preview.tools" :key="'tool ' + tool.name">{{ tool.name }} · {{ tool.description }}</p>
                <p v-for="skill in preview.skills" :key="'skill ' + skill.name">{{ skill.name }} · {{ skill.description }}</p>
              </div>
              <ToolPicker v-else :tools="preview.tools" :disabled="pending" :count="included.length" />
              <p v-if="duplicate" role="alert" class="error">
                {{ view === 'bundle' ? '已有同名能力包，请在已安装列表中刷新。' : '已有同名能力包，请更改包名称，或在已安装列表中刷新。' }}
              </p>
              <footer v-if="preview">
                <button type="button" :disabled="pending" @click="preview = null; error = ''">返回修改</button>
                <button class="solid" :disabled="pending || duplicate ||
                  (view === 'remote' && (!label.trim() || !included.length || included.length > 32))">
                  {{ refreshing ? '保存刷新' : '安装能力包' }}
                </button>
              </footer>
            </form>
          </template>
        </section>
      </template>
    </dialog>
  </Teleport>
</template>

<style scoped>
dialog {
  width: min(680px, calc(100% - 32px));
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
header, nav, .method, .refresh, .heading, .actions, footer { display: flex; align-items: center; gap: 8px; }
header, .method, .refresh { justify-content: space-between; }
h2 { margin: 0; font-size: 20px; }
dialog button { flex: none; gap: 6px; min-height: 36px; padding: 6px 12px; border-radius: 8px; }
dialog svg { width: 16px; height: 16px; }
header button { width: 36px; padding: 0; }
button:enabled:hover { background: #edf5f2; color: var(--accent); }
button:disabled { cursor: default; opacity: .55; }
.solid { color: white; background: var(--accent); font-weight: 600; }
.solid:enabled:hover { color: white; background: #005c50; }
.danger { color: #a63227; margin-left: auto; }
.danger:enabled:hover { color: #902619; background: #fff1ed; }
.success { margin-top: 10px; color: var(--accent); }
nav, .refresh { margin: 16px 0; }
nav { background: #edf5f2; padding: 4px; border-radius: 10px; gap: 4px; }
nav button { flex: 1; min-height: 32px; color: var(--secondary); white-space: nowrap; }
nav button[aria-pressed=true] { color: var(--accent); background: white; font-weight: 600; box-shadow: 0 1px 4px #15343b1a; }
section { max-width: none; }
.empty { text-align: center; padding: 24px 0; color: var(--secondary); }
.search { position: relative; color: var(--secondary); }
.search svg { position: absolute; left: 12px; top: 11px; }
.search input { padding-left: 36px; }
ul { list-style: none; margin: 0; padding: 0; }
li, .contents { padding: 14px; border: 1px solid #dfe8e6; border-radius: 12px; }
li { margin-top: 12px; }
.heading strong { flex: 1; font-size: 15px; }
.heading svg, .method button, .refresh button { color: var(--accent); }
.badge { border-radius: 6px; padding: 3px 8px; background: #e3f5ee; color: #01644f; font-size: 12px; }
.off { background: #f0f3f3; color: var(--secondary); }
.draft { background: #fff3df; color: #91510b; }
.sub { display: block; margin-top: 5px; font-size: 13px; color: var(--secondary); }
details, details p, .contents p { margin-top: 8px; }
summary { cursor: pointer; color: var(--accent); font-size: 13px; }
.actions { flex-wrap: wrap; padding-top: 10px; margin-top: 12px; border-top: 1px solid #edf2f1; }
.actions button { min-height: 32px; padding: 5px 10px; }
.method { margin-bottom: 12px; }
.method button { border: 1px solid var(--border); }
form { margin: 0; }
.pair, .contents, footer { margin-top: 16px; }
footer { justify-content: flex-end; }
footer .solid { padding-inline: 20px; }
.pair { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }
label { display: grid; min-width: 0; grid-template-columns: minmax(0, 1fr); margin: 0; gap: 6px; font-size: 14px; }
input {
  width: 100%;
  height: 38px;
  padding: 0 10px;
  border: 1px solid var(--border);
  border-radius: 8px;
  font: inherit;
  font-weight: 400;
  color: #142b30;
}
input::placeholder { font-size: 14px; }
input:focus { border-color: var(--accent); box-shadow: 0 0 0 3px #06756418; }
input:disabled { color: var(--secondary); background: #f3f7f6; }
input[type=file] { height: auto; padding: 12px; border-style: dashed; background: #f7fbfa; }
input::file-selector-button { border: 1px solid var(--border); border-radius: 7px; padding: 7px 12px; background: white; color: var(--accent); margin-right: 10px; cursor: pointer; }
@media (max-width: 480px) {
  dialog { padding: 16px; }
  nav button { padding-inline: 3px; font-size: 13px; }
  nav svg, .actions svg { display: none; }
  .pair { grid-template-columns: minmax(0, 1fr); }
  .actions { gap: 2px; }
  .actions button { padding-inline: 6px; }
  .method button { padding-inline: 6px; }
}
</style>
