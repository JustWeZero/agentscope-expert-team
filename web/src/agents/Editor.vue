<script setup>
import { computed, nextTick, ref } from 'vue'
import { Check, ChevronRight, ShieldCheck } from 'lucide-vue-next'
import { describe, findOption, kinds, permissions, reference } from './definition'
import Policy from '../team/Policy.vue'
import { newTeam } from '../team/settings'
import Candidates from './Candidates.vue'
import Permissions from './Permissions.vue'
import Resources from './Resources.vue'
import MapTool from '../mcp/MapTool.vue'
import Releases from '../agent-editor/Releases.vue'

const props = defineProps({
  request: Function, options: Object, dirty: Boolean, pending: String, conflict: Boolean, notice: String,
  releases: Array, preview: Object, shared: Boolean,
})
const emit = defineEmits(['save', 'back', 'release', 'mapped'])
const busy = computed(() => !!props.pending)
const draft = defineModel()
const panel = ref('profile')
const content = computed(() => draft.value.content)
const external = computed(() => draft.value.kind === 'external')
const supervisor = computed(() => draft.value.kind === 'supervisor')
const choices = computed(() => external.value ? props.options.connections : props.options.models)
const jobChoices = computed(() => props.options.connections.filter(item =>
  item.protocol === 'MCP' && item.capabilities.includes('query')))
const route = computed(() => external.value ? 'connection' : 'model')
const resource = computed(() => external.value ? '外部连接' : '模型')
const current = computed(() => content.value[route.value])
const tabs = computed(() => ({
  profile: '基本信息', resources: '资源与限制', ...(supervisor.value && { candidates: '候选编排', team: '团队约束' }), access: '权限范围',
  ...(draft.value.id && { releases: '版本' }),
}))
const scope = computed(() => !props.dirty && draft.value.permissions
  ? draft.value.permissions : permissions(content.value, props.options))

function select(key) {
  panel.value = key
  if (key === 'releases') emit('release', { type: 'history' })
}

function changeKind(kind) {
  if (kind === draft.value.kind) return
  draft.value.kind = kind
  if (kind !== 'native') delete content.value.job_connection
  if (kind === 'supervisor') content.value.team = newTeam()
  if (kind !== 'supervisor') {
    delete content.value.team
    content.value.candidates = []
    content.value.is_default = false
  }
  if (kind === 'external') {
    content.value.model = null
    content.value.tools = []
    content.value.skills = []
    content.value.limits.max_output_tokens = null
  } else content.value.connection = null
}

async function submit(event) {
  const form = event.target
  const invalid = form.querySelector('input:invalid, textarea:invalid, select:invalid')
  if (invalid) {
    panel.value = invalid.closest('[data-panel]').dataset.panel
    await nextTick()
    form.reportValidity()
    return
  }
  if (busy.value || props.conflict || !content.value.name.trim()) return
  content.value.name = content.value.name.trim()
  emit('save')
}
</script>

