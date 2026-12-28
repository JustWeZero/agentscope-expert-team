<script setup>
import CapabilityPreview from '../capabilities/CapabilityPreview.vue'
import { computed, nextTick, ref, watch } from 'vue'
import { ArrowRight, CircleStop, Eraser, FlaskConical, Plus, RefreshCw, X } from 'lucide-vue-next'
import Permissions from '../agents/Permissions.vue'
import Verification from '../operations/Verification.vue'
import Reply from '../questions/Reply.vue'
import { questionId } from '../questions/key'
import { useTrials } from './useTrials'

const props = defineProps({ request: Function, shared: Boolean, draft: Object, disabled: Boolean })
const emit = defineEmits(['expired'])
const dialog = ref()
const review = ref()
const input = ref()
const { items, plan, mode, readOnly, message, pending, error, notice, hidden, retry,
  snapshot, running, current, sameDraft, canContinue, close, fresh, start, select, refresh,
  inspect, send, submit, stop, clear, resetPlan } = useTrials(props, emit)
const states = { active: '执行中', waiting: '等待中', done: '已完成', failed: '失败', cancelled: '已停止', partial: '部分完成' }
const modes = { simulate: '模拟试跑', live: '真实试跑' }
const fields = {
  instructions: '提示词', message: '本次输入', trial_history: '本次试跑历史',
  permitted_tool_definitions: '已授权工具说明', tool_results: '工具结果', authorized_mcp_arguments: '已授权的 MCP 参数',
}
const titles = {
  'step.completed': '步骤完成', 'expert.intermediate': '中间结果', 'tool.started': '开始调用',
  'tool.delta': '工具进度', 'tool.finished': '调用结束', 'question.waiting': '等待答复', 'question.resumed': '收到答复',
}
const locked = computed(() => pending.value || !!retry.value)
const history = computed(() => [...(snapshot.value?.history || []), ...(snapshot.value ? [snapshot.value] : [])])
const steps = computed(() => history.value.flatMap(turn => turn.activity
  .filter(item => item.kind !== 'tool.delta').map(step => ({ ...step, root: turn.root_id }))))

function operationRequest(path, ...args) {
  return props.request('trials/' + current.value.id + '/' + path, ...args)
}

function answer(body) {
  const id = current.value.id
  send({ path: 'trials/' + id + '/replies', id, key: crypto.randomUUID(), body })
}

watch(plan, async value => {
  if (value) {
    await nextTick()
    review.value?.scrollIntoView({ block: 'nearest' })
    review.value?.focus({ preventScroll: true })
  }
})

function open() {
  dialog.value.showModal()
  start()
}
</script>

