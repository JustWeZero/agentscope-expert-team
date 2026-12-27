<script setup>
import { computed, ref } from 'vue'
import { Check, Layers, LoaderCircle, Plus, X } from 'lucide-vue-next'

const props = defineProps({
  target: Object, conversation: String, request: Function, disabled: Boolean, current: String, running: Boolean,
})
const choice = defineModel()
const emit = defineEmits(['expired'])
const dialog = ref()
const items = ref([])
const error = ref('')
const loading = ref(false)
const automatic = computed(() => choice.value ? choice.value.mode === 'auto' : !props.running)
const label = computed(() => choice.value?.mode === 'new' ? '新建实例'
  : choice.value?.mode === 'reuse' ? '实例 #' + choice.value.id : props.running && !choice.value ? '并行提问' : '自动匹配')
const usable = item => item.compatible && item.status === 'idle'
let requestId = 0

async function open() {
  dialog.value.showModal()
  const id = ++requestId
  items.value = []
  error.value = ''
  if (!props.conversation) return
  loading.value = true
  try {
    const params = new URLSearchParams({ resource_id: props.target.resource_id, version: props.target.version })
    const result = await props.request('conversations/' + props.conversation + '/instances?' + params)
    if (requestId === id) items.value = result.items
  } catch (e) {
    if (requestId !== id) return
    if (['unauthenticated', 'forbidden'].includes(e.code)) return emit('expired')
    error.value = e.code ? e.message : '暂时无法获取实例，请关闭后重试。'
  } finally {
    if (requestId === id) loading.value = false
  }
}

function select(mode, id) {
  choice.value = id ? { mode, id } : { mode }
  dialog.value.close()
}
</script>

<template>
  <button type="button" class="instance-button" aria-label="选择实例" :disabled="disabled" :title="label" @click="open">
    <Layers /><span>{{ label }}</span>
  </button>
  <Teleport to="body">
    <dialog ref="dialog" class="chat-dialog" aria-labelledby="instance-title">
      <header>
        <h2 id="instance-title">选择实例</h2>
        <button type="button" aria-label="关闭实例选择" @click="dialog.close()"><X /></button>
      </header>
      <div class="instance-list">
        <h3>{{ target.name }} · 第 {{ target.version }} 版</h3>
        <p>仅在当前对话复用同一发布版的实例。可用实例按你的空间和账号筛选。</p>
        <p v-if="running">选择实例即可并行提问，原任务会继续运行。</p>
        <button type="button" :aria-pressed="automatic" @click="select('auto')">
          <Layers /><span>自动匹配<small>选择空闲的兼容实例，没有时新建实例。</small></span>
          <Check v-if="automatic" />
        </button>
        <button type="button" :aria-pressed="choice?.mode === 'new'" @click="select('new')">
          <Plus /><span>新建实例<small>本次使用独立实例处理。</small></span><Check v-if="choice?.mode === 'new'" />
        </button>
        <template v-if="conversation">
          <h3>按编号复用</h3>
          <p v-if="error" role="alert">{{ error }}</p>
          <p v-else-if="loading" role="status"><LoaderCircle class="spinner" />正在读取实例…</p>
          <p v-else-if="!items.length">还没有可复用的实例。</p>
          <p v-else-if="choice?.id && !items.some(row => row.id === choice.id && usable(row))" role="alert">
            实例 #{{ choice.id }} 已不能复用，请重新选择。
          </p>
          <button v-for="item of items" :key="item.id" type="button" :disabled="!usable(item)"
            :aria-pressed="choice?.id === item.id" @click="select('reuse', item.id)">
            <span>实例 #{{ item.id }}{{ item.id === current ? ' · 当前' : '' }}
              <small>{{ item.status === 'busy' ? '任务进行中，暂不能复用' : usable(item) ? '可复用' : '不兼容或已失效' }}</small>
            </span>
            <Check v-if="choice?.id === item.id" />
          </button>
        </template>
      </div>
    </dialog>
  </Teleport>
</template>

<style scoped>
.instance-button { max-width: 148px; padding: 6px; margin: -5px 0 6px; gap: 4px; font-size: 13px; color: var(--accent); }
.instance-button svg { width: 16px; height: 16px; }
.instance-button span { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.instance-button:hover:enabled { background: #edf5f2; }
.instance-list { overflow-y: auto; min-height: 0; }
.instance-list button { justify-content: flex-start; width: 100%; padding: 12px; text-align: left; margin: 8px 0; border: 1px solid var(--border); }
.instance-list button[aria-pressed=true] { background: #ecf7f2; color: var(--accent); border-color: #89b7aa; }
.instance-list button span { flex: 1; font-weight: 600; }
.instance-list small { display: block; font-weight: normal; color: var(--secondary); font-size: 13px; margin-top: 4px; }
.instance-list button + h3 { margin-top: 20px; }
@media (max-width: 480px) { .instance-button { max-width: 104px; } }
</style>
