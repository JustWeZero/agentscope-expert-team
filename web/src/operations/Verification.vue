<script setup>
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { CircleAlert, Copy, RefreshCw, X } from 'lucide-vue-next'

const props = defineProps({ item: Object, root: String, request: Function, disabled: Boolean })
const emit = defineEmits(['expired', 'changed'])
const modal = ref()
const field = ref()
const detail = ref(props.item)
const busy = ref(false)
const confirming = ref(false)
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
  confirming.value = false
  error.value = feedback.value = ''
  try {
    const data = stop ? await props.request(path + '/stop', {}) : await props.request(path)
    if (disposed) return
    if (data.operation_id !== props.item.operation_id || data.root_id !== props.root) throw new Error()
    detail.value = data
    if (stop) emit('changed')
  } catch (e) {
    if (disposed) return
    if (['unauthenticated', 'forbidden', 'recovery'].includes(e.code)) return emit('expired')
    if (e.code === 'not_found') {
      modal.value.close()
      emit('changed')
      return
    }
    error.value = stop ? '停止状态未确认，请刷新核实进度。' : '暂时无法读取核实进度，请刷新重试。'
  } finally {
    busy.value = false
  }
}

function open() {
  confirming.value = false
  modal.value.showModal()
  update()
}

async function copy() {
  try {
    await navigator.clipboard.writeText(detail.value.query_ref)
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
        <p class="identity">任务 #{{ root }} · 操作 #{{ item.operation_id }}</p>
        <div class="notice" role="status">
          <strong>{{ labels[detail.observation] }}{{ stopped ? ' · 已停止本地跟踪' : '' }}</strong>
          <p v-if="detail.notice">{{ detail.notice }}</p>
        </div>
        <dl>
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
          <label>核实标识<input ref="field" :value="detail.query_ref" readonly @focus="$event.target.select()" /></label>
          <button type="button" aria-label="复制核实标识" @click="copy"><Copy />复制</button>
        </div>
        <p v-if="feedback" role="status">{{ feedback }}</p>
        <p>{{ detail.next_step }}</p>
        <p v-if="error" role="alert">{{ error }}</p>
        <template v-if="confirming && unresolved && !stopped">
          <p class="warning">停止跟踪只结束本地等待，不会撤销远端操作，也不能确认写入结果。</p>
          <footer>
            <button type="button" @click="confirming = false">返回</button>
            <button type="button" class="danger" :disabled="busy || disabled" @click="update(true)">确认停止跟踪</button>
          </footer>
        </template>
        <footer v-else>
          <button v-if="unresolved && !stopped" type="button" class="danger" :disabled="busy || disabled || !!error"
            @click="confirming = true">停止跟踪</button>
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
footer { margin-top: 20px; justify-content: flex-end; flex-wrap: wrap; }
@media (max-width: 720px) { .verification { margin-left: 0; } .reference { display: grid; grid-template-columns: minmax(0, 1fr); justify-items: start; } label { width: 100%; } }
</style>
