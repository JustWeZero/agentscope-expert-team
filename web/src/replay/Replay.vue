<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { ArrowLeft, Pause, Play, SkipBack, SkipForward } from 'lucide-vue-next'

const props = defineProps({ root: { type: String, required: true }, request: { type: Function, required: true } })
const emit = defineEmits(['expired'])
const events = ref([])
const upper = ref(null)
const frame = ref(null)
const index = ref(0)
const loading = ref(true)
const seeking = ref(false)
const problem = ref('')
const incomplete = ref(false)
const playing = ref(false)
const speed = ref(1)
const skip = ref(true)
const candidates = ref(false)
const detail = ref(null)
const count = computed(() => events.value.length)
const current = computed(() => events.value[index.value - 1])
const path = `tasks/${props.root}/replay`
const date = new Intl.DateTimeFormat('zh-CN', { dateStyle: 'medium', timeStyle: 'medium' })
const labels = {
  'task.submitted': '已提交', 'task.transmitted': '已派发', 'task.claimed': '已领取', 'task.started': '开始执行',
  'task.waiting': '等待中', 'task.done': '任务完成', 'task.failed': '任务失败', 'task.cancelled': '任务已停止',
  'question.waiting': '等待补答', 'question.resumed': '已补答', 'tool.started': '开始调用工具',
  'tool.delta': '工具进度', 'tool.finished': '工具已返回', 'step.completed': '步骤已保存',
  'context.compacting': '压缩上下文', 'context.compacted': '上下文已压缩', 'input.queued': '输入已排队',
  'input.applied': '输入已使用', 'input.discarded': '输入已失效', 'message.sent': '消息已发送',
  'expert.delta': '生成进度', 'expert.intermediate': '阶段输出', 'expert.reasoning': '推理进度',
}
const states = { ready: '排队中', running: '执行中', waiting: '等待中', done: '完成', failed: '失败', cancelled: '已停止', unknown: '缺少状态记录' }
const back = `./?task=${encodeURIComponent(props.root)}&view=task`
let alive = true
let loadToken = 0
let frameToken = 0
let clockTimer
let lastStep = null
let seekTimer
let accessTimer

function stop() {
  playing.value = false
  clearTimeout(clockTimer)
}

function invalidate(error) {
  ++loadToken
  ++frameToken
  stop()
  clearTimeout(seekTimer)
  events.value = []
  frame.value = null
  detail.value = null
  upper.value = null
  seeking.value = loading.value = false
  problem.value = error?.message || '暂时无法读取回放。'
  if (error?.code === 'unauthenticated') emit('expired')
}

async function seek(value, verify = false) {
  if (upper.value === null || problem.value) return
  const selected = Math.max(0, Math.min(value, count.value))
  index.value = selected
  const event = events.value[selected - 1]
  const token = ++frameToken
  if (!verify) {
    frame.value = null
    detail.value = null
    seeking.value = true
  }
  try {
    const next = await props.request(`${path}/frame?upper=${upper.value}&at=${event?.id || '0'}`)
    if (alive && token === frameToken) {
      frame.value = next
      if (detail.value && !next.results.some(result => result.ref === detail.value.id)) detail.value = null
    }
  } catch (error) {
    if (alive && token === frameToken) invalidate(error)
  } finally {
    if (alive && token === frameToken) seeking.value = false
  }
}

async function load() {
  const token = ++loadToken
  let after = '0'
  try {
    let page
    do {
      const bound = upper.value === null ? '' : `&upper=${upper.value}`
      page = await props.request(`${path}?limit=100&after=${after}${bound}`)
      if (!alive || token !== loadToken) return
      upper.value = page.upper
      incomplete.value ||= page.incomplete
      events.value.push(...page.events)
      if (after === '0') {
        loading.value = false
        await seek(0)
      }
      after = page.cursor
    } while (page.has_more && alive && token === loadToken)
  } catch (error) {
    if (alive && token === loadToken) invalidate(error)
  }
}

function schedule() {
  clearTimeout(clockTimer)
  if (!playing.value) return
  if (index.value >= count.value) return stop()
  const next = events.value[index.value]
  const gap = current.value ? Date.parse(next.at) - Date.parse(current.value.at) : 0
  const duration = skip.value && gap > 3000 ? 350 : Math.max(100, Math.min(gap / speed.value, 2147483000))
  const elapsed = lastStep === null ? 0 : performance.now() - lastStep
  clockTimer = setTimeout(async () => {
    lastStep = performance.now()
    await seek(index.value + 1)
    schedule()
  }, Math.max(20, duration - elapsed))
}

