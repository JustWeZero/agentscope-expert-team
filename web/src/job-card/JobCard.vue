<script setup>
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import JobResults from '../job-results/JobResults.vue'

const props = defineProps({
  request: { type: Function, required: true },
  root: { type: String, required: true },
  snapshot: { type: Object, required: true },
  pending: Boolean,
  final: Boolean,
  disabled: Boolean,
})
const emit = defineEmits(['changed', 'expired'])

const jobs = ref([])
defineExpose({ jobs })
const confirmation = ref()
const choice = ref(null)
const selected = computed(() => jobs.value.find(job => job.job_id === choice.value?.id))
const remote = computed(() => choice.value?.action === 'cancel')
const allowed = computed(() => remote.value ? selected.value?.can_cancel : selected.value?.can_stop)
const receipts = ref([])
const busy = ref('')
const loading = ref(false)
const error = ref('')
const checkedAt = ref('')
let generation = 0
let refreshPending = false

const labels = {
  prepared: '尚未发出', sending: '是否发出待核实', unknown: '待核实',
  accepted: '已受理', running: '运行中', succeeded: '已就绪', failed: '远端失败',
  stopped: '已停止本地跟踪', timed_out: '已到期', remote_cancelled: '远端已取消',
}
const cancellation = {
  sending: '取消请求待核实', unconfirmed: '取消结果待核实',
  requested: '远端已受理取消请求', confirmed: '收到远端取消确认',
}
const tracking = computed(() => jobs.value.filter(job => job.can_stop).length)
const ready = computed(() => jobs.value.filter(job => job.state === 'succeeded').length)
const pastDeadline = computed(() => jobs.value.filter(job => job.state === 'timed_out').length)

watch(tracking, (pending, _, cleanup) => {
  if (!pending) return
  const timer = setInterval(() => {
    if (!document.hidden && !loading.value && !busy.value) refresh()
  }, 4000)
  cleanup(() => clearInterval(timer))
})

function report(e) {
  if (['unauthenticated', 'forbidden', 'recovery'].includes(e.code)) emit('expired')
  else error.value = e.message || '暂时无法核对外部作业。'
}

async function load(current) {
  const query = '?root_id=' + encodeURIComponent(props.root)
  const [list, saved] = await Promise.all([
    props.request('jobs' + query),
    props.request('jobs/receipts' + query),
  ])
  if (current === generation) {
    jobs.value = list.jobs
    receipts.value = saved.receipts
    checkedAt.value = new Date().toLocaleTimeString()
  }
}

async function refresh() {
  if (busy.value) return
  if (loading.value) {
    refreshPending = true
    return
  }
  const current = ++generation
  loading.value = true
  refreshPending = false
  error.value = ''
  try {
    await load(current)
  } catch (e) {
    if (current === generation) {
      jobs.value = []
      receipts.value = []
      report(e)
    }
  } finally {
    if (current === generation) {
      loading.value = false
      if (refreshPending) refresh()
    }
  }
}

async function act(id, path, body = {}) {
  if (busy.value || props.disabled) return
  const current = ++generation
  busy.value = id
  loading.value = false
  error.value = ''
  try {
    await props.request(path, body)
    if (current !== generation) return
    await load(current)
    if (current === generation) emit('changed')
  } catch (e) {
    if (current === generation) report(e)
  } finally {
    if (current === generation) busy.value = ''
  }
}

function confirmAction(job, action) {
  choice.value = { id: job.job_id, action }
  confirmation.value.showModal()
}

function submitAction() {
  if (props.disabled || busy.value || !allowed.value || !confirmation.value.open) return
  const { id, action } = choice.value
  confirmation.value.close()
  act(id, 'jobs/' + id + '/' + action)
}

function adopt(receipt) {
  const { saved_at, ...body } = receipt
  act(receipt.receipt_id, 'jobs/adopt', body)
}

function format(time) {
  return new Date(time).toLocaleString()
}

// The parent replaces the snapshot on reload and updates streamed text in place.
watch([
  () => props.snapshot,
  () => props.snapshot.activity?.findLast(item => item.kind === 'tool.finished')?.event_id,
], refresh, { immediate: true })
onBeforeUnmount(() => { generation++ })
</script>

