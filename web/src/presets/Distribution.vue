<script setup>
import { computed, nextTick, ref, watch } from 'vue'
import { Boxes, Check, Copy, RefreshCw, X } from 'lucide-vue-next'
import WorkspaceName from '../login/WorkspaceName.vue'

const props = defineProps({ space: Object, request: Function, disabled: Boolean })
const emit = defineEmits(['changed', 'expired'])
const dialog = ref()
const data = ref(null)
const target = ref('')
const selected = ref([])
const all = ref(false)
const future = ref(false)
const preview = ref(null)
const summary = ref()
const busy = ref(false)
const error = ref('')
const notice = ref('')
const section = ref('items')
const copyKeys = new Map()
const signature = row => row.source_id + '/' + row.version
const source = computed(() => data.value?.sources.find(row => signature(row) === target.value))
const ready = computed(() => !!source.value && (all.value || selected.value.length))
const workspace = row => (row.name || '空间') + ' #' + row.workspace_id
const active = computed(() => data.value?.grants.filter(g => !g.revoked) || [])
const payload = computed(() => ({
  source_id: source.value?.source_id, version: source.value?.version,
  workspace_ids: all.value ? [] : [...selected.value],
  all_spaces: all.value, include_future: all.value && future.value,
}))
watch(payload, () => { preview.value = null })

function reset() {
  target.value = ''
  all.value = future.value = false
  selected.value = []
  preview.value = null
}

async function action(fn) {
  if (busy.value) return
  busy.value = true
  error.value = notice.value = ''
  try {
    await fn()
  } catch (e) {
    preview.value = null
    if (['unauthenticated', 'session_required', 'forbidden'].includes(e.code)) {
      data.value = null
      dialog.value.close()
      emit('expired')
      return
    }
    error.value = e.request_id ? e.message : '未能确认结果。请刷新后核对，避免重复提交。'
  } finally {
    busy.value = false
  }
}

async function load() {
  reset()
  data.value = await props.request('presets')
  if (section.value === 'manage' && !data.value.manage) section.value = 'items'
}

function open() {
  data.value = null
  section.value = 'items'
  dialog.value.showModal()
  action(load)
}

async function inspect() {
  preview.value = await props.request('presets/preview', payload.value)
  await nextTick()
  summary.value?.scrollIntoView({block: 'nearest'})
  summary.value?.focus({preventScroll: true})
}

async function changed(text) {
  await load()
  notice.value = text
  emit('changed')
}

async function apply() {
  if (!preview.value?.eligible) return
  await props.request('presets/apply', { ...payload.value, fingerprint: preview.value.fingerprint })
  section.value = 'grants'
  await changed('已应用预置版本。')
}

function toggle(row, revoke) {
  const path = 'presets/' + row.grant_id + '/'
  const blocked = !row.restricted
  const title = revoke ? '撤回此项分发' : blocked ? '在当前空间停用' : '在当前空间恢复'
  if (!confirm(title + '“' + row.name + '”第 ' + row.version + ' 版？')) return
  action(async () => {
    if (revoke) await props.request(path + 'revoke', null, null, 'POST')
    else await props.request(path + 'restrict', {blocked})
    await changed(revoke ? '已撤回这项分发。' : '已更新当前空间的使用范围。')
  })
}

async function copy(row) {
  const id = row.resource_id + '/' + row.version
  if (!copyKeys.has(id)) copyKeys.set(id, crypto.randomUUID())
  const result = await props.request('presets/' + row.resource_id + '/copy', { version: row.version }, copyKeys.get(id))
  copyKeys.delete(id)
  await changed('已创建个人草稿 #' + result.id + '，请返回目录重新绑定模型和凭据。')
}

function scopeLabel(row) {
  if (row.all_spaces) return row.include_future ? '所有现有及未来空间' : '分发时的全部空间'
  return row.workspace_ids.map(id => {
    const space = data.value.workspaces.find(w => w.workspace_id === id)
    return space ? workspace(space) : '空间 #' + id
  }).join('、')
}
</script>

