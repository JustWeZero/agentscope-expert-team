<script setup>
import { computed, ref, watch } from 'vue'
import { ArrowRight, Eye, EyeOff, KeyRound, LoaderCircle, LockKeyhole, Mail, Ticket } from 'lucide-vue-next'

const props = defineProps({
  setup: Boolean, register: Boolean, policy: String, needsKey: Boolean, pending: Boolean,
  error: String, errorCode: String,
})
const emit = defineEmits(['submit', 'switch', 'clear-error'])
const reveal = ref(false)
const form = ref(null)
const fields = {
  invalid_email: 'email', account_exists: 'email', invalid_password: 'password',
  invalid_setup_key: 'setup_key', invalid_invite: 'invite_token', invite_required: 'invite_token',
}
const invalidField = computed(() => props.error && fields[props.errorCode])

watch(invalidField, name => {
  if (name) form.value.elements.namedItem(name)?.focus()
}, { flush: 'post' })

function errorAttrs(name) {
  if (name === invalidField.value) return { 'aria-invalid': true, 'aria-describedby': 'field-error' }
}

function submit(event) {
  reveal.value = false
  emit('submit', Object.fromEntries(new FormData(event.currentTarget)))
}
</script>

<template>
  <p class="subtitle">
    <template v-if="setup">设置组织所有者，开通公共空间和个人空间。</template>
    <template v-else-if="register">邮箱仅作为本地账号名。使用邀请码时，请填写受邀邮箱。</template>
    <template v-else>输入邮箱和密码，进入工作空间。</template>
  </p>
  <form ref="form" novalidate @submit.prevent="submit"
    @input="invalidField === $event.target.name && emit('clear-error')">
    <label for="email">{{ setup ? '所有者邮箱' : '邮箱' }}</label>
    <div class="field">
      <Mail aria-hidden="true" />
      <input
        id="email" name="email" type="email" data-testid="email" v-bind="errorAttrs('email')"
        autocomplete="username" placeholder="name@example.com" required
        spellcheck="false" autocapitalize="off" :readonly="pending"
      />
    </div>
    <p v-if="invalidField === 'email'" id="field-error">{{ error }}</p>
    <label for="password">
      密码 <span v-if="setup || register">8 至 128 位，仅限英文字母和数字，缺一不可</span>
    </label>
    <div class="field">
      <LockKeyhole aria-hidden="true" />
      <input
        id="password" name="password" data-testid="password" :type="reveal ? 'text' : 'password'"
        v-bind="errorAttrs('password')"
        :autocomplete="setup || register ? 'new-password' : 'current-password'"
        :placeholder="setup || register ? '设置登录密码' : '输入密码'" required
        spellcheck="false" autocapitalize="off" :readonly="pending"
      />
      <button
        class="reveal" type="button" :aria-label="reveal ? '隐藏密码' : '显示密码'"
        aria-controls="password" @click="reveal = !reveal"
      >
        <component :is="reveal ? EyeOff : Eye" aria-hidden="true" />
      </button>
    </div>
    <p v-if="invalidField === 'password'" id="field-error">{{ error }}</p>
    <template v-if="setup && needsKey">
      <label for="setup-key">安装密钥 <span>由部署方提供</span></label>
      <div class="field">
        <KeyRound aria-hidden="true" />
        <input
          id="setup-key" name="setup_key" type="password" data-testid="setup_key"
          v-bind="errorAttrs('setup_key')"
          autocomplete="off" placeholder="输入安装密钥" required :readonly="pending"
        />
      </div>
      <p v-if="invalidField === 'setup_key'" id="field-error">{{ error }}</p>
    </template>
    <template v-if="register">
      <label for="invite-token">
        邀请码 <span>{{ policy === 'invite_only' ? '仅限受邀注册' : '选填' }} · 24 小时内有效</span>
      </label>
      <div class="field">
        <Ticket aria-hidden="true" />
        <input
          id="invite-token" name="invite_token" type="password" data-testid="invite-token"
          v-bind="errorAttrs('invite_token')"
          :required="policy === 'invite_only'" autocomplete="off" :readonly="pending"
          placeholder="粘贴管理员提供的邀请码"
        />
      </div>
      <p v-if="invalidField === 'invite_token'" id="field-error">{{ error }}</p>
    </template>
    <button class="primary" type="submit" data-testid="submit" :disabled="pending">
      {{ setup ? '完成设置并登录' : register ? '注册并登录' : '登录' }}
      <LoaderCircle v-if="pending" class="spinner" aria-hidden="true" />
      <ArrowRight v-else aria-hidden="true" />
    </button>
  </form>
  <div v-if="!setup" class="registration-link">
    <button v-if="register" :disabled="pending" @click="emit('switch', 'login')">返回登录</button>
    <button v-else-if="['open', 'invite_only'].includes(policy)" :disabled="pending" @click="emit('switch', 'register')">
      {{ policy === 'invite_only' ? '使用邀请码注册' : '注册新账号' }}
    </button>
    <p v-else-if="policy === 'closed'">当前已关闭注册</p>
    <p v-else-if="policy === 'unavailable'">无法查询注册方式，请刷新页面重试。</p>
  </div>
</template>

<style scoped>
#field-error { margin-top: 8px; font-size: 14px; line-height: 1.5; color: #933318; }
.field:has([aria-invalid]) { border-color: #a3402d; }
.registration-link { display: flex; justify-content: center; margin-top: 20px; font-size: 14px; color: var(--secondary); }
.registration-link button { padding: 8px 12px; color: var(--accent); font-weight: 600; }
.registration-link button:hover { background: #eef7f5; }
</style>
