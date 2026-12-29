<script setup>
import { computed, nextTick, onBeforeUnmount, ref, useId, watch } from 'vue'
import { CircleAlert, Download, FileText, RefreshCw, X } from 'lucide-vue-next'

const props = defineProps({
  request: { type: Function, required: true },
  job: { type: Object, required: true },
  label: { type: String, default: '作业结果' },
})
const titleId = useId()
const credentialErrorId = useId()
const credential = ref()
const credentialError = ref('')
const dialog = ref()
const item = ref(null)
const page = ref(null)
const cursors = ref([])
const body = ref()
const token = ref('')
const error = ref('')
const busy = ref(false)
const renew = ref(false)
const base = computed(() => 'jobs/' + props.job.job_id)
const states = {
  prepared: '准备提交', sending: '正在提交', unknown: '等待核实', accepted: '已受理',
  running: '运行中', succeeded: '已完成', failed: '失败', remote_cancelled: '远端已取消',
  timed_out: '已到期', stopped: '已停止跟踪',
}
let sequence = 0

function clearPage() {
  page.value = null
  cursors.value = []
}

function reset() {
  sequence++
  item.value = null
  clearPage()
  error.value = credentialError.value = token.value = ''
  busy.value = renew.value = false
}

watch([() => props.job.job_id, () => props.job.result_version], () => { dialog.value?.close(); reset() })
onBeforeUnmount(reset)

function run(action) {
  const serial = ++sequence
  const current = () => serial === sequence && dialog.value?.open
  busy.value = true
  error.value = credentialError.value = ''
  return action(current).catch(e => {
    if (!current()) return
    clearPage()
    if (e.code === 'job_reauthorization_required') renew.value = true
    error.value = e.message || '无法读取此作业，请重试。'
  }).finally(() => {
    if (current()) busy.value = false
  })
}

async function detail(current) {
  const job = await props.request(base.value)
  if (!current()) return
  const expected = props.job
  if (job.job_id !== expected.job_id || job.root_id !== expected.root_id ||
    job.operation_id !== expected.operation_id || job.version !== expected.result_version) {
    item.value = null
    throw new Error('作业或结果版本已变化，请刷新作业后再查看。')
  }
  item.value = job
  renew.value = job.authorization?.code === 'job_reauthorization_required'
  if (job.authorization) error.value = job.authorization.message
}

function refresh() {
  clearPage()
  return run(detail)
}

function open() {
  dialog.value.showModal()
  refresh()
}

async function fetchPage(cursor) {
  const suffix = cursor ? '?cursor=' + encodeURIComponent(cursor) : ''
  const result = await props.request(base.value + '/result' + suffix)
  if (result.version !== props.job.result_version) throw new Error('结果版本已变化，请刷新作业后再查看。')
  return result
}

function load(history = []) {
  return run(async current => {
    const result = await fetchPage(history.at(-1))
    if (!current()) return
    cursors.value = history
    page.value = result
    await nextTick()
    if (current()) body.value.scrollTop = 0
  })
}

function download() {
  return run(async current => {
    const chunks = []
    let cursor = null
    do {
      const result = await fetchPage(cursor)
      if (!current()) return
      chunks.push(result.text)
      cursor = result.next_cursor
    } while (cursor)
    const anchor = document.createElement('a')
    const url = URL.createObjectURL(new Blob(chunks, { type: 'text/plain;charset=utf-8' }))
    anchor.href = url
    anchor.download = '操作-' + item.value.operation_id + '-v' + page.value.version + '.txt'
    anchor.click()
    setTimeout(() => URL.revokeObjectURL(url), 1000)
  })
}

function apply() {
  clearPage()
  const secret = token.value
  token.value = ''
  return run(async current => {
    try {
      await props.request(base.value + '/reauthorize', { token: secret })
    } catch (e) {
      if (!current()) return
      if (e.code !== 'job_reauthorization_required' && e.code !== 'invalid_input') throw e
      renew.value = true
      credentialError.value = e.code === 'invalid_input'
        ? '凭据格式有误。请只粘贴凭据本身，去掉空格、换行和 Bearer 前缀。'
        : '无法核实凭据或作业归属。请确认凭据有效且属于原远端账号，然后重新输入。'
      await nextTick()
      if (current()) {
        credential.value.closest('details').open = true
        credential.value.focus()
        credential.value.scrollIntoView({ block: 'center' })
      }
      return
    }
    if (current()) await detail(current)
  })
}

