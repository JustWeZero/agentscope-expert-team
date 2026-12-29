<script setup>
import { computed, ref } from 'vue'
import { Cable, Plus, RefreshCw, X } from 'lucide-vue-next'

const props = defineProps({ request: Function, disabled: Boolean, shared: Boolean })
const emit = defineEmits(['expired', 'changed'])
const base = props.shared ? 'workspace/agent-connections' : 'agent-connections'
const title = props.shared ? '智能体接入中心' : '个人连接'
const formId = props.shared ? 'shared-connection' : 'personal-connection'
const states = { published: '已发布', draft: '草稿', disabled: '已停用' }
const dialog = ref()
const items = ref([])
const saved = ref()
const form = ref({})
const pending = ref(false)
const notice = ref('')
const error = ref('')
const search = ref('')
const releaseName = ref('')
const copyName = ref('')
const trialInput = ref('{}')
const trialTool = ref('')
const result = ref()
const version = ref()
const operations = { query: '核实', read: '读取', stop: '停止' }
const labels = { parameters: '参数', result: '结果类型', description: '描述', read_only: '读写权限', fingerprint: '工具指纹' }

const card = ref()
const isAgent = computed(() => form.value.protocol === 'a2a')
const needsCard = computed(() => isAgent.value && !card.value &&
  (form.value.card_url !== saved.value?.draft.card_url || form.value.binding !== saved.value?.draft.binding))
const needsRebind = computed(() => !!saved.value?.draft.credential_version && form.value.endpoint !== saved.value.draft.endpoint)
const current = computed(() => saved.value ? base + '/' + saved.value.id : base)
const tools = computed(() => Object.values(saved.value?.report?.tools || {}))
const filtered = computed(() => items.value.filter(item => item.name.toLowerCase().includes(search.value.trim().toLowerCase())))
const dirty = computed(() => JSON.stringify(form.value) !== original)
const ready = computed(() => !!saved.value?.verified && !dirty.value)
const trials = computed(() => tools.value.filter(tool => selected(tool.name) && tool.read_only))
const requiredFields = computed(() => trials.value.find(t => t.name === trialTool.value)?.parameters.required || [])
const differences = computed(() => {
  const change = saved.value?.changes
  if (!change) return []
  return [
    ...change.added.map(name => '新增 ' + name), ...change.removed.map(name => '移除 ' + name),
    ...Object.entries(change.changed).map(([name, fields]) => name + ' 更新了' + fields.map(k => labels[k]).join('、')),
    ...(change.fields || []).map(({ tool, group, added, removed, changed }) => {
      const diff = [added.length && '新增 ' + added.join('、'), removed.length && '移除 ' + removed.join('、'),
        changed.length && '变更 ' + changed.join('、')].filter(Boolean)
      return tool + ' ' + labels[group] + ' ' + diff.join('，')
    }),
    ...(change.identity ? ['服务身份已变化'] : []), ...(change.endpoint ? ['地址或证书已变化'] : []),
    ...(change.protocol ? ['协议版本已变化'] : []),
  ]
})
let original

function selected(name) {
  return form.value.capabilities?.find(item => item.tool === name)
}

function toggle(tool) {
  if (selected(tool.name)) form.value.capabilities = form.value.capabilities.filter(item => item.tool !== tool.name)
  else form.value.capabilities.push({
    tool: tool.name, fields: isAgent.value ? ['task'] : (tool.parameters.required || []).filter(k => k !== 'operation_id'),
    query: null, read: null, stop: null,
  })
}

function setDraft(data) {
  saved.value = data
  const draft = data?.draft
  card.value = data?.report?.card
  form.value = {
    protocol: draft?.protocol || 'mcp', card_url: draft?.card_url || '', binding: draft?.binding || 'HTTP+JSON',
    auth: draft?.auth || 'bearer', stream: !!draft?.stream, allow_files: !!draft?.allow_files,
    allow_cancel: !!draft?.allow_cancel, continue_context: !!draft?.continue_context,
    name: data?.name || '', endpoint: draft?.endpoint || '', timeout: draft?.timeout || 10,
    capabilities: draft ? JSON.parse(JSON.stringify(draft.capabilities)) : [], token: '',
  }
  original = JSON.stringify(form.value)
  releaseName.value = ''
  copyName.value = data ? data.name + ' 副本' : ''
  trialTool.value = trials.value[0]?.name || ''
  trialInput.value = '{}'
  result.value = version.value = null
  error.value = notice.value = ''
}

