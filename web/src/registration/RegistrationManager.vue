<script setup>
import { nextTick, ref } from 'vue'
import { Check, Copy, Ticket, UserRoundPlus, X } from 'lucide-vue-next'

const props = defineProps({ request: Function, disabled: Boolean })
const emit = defineEmits(['expired'])
const dialog = ref()
const tokenField = ref()
const mode = ref('')
const draft = ref('')
const pending = ref(false)
const message = ref('')
const error = ref('')
const invitation = ref(null)
const copied = ref(false)
const roles = { member: '普通成员', admin: '组织管理员' }
const modes = {
  closed: ['关闭注册', '已有账号可以登录。暂时无法生成或使用邀请码。'],
  invite_only: ['仅限邀请', '新成员须使用受邀邮箱和一次性邀请码注册。'],
  open: ['开放注册', '任何人都能注册为普通成员。使用邀请码可获得指定角色。'],
}

async function submit(action, body) {
  if (pending.value) return
  pending.value = true
  message.value = error.value = ''
  try {
    if (action === 'invite') {
      invitation.value = await props.request('auth/invitations', body)
      await nextTick()
      tokenField.value.focus()
    } else {
      const policy = await props.request('auth/registration', body, null, body ? 'PATCH' : 'GET')
      draft.value = mode.value = policy.mode
      if (body) message.value = '已保存注册方式'
    }
  } catch (e) {
    if (['unauthenticated', 'forbidden', 'registration_forbidden'].includes(e.code)) {
      dialog.value.close()
      emit('expired')
      return
    }
    if (e.code === 'registration_closed') draft.value = mode.value = 'closed'
    error.value = e.code ? e.message : '连接中断，请重新打开并检查注册方式。'
  } finally {
    pending.value = false
  }
}

function open() {
  mode.value = ''
  dialog.value.showModal()
  submit('load')
}

function clear() {
  invitation.value = null
  copied.value = false
  error.value = message.value = ''
}

async function copy() {
  try {
    await navigator.clipboard.writeText(invitation.value.invite_token)
    copied.value = true
    error.value = ''
  } catch {
    tokenField.value.select()
    error.value = '请手动复制选中的邀请码。'
  }
}

function invite(event) {
  submit('invite', Object.fromEntries(new FormData(event.currentTarget)))
}
</script>

<template>
  <button type="button" class="space manage" :disabled="disabled" @click="open">
    <UserRoundPlus aria-hidden="true" />注册与邀请
  </button>
  <Teleport to="body">
    <dialog ref="dialog" aria-labelledby="registration-title" @close="clear"
      @cancel="pending && $event.preventDefault()">
      <header>
        <h2 id="registration-title">{{ invitation ? '邀请码已生成' : '注册与邀请' }}</h2>
        <button type="button" aria-label="关闭窗口" :disabled="pending" @click="dialog.close()">
          <X aria-hidden="true" />
        </button>
      </header>
      <p v-if="error" role="alert" class="error">{{ error }}</p>
      <template v-if="invitation">
        <p class="recipient">{{ invitation.email }} · {{ roles[invitation.role] }}</p>
        <p class="hint">此码仅显示一次，请复制后离线交给受邀人。每个码限用一次。</p>
        <label for="issued-token">邀请码</label>
        <div class="field">
          <Ticket aria-hidden="true" />
          <input id="issued-token" ref="tokenField" readonly :value="invitation.invite_token" @click="$event.target.select()" />
          <button class="copy" type="button" @click="copy">
            <component :is="copied ? Check : Copy" aria-hidden="true" />
            <span aria-live="polite">{{ copied ? '已复制' : '复制' }}</span>
          </button>
        </div>
        <p class="hint">有效期至 {{ new Date(invitation.expires_at).toLocaleString('zh-CN') }}</p>
        <button class="primary" type="button" @click="clear">完成</button>
      </template>
      <template v-else-if="mode">
        <form @submit.prevent="submit('save', { mode: draft })">
          <label for="registration-mode">注册方式</label>
          <div class="policy">
            <select id="registration-mode" v-model="draft" :disabled="pending">
              <option v-for="(option, key) in modes" :key="key" :value="key">{{ option[0] }}</option>
            </select>
            <button type="submit" class="save" :disabled="pending || draft === mode">保存</button>
          </div>
          <p class="hint">{{ modes[draft][1] }}</p>
          <p v-if="message" role="status" class="success"><Check aria-hidden="true" />{{ message }}</p>
        </form>
        <form v-if="mode !== 'closed'" class="invite" @submit.prevent="invite">
          <label for="invited-email">受邀邮箱</label>
          <div class="field">
            <input id="invited-email" type="email" name="email" autocomplete="off" placeholder="name@example.com"
              spellcheck="false" required :readonly="pending" />
          </div>
          <label for="invited-role">组织角色</label>
          <select id="invited-role" name="role" :disabled="pending">
            <option v-for="(label, role) in roles" :key="role" :value="role">{{ label }}</option>
          </select>
          <p class="hint">邀请码绑定邮箱和角色，24 小时内仅可使用一次。请离线转交，系统不会发送邮件。</p>
          <button type="submit" class="primary" :disabled="pending || draft !== mode">
            <Ticket aria-hidden="true" />生成邀请码
          </button>
        </form>
      </template>
      <p v-else-if="pending" class="hint" role="status">正在读取注册方式…</p>
    </dialog>
  </Teleport>
</template>

<style scoped>
.manage { margin-top: 10px; }
dialog {
  width: min(440px, calc(100% - 32px));
  max-height: calc(100dvh - 48px);
  padding: clamp(20px, 4vw, 30px);
  border: 0;
  color: inherit;
  border-radius: 18px;
  box-shadow: 0 16px 68px #082f3045;
}
dialog::backdrop { background: #0b282d61; }
header, .policy, .success { display: flex; align-items: center; gap: 12px; }
header { justify-content: space-between; }
header h2 { font-size: 22px; margin: 0; }
header button { width: 36px; height: 36px; }
header button:hover, .copy:hover { background: #f0f6f5; }
form { margin: 0; }
select {
  width: 100%;
  min-width: 0;
  padding: 0 12px;
  height: 46px;
  background-color: white;
  border: 1px solid var(--border);
  border-radius: 10px;
  font: inherit;
  color: inherit;
}
select:focus-visible { outline: 2px solid var(--accent); }
.save { flex: none; padding: 0 24px; min-height: 46px; color: white; background: var(--accent); }
button:disabled { cursor: default; }
.success { color: var(--accent); font-size: 14px; margin-top: 12px; gap: 6px; }
.hint { margin-top: 10px; }
.invite { border-top: 1px solid #dfe8e6; margin-top: 22px; }
.invite .field { padding-left: 0; }
.primary { margin-top: 22px; }
.recipient { margin-top: 18px; overflow-wrap: anywhere; }
.copy { font-size: 14px; gap: 6px; min-height: 40px; padding: 0 10px; color: var(--accent); }
</style>