<template>
  <div role="region" v-if="jobs.length || receipts.length || error" class="job-card" aria-label="外部作业">
    <header>
      <h3>{{ final ? '作业核对清单' : '外部作业' }}</h3>
      <small v-if="checkedAt">{{ tracking ? '自动更新中 · ' : '' }}上次刷新 {{ checkedAt }}</small>
      <button type="button" :disabled="!!busy || loading" @click="refresh">{{ loading ? '刷新中…' : '刷新作业' }}</button>
    </header>
    <p v-if="jobs.length">跟踪中 {{ tracking }} 项 · 已就绪 {{ ready }} 项</p>
    <p v-if="pending && pastDeadline">已到期 {{ pastDeadline }} 项，其他作业仍可继续。</p>
    <p v-if="error" role="alert">{{ error }}</p>
    <ul>
      <li v-for="job in jobs" :key="job.job_id" :id="'job-' + job.job_id" tabindex="-1">
        <div class="job-summary">
          <strong>操作 {{ job.operation_id }}</strong>
          <span :class="{ ready: job.state === 'succeeded', missing: job.state === 'timed_out' }">{{ labels[job.state] }}</span>
          <JobResults :request="request" :job="job" :label="job.state === 'succeeded' ? '查看报告' : '查看状态'" />
          <button v-if="['unknown', 'sending', 'stopped', 'timed_out'].includes(job.state) && !job.late_state"
            type="button" :disabled="disabled || !!busy"
            @click="act(job.job_id, 'jobs/' + job.job_id + '/repair')">核实原操作</button>
        </div>
        <p v-if="job.cancel_state && job.can_stop" role="status">{{ cancellation[job.cancel_state] }}<template v-if="job.cancel_state === 'requested'">，等待远端确认，作业仍可能完成。</template></p>
        <p v-if="job.late_state">独立核实结果 · {{ labels[job.late_state] }}</p>
        <div v-if="job.can_cancel || job.can_stop" class="job-actions">
          <button v-if="job.can_cancel" type="button" aria-label="请求远端取消"
            :disabled="disabled || !!busy" @click="confirmAction(job, 'cancel')">
            <strong>请求远端取消</strong><span>请远端停止执行，继续跟踪至确认。</span>
          </button>
          <button v-if="job.can_stop" type="button" class="local" aria-label="仅停止本地跟踪"
            :disabled="disabled || !!busy" @click="confirmAction(job, 'stop')">
            <strong>仅停止本地跟踪</strong><span>停止自动查询，远端可能继续执行。</span>
          </button>
        </div>
        <details>
          <summary>作业详情 · 任务 #{{ job.task_id }}<template v-if="job.state === 'succeeded'"> · 版本 {{ job.result_version }}</template></summary>
          <dl>
          <dt>作业标识</dt><dd>{{ job.job_id }}</dd>
          <template v-if="job.accepted_at"><dt>受理</dt><dd>{{ format(job.accepted_at) }}</dd></template>
          <template v-if="job.observed_at"><dt>观察</dt><dd>{{ format(job.observed_at) }}</dd></template>
          <template v-if="job.completed_at"><dt>可信完成</dt><dd>{{ format(job.completed_at) }}</dd></template>
          <template v-if="job.cancel_at"><dt>取消回执</dt><dd>{{ format(job.cancel_at) }}</dd></template>
          <template v-if="job.late_at"><dt>独立核实</dt><dd>{{ format(job.late_at) }}</dd></template>
          </dl>
        </details>
      </li>
      <li v-for="receipt in receipts" :key="receipt.receipt_id">
        <div class="job-summary">
          <strong>工具回执已保存</strong>
          <span>任务 #{{ receipt.task_id }} · {{ receipt.ref.tool }}</span>
        </div>
        <button type="button" :disabled="disabled || !!busy" @click="adopt(receipt)">接管作业</button>
      </li>
    </ul>
    <Teleport to="body">
      <dialog ref="confirmation" aria-labelledby="job-confirm-title" @close="choice = null">
        <h3 id="job-confirm-title">{{ remote ? '请求远端取消' : '仅停止本地跟踪' }} · 操作 {{ selected?.operation_id }}</h3>
        <p v-if="!allowed" role="alert">作业状态已变化，请返回后刷新。</p>
        <template v-else>
          <p>只影响任务 #{{ selected.task_id }} 的操作 {{ selected.operation_id }}，其他作业不受影响。</p>
          <p v-if="remote">将向远端发送一次取消请求。收到确认前仍会跟踪进度，作业也可能正常完成。</p>
          <p v-else>此操作会停止自动查询，无法从此卡片恢复跟踪或再请求取消。远端可能继续执行并计费。</p>
        </template>
        <footer>
          <button type="button" autofocus @click="confirmation.close()">返回</button>
          <button type="button" :disabled="!allowed || disabled || !!busy" :class="{ warn: !remote }"
            @click="submitAction">{{ remote ? '发送取消请求' : '确认停止跟踪' }}</button>
        </footer>
      </dialog>
    </Teleport>
  </div>
</template>

<style scoped>
.job-card { margin: 12px 0 0 42px; padding: 14px 16px; border: 1px solid var(--border); border-radius: 14px; }
header, .job-summary, .job-actions { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; }
header { justify-content: space-between; }
header small { margin-left: auto; color: var(--secondary); }
h3 { font-size: 15px; margin: 0; }
button { color: var(--accent); font-size: 14px; }
p { margin: 6px 0; }
.job-summary span, p, dl { color: var(--secondary); font-size: 13px; }
.job-summary .ready { color: var(--accent); }
.job-summary .missing, .job-actions .local { color: #974310; }
.job-summary :deep(button:first-of-type) { margin-left: auto; }
.job-actions { margin: 8px 0; }
.job-actions button { display: grid; justify-content: start; gap: 4px; text-align: left; flex: 1 1 220px; padding: 12px; border-radius: 10px; background: #eff8f5; }
.job-actions button:hover:enabled { box-shadow: inset 0 0 0 1px currentColor; }
.job-actions .local { background: #fcf6ef; }
.job-actions span { color: var(--secondary); font-size: 13px; }
summary { cursor: pointer; color: var(--secondary); font-size: 13px; }
li:target, li:focus { border-radius: 8px; outline: 2px solid var(--accent); outline-offset: 3px; }
dialog { width: min(430px, 94vw); padding: 24px; border-radius: 16px; border: 0; color: inherit; }
dialog::backdrop { background: #0b282d61; }
dialog h3 { font-size: 18px; }
dialog p { font-size: 15px; line-height: 1.65; margin: 12px 0; }
footer { display: flex; justify-content: flex-end; gap: 10px; margin-top: 20px; }
footer button { padding: 10px 15px; }
footer button:last-child { color: white; background: var(--accent); }
footer button.warn { background: #994010; }
ul { list-style-type: none; margin: 8px 0 0; padding: 0; }
li { border-top: 1px solid var(--border); padding: 8px 0; }
dl { display: grid; grid-template-columns: auto 1fr; gap: 2px 8px; margin: 6px 0; }
dd { margin: 0; }
@media (max-width: 800px) { .job-card { margin-left: 0; } }
</style>