async function run(work) {
  if (pending.value) return
  pending.value = true
  notice.value = error.value = ''
  try {
    await work()
  } catch (e) {
    if (['unauthenticated', 'session_required', 'forbidden'].includes(e.code)) {
      dialog.value?.close()
      emit('expired')
      return
    }
    if (e.code === 'mcp_changed' && saved.value && !dirty.value) {
      const data = await props.request(current.value + '/draft').catch(() => null)
      if (data) setDraft(data)
    }
    error.value = e.message || '操作未完成，请重新打开连接检查状态。'
  } finally {
    pending.value = false
  }
}

async function list() {
  items.value = (await props.request(base)).items
}

function open() {
  search.value = ''
  items.value = []
  setDraft()
  dialog.value.showModal()
  run(async () => {
    await list()
    if (items.value.length) setDraft(await props.request(base + '/' + items.value[0].id + '/draft'))
  })
}

function select(id) {
  if (dirty.value && !confirm('放弃未保存的修改？')) return
  run(async () => {
    setDraft(id ? await props.request(base + '/' + id + '/draft') : null)
    dialog.value.querySelector('.content').scrollTop = 0
  })
}

function send(suffix, body, method) {
  const options = saved.value ? { ifMatch: '"draft:' + saved.value.id + ':' + saved.value.revision + '"' } : {}
  return props.request(current.value + suffix, body, crypto.randomUUID(), method, options)
}

function apply(suffix, body, message, method = 'POST') {
  run(async () => {
    const data = await send(suffix, body, method)
    setDraft(data.deleted ? null : data)
    if (data.deleted || suffix === '/copy') dialog.value.querySelector('.content').scrollTop = 0
    notice.value = message
    if (suffix === '/copy' || suffix === '') search.value = ''
    if (suffix !== '/detect') await list()
    if (suffix === '/publish') emit('changed')
  })
}

function inspectCard() {
  run(async () => {
    const f = form.value
    const result = await props.request(base + '/card', { card_url: f.card_url, binding: f.binding }, crypto.randomUUID(), 'POST')
    if (!f.name) f.name = result.name.slice(0, 80)
    if (f.endpoint !== result.endpoint || f.auth !== result.auth) f.token = ''
    f.endpoint = result.endpoint
    f.auth = result.auth
    f.stream = f.stream && result.streaming
    card.value = result
    notice.value = '请核对服务地址。保存并检测后选择技能。'
  })
}

function save() {
  const body = { ...form.value, token: form.value.token || null }
  apply(saved.value ? '/draft' : '', body, '已保存草稿。', saved.value ? 'PUT' : 'POST')
}

function trial() {
  run(async () => {
    result.value = null
    let args
    try { args = JSON.parse(trialInput.value) } catch { throw new Error('请输入有效的 JSON 参数。') }
    result.value = await send('/trial', { tool: trialTool.value, arguments: args }, 'POST')
    notice.value = '只读试跑完成。'
  })
}

function remove() {
  if (confirm('删除连接“' + saved.value.name + '”？已有试跑、发布历史或引用的连接不能删除。'))
    apply('', null, '已删除连接。', 'DELETE')
}

function impactText(impact) {
  const names = impact.definitions.length ? '（' + impact.definitions.join('、') + '）' : ''
  return '空间定义 ' + impact.shared + ' 个' + names + '，个人引用 ' + impact.personal + ' 个'
}

async function refreshImpact(v) {
  v.impact = await props.request(current.value + '/versions/' + v.version + '/impact')
}

function disable(v) {
  run(async () => {
    await refreshImpact(v)
    const impact = v.impact ? impactText(v.impact) + '。' : ''
    if (!confirm(impact + '停用版本 ' + v.version + ' 将阻止所有依赖该版本的新调用。已发操作仍按原号核实。')) return
    setDraft(await send('/versions/' + v.version + '/disable', {}, 'POST'))
    notice.value = '已停用此版本。'
    await list()
    emit('changed')
  })
}

