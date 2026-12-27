<script setup>
import { computed, ref, watch } from 'vue'
import { ChevronDown, CircleCheck, CirclePause, GitBranch, LoaderCircle } from 'lucide-vue-next'

const props = defineProps({ turn: { type: Object, required: true }, historical: Boolean })
const expanded = ref(!props.historical)
const running = computed(() => props.turn.state === 'active')
const calls = computed(() => props.turn.activity.filter(a => a.kind === 'tool.started').length)
watch(running, active => { if (active) expanded.value = true })
function inProgress(item) {
  if (!running.value || item.kind !== 'tool.started') return false
  if (!item.call_ref) return props.turn.activity.at(-1) === item
  return !props.turn.activity.some(a => a.kind === 'tool.finished' && a.call_ref === item.call_ref
    && a.step_no === item.step_no && a.attempt_no === item.attempt_no)
}
function outcome(tool) {
  if (tool?.error === 'invalid_arguments') return '参数无效，未执行查询'
  if (tool?.error === 'not_found') return '未找到对应记录'
  return tool?.value ?? '此结果未开放展示'
}
</script>

<template>
  <section class="trace" aria-label="执行过程" data-testid="tool-activity">
    <button type="button" :aria-expanded="expanded" :disabled="running"
      data-testid="tool-toggle" @click="expanded = !expanded">
      <GitBranch />执行过程<span v-if="calls" class="count">{{ calls }} 次工具调用</span>
      <span v-if="!running" class="toggle">{{ expanded ? '收起' : '展开' }}<ChevronDown /></span>
    </button>
    <ol v-show="expanded" aria-live="polite">
      <li v-for="item in turn.activity" :key="item.event_id" :data-kind="item.kind"
        :data-event="item.event_id" :data-step="item.step_no" :data-call="item.call_no" :data-ordinal="item.ordinal">
        <span class="dot">
          <LoaderCircle v-if="inProgress(item)" class="spinner" />
          <CirclePause v-else-if="item.kind === 'question.waiting' || (item.kind === 'tool.started' && item === turn.activity.at(-1))" />
          <CircleCheck v-else />
        </span>
        <div class="entry">
          <span v-if="item.step_no" class="step">第 {{ item.step_no }} 步<template v-if="item.call_no"> · 调用 {{ item.call_no }}</template></span>
          <template v-if="item.kind === 'step.completed'">
            <template v-if="item.purpose === 'summary'">已压缩历史对话，保留工具结果</template>
            <template v-else-if="item.tool">模型选择工具 <code>{{ item.tool.name }}</code></template>
            <template v-else-if="item.purpose === 'continuation'">已根据工具结果生成答复</template>
            <template v-else>已完成推理</template>
          </template>
          <span v-else-if="item.kind === 'expert.intermediate'" data-testid="intermediate">
            中间说明<span class="note">{{ item.delta }}</span>
          </span>
          <span v-else-if="item.kind === 'tool.started'" data-testid="tool-progress">
            {{ inProgress(item) ? '正在调用' : '发起调用' }}
            <code v-if="item.tool">{{ item.tool.name }}</code><span v-else>只读工具</span>
            <span v-if="item.tool?.field"> · 查询字段 <code>{{ item.tool.field }}</code></span>
          </span>
          <span v-else-if="item.kind === 'tool.delta'" class="note" data-testid="tool-delta">{{ item.delta }}</span>
          <span v-else-if="item.kind === 'question.waiting'">等待你补充信息</span>
          <span v-else-if="item.kind === 'question.resumed'">已收到补充信息，恢复任务</span>
          <template v-else-if="item.kind === 'tool.finished'">
            <span data-testid="tool-progress">工具已返回</span>
            <span v-if="item.tool?.elapsed_ms != null" class="duration">{{ item.tool.elapsed_ms }} ms</span>
            <pre tabindex="0" data-testid="tool-result">{{ outcome(item.tool) }}</pre>
          </template>
        </div>
      </li>
    </ol>
  </section>
</template>

<style scoped>
.trace { height: auto; width: auto; margin: 0 0 18px 42px; font-size: 14px; line-height: 1.65; color: #384e4a; }
button { gap: 8px; padding: 4px 6px; margin-left: -6px; font-weight: 550; }
button:not(:disabled):hover { background: #f1f6f4; }
button:disabled { opacity: 1; cursor: default; }
svg { width: 16px; height: 16px; color: var(--accent); }
.count, .duration, .step { font-size: 12px; color: var(--secondary); font-weight: 400; }
.toggle { display: flex; align-items: center; gap: 2px; color: var(--accent); font-size: 13px; }
[aria-expanded="true"] .toggle svg { transform: rotate(180deg); }
ol { list-style: none; padding: 0; margin: 8px 0 0; }
li { display: flex; gap: 9px; position: relative; }
li:not(:last-child) { padding-bottom: 9px; }
li:not(:last-child)::before { content: ''; position: absolute; top: 20px; left: 7px; bottom: -3px; width: 1px; background: #c9dfd8; }
.dot { display: flex; padding-top: 4px; }
.entry { min-width: 0; }
.step { margin-right: 9px; }
.note { display: block; white-space: pre-wrap; }
.duration { margin-left: 8px; }
code, pre { font: 13px/1.6 ui-monospace, Consolas, monospace; color: #155e51; background: #f2f7f5; border-radius: 5px; }
code { padding: 2px 5px; }
pre { max-height: min(200px, 26dvh); white-space: pre-wrap; overflow: auto; overflow-wrap: anywhere; padding: 6px 10px; margin: 4px 0 0; }
@media (max-width: 800px) { .trace { margin-left: 0; } }
</style>
