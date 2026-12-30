<script setup>
import { computed } from 'vue'
import { ChevronRight, History } from 'lucide-vue-next'

const props = defineProps({ turn: Object, disabled: Boolean, expanded: Boolean })
defineEmits(['restore'])
const state = {
  ready: '排队中', running: '执行中', waiting: '等待中', done: '已完成', failed: '失败',
  cancelled: '已取消', superseded: '已替换', stopped: '已停止',
}
const latest = computed(() => props.turn.task || props.turn.attempts?.at(-1))

function progress(input) {
  if (input.state === 'discarded') return '已失效'
  if (input.kind === 'guide') return input.state === 'queued' ? '等待下次推理' : '已采用'
  if (input.child_root_id) return '已另开任务 #' + input.child_root_id
  return '等待原任务完成'
}
</script>

<template>
  <div v-if="turn.instance_id || turn.inputs?.length" class="run-info">
    <details v-if="turn.instance_id" data-testid="attempts" :open="expanded">
      <summary>
        <History />实例 #{{ turn.instance_id }}
        <span v-if="latest">修订 {{ turn.revision_no ?? latest.revision_no }} · 第 {{ latest.attempt_no }} 次尝试</span>
        <ChevronRight />
      </summary>
      <ol>
        <li v-for="row in turn.attempts" :key="[row.task_id, row.revision_no, row.attempt_no].join('/')">
          任务 #{{ row.task_id }} · 修订 {{ row.revision_no }} · 第 {{ row.attempt_no }} 次尝试
          <strong>{{ latest.task_id === row.task_id && latest.attempt_no === row.attempt_no
            ? state[latest.state] || latest.state : state[row.state] || row.state }}</strong>
        </li>
      </ol>
    </details>
    <ul v-if="turn.inputs?.length" aria-label="任务补充记录">
      <li v-for="row of turn.inputs" :key="row.id">
        <strong>{{ row.kind === 'guide' ? '补充本次要求' : '做完再问' }} · {{ progress(row) }}</strong>
        <p>{{ row.message }}</p>
        <button type="button" v-if="row.kind === 'follow_up' && row.state === 'discarded'" :disabled="disabled"
          @click="$emit('restore', row.message)">把追问放回草稿</button>
      </li>
    </ul>
  </div>
</template>

<style scoped>
.run-info { font-size: 13px; line-height: 1.65; margin-top: 16px; }
summary { color: var(--secondary); display: flex; align-items: center; gap: 6px; flex-wrap: wrap; cursor: pointer; }
summary svg { width: 15px; height: 15px; }
details[open] summary svg:last-child { transform: rotate(90deg); }
ul, ol { padding: 0; list-style: none; margin: 8px 0; }
ol { padding: 10px 14px; border-radius: 9px; background: #f4f7f6; }
ol li { display: flex; justify-content: space-between; flex-wrap: wrap; gap: 4px; }
ul li { border-left: 3px solid #a1c6bc; padding: 4px 12px; margin-top: 10px; }
ul strong { color: var(--accent); }
li button { padding: 6px 0; color: var(--accent); text-decoration: underline; }
p { white-space: pre-wrap; margin: 3px 0 0; font-size: 14px; }
</style>
