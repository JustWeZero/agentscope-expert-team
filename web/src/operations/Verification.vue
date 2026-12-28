<script setup>
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { CircleAlert, Copy, RefreshCw, X } from 'lucide-vue-next'

const props = defineProps({ item: Object, root: String, request: Function, disabled: Boolean })
const emit = defineEmits(['expired', 'changed'])
const modal = ref()
const field = ref()
const detail = ref(props.item)
const trace = ref(null)
const busy = ref(false)
const checking = ref(false)
const reference = computed(() => trace.value ? detail.value.operation_id : detail.value.query_ref)
function source(value) {
  if (value === 'attachment') return '所选附件'
  if (value === 'delegation_step') return '主管委派的步骤输入'
  return value.startsWith('question:') ? '定向补答 #' + value.slice(9) : '原任务'
}
const confirming = ref('')
const result = ref(null)
const canRead = computed(() => trace.value?.actions.includes('read') && detail.value.observation === 'succeeded')
const canStop = computed(() => trace.value?.actions.includes('stop') && !stopped.value && detail.value.observation === 'accepted')
const error = ref('')
const feedback = ref('')
const labels = {
  prepared: '待发送', sending: '结果未知', accepted: '已受理，结果待核实', unknown: '结果未知',
  succeeded: '已成功', failed: '已失败', remote_cancelled: '远端已取消',
}
const unresolved = computed(() => ['sending', 'accepted', 'unknown'].includes(detail.value.observation))
const stopped = computed(() => detail.value.tracking === 'stopped')
const path = 'tasks/' + props.root + '/operations/' + props.item.operation_id
const time = value => new Date(value).toLocaleString('zh-CN', { hour12: false })
let disposed = false

watch(() => props.item, item => {
  if (!busy.value && !modal.value.open) detail.value = item
})
onBeforeUnmount(() => { disposed = true })

async function update(stop = false) {
  if (busy.value) return
  busy.value = true
  confirming.value = ''
  result.value = null
  error.value = feedback.value = ''
  try {
    const data = stop ? await props.request(path + '/stop', {}) : await props.request(path)
    if (disposed) return
    if (data.operation_id !== props.item.operation_id || data.root_id !== props.root) throw new Error()
    detail.value = data
    if (stop) {
      emit('changed')
      return
    }
    trace.value = await props.request(path + '/context')
    if (!disposed && trace.value && unresolved.value && !stopped.value && data.queryable) {
      checking.value = true
      const checked = await props.request(path + '/verify', { revision_no: trace.value.revision_no })
      if (disposed) return
      if (checked.operation_id !== props.item.operation_id || checked.root_id !== props.root) throw new Error()
      detail.value = checked
      if (checked.observation !== data.observation) trace.value = await props.request(path + '/context')
    }
  } catch (e) {
    if (disposed) return
    if (['unauthenticated', 'forbidden', 'recovery'].includes(e.code)) return emit('expired')
    if (e.code === 'not_found') {
      modal.value.close()
      emit('changed')
      return
    }
    if (trace.value) trace.value.actions = []
    if (['verification_blocked', 'unconfirmed', 'stale_revision', 'tracking_closed', 'not_queryable'].includes(e.code)) {
      error.value = e.message
      return
    }
    error.value = stop ? '停止状态未确认，请刷新核实进度。' : '暂时无法读取核实进度，请刷新重试。'
  } finally {
    checking.value = false
    busy.value = false
  }
}

async function download(file) {
  try {
    const blob = await props.request(path + '/artifacts/' + file.ordinal, null, null, 'GET', { as: 'blob' })
    const link = document.createElement('a')
    link.href = URL.createObjectURL(blob)
    link.download = file.name
    link.click()
    setTimeout(() => URL.revokeObjectURL(link.href), 1000)
  } catch { error.value = '产物不可用，请检查连接和版本授权。' }
}