<template>
  <button :disabled="disabled" title="仅试跑已保存的修订" @click="open"><FlaskConical />试跑</button>
  <Teleport to="body">
    <dialog ref="dialog" aria-labelledby="trial-heading" class="agent-center trial-panel"
      @cancel="pending && $event.preventDefault()" @close="close">
      <header class="agent-heading">
        <div class="agent-heading-title">
          <h2 id="trial-heading">草稿试跑</h2>
          <div class="subtitle">{{ shared ? '空间草稿 · ' : '' }}{{ draft.content.name }} · 修订 {{ draft.revision }}</div>
        </div>
        <button :disabled="pending" title="刷新历史" aria-label="刷新试跑历史" @click="refresh"><RefreshCw /></button>
        <button :disabled="pending" aria-label="关闭试跑" @click="dialog.close()"><X /></button>
      </header>
      <div v-if="error" role="alert" class="error">
        <span>{{ error }}</span>
        <button v-if="retry" :disabled="pending" @click="send()">核对收据</button>
      </div>
      <div v-if="notice" role="status" class="trial-notice">{{ notice }}</div>
      <div class="trial-layout">
        <aside>
          <button :disabled="locked" @click="fresh"><Plus />新试跑</button>
          <label><input v-model="hidden" type="checkbox" :disabled="locked" @change="refresh" /> 全部历史</label>
          <div class="history">
            <p v-if="!items.length && !pending">尚无试跑记录</p>
            <button v-for="row in items" :key="row.id" :aria-pressed="current?.id === row.id"
              :disabled="locked" @click="select(row.id)">
              <strong>#{{ row.id }} · {{ modes[row.mode] }}</strong>
              <small>修订 {{ row.revision }} · {{ states[row.status] || '查看记录' }}</small>
            </button>
          </div>
        </aside>
        <section class="trial-body">
          <template v-if="current">
            <div class="trial-actions">
              <h3>#{{ current.id }} · {{ modes[current.mode] }}</h3>
              <button v-if="running && snapshot.allowed_actions?.length" :disabled="locked" class="danger" @click="stop">
                <CircleStop />停止试跑
              </button>
              <button :disabled="locked" @click="clear"><Eraser />清空显示</button>
            </div>
            <p role="status">修订 {{ current.revision }} · {{ states[snapshot.state] }} · 任务 #{{ snapshot.root_id }}</p>
            <div class="turn" v-for="turn in history" :key="turn.root_id">
              <p>{{ turn.message }}</p>
              <div v-if="turn.answer">{{ turn.answer }}</div>
            </div>
            <p v-if="snapshot.progress">{{ snapshot.progress }}</p>
            <Verification v-for="item in snapshot.verification" :key="item.operation_id"
              :item="item" :root="snapshot.root_id" :request="operationRequest" :disabled="locked"
              @expired="emit('expired')" @changed="refresh" />
            <Reply v-for="question in snapshot.questions" :key="questionId(question)"
              :question="question" :disabled="!!locked" @reply="answer" />
            <h3>执行步骤</h3>
            <ol v-if="steps.length">
              <li v-for="step in steps" :key="step.event_id">
                <details>
                  <summary>
                    <span v-if="step.step_no">第 {{ step.step_no }} 步 · </span>{{ titles[step.kind] || step.kind }}
                    {{ step.tool?.name }}<strong v-if="step.tool?.error"> · {{ step.tool.error }}</strong>
                  </summary>
                  <small>根任务 #{{ step.root }} · 事件 #{{ step.event_id }} · 任务 #{{ step.task_id }} · 尝试 {{ step.attempt_no }}</small>
                  <small v-if="step.call_ref">调用 {{ step.call_ref }}</small>
                  <p v-if="step.tool?.detail || step.delta">{{ step.tool?.detail || step.delta }}</p>
                </details>
              </li>
            </ol>
            <p v-else>暂无已记录的步骤</p>
            <p v-if="!sameDraft">草稿已有新修订。请新建试跑，原记录仍可查看。</p>
          </template>
          <form v-if="canContinue && !(current && draft.kind === 'external')" @submit.prevent="inspect">
            <fieldset :disabled="locked || !!plan">
              <div v-if="!current && draft.kind !== 'supervisor'" class="modes" aria-label="试跑模式">
                <button v-for="(label, key) in modes" :key="key" type="button" :aria-pressed="mode === key"
                  @click="mode = key">{{ label }}</button>
              </div>
              <p v-if="draft.kind === 'supervisor'">主管真实试跑使用已发布的候选版本。可能实际调用外部服务，发送前请核对各项授权。</p>
              <p v-else-if="draft.kind === 'external'">用 JSON 对象填写参数。模拟只校验输入，不连接外部服务。</p>
              <p v-else>{{ mode === 'live' ? '将按当前授权执行。请先核对允许写入的对象、接收方和外发范围。' : '模拟模式可请求模型，不会写入真实业务数据。' }}</p>
              <label v-if="mode === 'live'">
                <input v-model="readOnly" type="checkbox" :disabled="!!current" />只读试跑
              </label>
              <label>{{ current ? '继续输入' : '试跑输入' }}
                <textarea v-model="message" ref="input" required rows="4" maxlength="16000" placeholder="输入用于验证此修订的任务" />
              </label>
              <button v-if="!plan" class="solid" type="submit" :disabled="!message.trim()">核对本次权限<ArrowRight /></button>
            </fieldset>
          </form>
          <div v-if="plan" ref="review" class="plan" tabindex="-1">
            <h3>{{ modes[plan.mode] }} · 修订 {{ plan.revision }}{{ plan.read_only ? ' · 只读' : '' }}</h3>
            <p v-if="plan.capability && plan.mode === 'simulate'">仅本地校验，以下范围用于核对真实执行权限。本次不会外发。</p>
            <CapabilityPreview v-if="plan.capability" :capability="plan.capability" />
            <Permissions v-else :summary="plan.permissions" />
            <CapabilityPreview v-for="entry in plan.delegated" :key="entry.candidate.id" :capability="entry" />
            <p>外发字段　{{ plan.external_fields.map(f => fields[f] || f).join('、') || '无' }}</p>
            <p>权限确认有效至 {{ new Date(plan.expires_at).toLocaleString() }}</p>
            <div class="trial-actions">
              <button class="solid" :disabled="locked" @click="submit">{{ current ? '继续试跑' : '开始' + modes[plan.mode] }}</button>
              <button :disabled="locked" @click="resetPlan">返回修改</button>
            </div>
          </div>
        </section>
      </div>
    </dialog>
  </Teleport>
