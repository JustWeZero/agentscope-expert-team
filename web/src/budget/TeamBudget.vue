<script setup>
const props = defineProps({ budget: { type: Object, required: true }, task: { type: String, required: true } })
const stopReason = { queue: '排队时间耗尽', attempt_active: '本次尝试的主动时间耗尽', goal_active: '目标的主动时间耗尽' }
const units = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 1 })
function duration(ms) {
  const hours = Math.floor(ms / 3600000)
  return hours ? `${hours} 小时 ${Math.floor(ms / 60000) % 60} 分` : `${units.format(ms / 1000)} 秒`
}
const own = () => props.budget.attempts.findLast(attempt => attempt.task_id === props.task)
</script>

<template>
  <section class="team-budget" aria-label="目标预算" data-testid="team-budget">
    <dl>
      <div><dt>排队</dt><dd>{{ duration(budget.elapsed.queue_ms) }}</dd></div>
      <div><dt>主动执行</dt><dd>{{ duration(budget.elapsed.active_ms) }}</dd></div>
      <div><dt>等用户</dt><dd>{{ duration(budget.elapsed.user_ms) }}</dd></div>
      <div><dt>等外部作业</dt><dd>{{ duration(budget.elapsed.external_ms) }}</dd></div>
      <div><dt>目标剩余主动时间</dt><dd>{{ duration(budget.active_remaining_ms) }}</dd></div>
      <div v-if="own()"><dt>本次尝试剩余主动时间</dt><dd>{{ duration(own().attempt_remaining_ms) }}</dd></div>
      <div v-if="own()"><dt>本任务剩余重试</dt><dd>{{ own().retries_remaining }} 次</dd></div>
    </dl>
    <details v-if="budget.stops.length">
      <summary>停止记录</summary>
      <ul>
        <li v-for="stop in budget.stops" :key="`${stop.task_id}:${stop.attempt_no}`">
          任务 #{{ stop.task_id }} · 尝试 {{ stop.attempt_no }} · {{ stop.step_no ? `第 ${stop.step_no} 步` : '执行前' }} · {{ stopReason[stop.reason] }}
        </li>
      </ul>
    </details>
  </section>
</template>

<style scoped>
.team-budget { height: auto; margin-block: .75rem; border: 1px solid var(--line, #cddad5); padding: .75rem; border-radius: .55rem; }
dl { display: flex; flex-wrap: wrap; gap: .6rem 1.2rem; margin: 0; }
dt { font-size: .82rem; }
dd { margin: .2rem 0 0; font-variant-numeric: tabular-nums; }
details { margin-top: .65rem; }
</style>
