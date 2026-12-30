<script setup>
import { computed, ref, watch } from 'vue'
import { ArrowLeft, ChartColumn, ChevronRight, RefreshCw, Search, X } from 'lucide-vue-next'
import WorkspaceName from '../login/WorkspaceName.vue'
import Counts from './Counts.vue'

const props = defineProps({ space: Object, request: Function, root: String, disabled: Boolean, admin: Boolean })
const emit = defineEmits(['expired', 'open'])
const dialog = ref()
const data = ref()
const busy = ref(false)
const error = ref('')
const current = ref(false)
const account = ref('formal')
const shared = ref(false)
const model = ref()
const provider = ref('')
const offset = ref(0)
const total = computed(() => data.value?.total)
const hasAdmin = computed(() => props.admin && props.space?.kind !== 'personal')
const source = { estimated: '估算', reported: '实报', unknown: '供应商未返回用量' }
const recorded = computed(() => total.value.reported + total.value.estimated)
const purpose = { initial: '首次推理', continuation: '工具后推理', summary: '摘要' }
const groups = { initial: '首次推理', tool_continuation: '工具后推理', summary: '摘要', guide_continuation: '引导续答', retries: '其中重试' }
const breakdown = item => Object.entries(groups).filter(([key]) => item[key]).map(([key, label]) => label + ' ' + item[key]).join(' · ')
const status = { ready: '排队中', running: '进行中', waiting: '等待中', done: '已完成',
  cancelled: '已取消', failed: '失败', retried: '已重试' }
const time = ms => ms == null ? '未知' : ms < 1000 ? ms + ' 毫秒' : (ms / 1000).toFixed(2) + ' 秒'
let generation = 0

function close() {
  generation++
  dialog.value.close()
  data.value = model.value = null
  error.value = provider.value = ''
  busy.value = false
}

function openTask(root) {
  close()
  emit('open', root)
}

async function load(start = 0) {
  const id = ++generation
  data.value = null
  offset.value = start
  error.value = ''
  busy.value = true
  const params = new URLSearchParams({ account: account.value, offset: String(start) })
  let path = 'usage'
  if (model.value) {
    path += '/shared/requests'
    params.set('asset_id', model.value.asset_id)
    params.set('version', model.value.version)
    if (provider.value.trim()) params.set('provider', provider.value.trim())
  } else if (shared.value) path += '/shared'
  else if (current.value && props.root) params.set('root_id', props.root)
  try {
    const result = await props.request(path + '?' + params)
    if (generation === id) data.value = result
  } catch (e) {
    if (generation !== id) return
    if (['unauthenticated', 'forbidden', 'session_required'].includes(e.code)) {
      close()
      emit('expired')
    } else error.value = e.code ? e.message : '无法读取用量，请稍后刷新。'
  } finally {
    if (generation === id) busy.value = false
  }
}

function select(domain, admin, only = false) {
  account.value = domain
  shared.value = admin
  current.value = only
  model.value = null
  provider.value = ''
  load()
}

function open() {
  dialog.value.showModal()
  select('formal', false, !!props.root)
}

function inspect(item) {
  model.value = item
  load()
}

watch(hasAdmin, () => {
  if (dialog.value?.open) close()
})
watch(() => props.root, () => {
  if (dialog.value?.open && current.value) select('formal', false, !!props.root)
})
</script>