</template>

<style scoped>
.trial-layout { display: grid; grid-template-columns: 198px minmax(0, 1fr); min-height: 0; flex: 1; font-size: 14px; line-height: 1.65; }
.trial-notice { color: var(--accent); margin: 12px var(--pad); font-size: 14px; }
aside, .trial-body { min-height: 0; overflow: auto; }
aside { padding: 18px 12px; background: #f5f8f7; }
aside button { width: 100%; }
aside label { margin: 12px; font-size: 13px; font-weight: 500; }
.history { padding-top: 8px; }
.history button { display: grid; justify-items: start; justify-content: start; gap: 2px; }
.history button + button { margin-top: 4px; }
button[aria-pressed=true] { color: var(--accent); background: #dfefe9; }
small, p, .subtitle { color: var(--secondary); }
.subtitle { text-overflow: ellipsis; overflow: hidden; white-space: nowrap; font-size: 13px; margin-top: 5px; }
.trial-body { max-width: none; padding: 20px var(--pad) 32px; overflow-wrap: anywhere; }
.trial-actions { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
.trial-actions h3 { flex: 1; }
.danger, summary strong { color: #ab3419; }
.modes { display: flex; gap: 5px; padding: 4px; background: #f3f7f6; border-radius: 12px; }
.modes button { flex: 1; }
fieldset { margin: 0; min-width: 0; border: none; padding: 0; }
textarea { resize: vertical; }
fieldset button.solid { margin-top: 12px; }
.plan { margin-top: 16px; padding: 16px; background: #eff8f5; border-radius: 12px; }
.plan h3 { margin-bottom: 14px; }
.turn { border-left: 3px solid var(--accent); padding-left: 12px; white-space: pre-wrap; margin-bottom: 20px; }
ol { margin: 15px 0 22px 7px; padding: 0; list-style: none; }
li { padding: 0 0 10px 18px; border-left: 2px solid #c1dcd6; position: relative; }
li::before { content: ''; position: absolute; top: 6px; left: -6px; width: 10px; height: 10px; border-radius: 50%; background: #208671; }
li:last-child { border-color: transparent; }
summary { cursor: pointer; }
small { display: block; }
@media (max-width: 620px) {
  .trial-layout { grid-template-columns: 1fr; grid-template-rows: auto minmax(0, 1fr); }
  aside { display: grid; grid-template-columns: 1fr 1fr; padding: 8px; }
  .history { grid-column: span 2; display: flex; gap: 6px; overflow-x: auto; }
  .history button { width: auto; flex-shrink: 0; }
  .history button + button { margin-top: 0; }
  .history p { margin: 0 auto; }
}
</style>