function close() {
  if (!dirty.value || confirm('放弃未保存的修改？')) dialog.value.close()
}
</script>

<template>
  <button type="button" class="space" :disabled="disabled" @click="open"><Cable />{{ title }}</button>
  <Teleport to="body">
    <dialog ref="dialog" :aria-label="title" @close="setDraft()" @cancel.prevent="!pending && close()">
      <header>
        <h2><Cable />{{ title }}</h2>
        <span role="alert" v-if="error">{{ error }}</span>
        <span role="status" v-else>{{ pending ? '正在处理…' : notice }}</span>
        <button class="quiet" :aria-label="'关闭' + title" :disabled="pending" @click="close"><X /></button>
      </header>
      <div class="layout">
        <div class="directory">
          <button class="primary" :disabled="pending" @click="select()"><Plus />新建连接</button>
          <input v-model="search" type="search" aria-label="搜索连接" placeholder="搜索连接" />
          <button v-for="item in filtered" :key="item.id" :disabled="pending" :aria-pressed="saved?.id === item.id" @click="select(item.id)">
            <strong>{{ item.name }}</strong><small>{{ states[item.status] }}</small>
          </button>
          <small v-if="!filtered.length && !pending">{{ items.length ? '没有匹配的连接' : '尚未保存连接' }}</small>
        </div>
        <fieldset class="content" :disabled="pending">
          <div class="row title">
            <h3>{{ saved ? saved.name : isAgent ? '导入 A2A Agent' : '新建 MCP 连接' }}</h3>
            <small v-if="saved">草稿 {{ saved.revision }} · {{ dirty ? '未保存' : saved.verified ? '检测通过' : '待检测' }}</small>
          </div>
          <div class="row" v-if="!saved">
            <button type="button" :aria-pressed="!isAgent" @click="setDraft()">MCP 服务</button>
            <button type="button" :aria-pressed="isAgent" @click="setDraft(); form.protocol = 'a2a'">A2A Agent</button>
          </div>
          <p v-if="isAgent">只读取公开卡片。每项获准技能将发布为一个可委派的外部专家。新版发布后旧版停用，主管需重新选择。不会开放入站服务。</p>
          <p v-else-if="shared">在本空间发布 MCP 连接后，成员可绑定已发布的能力。只有发布外部专家后才能点名。不会开放入站访问。</p>
          <p v-else>这里配置外部专家可发送的字段。要预览工具、选择返回字段并安装能力包，请打开侧栏「个人能力包」→「MCP 服务」。</p>
          <form class="config" :id="formId" @submit.prevent="save">
            <template v-if="isAgent">
              <label class="full">Agent Card 地址<input type="url" required v-model.trim="form.card_url" @input="card = null" placeholder="https://…/.well-known/agent-card.json" /></label>
              <label>协议绑定<select v-model="form.binding" @change="card = null"><option>HTTP+JSON</option><option value="JSONRPC">JSON-RPC（仅文本）</option></select></label>
              <button class="read-card" type="button" :disabled="!form.card_url" @click="inspectCard">读取卡片</button>
              <section v-if="card" class="full agent-card">
                <strong>{{ card.name }} · {{ card.version }}</strong>
                <p>{{ card.description }}</p>
                <p>A2A {{ card.protocol_version }} · {{ card.binding }} · {{ card.auth === 'bearer' ? 'Bearer Token' : '无鉴权' }}</p>
                <p>服务地址 {{ card.endpoint }}</p>
                <p>输入 {{ card.input_modes.join('、') }}　输出 {{ card.output_modes.join('、') }}</p>
                <p>即时答复 · 轮询 · 定向补答{{ card.streaming ? ' · 流式和订阅' : '' }}</p>
                <p v-for="(skill, key) in card.skills" :key="key">{{ skill.name }}（{{ skill.id || key }}） · {{ skill.description }}</p>
              </section>
              <div class="row full">
                <label class="check" v-if="card?.streaming"><input type="checkbox" v-model="form.stream" />使用流式响应</label>
                <label class="check"><input type="checkbox" v-model="form.allow_cancel" />允许远端取消</label>
                <label class="check"><input type="checkbox" v-model="form.continue_context" />允许在同一目标或点名对话中续接</label>
                <label class="check" v-if="form.binding === 'HTTP+JSON'"><input type="checkbox" v-model="form.allow_files" />允许选定附件</label>
              </div>
            </template>
            <label>连接名称<input v-model.trim="form.name" maxlength="80" required /></label>
            <label>超时（秒）<input v-model.number="form.timeout" type="number" required min="1" max="60" /></label>
            <label v-if="!isAgent" class="full">MCP 地址<input type="url" v-model.trim="form.endpoint" required maxlength="1024" placeholder="完整服务地址" /></label>
            <label v-if="!isAgent || form.auth === 'bearer'" class="full">服务凭据{{ needsRebind ? '（更换地址需重新绑定）' : '（选填）' }}
              <input v-model="form.token" aria-label="服务凭据" :aria-describedby="formId + '-token-rule'" type="password" autocomplete="new-password" maxlength="4096"
                :required="needsRebind"
                :placeholder="saved?.draft.credential_version && form.endpoint === saved.draft.endpoint ? '已绑定' : '输入凭据'" />
              <small :id="formId + '-token-rule'">
                <template v-if="saved?.draft.credential_version && form.endpoint === saved.draft.endpoint">留空沿用原凭据。更换地址或证书须重新输入。</template>
                <template v-else-if="isAgent">留空可保存草稿和检测公开技能。若卡片要求 Bearer Token，请在发布前填写并重新检测。</template>
                <template v-else>留空可保存草稿。检测或发布此 MCP 连接前，请先绑定服务凭据。</template>
              </small>
            </label>
            <div class="row full">
              <button class="primary" :disabled="!dirty || needsCard">保存草稿</button>
              <button type="button" v-if="saved" :disabled="dirty || (!isAgent && !saved.draft.credential_version)"
                @click="apply('/detect', {}, '只读检测完成。')"><RefreshCw />只读检测</button>
              <small v-if="dirty">保存后可重新检测</small>
            </div>
          </form>
          <template v-if="saved">
            <p class="warning" v-if="saved.duplicates.length">同一地址已有连接 · {{ saved.duplicates.join('、') }}</p>
            <p class="warning" v-if="saved.problems.length && !dirty">{{ saved.problems.join(' ') }}</p>
            <template v-if="saved.report">
              <h3>{{ isAgent ? '授权技能' : '工具清单' }} <small>{{ saved.report.subject }} · {{ isAgent ? 'A2A' : 'MCP' }} {{ saved.report.protocol_version }}</small></h3>
              <p>{{ differences.join(' · ') || '与上次检测相比没有变化。' }}</p>
              <div class="tool" v-for="tool in tools" :key="tool.name">
                <div class="row">
                  <label class="check"><input type="checkbox" :checked="!!selected(tool.name)" @change="toggle(tool)" />{{ tool.name }}</label>
                  <small>{{ tool.read_only ? '只读' : '可能写入' }}</small>
                </div>
                <p>{{ tool.description }}</p>
                <template v-if="isAgent">
                  <p>远端技能 {{ tool.skill }}</p>
                  <label v-if="selected(tool.name)">允许外发的字段（英文逗号分隔）
                    <input :value="selected(tool.name).fields.join(',')" @change="selected(tool.name).fields = $event.target.value.split(',').map(x => x.trim()).filter(Boolean)" />
                  </label>
                  <small>task 可发送子任务指令。文件需另填 files 并明确授权。JSON-RPC 仅支持文本。</small>
                </template>
                <details v-else>
                  <summary>参数结构与结果类型</summary>
                  <pre>{{ JSON.stringify({ 参数: tool.parameters, 结果: tool.result || 'MCP content' }, null, 2) }}</pre>
                </details>
                <template v-if="!isAgent && selected(tool.name)">
                  <div class="row fields">
                    <span>外发字段</span>
                    <label class="check" v-for="field in Object.keys(tool.parameters.properties || {}).filter(f => f !== 'operation_id')" :key="field">
                      <input type="checkbox" v-model="selected(tool.name).fields" :value="field" />{{ field }}
                    </label>
                    <small v-if="tool.parameters.properties?.operation_id">操作号由平台关联</small>
                  </div>
                  <div class="row" v-if="!tool.read_only && tool.parameters.properties?.operation_id">
                    <label v-for="(label, op) in operations" :key="op">{{ label }}
                      <select v-model="selected(tool.name)[op]">
                        <option :value="null">未绑定</option>
                        <option v-for="entry in tools.filter(t => t !== tool && t.read_only === (op !== 'stop') && t.parameters.properties?.operation_id)" :key="entry.name">{{ entry.name }}</option>
                      </select>
                    </label>
                  </div>
                </template>
                <p class="warning" v-if="!isAgent && !tool.read_only && !selected(tool.name)?.query">仅提交，无法按原号自动核实。若结果未知，请勿重复提交。</p>
              </div>
              <button v-for="missing in form.capabilities.filter(c => !saved.report.tools[c.tool])" :key="missing.tool" @click="toggle({ name: missing.tool })">移除失效工具 {{ missing.tool }}</button>
              <form class="row" v-if="trials.length && ready" @submit.prevent="trial">
                <select v-model="trialTool" aria-label="试跑工具"><option v-for="tool in trials" :key="tool.name">{{ tool.name }}</option></select>
                <input v-model="trialInput" aria-label="试跑参数" class="grow" required placeholder="JSON 参数" />
                <button>只读试跑</button>
                <small v-if="requiredFields.length" class="trial-help">试跑参数请填写 JSON 对象，必填字段为 {{ requiredFields.join('、') }}。</small>
              </form>
              <pre v-if="result && ready">{{ JSON.stringify(result.result, null, 2) }}</pre>
              <div class="row" v-if="dirty"><button class="primary" :form="formId">保存能力配置</button></div>
            </template>
            <h3>发布版本</h3>
            <form class="row" @submit.prevent="apply('/publish', {name: releaseName}, '连接版本已发布。')">
              <input v-model.trim="releaseName" class="grow" aria-label="版本名称" placeholder="版本名称" required maxlength="80" />
              <button class="primary" :disabled="!ready">发布连接</button>
            </form>
            <div v-for="v in saved.versions" :key="v.version" class="row">
              <button @click="run(async () => version = await request(current + '/versions/' + v.version))">版本 {{ v.version }} · {{ v.name }}</button>
              <small v-if="v.disabled">已停用</small>
              <button :disabled="dirty" @click="apply('/versions/' + v.version + '/restore', {}, '已恢复为草稿，请重新检测。')">恢复为草稿</button>
              <button @click="run(() => refreshImpact(v))">影响预览</button>
              <button v-if="!v.disabled" :disabled="dirty" @click="disable(v)">停用</button>
              <p v-if="v.impact" class="impact">{{ impactText(v.impact) }}。{{ v.disabled ? '此版本已阻止新调用。' : '已有定义固定引用此版本。' }}</p>
            </div>
            <pre v-if="version">{{ JSON.stringify(version, null, 2) }}</pre>
            <form class="row copy" @submit.prevent="apply('/copy', {name: copyName}, '已复制，请为副本设置凭据。')">
              <input v-model.trim="copyName" aria-label="副本名称" class="grow" maxlength="80" required />
              <button :disabled="dirty">复制连接</button>
              <button class="danger" type="button" :disabled="dirty" @click="remove">删除连接</button>
            </form>
          </template>
        </fieldset>
      </div>
    </dialog>
  </Teleport>