<template>
  <button aria-label="组织预置" title="组织预置" :disabled="disabled" @click="open">
    <Boxes aria-hidden="true" /><span class="preset-caption">组织预置</span>
  </button>
  <Teleport to="body">
    <dialog ref="dialog" class="agent-center preset-dialog" aria-labelledby="preset-title"
      @cancel="busy && $event.preventDefault()">
      <header class="agent-heading">
        <div class="agent-heading-title">
          <h2 id="preset-title">组织预置</h2>
          <div class="agent-scope"><WorkspaceName :space="space" /></div>
        </div>
        <button aria-label="刷新预置" :disabled="busy" @click="action(load)"><RefreshCw :class="{ spinner: busy }" /></button>
        <button aria-label="关闭组织预置" :disabled="busy" @click="dialog.close()"><X /></button>
      </header>
      <nav v-if="data" aria-label="预置管理">
        <button :aria-pressed="section === 'items'" @click="section = 'items'">可用预置</button>
        <button v-if="data.manage" :aria-pressed="section === 'manage'" @click="section = 'manage'">分发版本</button>
        <button v-if="data.manage || data.local_admin" :aria-pressed="section === 'grants'" @click="section = 'grants'">分发记录</button>
      </nav>
      <p v-if="error" role="alert">{{ error }}</p>
      <p v-else-if="notice" role="status"><Check />{{ notice }}</p>
      <div v-if="data" class="preset-content" :aria-busy="busy">
        <template v-if="section === 'items'">
          <p v-if="!data.items.length" class="empty">当前空间暂无可用的预置专家。</p>
          <template v-else>
            <p>复制后只保留可编辑的定义。副本需要重新绑定模型和凭据，不含授权和对话历史。</p>
            <article v-for="row in data.items" :key="row.resource_id + '/' + row.version">
              <div><h3>{{ row.name }}</h3><small>第 {{ row.version }} 版 · 只读</small></div>
              <button :disabled="busy" @click="action(() => copy(row))"><Copy />复制为草稿</button>
            </article>
          </template>
        </template>
        <template v-else-if="section === 'grants'">
          <p v-if="!active.length" class="empty">暂无生效中的分发记录。</p>
          <article v-for="row in active" :key="row.grant_id">
            <div><h3>{{ row.name }} · 第 {{ row.version }} 版</h3>
              <small>{{ scopeLabel(row) }}</small>
              <small v-if="row.restricted">在本空间已停用</small>
            </div>
            <button v-if="data.local_admin && row.can_restrict" :disabled="busy" @click="toggle(row, false)">
              {{ row.restricted ? '在本空间恢复' : '在本空间停用' }}
            </button>
            <button v-if="data.manage" class="danger" :disabled="busy" @click="toggle(row, true)">撤回分发</button>
          </article>
        </template>
        <p v-else-if="!data.sources.length" class="empty">当前没有可分发的版本。请先在本人目录中发布原生专家。</p>
        <form v-else @submit.prevent="action(inspect)">
          <fieldset :disabled="busy">
            <label>来源版本
              <select v-model="target" required>
                <option value="" disabled>选择已发布的专家</option>
                <option v-for="row in data.sources" :key="signature(row)" :value="signature(row)">
                  {{ row.name }} · 第 {{ row.version }} 版 · #{{ row.source_id }}
                </option>
              </select>
            </label>
            <h3>分发范围</h3>
            <label><input v-model="all" type="checkbox" /> 全部现有空间</label>
            <label v-if="all"><input v-model="future" type="checkbox" /> 包含以后新建的空间</label>
            <div v-else class="targets">
              <label v-for="row in data.workspaces" :key="row.workspace_id">
                <input v-model="selected" type="checkbox" :value="row.workspace_id" /> {{ workspace(row) }}
              </label>
            </div>
            <button class="solid" type="submit" :disabled="!ready">预览依赖和范围</button>
          </fieldset>
          <section v-if="preview" ref="summary" tabindex="-1">
            <h3>分发预览</h3>
            <p>目标空间　{{ preview.targets.map(workspace).join('、') || '无' }}</p>
            <p v-if="future && all">包含以后新建的空间</p>
            <p>依赖　{{ preview.dependencies.join('、') || '无' }}</p>
            <p v-if="preview.missing.length" class="danger">缺少　{{ preview.missing.join('、') }}</p>
            <button type="button" class="solid" :disabled="busy || !preview.eligible" @click="action(apply)">确认分发</button>
          </section>
        </form>
      </div>
    </dialog>
  </Teleport>
</template>

<style scoped>
.preset-dialog { width: min(740px, 94vw); height: min(710px, 91dvh); }
nav { display: flex; gap: 4px; margin: 12px var(--pad) 0; border-bottom: 1px solid var(--border); }
nav button { border-radius: 0; border-bottom: 2px solid transparent; }
nav button[aria-pressed=true] { color: var(--accent); font-weight: 650; border-color: currentColor; }
.preset-content { overflow-y: auto; padding: 8px var(--pad) 32px; font-size: 14px; line-height: 1.6; overflow-wrap: anywhere; }
article { border-bottom: 1px solid var(--border); display: flex; flex-wrap: wrap; gap: 8px; align-items: center; padding: 16px 0; }
article div { flex: 1; min-width: 140px; }
small { display: block; font-size: 13px; margin-top: 6px; }
.empty, small, p { color: var(--secondary); }
.empty { text-align: center; padding: 64px 8px; }
.danger, p[role=alert] { color: #a53620; }
p[role] { padding: 10px var(--pad) 0; margin: 0; font-size: 14px; display: flex; gap: 8px; }
p[role=status] { color: var(--accent); }
fieldset { border: 0; padding: 0; margin: 0; min-width: 0; }
fieldset h3 { margin: 22px 0 6px; }
.preset-content label { display: flex; align-items: center; gap: 8px; margin-top: 10px; font-weight: 500; }
.targets { display: grid; gap: 0 12px; grid-template-columns: repeat(auto-fit,minmax(170px, 1fr)); max-height: 225px; overflow-y: auto; }
form button { margin-top: 20px; }
section { max-width: none; margin-top: 22px; padding: 16px; border-radius: 12px; background: #eef7f4; }
section p { margin: 6px 0; }
@media (max-width: 630px) { .preset-caption { display: none; } nav button { padding-inline: 6px; } }
</style>