function revoke() {
  clearPage()
  return run(async current => {
    await props.request(base.value + '/authorization', null, null, 'DELETE')
    if (!current()) return
    await detail(current)
  })
}
</script>

<template>
  <button type="button" @click="open"><FileText />{{ label }}</button>
  <Teleport to="body">
    <dialog ref="dialog" class="agent-center job-results" :aria-labelledby="titleId" @close="reset">
      <header class="agent-heading">
        <div class="agent-heading-title">
          <h2 :id="titleId">作业结果</h2>
          <small>操作 {{ job.operation_id }}<template v-if="page"> · 版本 {{ page.version }}</template></small>
        </div>
        <button type="button" aria-label="刷新作业状态" :disabled="busy" @click="refresh"><RefreshCw /></button>
        <button type="button" aria-label="关闭作业结果" @click="dialog.close()"><X /></button>
      </header>
      <div v-if="page" class="job-actions pages" role="group" aria-label="报告翻页">
        <button type="button" :disabled="busy || !cursors.length" @click="load(cursors.slice(0, -1))">上一页</button>
        <span aria-live="polite">第 {{ cursors.length + 1 }} 页{{ page.next_cursor ? '' : ' · 末页' }}</span>
        <button type="button" :disabled="busy || !page.next_cursor" @click="load([...cursors, page.next_cursor])">下一页</button>
        <button v-if="cursors.length > 1" type="button" :disabled="busy" @click="load()">回到第一页</button>
        <button class="solid" :disabled="busy" type="button" @click="download"><Download />下载原文</button>
      </div>
      <div ref="body" class="job-body">
        <p v-if="busy" role="status">正在核对原作业…</p>
        <p v-if="error" role="alert">{{ error }}</p>
        <template v-if="item">
          <p v-if="!page">作业状态 · {{ states[item.state] }}</p>
          <button v-if="item.state === 'succeeded' && !renew && !page && !item.authorization"
            :disabled="busy" type="button" @click="load()">读取结果</button>
          <pre v-if="page">{{ page.text }}</pre>
          <details v-if="item.state === 'succeeded' || item.state === 'accepted' || item.state === 'running'" :open="renew">
            <summary>只读授权</summary>
            <p v-if="item.shared">请空间管理员处理，核实时使用原操作号和作业标识 {{ item.job_id }}。</p>
            <form @submit.prevent="apply">
              <label>原远端账号的新凭据
                <input ref="credential" v-model="token" type="password" autocomplete="off" maxlength="4096" required
                  :aria-invalid="credentialError ? 'true' : undefined"
                  :aria-describedby="credentialError ? credentialErrorId : undefined">
              </label>
              <div v-if="credentialError" :id="credentialErrorId" class="error credential-error" role="alert">
                <CircleAlert aria-hidden="true" />
                <div><strong>只读授权失败</strong>{{ credentialError }}</div>
              </div>
              <div class="job-actions">
                <button class="solid" :disabled="busy || !token" type="submit">核实并授权</button>
                <button :disabled="busy" type="button" @click="revoke">撤销临时授权</button>
              </div>
            </form>
          </details>
        </template>
      </div>
    </dialog>
  </Teleport>
</template>

<style scoped>
.job-results { width: min(720px, 95vw); max-height: min(720px, 93dvh); }
.agent-heading-title small { color: var(--secondary); }
.pages { align-items: center; padding: 10px var(--pad); border-bottom: 1px solid var(--border); font-size: 14px; }
.pages .solid { margin-left: auto; }
.job-body { padding: 12px var(--pad) 24px; overflow: auto; overflow-wrap: anywhere; }
.job-body p { margin: 0 0 12px; color: var(--secondary); }
.job-body pre { white-space: pre-wrap; overflow-wrap: anywhere; padding: 12px; background: var(--surface); margin: 0; line-height: 1.65; }
.job-body summary { cursor: pointer; padding: 10px 0; }
.job-body form { display: grid; margin-top: 0; gap: 10px; }
.job-body form label { margin-top: 4px; }
.job-body .credential-error { margin: 0; align-items: flex-start; flex-wrap: nowrap; }
.credential-error strong { display: block; }
.job-body input[aria-invalid] { border-color: #b63e1a; }
.job-body input[aria-invalid]:focus-visible { outline-color: #b63e1a; }
.job-actions { display: flex; flex-wrap: wrap; gap: 8px; }
</style>
