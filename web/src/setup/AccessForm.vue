<script setup>
import { ref } from 'vue'
import { ArrowRight, Eye, EyeOff, KeyRound, LoaderCircle, LockKeyhole, Mail } from 'lucide-vue-next'

defineProps({ setup: Boolean, needsKey: Boolean, pending: Boolean })
const emit = defineEmits(['submit'])
const reveal = ref(false)

function submit(event) {
  reveal.value = false
  emit('submit', Object.fromEntries(new FormData(event.currentTarget)))
}
</script>

<template>
  <p class="subtitle">
    {{ setup ? '设置组织所有者，开通公共空间和个人空间。' : '输入邮箱和密码，进入工作空间。' }}
  </p>
  <form novalidate @submit.prevent="submit">
    <label for="email">{{ setup ? '所有者邮箱' : '邮箱' }}</label>
    <div class="field">
      <Mail aria-hidden="true" />
      <input
        id="email" name="email" type="email" data-testid="email"
        autocomplete="username" placeholder="name@example.com" required
        spellcheck="false" autocapitalize="off" :readonly="pending"
      />
    </div>
    <label for="password">
      密码 <span v-if="setup">8 至 128 位，仅限英文字母和数字，缺一不可</span>
    </label>
    <div class="field">
      <LockKeyhole aria-hidden="true" />
      <input
        id="password" name="password" data-testid="password" :type="reveal ? 'text' : 'password'"
        :autocomplete="setup ? 'new-password' : 'current-password'"
        :placeholder="setup ? '设置登录密码' : '输入密码'" required
        spellcheck="false" autocapitalize="off" :readonly="pending"
      />
      <button
        class="reveal" type="button" :aria-label="reveal ? '隐藏密码' : '显示密码'"
        aria-controls="password" @click="reveal = !reveal"
      >
        <component :is="reveal ? EyeOff : Eye" aria-hidden="true" />
      </button>
    </div>
    <template v-if="setup && needsKey">
      <label for="setup-key">安装密钥 <span>由部署方提供</span></label>
      <div class="field">
        <KeyRound aria-hidden="true" />
        <input
          id="setup-key" name="setup_key" type="password" data-testid="setup_key"
          autocomplete="off" placeholder="输入安装密钥" required :readonly="pending"
        />
      </div>
    </template>
    <button class="primary" type="submit" data-testid="submit" :disabled="pending">
      {{ setup ? '完成设置并登录' : '登录' }}
      <LoaderCircle v-if="pending" class="spinner" aria-hidden="true" />
      <ArrowRight v-else aria-hidden="true" />
    </button>
  </form>
</template>