function toggle() {
  if (playing.value) return stop()
  if (index.value >= count.value) index.value = 0
  lastStep = null
  playing.value = true
  schedule()
}

function step(value) {
  stop()
  clearTimeout(seekTimer)
  seek(value)
}

function drag(event) {
  stop()
  index.value = Number(event.target.value)
  frame.value = null
  detail.value = null
  seeking.value = true
  ++frameToken
  clearTimeout(seekTimer)
  seekTimer = setTimeout(() => seek(index.value), 100)
}

async function readResult(item) {
  const token = frameToken
  try {
    const result = await props.request(`tasks/${props.root}/results/${item.ref}/${item.version}/content`, undefined, undefined, 'GET', { as: 'text' })
    if (alive && token === frameToken) detail.value = { id: item.ref, text: result.text }
  } catch (error) {
    if (alive && token === frameToken) {
      if (error?.code === 'unauthenticated' || error?.code === 'forbidden') invalidate(error)
      else detail.value = { id: item.ref, text: error?.message || '成果已不可读。' }
    }
  }
}

function recheck() {
  if (!document.hidden && !seeking.value && !playing.value) seek(index.value, true)
}

onMounted(() => {
  load()
  accessTimer = setInterval(recheck, 2500)
  window.addEventListener('focus', recheck)
})
onBeforeUnmount(() => {
  alive = false
  stop()
  clearTimeout(seekTimer)
  clearInterval(accessTimer)
  window.removeEventListener('focus', recheck)
})
</script>

<template>
  <section class="replay" aria-labelledby="replay-title" data-testid="replay" :data-upper="upper">
    <header class="replay-header">
      <a :href="back"><ArrowLeft aria-hidden="true" />返回对话</a>
      <h2 id="replay-title">任务历史回放</h2>
    </header>
    <p v-if="problem" role="alert" class="replay-problem">{{ problem }}</p>
    <p v-else-if="loading" role="status">正在读取已记录的事件…</p>
    <div v-else class="replay-body">
      <div class="replay-controls" aria-label="回放控制">
        <button type="button" aria-label="上一步" :disabled="!index" @click="step(index - 1)"><SkipBack /></button>
        <button type="button" :disabled="!count" :aria-label="playing ? '暂停' : '播放'" @click="toggle"><Pause v-if="playing" /><Play v-else /></button>
        <button type="button" aria-label="下一步" :disabled="index >= count" @click="step(index + 1)"><SkipForward /></button>
        <label>速度 <select v-model.number="speed" aria-label="回放速度" @change="schedule">
          <option :value="0.5">0.5×</option><option :value="1">1×</option><option :value="2">2×</option><option :value="4">4×</option>
        </select></label>
        <div class="replay-options">
          <label><input v-model="skip" type="checkbox" @change="schedule" />跳过长等待</label>
          <label><input v-model="candidates" type="checkbox" />显示候选</label>
        </div>
      </div>
      <div class="replay-progress">
        <label for="replay-position">时间线</label>
        <input id="replay-position" type="range" min="0" :max="count" :value="index" :disabled="!count" @input="drag" />
        <output for="replay-position" :style="{ minWidth: (String(count).length * 2 + 3) + 'ch' }">{{ index }} / {{ count }}</output>
      </div>
      <div class="replay-frame" :aria-busy="seeking" data-testid="replay-frame" :data-at="frame?.at">
        <p v-if="incomplete || !count" role="status" class="replay-problem">部分历史未记录或当前已不可读。</p>
        <p v-if="current" class="replay-position" data-testid="replay-event">
          {{ labels[current.kind] || current.kind }}<span v-if="current.tool"> · {{ current.tool }}</span> · {{ date.format(new Date(current.at)) }}
        </p>
        <p v-else>第一条事件之前</p>
        <p v-if="seeking" role="status">{{ index ? '正在读取第 ' + index + ' 条事件…' : '正在读取起始画面…' }}</p>
        <template v-else-if="frame">
          <article v-for="item in frame.attempts" :key="`${item.task_id}:${item.attempt_no}`">
            <header><strong>{{ item.name }}</strong><span>修订 {{ item.revision_no }} · 尝试 {{ item.attempt_no }} · {{ states[item.state] }}</span></header>
            <p v-if="item.message">{{ item.message }}</p>
            <p v-for="relation in frame.edges.filter(edge => edge.target === item.task_id)" :key="`${relation.source}:${relation.kind}`">
              {{ relation.kind === 'delegate' ? '委派来源' : '任务依赖' }} #{{ relation.source }}
            </p>
            <ul v-if="candidates" aria-label="候选专家">
              <li v-for="candidate in frame.candidates.filter(c => c.task_id === item.task_id)" :key="`${candidate.resource_id}:${candidate.version}`">
                {{ candidate.name }} · 第 {{ candidate.version }} 版
              </li>
            </ul>
          </article>
          <section v-if="frame.results.length" aria-label="该时点的成果" class="replay-products">
            <h3>成果</h3>
            <article v-for="result in frame.results" :key="result.ref">
              <p v-if="result.excerpt">{{ result.excerpt }}<template v-if="result.truncated">…</template></p>
              <button type="button" @click="readResult(result)">读取成果 #{{ result.ref }}</button>
              <pre v-if="detail?.id === result.ref">{{ detail.text }}</pre>
            </article>
          </section>
          <section v-if="frame.files.length" aria-label="该时点的文件" class="replay-products">
            <h3>文件</h3>
            <ul>
              <li v-for="file in frame.files" :key="file.file_id">
                <a :href="`./api/v1/files/${root}/${file.file_id}/${file.version}/download`">{{ file.name }} · 第 {{ file.version }} 版</a>
              </li>
            </ul>
          </section>
        </template>
      </div>
    </div>
  </section>
