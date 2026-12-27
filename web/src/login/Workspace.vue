<script setup>
import { Check, LogOut, UserRound, UsersRound } from 'lucide-vue-next'
import WorkspaceName from './WorkspaceName.vue'

defineProps({ user: Object, pending: String })
defineEmits(['select', 'logout'])
</script>

<template>
  <div class="account">
    <span class="email">{{ user.email }}</span>
    <span v-if="user.is_owner" class="owner">组织所有者</span>
    <span v-else-if="user.role === 'admin'" class="owner">组织管理员</span>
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
      <WorkspaceName :space="space" :current="user.workspace_id === space.workspace_id" />
      <span v-if="user.workspace_id === space.workspace_id" class="current">
        <Check aria-label="当前空间" />
      </span>
    </button>
  </div>
  <p v-if="pending === 'workspace'" class="hint" role="status">正在切换空间…</p>
  <button class="logout" data-testid="logout" :disabled="!!pending" @click="$emit('logout')">
    <LogOut aria-hidden="true" />{{ pending === 'logout' ? '正在退出…' : '退出登录' }}
  </button>
</template>
