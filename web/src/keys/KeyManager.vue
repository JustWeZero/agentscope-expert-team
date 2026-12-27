<script setup>
import { nextTick, ref } from 'vue'
import { Check, Copy, KeyRound, Plus, X } from 'lucide-vue-next'
import WorkspaceName from '../login/WorkspaceName.vue'

const props = defineProps({ request: Function, disabled: Boolean, space: Object })
const emit = defineEmits(['expired'])
const dialog = ref()
const tokenField = ref()
const keys = ref([])
const page = ref({ view: 'list' })
const pending = ref(false)
const copied = ref(false)
const error = ref('')
const zone = Intl.DateTimeFormat().resolvedOptions().timeZone
const titles = { list: '个人 API 密钥', create: '新建密钥', issued: '密钥已生成', revoke: '撤销密钥' }
const states = { active: '有效', revoked: '已撤销', expired: '已过期' }

function show(view, item, token) {
  page.value = { view, item, token }
  error.value = ''
  copied.value = false
}

function open() {
  keys.value = []
  show('list')
  dialog.value.showModal()
  submit('load')
}

async function submit(action, body) {
  if (pending.value) return
  pending.value = true
  error.value = ''
  try {
    if (action === 'create') {
      const { token, ...item } = await props.request('auth/keys', body)
      keys.value.unshift(item)
      show('issued', item, token)
      await nextTick()
      tokenField.value?.focus()
    } else if (action === 'revoke') {
      const item = page.value.item
      await props.request('auth/keys/' + item.key_id, null, null, 'DELETE')
      item.status = 'revoked'
      show('list')
    } else {
      keys.value = (await props.request('auth/keys')).keys
    }
  } catch (e) {
    if (['unauthenticated', 'forbidden', 'session_required'].includes(e.code)) {
      dialog.value?.close()
      emit('expired')
      return
    }
    error.value = e.code ? e.message : '连接中断，请重新打开密钥列表核对结果。'
  } finally {
    pending.value = false
  }
}

function create(event) {
  const fields = new FormData(event.currentTarget)
  const name = fields.get('name').trim()
  const date = new Date(fields.get('expires_at'))
  if (!name) error.value = '请输入密钥名称。'
  else if (!(date.getTime() > Date.now())) error.value = '到期时间必须晚于当前时间。'
  else submit('create', { name, expires_at: date.toISOString() })
}

async function copy() {
  try {
    await navigator.clipboard.writeText(page.value.token)
    copied.value = true
    error.value = ''
  } catch {
    tokenField.value?.select()
    error.value = '请手动复制选中的密钥。'
  }
}

function local(value) {
  return new Date(value).toLocaleString('zh-CN', { dateStyle: 'medium', timeStyle: 'short' })
}
</script>