async function act(action) {
  if (busy.value || !trace.value) return
  busy.value = true
  confirming.value = error.value = feedback.value = ''
  result.value = null
  try {
    const data = await props.request(path + '/' + action, { revision_no: trace.value.revision_no })
    if (disposed) return
    if (data.operation_id !== props.item.operation_id) throw new Error()
    if (action === 'read') result.value = data.result
    else {
      trace.value.actions = []
      trace.value.stop_marked = true
      feedback.value = '停止请求已发出，原操作仍需核实。'
    }
  } catch (e) {
    if (disposed) return
    trace.value.actions = []
    if (['unauthenticated', 'forbidden', 'recovery'].includes(e.code)) return emit('expired')
    if (e.code === 'not_found') {
      modal.value.close()
      emit('changed')
      return
    }
    error.value = e.code ? e.message : '未能确认本次请求，请刷新核实进度。'
  } finally {
    busy.value = false
  }
}

function open() {
  confirming.value = ''
  modal.value.showModal()
  update()
}

async function copy() {
  try {
    await navigator.clipboard.writeText(reference.value)
    feedback.value = '已复制核实标识。'
  } catch {
    field.value?.select()
    feedback.value = '请手动复制选中的核实标识。'
  }
}
</script>

<template>
  <div role="region" class="verification" :aria-label="'外部写入 #' + item.operation_id">
    <CircleAlert aria-hidden="true" />
    <div>
      <strong>外部写入 #{{ item.operation_id }} · {{ labels[detail.observation] }}</strong>
      <p v-if="unresolved">{{ stopped ? '已停止本地跟踪。' : '' }}请勿重复提交。</p>
    </div>
    <button type="button" :disabled="disabled" @click="open">核实详情</button>
    <Teleport to="body">
      <dialog ref="modal" aria-label="写入核实详情" @close="!unresolved && emit('changed')" @cancel="busy && $event.preventDefault()">
        <header>
          <h2>写入核实详情</h2>
          <button type="button" aria-label="关闭核实详情" :disabled="busy" @click="modal.close()"><X /></button>
        </header>
        <p class="identity">任务 #{{ root }}<template v-if="trace && trace.task_id !== root"> · 子任务 #{{ trace.task_id }}</template> · 操作 #{{ item.operation_id }}</p>
        <div class="notice" role="status">
          <strong>{{ labels[detail.observation] }}{{ stopped ? ' · 已停止本地跟踪' : '' }}</strong>
          <p v-if="detail.notice">{{ detail.notice }}</p>
        </div>
        <dl>
          <template v-if="trace">
            <dt>原服务</dt><dd>{{ trace.subject }} · {{ trace.tool }}</dd>
            <template v-if="trace.protocol === 'A2A'">
              <dt>远端任务</dt><dd>{{ trace.remote_task || '未取得标识，无法按任务核实' }}</dd>
              <dt>上下文</dt><dd>{{ trace.remote_context || '无' }}</dd>
              <template v-for="file in trace.artifacts" :key="file.ordinal">
                <dt>远端产物</dt><dd><button @click="download(file)">{{ file.name }} · 第 {{ file.version }} 版</button></dd>
              </template>
            </template>
            <dt>原版本</dt><dd>专家 v{{ trace.expert_version }} · 连接 v{{ trace.connection_version }} · 凭据 v{{ trace.credential_version }}</dd>
            <dt>字段来源</dt>
            <dd><div v-for="(value, key) in trace.sources" :key="key">{{ key }} · {{ source(value) }}</div></dd>
          </template>
          <dt>核实途径</dt><dd>{{ detail.channel === 'original' ? '按原操作号查询' : '服务未提供原号查询' }}</dd>
          <dt>责任方</dt><dd>{{ detail.responsible }}</dd>
          <template v-if="detail.marked_at">
            <dt>发送标记</dt><dd>{{ time(detail.marked_at) }}<small>标记时间不能证明请求已发出。</small></dd>
          </template>
          <template v-if="detail.observed_at">
            <dt>最近记录</dt><dd>{{ time(detail.observed_at) }}</dd>
          </template>
        </dl>
        <div v-if="detail.query_ref" class="reference">
          <label>核实标识<input ref="field" :value="reference" readonly @focus="$event.target.select()" /></label>
          <button type="button" aria-label="复制核实标识" @click="copy"><Copy />复制</button>
        </div>
        <p v-if="feedback" role="status">{{ feedback }}</p>
        <p v-else-if="trace?.stop_marked && unresolved">已登记远端停止请求，尚未确认远端已取消。</p>
        <section v-if="result" aria-label="原服务结果">
          <strong>原服务结果</strong>
          <pre>{{ JSON.stringify(result, null, 2) }}</pre>
        </section>
        <p v-if="checking" role="status">正在向原服务核实原任务。</p>
        <p v-else-if="trace && detail.queryable && unresolved">可将原操作号交给 {{ trace.subject }} 的经办人核对。请勿重复提交。</p>
        <p v-else>{{ detail.next_step }}</p>
        <p v-if="error" role="alert">{{ error }}</p>
        <template v-if="confirming === 'remote' && canStop">
          <p class="warning">将向 {{ trace.subject }} 发送一次停止请求，{{ trace.protocol === 'A2A' ? '仅附原远端任务标识' : '仅附原操作号 #' + item.operation_id }}。收到请求不代表远端已取消。</p>
          <footer>
            <button type="button" @click="confirming = ''">返回</button>
            <button type="button" class="danger" :disabled="busy || disabled" @click="act('remote-stop')">确认请求远端停止</button>
          </footer>
        </template>
        <template v-else-if="confirming === 'local' && unresolved && !stopped">
          <p class="warning">停止跟踪只结束本地等待，不会撤销远端操作，也不能确认写入结果。</p>
          <footer>
            <button type="button" @click="confirming = ''">返回</button>
            <button type="button" class="danger" :disabled="busy || disabled" @click="update(true)">确认停止跟踪</button>
          </footer>
        </template>
        <footer v-else>
          <button v-if="canRead" type="button" :disabled="busy || disabled" @click="act('read')">读取结果</button>
          <button v-if="canStop" type="button" class="danger" :disabled="busy || disabled"
            @click="confirming = 'remote'">请求远端停止</button>
          <button v-if="unresolved && !stopped" type="button" class="danger" :disabled="busy || disabled"
            @click="confirming = 'local'">停止跟踪</button>
          <button type="button" :disabled="busy || disabled" @click="update()"><RefreshCw />刷新核实进度</button>
        </footer>
      </dialog>
    </Teleport>
  </div>