</template>

<style scoped>
.replay-header { grid-area: 1 / 2; display: flex; align-items: center; justify-content: end; flex-wrap: wrap; gap: 1rem; padding-block: .75rem; }
.replay-header a { display: inline-flex; align-items: center; gap: .35rem; min-height: 2.5rem; padding-inline: .75rem; color: var(--accent); background: #eaf5f2; border-radius: 10px; text-decoration: none; white-space: nowrap; }
.replay-header a:hover, .replay-controls button:enabled:hover { background: #dcefe8; }
.replay-header a:focus-visible, .replay input:focus-visible { outline: 3px solid var(--accent); outline-offset: 3px; }
.replay-header h2 { margin: 0; font-size: 1.25rem; }
.replay-header svg, .replay-controls svg { width: 1.1rem; height: 1.1rem; }
.replay > :not(.replay-header) { grid-area: 2 / 1 / -1 / -1; border-top: 1px solid var(--border); padding-block: 1rem; overflow: auto; }
.replay-body { display: grid; grid-template-rows: auto auto minmax(5rem, 1fr); gap: .75rem; }
.replay label { margin: 0; }
.replay input { height: auto; padding: 0; margin: 0; accent-color: var(--accent); }
.replay-controls, .replay-options { display: flex; flex-wrap: wrap; align-items: center; gap: .65rem; }
.replay-controls label { display: inline-flex; align-items: center; gap: .3rem; min-height: 2rem; }
.replay-controls select { padding: .3rem; color: inherit; border-radius: .4rem; border: 1px solid var(--border); }
.replay-controls button { min-width: 2.5rem; min-height: 2.5rem; color: var(--accent); background: #eaf5f2; }
.replay-progress { display: grid; grid-template-columns: auto minmax(4rem, 1fr) auto; gap: .75rem; align-items: center; }
.replay-progress input { height: 2rem; width: 100%; }
.replay-progress output { font-variant-numeric: tabular-nums; text-align: right; }
.replay-frame { display: grid; gap: .75rem; align-content: start; overflow: auto; overflow-wrap: anywhere; }
.replay-frame article { padding: .8rem 1rem; border: 1px solid var(--line, #cbd5d1); border-radius: .6rem; overflow-wrap: anywhere; }
.replay-frame article header { display: flex; flex-wrap: wrap; gap: .65rem; }
.replay-frame article p, pre { white-space: pre-wrap; }
.replay-frame .replay-products { display: grid; gap: .5rem; height: auto; }
.replay-products h3 { margin: 0; }
@media (max-width: 40rem) {
  .replay-header { grid-column: 1 / -1; justify-content: space-between; }
}
</style>
