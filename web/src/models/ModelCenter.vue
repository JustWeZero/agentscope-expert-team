<script setup>
import { ref } from 'vue'
import { Boxes, Plus, RefreshCw, X } from 'lucide-vue-next'
import WorkspaceName from '../login/WorkspaceName.vue'
import ModelForm from './ModelForm.vue'

const props = defineProps({ space: Object, request: Function, disabled: Boolean })
const emit = defineEmits(['expired'])
const dialog = ref()
const catalog = ref(null)
const initial = ref(null)
const discovered = ref([])
const pending = ref('')
const error = ref('')
const notice = ref('')
const states = {
  draft: '草稿', verifying: '验证中', verified: '验证通过', published: '已发布',
  disabled: '已停用', failed: '验证失败', unknown: '结果未知',
}
const efforts = { default: '默认', off: '关闭', low: '低', medium: '中', high: '高' }

function reset() {
  error.value = notice.value = ''
  discovered.value = []
}

function edit(model) {
  reset()
  initial.value = model
  dialog.value.scrollTop = 0
}

async function load() {
  catalog.value = await props.request('models')
}

async function run(action, body, model) {
  if (pending.value) return
  pending.value = action
  notice.value = error.value = ''
  try {
    if (action === 'discover') {
      discovered.value = []
      const response = await props.request('models/discover', body)
      discovered.value = response.models
      if (!discovered.value.length) notice.value = '未发现模型，可直接填写模型 ID。'
      return
    }
    if (action === 'save') {
      await props.request('models', body)
      edit(null)
      notice.value = '已保存草稿，请验证连接与只读工具调用。'
    } else if (model) {
      const updated = await props.request('models/' + model.id + '/' + action, { version: model.version })
      if (!dialog.value?.open) return
      Object.assign(model, updated)
    }
    await load()
  } catch (e) {
    if (!dialog.value?.open) return
    if (['unauthenticated', 'forbidden', 'session_required'].includes(e.code)) {
      dialog.value.close()
      emit('expired')
      return
    }
    if (!e.request_id || ['internal_error', 'unavailable'].includes(e.code)) {
      catalog.value = initial.value = null
      error.value = action === 'verify'
        ? '验证结果未确认，系统没有重发。请刷新列表核对状态，仍不明确时请联系部署方。'
        : '连接中断，请刷新列表核对结果。'
    } else {
      error.value = e.message
    }
    dialog.value.scrollTop = 0
  } finally {
    pending.value = ''
  }
}

function open() {
  reset()
  catalog.value = initial.value = null
  dialog.value.showModal()
  run('load')
}

function disable(model) {
  if (confirm('停用“' + model.model + '”第 ' + model.version + ' 版后，该版本将无法调用。确认停用？')) {
    run('disable', null, model)
  }
}

function provider(id) {
  return catalog.value.providers.find(item => item.id === id)?.label || id
}
</script>

