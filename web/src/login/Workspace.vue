<script setup>
import { Check, LogOut, UserRound, UsersRound } from 'lucide-vue-next'

defineProps({ user: Object, pending: String })
defineEmits(['select', 'logout'])
const names = { public: '公共空间', personal: '个人空间', shared: '共享空间' }
</script>

<template>
  <div class="account">
    <span class="email">{{ user.email }}</span>
    <span v-if="user.is_owner" class="owner">组织所有者</span>
  </div>
  <div class="spaces" role="group" aria-label="切换工作空间">
    <button
      v-for="space in user.workspaces" :key="space.workspace_id"
      :data-testid="'space-' + space.kind" class="space"
      :aria-pressed="user.workspace_id === space.workspace_id"
      :disabled="!!pending"
      @click="$emit('select', space.workspace_id)"
    >
      <component :is="space.kind === 'personal' ? UserRound : UsersRound" aria-hidden="true" />
      <span :data-testid="user.workspace_id === space.workspace_id ? 'current-space' : undefined">
        {{ names[space.kind] }}
      </span>
      <span v-if="user.workspace_id === space.workspace_id" class="current">
        <Check aria-hidden="true" />当前空间
      </span>
    </button>
  </div>
  <p class="hint" role="status">
    {{ pending === 'workspace' ? '正在切换空间…' : '下次登录时会优先进入上次选择的空间。' }}
  </p>
  <button class="logout" data-testid="logout" :disabled="!!pending" @click="$emit('logout')">
    <LogOut aria-hidden="true" />{{ pending === 'logout' ? '正在退出…' : '退出登录' }}
  </button>
</template>
