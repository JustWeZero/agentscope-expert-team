<script setup>
import { ref } from 'vue'
import { Activity, CircleAlert, CircleCheck, RefreshCw, X } from 'lucide-vue-next'

const props = defineProps({ request: Function, disabled: Boolean })
const emit = defineEmits(['expired'])
const panel = ref()
const snapshot = ref()
const busy = ref(false)
const error = ref('')
const time = value => value ? new Date(value).toLocaleString('zh-CN', { hour12: false }) : '暂无'
const state = row => !row.enabled ? '已暂停' : !row.compatible ? '无兼容槽' : row.queued >= row.queue_limit ? '队列已满' : '可用'
let sequence = 0

async function refresh() {
  const id = ++sequence
  if (!panel.value.open) panel.value.showModal()
  busy.value = true
  error.value = ''
  try {
    const result = await props.request('operations')
    if (id === sequence) snapshot.value = result
  } catch (e) {
    if (id !== sequence) return
    snapshot.value = null
    if (['unauthenticated', 'forbidden', 'session_required'].includes(e.code)) {
      panel.value.close()
      emit('expired')
    } else error.value = '暂时无法读取运行状态，请检查服务连接后刷新。'
  } finally {
    if (id === sequence) busy.value = false
  }
}

function reset() {
  sequence++
  snapshot.value = null
  busy.value = false
}
</script>