<template>
  <button class="space" :disabled="disabled" @click="open"><ChartColumn />用量</button>
  <Teleport to="body">
    <dialog ref="dialog" class="agent-center usage-panel" aria-labelledby="usage-title" @cancel.prevent="close">
      <header class="agent-heading">
        <button v-if="model" aria-label="返回模型汇总" @click="select(account, true)"><ArrowLeft /></button>
        <div class="agent-heading-title">
          <h2 id="usage-title">{{ model ? '请求对账' : '模型用量' }}</h2>
          <div class="agent-scope"><WorkspaceName :space="space" /></div>
        </div>
        <button aria-label="刷新用量" :disabled="busy" @click="load(offset)"><RefreshCw :class="{ spinner: busy }" /></button>
        <button aria-label="关闭用量" @click="close"><X /></button>
      </header>

      <div class="agent-body" :aria-busy="busy">
        <template v-if="model">
          <h3>{{ model.name }} · 第 {{ model.version }} 版 · {{ account === 'formal' ? '正式任务' : '试跑' }}</h3>
          <form class="filter" @submit.prevent="load()">
            <input v-model="provider" type="search" aria-label="供应商请求号" maxlength="160" placeholder="输入完整供应商请求号" />
            <button type="submit" :disabled="busy"><Search />查找</button>
          </form>
        </template>
        <div v-else class="filters">
          <div v-if="hasAdmin" class="segments">
            <button :aria-pressed="!shared" @click="select(account, false)">我的用量</button>
            <button :aria-pressed="shared" @click="select(account, true)">空间模型</button>
          </div>
          <div class="segments">
            <button v-if="root && !shared" :aria-pressed="current" @click="select('formal', false, true)">当前任务</button>
            <button :aria-pressed="!current && account === 'formal'" @click="select('formal', shared)">正式任务</button>
            <button :aria-pressed="account === 'trial'" @click="select('trial', shared)">试跑</button>
          </div>
        </div>
        <p v-if="busy" role="status" class="agent-empty">正在读取用量…</p>
        <p v-else-if="error" class="error" role="alert">{{ error }}</p>
        <template v-else-if="data">
          <section v-if="total && (data.items.length || offset)" class="summary">
            <h3>{{ total.calls }} 次模型调用</h3>
            <p v-if="total.elapsed_ms != null">已结束请求共用时 {{ time(total.elapsed_ms) }}，并行时段只计一次。</p>
            <template v-if="recorded">
              <p class="subtotal">已记录 {{ recorded }} 次，已知小计 {{ total.subtotal.input_tokens + total.subtotal.output_tokens }} 词元</p>
              <Counts :row="total.subtotal" />
              <p>各项只累计已记录的数值。缓存已含在输入中，推理已含在输出中。</p>
            </template>
            <p v-else>暂无可计入小计的用量记录。</p>
            <p class="details">
              <span>实报 {{ total.reported }} 次<template v-if="total.reported"> · {{ total.reported_tokens }} 词元</template></span>
              <span>估算 {{ total.estimated }} 次<template v-if="total.estimated"> · {{ total.estimated_tokens }} 词元</template></span>
              <span>未报 {{ total.unknown - total.in_progress }} 次</span>
              <span v-if="total.in_progress">请求进行中 {{ total.in_progress }} 次</span>
            </p>
            <div class="breakdown">
              <template v-for="(label, key) in groups" :key="key">
                <span v-if="total[key]">{{ label }} {{ total[key] }} 次 · {{ total[key + '_tokens'] == null ? '用量未知' : total[key + '_tokens'] + ' 词元' }}</span>
              </template>
            </div>
            <p v-if="total.missing_attempts">
              {{ total.missing_attempts }} 次尝试无请求记录，未计入小计。
              <button v-if="total.latest_missing" :disabled="disabled" @click="openTask(total.latest_missing)">
                查看{{ total.missing_attempts > 1 ? '最近的' : '' }}任务 #{{ total.latest_missing }}
              </button>
            </p>
            <p v-if="total.unknown > total.in_progress">供应商未返回用量的请求计入调用次数，未计入词元小计。</p>
            <p v-if="total.pre_send">另有 {{ total.pre_send }} 次发送前失败，不计入调用。</p>
          </section>

          <h3 v-if="!model && data.items.length" class="section-title">{{ shared ? '按模型版本' : '按任务与尝试' }}</h3>
          <article v-for="item in data.items" :key="item.request_id || [item.asset_id || item.task_id, item.version, item.attempt_no].join('-')">
            <template v-if="model">
              <h4>成员 #{{ item.principal_id }} · {{ item.late_guide ? '引导续答' : purpose[item.purpose] }}{{ item.retry ? ' · 重试' : '' }} · {{ item.finished_at ? source[item.source] : '请求进行中' }}</h4>
              <p>{{ new Date(item.started_at).toLocaleString('zh-CN', { hour12: false }) }}</p>
              <p>供应商请求号 <code>{{ item.provider_request_id || '未知' }}</code></p>
              <p>网关请求号 <code>{{ item.request_id }}</code></p>
            </template>
            <template v-else>
              <div class="line">
                <h4 v-if="shared">{{ item.name }} · 第 {{ item.version }} 版</h4>
                <h4 v-else>
                  <button v-if="account === 'formal'" class="open-task" :disabled="disabled"
                    :aria-label="'打开任务 #' + item.root_id" @click="openTask(item.root_id)">任务 #{{ item.root_id }}</button>
                  <template v-else>任务 #{{ item.root_id }}</template>
                  · 目标第 {{ item.revision_no }} 版 · 第 {{ item.attempt_no }} 次尝试
                </h4>
                <button v-if="shared" @click="inspect(item)">请求对账<ChevronRight /></button>
                <span v-else>{{ status[item.state] }}</span>
              </div>
              <p v-if="!shared">执行 #{{ item.task_id }} · 智能体 #{{ item.resource_id }} 第 {{ item.version }} 版</p>
              <p v-if="item.calls">{{ item.calls }} 次调用 · {{ breakdown(item) }} · {{ time(item.elapsed_ms) }}</p>
              <p v-if="item.calls">
                实报 {{ item.reported }} 次 · 估算 {{ item.estimated }} 次
                <template v-if="item.unknown > item.in_progress"> · 供应商未返回用量 {{ item.unknown - item.in_progress }} 次</template>
                <template v-if="item.in_progress"> · 请求进行中 {{ item.in_progress }} 次</template>
              </p>
              <p v-if="item.missing_attempts">无请求记录，未计入小计。</p>
              <p v-if="item.pre_send">发送前失败 {{ item.pre_send }} 次，不计入调用。</p>
              <p v-if="item.reported + item.estimated && item.unknown">以下为已知小计。</p>
            </template>
            <Counts v-if="model ? item.source !== 'unknown' : item.reported + item.estimated" :row="item.subtotal || item" />
          </article>
          <p v-if="!data.items.length" class="agent-empty">
            {{ model ? '未找到匹配的请求。' : account === 'trial' ? '暂无试跑记录。' : '暂无正式任务记录。' }}
          </p>
          <div v-if="offset || data.has_more" class="pages">
            <button :disabled="offset === 0" @click="load(Math.max(offset - 25, 0))">上一页</button>
            <button :disabled="!data.has_more" @click="load(offset + data.items.length)">下一页</button>
          </div>
        </template>
      </div>
    </dialog>
  </Teleport>