</template>

<style scoped>
.verification, header, .reference, footer, button { display: flex; align-items: center; gap: 10px; }
.verification, .notice { padding: 14px 16px; border-radius: 12px; color: #724410; background: #fff7e5; }
.verification { margin: 12px 0 12px 42px; font-size: 14px; flex-wrap: wrap; }
.verification div { flex: 1; min-width: 140px; }
.verification p, .notice p { margin: 4px 0 0; }
dialog { width: min(92vw, 490px); max-height: 90dvh; padding: 22px; border: 1px solid var(--border); border-radius: 16px; font-size: 14px; line-height: 1.6; color: #183732; overflow-wrap: anywhere; }
dialog::backdrop { background: #0f2f3260; }
header { justify-content: space-between; }
h2 { margin: 0; font-size: 18px; }
.identity { margin-top: 0; }
dl { display: grid; grid-template-columns: auto 1fr; gap: 9px 16px; }
dt, small, .identity { color: #49645e; }
dd { margin: 0; }
small { display: block; font-size: 13px; }
.reference { align-items: end; margin: 16px 0 8px; }
label { display: grid; grid-template-columns: minmax(0, 1fr); gap: 5px; flex: 1; min-width: 0; margin: 0; }
input { display: block; width: 100%; min-width: 0; height: 40px; padding: 9px 8px; border: 1px solid var(--border); border-radius: 8px; font: 13px monospace; color: inherit; }
input:focus { outline: 2px solid var(--accent); }
button { color: var(--accent); padding: 8px 12px; border-radius: 8px; font-size: 14px; background: white; border: 1px solid #cce3da; gap: 6px; }
button:hover { background: #f2f7f5; }
header button { border: none; padding: 6px; }
button svg { width: 16px; height: 16px; }
.danger, .warning, [role=alert] { color: #a5342e; }
.danger { border-color: #edccc5; }
pre { white-space: pre-wrap; overflow-wrap: anywhere; padding: 12px; background: #eff6f4; border-radius: 8px; }
footer { margin-top: 20px; justify-content: flex-end; flex-wrap: wrap; }
@media (max-width: 720px) { .verification { margin-left: 0; } .reference { display: grid; grid-template-columns: minmax(0, 1fr); justify-items: start; } label { width: 100%; } }
</style>