<template>
  <button type="button" class="space manage" :disabled="disabled" @click="open">
    <KeyRound aria-hidden="true" />个人 API 密钥
  </button>
  <Teleport to="body">
    <dialog ref="dialog" aria-labelledby="keys-title" @close="show('list')" @cancel="pending && $event.preventDefault()">
      <header>
        <h2 id="keys-title">{{ titles[page.view] }}</h2>
        <button type="button" aria-label="关闭窗口" :disabled="pending" @click="dialog.close()">
          <X aria-hidden="true" />
        </button>
      </header>
      <p v-if="error" role="alert" class="error">{{ error }}</p>
      <template v-if="page.view === 'list'">
        <p class="hint">密钥只能在创建时的工作空间内，以你的身份访问资源。</p>
        <p v-if="pending" class="empty" role="status">正在读取密钥…</p>
        <ul v-else-if="keys.length" aria-label="我的密钥">
          <li v-for="item in keys" :key="item.key_id">
            <div>
              <strong>{{ item.name }}</strong> #{{ item.key_id }}
              <span :class="{ active: item.status === 'active' }">{{ states[item.status] }}</span>
              <p class="hint">空间 #{{ item.workspace_id }} · {{ local(item.expires_at) }} 到期</p>
            </div>
            <button v-if="item.status === 'active'" class="danger" :aria-label="'撤销 ' + item.name"
              @click="show('revoke', item)">撤销</button>
          </li>
        </ul>
        <p v-else-if="!error" class="empty">还没有个人 API 密钥</p>
        <button v-if="error" class="primary" @click="submit('load')">重新读取</button>
        <button v-else class="primary" :disabled="pending" @click="show('create')">
          <Plus aria-hidden="true" />新建密钥
        </button>
      </template>
      <form v-else-if="page.view === 'create'" @submit.prevent="create">
        <div class="scope">绑定空间 <WorkspaceName :space="space" /></div>
        <label for="key-name">密钥名称</label>
        <div class="field"><input id="key-name" name="name" placeholder="例如，每日报表" maxlength="80"
          autocomplete="off" required :readonly="pending" /></div>
        <label for="key-expiry">到期时间 <span>{{ zone }}</span></label>
        <div class="field"><input id="key-expiry" name="expires_at" type="datetime-local" required :readonly="pending" /></div>
        <div class="actions">
          <button type="button" :disabled="pending" @click="show('list')">取消</button>
          <button type="submit" class="primary" :disabled="pending">生成密钥</button>
        </div>
      </form>
      <template v-else-if="page.view === 'issued'">
        <p class="detail"><strong>{{ page.item.name }}</strong> #{{ page.item.key_id }} · 空间 #{{ page.item.workspace_id }}</p>
        <p class="hint">完整密钥仅显示一次。现在复制并安全保存，关闭后无法再次查看。</p>
        <label for="issued-key">个人 API 密钥</label>
        <div class="field">
          <input id="issued-key" ref="tokenField" readonly autocomplete="off" spellcheck="false"
            :value="page.token" @click="$event.target.select()" />
          <button class="copy" @click="copy">
            <component :is="copied ? Check : Copy" aria-hidden="true" />
            <span aria-live="polite">{{ copied ? '已复制' : '复制' }}</span>
          </button>
        </div>
        <p class="hint">在请求头中使用 <code>Authorization: Bearer &lt;密钥&gt;</code></p>
        <button class="primary" @click="show('list')">完成</button>
      </template>
      <template v-else>
        <p class="detail">确认撤销空间 #{{ page.item.workspace_id }} 的“{{ page.item.name }}” #{{ page.item.key_id }}？</p>
        <p class="hint">撤销后无法恢复。使用这把密钥的新请求会被拒绝，现有订阅会断开。</p>
        <div class="actions">
          <button :disabled="pending" @click="show('list')">取消</button>
          <button class="primary revoke" :disabled="pending" @click="submit('revoke')">确认撤销</button>
        </div>
      </template>
    </dialog>
  </Teleport>
</template>

<style scoped>
.manage { margin-top: 10px; }
dialog {
  width: min(464px, calc(100% - 32px));
  max-height: calc(100dvh - 48px);
  padding: clamp(20px, 4vw, 30px);
  border: 0;
  color: inherit;
  border-radius: 18px;
  box-shadow: 0 16px 68px #082f3045;
  overflow-wrap: anywhere;
}
dialog::backdrop { background: #0b282d61; }
header, .scope, .actions, li { display: flex; align-items: center; gap: 12px; }
header, li { justify-content: space-between; }
h2 { font-size: 22px; margin: 0; }
header button { width: 36px; height: 36px; }
header button:hover, .copy:hover, .actions button:first-child:hover { background: #f0f6f5; }
.empty { margin: 22px 0; text-align: center; font-size: 14px; color: var(--secondary); }
ul { margin: 18px 0 0; padding: 0; max-height: 44dvh; overflow-y: auto; }
li { padding: 14px 0; border-top: 1px solid #dfe8e6; font-size: 15px; }
li span { margin-left: 8px; font-size: 12px; color: var(--secondary); white-space: nowrap; }
li .active, .copy { color: var(--accent); }
li .hint { margin-top: 4px; }
.danger { flex: none; color: #a02e23; min-height: 38px; font-size: 14px; }
.danger:hover { background: #fff6f1; }
.scope { margin-top: 16px; font-size: 14px; color: var(--secondary); }
.scope :deep(.space-name) { color: #174e43; font-weight: 600; }
form { margin: 0; }
.field { padding-left: 0; }
.primary, .actions, .detail { margin-top: 22px; }
.actions button { min-height: 46px; flex: 1; margin: 0; }
.actions button:first-child { border: 1px solid var(--border); }
.actions .revoke { background: #ad3023; }
.actions .revoke:hover { background: #8e291f; }
.copy { gap: 6px; font-size: 14px; min-height: 42px; padding: 0 12px; }
</style>