</template>

<style scoped>
.usage-panel { font-variant-numeric: tabular-nums; width: min(760px, 94vw); }
.filters, .line, .pages, .details, .filter { display: flex; gap: 10px; align-items: center; justify-content: space-between; flex-wrap: wrap; }
.filter { margin: 16px 0; flex-wrap: nowrap; }
.filter button, .line button, .line span { color: var(--accent); white-space: nowrap; }
.summary { max-width: none; background: #eef7f4; padding: 20px; border-radius: 14px; margin: 18px 0 24px; }
.summary button, .open-task { color: var(--accent); text-decoration: underline; text-underline-offset: 3px; }
.line .open-task { display: inline; font: inherit; padding-inline: 0; }
.subtotal { color: inherit; font-weight: 600; margin-top: 12px; }
h4 { margin: 0; font-size: 15px; font-weight: 600; }
p { font-size: 14px; margin: 5px 0 0; line-height: 1.6; color: var(--secondary); }
.details { margin-top: 14px; justify-content: flex-start; column-gap: 20px; border-top: 1px solid #d8e6e1; padding-top: 12px; }
.counts { margin-top: 14px; }
.breakdown { display: flex; flex-wrap: wrap; gap: 6px 20px; font-size: 14px; margin-top: 6px; }
article { padding: 16px 0; border-bottom: 1px solid var(--border); overflow-wrap: anywhere; }
article:last-of-type { border-bottom: 0; }
code { color: #153d34; user-select: all; font-size: 13px; }
.pages { padding-top: 12px; }
@media (max-width: 570px) {
  .segments { width: 100%; }
  .segments button { padding-inline: 6px; }
  .summary { padding: 14px; }
  .details { row-gap: 4px; }
}
</style>