</template>

<style scoped>
.agent-card { grid-column: 1 / -1; overflow-wrap: anywhere; background: #eff7f6; border-radius: 10px; padding: 14px; display: grid; gap: 5px; }
button[aria-pressed="true"] { background: #d8eee9; color: #12473d; }
.row, header, h2, dialog button, .check { display: flex; align-items: center; gap: 8px; }
dialog svg { width: 17px; height: 17px; flex-shrink: 0; }
dialog { width: min(920px, calc(100vw - 24px)); max-height: calc(100dvh - 24px); padding: 0; color: #183d39; border: 1px solid #c9dbd7; border-radius: 16px; background: white; box-shadow: 0 20px 64px #0b373244; font-size: 14px; line-height: 1.5; }
dialog::backdrop { background: #12333066; }
header { padding: 12px 20px; border-bottom: 1px solid #dde7e5; }
h2, h3, p, pre { margin: 0; }
h2 { font-size: 18px; margin-right: 8px; flex-shrink: 0; }
h3 { font-size: 16px; margin-top: 6px; }
small, p { color: #5a736f; font-size: 13px; font-weight: 400; }
.layout { display: grid; grid-template-columns: 202px minmax(0, 1fr); height: min(710px, 100dvh - 96px); }
.directory, .content { display: flex; flex-direction: column; overflow: auto; min-width: 0; overflow-wrap: anywhere; }
.directory { background: #f3f8f7; border-right: 1px solid #dce6e4; padding: 16px; gap: 8px; }
.directory button:not(.primary) { align-items: flex-start; flex-direction: column; gap: 2px; border-color: transparent; text-align: left; background: transparent; }
.directory button[aria-pressed=true] { background: #deeee9; color: #045448; }
.content { margin: 0; border: 0; gap: 12px; padding: 18px 24px; }
.content > * { flex-shrink: 0; }
.row { flex-wrap: wrap; }
.title { justify-content: space-between; }
.title h3 { margin: 0; }
.config { display: grid; grid-template-columns: minmax(0, 1fr) 130px; gap: 10px 14px; }
.config select, .config .read-card { height: 38px; }
.read-card { align-self: end; }
.trial-help { flex-basis: 100%; }
.full { grid-column: 1 / -1; }
form, label, dialog button { margin: 0; }
label { display: grid; gap: 4px; font-weight: 500; font-size: 14px; min-width: 0; justify-content: stretch; }
.config input { width: 100%; }
input { height: 38px; flex: none; }
input::placeholder { font-size: 14px; }
input:focus-visible, select:focus-visible { outline: 2px solid #096455; outline-offset: 1px; }
.directory input { width: 100%; }
dialog .primary { width: auto; min-height: 36px; }
.directory button { flex-shrink: 0; }
.directory button strong { max-width: 100%; overflow-wrap: anywhere; }
input, select, dialog button { font: inherit; color: inherit; background: #fff; border-radius: 8px; border: 1px solid #c4d6d3; padding: 7px 10px; min-width: 0; max-width: 100%; }
input[type=checkbox] { accent-color: #066754; width: 16px; height: 16px; margin: 0; }
dialog button { cursor: pointer; justify-content: center; }
dialog button:hover:enabled { background: #edf5f2; }
dialog button:disabled, fieldset:disabled button { cursor: default; opacity: .55; }
button.primary { background: #096455; color: white; border-color: transparent; }
button.primary:enabled:hover { background: #084e43; }
button.quiet { margin-left: auto; border-color: transparent; }
.grow { flex: 1 1 180px; }
.danger, [role=alert] { color: #a53127; }
[role=status] { color: #056653; }
.tool { padding: 12px 14px; border: 1px solid #d7e5e1; border-radius: 10px; display: grid; gap: 7px; grid-template-columns: minmax(0, 1fr); }
.fields { border-top: 1px solid #e1ebe8; padding-top: 8px; }
summary { cursor: pointer; color: #096455; }
.warning { background: #fff6e2; color: #845416; border-radius: 8px; padding: 8px 10px; }
pre { font: 13px/1.5 monospace; white-space: pre-wrap; overflow-wrap: anywhere; background: #f3f7f6; padding: 10px; border-radius: 8px; max-height: 260px; overflow: auto; }
.impact { flex-basis: 100%; padding: 8px 10px; background: #edf6f3; border-radius: 8px; color: #205d51; }
.copy { border-top: 1px solid #dbe6e4; padding-top: 14px; }
@media (max-width: 660px) {
  .layout { grid-template-columns: minmax(0, 1fr); grid-template-rows: auto minmax(0, 1fr); }
  .directory { flex-direction: row; padding: 10px; align-items: center; }
  .directory > * { flex-shrink: 0; max-width: 150px; }
  .directory input { width: 104px; }
  .config { grid-template-columns: minmax(0, 1fr) 90px; }
  .content { padding: 14px; }
  header { padding: 8px 12px; }
}
</style>
