<script setup>
import { ref } from 'vue'
import { Check, LogOut, UserRound, UsersRound, X } from 'lucide-vue-next'
import WorkspaceName from './WorkspaceName.vue'

defineProps({ user: Object, pending: String })
defineEmits(['select', 'logout'])
const dialog = ref()
defineExpose({ open: () => dialog.value.showModal() })
</script>

<template>
  <footer class="account-bar">
    <button type="button" class="identity" aria-label="切换空间" :title="user.email" @click="dialog.showModal()">
      <span>{{ user.email }}</span>
      <small>{{ user.is_owner ? '组织所有者' : user.role === 'admin' ? '组织管理员' : '切换空间' }}</small>
    </button>
    <button class="logout" data-testid="logout" :disabled="!!pending" @click="$emit('logout')">
      <LogOut aria-hidden="true" />{{ pending === 'logout' ? '正在退出…' : '退出登录' }}
    </button>
  </footer>
  <Teleport to="body">
    <dialog ref="dialog" class="chat-dialog switcher" aria-label="切换工作空间">
      <header><h2>切换工作空间</h2><button aria-label="关闭空间选择" @click="dialog.close()"><X /></button></header>
      <div class="spaces">
    <button
      v-for="space in user.workspaces" :key="space.workspace_id"
      :data-testid="'space-' + space.kind" class="space"
      :aria-pressed="user.workspace_id === space.workspace_id"
      :disabled="!!pending"
      @click="dialog.close(); user.workspace_id !== space.workspace_id && $emit('select', space.workspace_id)"
    >
      <component :is="space.kind === 'personal' ? UserRound : UsersRound" aria-hidden="true" />
      <WorkspaceName :space="space" />
      <span v-if="user.workspace_id === space.workspace_id" class="current">
        <Check aria-label="当前空间" />
      </span>
    </button>
      </div>
    </dialog>
  </Teleport>
</template>

<style scoped>
.account-bar { display: flex; align-items: center; justify-content: space-between; border-top: 1px solid #dce6e3; padding-top: 9px; }
.account-bar .identity { min-width: 0; display: grid; text-align: left; justify-content: start; grid-template-columns: minmax(0,1fr); gap: 3px; color: #254943; font-size: 13px; padding: 6px; }
.identity span { white-space: nowrap; text-overflow: ellipsis; overflow: hidden; }
.identity small { color: var(--secondary); font-size: 12px; }
.account-bar .logout { flex: none; margin: 0; gap: 4px; padding: 7px; }
.account-bar button:hover { background: #e3f1ed; }
.switcher { width: min(420px,94vw); }
.switcher .spaces { display: grid; grid-template-columns: minmax(0,1fr); overflow: auto; gap: 6px; margin: 0; padding: 5px; }
.switcher .space { min-height: 44px; padding: 12px; font-size: 14px; }
</style>