<template>
  <button type="button" class="space" :disabled="disabled || !!pending" @click="open">
    <Boxes aria-hidden="true" />个人模型{{ pending === 'verify' ? ' · 验证中' : '' }}
  </button>
  <Teleport to="body">
    <dialog ref="dialog" class="model-center" aria-labelledby="models-title"
      @cancel="pending && pending !== 'verify' && $event.preventDefault()"
      @close="initial = catalog = null; reset()">
      <header>
        <div>
          <h2 id="models-title">{{ initial ? '导入个人模型' : '个人模型' }}</h2>
          <div class="scope"><WorkspaceName :space="space" /> · 仅本人可见</div>
        </div>
        <button aria-label="关闭窗口" :disabled="!!pending && pending !== 'verify'" @click="dialog.close()"><X /></button>
      </header>
      <p v-if="error" class="error" role="alert">{{ error }}</p>
      <p v-if="notice" class="notice" role="status">{{ notice }}</p>
      <ModelForm v-if="initial" :initial="initial" :providers="catalog.providers" :pending="pending"
        :discovered="discovered" @cancel="edit(null)" @reset="reset"
        @discover="run('discover', $event)" @save="run('save', $event)" />
      <template v-else>
        <div class="tools">
          <button :disabled="!!pending" @click="run('load')">
            <RefreshCw aria-hidden="true" :class="{ spinner: pending === 'load' }" />刷新列表
          </button>
          <button v-if="catalog?.providers.length" class="solid" :disabled="!!pending" @click="edit({})">
            <Plus aria-hidden="true" />导入模型
          </button>
        </div>
        <p v-if="pending === 'verify'" role="status" class="notice">正在验证连接和只读工具往返。可关闭窗口，稍后查看结果。</p>
        <p v-if="catalog && !catalog.providers.length" class="hint">暂无可用供应商，请联系部署方配置内网模型服务。</p>
        <p v-else-if="catalog && !catalog.models.length" class="empty">尚未导入模型。可发现供应商提供的模型，也可以直接填写模型 ID。</p>
        <ul v-if="catalog">
          <li v-for="item in catalog.models" :key="item.id + '-' + item.version">
            <div class="summary">
              <strong>{{ item.model }}</strong>
              <span class="state" :class="item.status">{{ states[item.status] }}</span>
            </div>
            <p class="meta">{{ provider(item.provider) }} · 第 {{ item.version }} 版 ·
              {{ item.protocol === 'chat' ? 'Chat Completions' : 'Responses' }} ·
              {{ item.stream ? '流式' : '非流式' }} · 窗口 {{ item.context_limit }} Token</p>
            <details><summary>参数详情</summary>
              <p class="meta">温度 {{ item.temperature ?? '默认' }} · 最大输出 {{ item.max_output_tokens ?? '默认' }} ·
                推理强度 {{ efforts[item.effort] }}</p>
            </details>
            <p v-if="item.reason" class="reason">{{ item.reason }}</p>
            <p v-if="item.status === 'unknown'" class="reason">系统不会自动重发。{{ !item.reason ? '请联系部署方核对请求记录。' : '' }}</p>
            <p v-if="item.status === 'verifying'" class="meta">请稍后刷新列表查看验证结果。</p>
            <div class="actions">
              <button v-if="!['verifying', 'disabled'].includes(item.status)" class="danger"
                :disabled="!!pending" @click="disable(item)">停用</button>
              <button v-if="['published', 'disabled', 'failed'].includes(item.status) && catalog.providers.length"
                class="muted" :disabled="!!pending" @click="edit(item)">新建版本</button>
              <button v-if="item.status === 'draft'" class="solid" :disabled="!!pending"
                @click="run('verify', null, item)">验证模型</button>
              <button v-if="item.status === 'verified'" class="solid" :disabled="!!pending"
                @click="run('publish', null, item)">发布模型</button>
            </div>
          </li>
        </ul>
      </template>
    </dialog>
  </Teleport>
</template>

<style scoped>
dialog {
  color: inherit; width: min(680px, calc(100% - 24px)); max-height: calc(100dvh - 36px);
  padding: clamp(18px, 4vw, 28px); border: none; border-radius: 18px; box-shadow: 0 16px 68px #082f3045;
}
dialog::backdrop { background: #0b282d61; }
header, .scope, .tools, .summary, .actions { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
header { align-items: flex-start; }
h2 { font-size: 21px; margin: 0; }
.scope { justify-content: flex-start; font-size: 14px; color: var(--secondary); margin-top: 6px; }
.tools { margin: 20px 0 12px; }
.notice, .reason, .meta, .empty { font-size: 14px; line-height: 1.6; overflow-wrap: anywhere; }
.notice { margin-top: 16px; color: var(--accent); }
.empty { padding: 32px 8px; text-align: center; color: var(--secondary); }
ul { padding: 0; margin: 0; }
li { padding: 18px 0 12px; list-style: none; border-top: 1px solid #e2ebe9; }
strong { overflow-wrap: anywhere; }
.state { flex: none; padding: 4px 8px; border-radius: 7px; font-size: 13px; color: #4d6368; background: #eef2f1; }
.state.verified, .state.published { background: #e5f5ef; color: var(--accent); }
.state.failed, .state.unknown { background: #fff2e8; color: #a33e1c; }
.meta { font-size: 13px; color: var(--secondary); margin-top: 6px; }
summary { font-size: 13px; color: var(--accent); margin-top: 8px; cursor: pointer; }
.reason { color: #933318; margin-top: 10px; }
.actions { margin-top: 10px; justify-content: flex-end; }
.actions:empty { display: none; }
</style>

<style>
.model-center button { min-height: 36px; flex: none; padding: 8px 12px; gap: 6px; font-size: 14px; }
.model-center button:hover:enabled, .model-center button.muted { color: var(--accent); background: #eaf5f2; }
.model-center button.solid { background: var(--accent); color: white; }
.model-center button.solid:hover:enabled { background: #005c50; }
.model-center button.danger { color: #a3402d; }
.model-center button.danger:hover:enabled { background: #fff2ef; }
</style>