<template>
  <form class="agent-editor" novalidate @submit.prevent="submit">
    <div class="editor-tabs" role="group" aria-label="编辑草稿">
      <button type="button" v-for="(name,key) in tabs" :key="key" :aria-pressed="panel === key"
        :disabled="key === 'releases' && (conflict || dirty || busy)"
        @click="select(key)">{{ name }}</button>
    </div>
    <fieldset class="agent-body" :disabled="busy && pending !== 'autosave'">
      <div data-panel="profile" v-show="panel === 'profile'">
        <div v-if="!draft.id" class="segments types" role="group" aria-label="选择类型">
          <button type="button" v-for="(kind, key) in kinds" :key="key" :aria-pressed="draft.kind === key"
            @click="changeKind(key)"><component :is="kind.icon" aria-hidden="true" />{{ kind.name }}</button>
        </div>
        <h3 v-else>{{ kinds[draft.kind].name }} · 草稿修订 {{ draft.revision }}</h3>
        <label>名称 <span>必填</span>
          <input name="name" aria-label="名称" required maxlength="80" v-model="content.name" placeholder="为智能体命名" />
        </label>
        <label v-if="supervisor" class="check-row"><input type="checkbox" v-model="content.is_default" />{{ shared ? '设为空间默认主管' : '设为我的默认主管' }}</label>
        <label>职责<textarea v-model="content.responsibilities" rows="2" maxlength="2000" placeholder="负责哪些工作，何时适合使用？"></textarea></label>
        <div class="pair">
          <label>输入说明<textarea v-model="content.input_description" rows="2" maxlength="4000" placeholder="需要提供什么材料？"></textarea></label>
          <label>输出说明<textarea v-model="content.output_description" rows="2" maxlength="4000" placeholder="应交付什么结果？"></textarea></label>
        </div>
        <label>提示词<textarea v-model="content.instructions" rows="5" maxlength="12000" placeholder="工作要求、执行步骤和注意事项"></textarea></label>
        <button class="next" type="button" @click="panel = 'resources'">配置资源与限制<ChevronRight /></button>
      </div>
      <div data-panel="resources" v-show="panel === 'resources'">
        <h3>{{ kinds[draft.kind].name }}的执行配置</h3>
        <label>{{ resource }}
          <select :aria-label="resource" :value="reference(current)"
            @change="content[route] = choices.find(x => reference(x.ref) === $event.target.value)?.ref || null">
            <option value="">暂不绑定</option>
            <option v-if="current && !findOption(choices, current)" :value="reference(current)" disabled>原版本已不可用</option>
            <option v-for="opt in choices" :key="reference(opt.ref)" :value="reference(opt.ref)">{{ describe(opt) }}</option>
          </select>
        </label>
        <label v-if="draft.kind === 'native' && (jobChoices.length || content.job_connection)">异步作业连接
          <select aria-label="异步作业连接" :value="reference(content.job_connection)"
            @change="content.job_connection = jobChoices.find(x => reference(x.ref) === $event.target.value)?.ref || null">
            <option value="">不使用异步作业</option>
            <option v-if="content.job_connection && !findOption(jobChoices, content.job_connection)"
              :value="reference(content.job_connection)" disabled>原版本已不可用</option>
            <option v-for="opt in jobChoices" :key="reference(opt.ref)" :value="reference(opt.ref)">{{ describe(opt) }}</option>
          </select>
          <span v-if="content.job_connection">请同时选择下方的“提交异步作业”和“读取作业结果”。</span>
        </label>
        <MapTool v-if="external && current && !current.tool && !shared" :source="current"
          :request="request" @mapped="emit('mapped', $event)" />
        <p v-if="external && current?.tool" class="explanation">
          固定工具 {{ current.tool }} · {{ findOption(choices, current)?.recipients.join('、') }}
        </p>
        <p v-if="!choices.length" class="explanation">当前空间暂无可用{{ resource }}，可以先保存草稿。</p>
        <div v-if="!external" class="pair">
          <Resources title="工具" :options="options.tools" v-model="content.tools" />
          <Resources title="Skill" :options="options.skills" v-model="content.skills" />
        </div>
        <p v-else class="explanation">外部专家仅使用所选连接，不能调用本地工具或 Skill。</p>
        <div class="pair">
          <label v-if="!external">最大输出词元数
            <input type="number" min="1" max="1000000" step="1" placeholder="沿用模型设置" :value="content.limits.max_output_tokens"
              @input="content.limits.max_output_tokens = $event.target.value ? $event.target.valueAsNumber : null" />
          </label>
        </div>
        <button class="next" type="button" @click="panel = supervisor ? 'candidates' : 'access'">
          {{ supervisor ? '编排主管候选' : '查看权限范围' }}<ChevronRight />
        </button>
      </div>
      <Candidates v-if="supervisor" v-show="panel === 'candidates'" :name="content.name"
        :options="options.candidates" v-model="content.candidates" />
      <Policy v-if="supervisor" v-show="panel === 'team'" v-model="content.team" :selected="content.candidates" :options="options.candidates" />
      <div v-show="panel === 'access'">
        <h3><ShieldCheck />{{ dirty ? '当前选择的权限范围' : '权限范围' }}</h3>
        <p class="explanation">可用权限随你在当前空间的授权变化。停用或被撤权的版本不能使用。</p>
        <Permissions :summary="scope" />
      </div>
      <Releases :shared="shared" v-if="panel === 'releases'" :key="draft.revision" :draft="draft" :options="options"
        :releases="releases" :preview="preview" :blocked="dirty || conflict || busy"
        @action="emit('release', $event)" />
    </fieldset>
    <p v-if="scope.unavailable" class="stale">有 {{ scope.unavailable }} 个引用已不可用，请重新选择或移除。</p>
    <footer>
      <span role="status">
        <template v-if="busy">{{ ['save', 'autosave'].includes(pending) ? '正在保存…' : '正在处理…' }}</template>
        <template v-else-if="dirty">有未保存的修改</template>
        <template v-else-if="notice"><Check />{{ notice }}</template>
        <template v-else-if="draft.id && !conflict">自动保存已开启</template>
      </span>
      <button type="button" :disabled="busy" @click="emit('back')">返回目录</button>
      <button class="solid" :disabled="!content.name.trim() || busy || conflict || !dirty || !!scope.unavailable">保存草稿</button>
    </footer>
  </form>
</template>

<style scoped>
.agent-editor { min-height: 0; flex: 1; display: flex; flex-direction: column; margin: 0; }
fieldset { margin: 0; border: 0; min-width: 0; }
.editor-tabs { display: flex; border-bottom: 1px solid #e1eae7; padding: 0 var(--pad); gap: 18px; }
.editor-tabs button { padding: 12px 5px; border-radius: 0; color: var(--secondary); border-bottom: 2px solid transparent; }
.editor-tabs button[aria-pressed=true] { color: var(--accent); border-color: var(--accent); font-weight: 650; }
.types { display: grid; grid-auto-flow: column; grid-auto-columns: 1fr; }
.types button { min-height: 46px; }
.check-row { align-items: center; gap: 9px; justify-content: flex-start; }
.check-row input { flex: none; width: 17px; height: 17px; margin: 0; accent-color: var(--accent); }
.next { margin: 16px 0 0 auto; color: var(--accent); }
.next svg { width: 16px; }
.pair { display: grid; gap: 18px; grid-template-columns: repeat(2, minmax(0, 1fr)); }
.explanation + dl { background: #f4f8f7; padding: 22px; border-radius: 12px; margin-top: 20px; }
footer { border-top: 1px solid #e1eae7; display: flex; align-items: center; gap: 12px; padding: 15px var(--pad); }
footer span { flex: 1; font-size: 13px; display: flex; align-items: center; gap: 6px; color: var(--accent); }
.stale { padding: 8px var(--pad); font-size: 14px; }
@media (max-width: 590px) {
  .editor-tabs { justify-content: space-between; gap: 3px; }
  .editor-tabs button { padding: 12px 0; font-size: 13px; }
  .editor-tabs { flex-wrap: wrap; }
  .pair { grid-template-columns: 1fr; gap: 0; }
  .types button { flex-direction: column; gap: 6px; font-size: 13px; padding: 8px 0; }
  footer { gap: 5px; padding-block: 12px; }
  footer svg { display: none; }
}
</style>