<template>
  <button class="space" :disabled="disabled" @click="refresh"><Activity />运行状态</button>
  <Teleport to="body">
    <dialog ref="panel" class="agent-center" aria-labelledby="health-title" @close="reset">
      <header class="agent-heading">
        <div class="agent-heading-title">
          <h2 id="health-title">运行状态</h2>
          <div class="agent-scope">全组织 · {{ snapshot ? time(snapshot.sampled_at) : busy ? '正在获取快照' : '未取得快照' }}</div>
        </div>
        <button :disabled="busy" @click="refresh"><RefreshCw :class="{ spinner: busy }" :size="17" />刷新</button>
        <button aria-label="关闭运行状态" @click="panel.close()"><X /></button>
      </header>
      <p v-if="error" class="error" role="alert">{{ error }}</p>
      <div v-if="snapshot" class="report" :aria-busy="busy">
        <section class="summary" :class="{ issues: !snapshot.ready }" role="status">
          <component :is="snapshot.ready ? CircleCheck : CircleAlert" :size="22" />
          <strong>{{ snapshot.ready ? '执行服务就绪' : '执行受限' }}</strong>
          <span>{{ snapshot.pools }} 个在线池 · {{ snapshot.slots }} 个健康槽</span>
          <span>存储{{ snapshot.storage ? '正常' : '不可用' }}</span>
          <span>准入{{ snapshot.admission ? '开放' : '已关闭' }}</span>
        </section>
        <p v-if="!snapshot.routes_ready || !snapshot.slots" class="warning">缺少兼容的执行槽。请检查对应池的镜像和心跳。已受理任务仍可查询和取消。</p>
        <h3>执行队列</h3>
        <div class="scroll">
          <table>
            <thead><tr><th>空间</th><th>池编号</th><th>路由</th><th>空闲 / 健康</th><th>排队 / 上限</th><th>最长等待</th><th>租约 / 上限</th><th>待接管</th></tr></thead>
            <tbody>
              <tr v-for="q in snapshot.queues" :key="q.workspace_id">
                <td>#{{ q.workspace_id }}</td><td :title="q.pool_id">{{ q.pool_id?.slice(0, 8) || '任意' }}</td>
                <td :class="{ warning: !q.compatible }">{{ state(q) }}</td>
                <td>{{ q.idle_agent_slots }} / {{ q.healthy_agent_slots }}</td>
                <td>{{ q.queued }} / {{ q.queue_limit }}</td>
                <td>{{ q.oldest_seconds == null ? '无' : q.oldest_seconds + ' 秒' }}</td>
                <td>{{ q.running }} / {{ q.run_limit }}</td><td>{{ q.awaiting_takeover }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <h3>模型调用 <small>近 24 小时</small></h3>
        <div class="figures">
          <div>请求次数<b>{{ snapshot.usage.calls }}</b></div>
          <div>慢请求 ≥ {{ snapshot.slow_ms / 1000 }} 秒<b>{{ snapshot.usage.slow }}</b></div>
          <div>输入 Token<b>{{ snapshot.usage.input_tokens ?? (snapshot.usage.calls ? '未上报' : '无调用') }}</b></div>
          <div>输出 Token<b>{{ snapshot.usage.output_tokens ?? (snapshot.usage.calls ? '未上报' : '无调用') }}</b></div>
        </div>
        <p>处理中 {{ snapshot.usage.in_flight }} 次，最长耗时 {{ snapshot.usage.longest_ms }} 毫秒。用量含 {{ snapshot.usage.estimates }} 次估算，另有 {{ snapshot.usage.unreported }} 次未上报。</p>
        <p v-if="snapshot.errors.length">错误分类 <span v-for="e in snapshot.errors" :key="e.code">{{ e.code }} × {{ e.count }}　</span></p>
        <p v-else>暂无模型错误。</p>
        <h3>未决操作与外部作业</h3>
        <p>未决操作 {{ snapshot.activity.unresolved }} 条，其中结果未知 {{ snapshot.activity.unknown }} 条。待核实记录 {{ snapshot.activity.verification }} 条，挂起等待 {{ snapshot.activity.waiting }} 项。</p>
        <p>跟踪中 {{ snapshot.activity.tracking }} 项，异常作业 {{ snapshot.activity.job_errors }} 项。</p>
        <div class="times">
          <span>最近受理　{{ time(snapshot.activity.accepted_at) }}</span>
          <span>最近观察　{{ time(snapshot.activity.observed_at) }}</span>
          <span>可信完成　{{ time(snapshot.activity.completed_at) }}</span>
        </div>
        <h3>默认团队预算</h3>
        <p>最多并行 {{ snapshot.budget.parallel }} 项，每位专家可委派 {{ snapshot.budget.per_expert }} 次，每项可重试 {{ snapshot.budget.retries }} 次。每段排队上限 {{ snapshot.budget.queue_seconds }} 秒，累计触发预算停止 {{ snapshot.activity.budget_stops }} 次。</p>
      </div>
    </dialog>
  </Teleport>
</template>

<style scoped>
.agent-center { height: min(890px, 93dvh); }
.report { padding: 17px var(--pad) 22px; overflow: auto; font-size: 14px; font-variant-numeric: tabular-nums; }
.summary, .times { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 18px; }
.summary { max-width: none; background: #e8f6f0; color: #066351; padding: 16px; border-radius: 10px; }
.summary strong { margin-right: auto; font-size: 16px; }
.summary.issues { background: #fff3e4; }
.summary.issues, .report .warning { color: #904002; }
.report h3 { margin: 17px 0 10px; }
.report small, p, .times { color: var(--secondary); font-weight: 400; }
.report p { margin: 7px 0; line-height: 1.6; }
.scroll { overflow: auto; max-height: 230px; border: 1px solid #dce7e4; border-radius: 10px; }
table { border-collapse: collapse; width: 100%; font-size: 13px; white-space: nowrap; text-align: left; }
th, td { padding: 10px; border-bottom: 1px solid #e9efed; }
th { background: #f3f7f6; position: sticky; top: 0; }
tr:last-child td { border: 0; }
.figures { display: grid; grid-template-columns: repeat(auto-fit, minmax(130px, 1fr)); gap: 8px; }
.figures > div { background: #f4f7f6; color: var(--secondary); padding: 12px; border-radius: 9px; font-size: 13px; overflow-wrap: anywhere; }
.figures b { display: block; margin-top: 4px; font-size: 21px; color: #183d39; }
</style>
