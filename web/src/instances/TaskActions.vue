<script setup>
import { computed, ref } from 'vue'
import { X } from 'lucide-vue-next'
import Permissions from '../agents/Permissions.vue'
import { kinds, version } from '../agents/definition'
import { supports } from '../chat/session'
import { operations, matches } from './commands'

const props = defineProps({ task: Object, targets: Array, disabled: Boolean })
const emit = defineEmits(['action', 'restart'])
const dialog = ref()
const selected = ref()
const text = ref('')
const targetKey = ref('')
const actions = computed(() => props.task.allowed_actions.filter(a => operations[a.command]
  && (a.command !== 'retry' || (!props.task.partial && props.task.state !== 'partial'
    && !props.task.unmet_requirements?.length && props.task.retry_remaining > 0))))
const revoked = computed(() => props.task.blocked?.code === 'release_revoked')
const active = computed(() => selected.value && actions.value.some(row => matches(row, selected.value)))
const operation = computed(() => operations[selected.value?.command])
const allowed = computed(() => props.targets.filter(item => supports(props.task.mode, item)))
const key = item => item.resource_id + '/' + item.version
const target = computed(() => allowed.value.find(item => key(item) === targetKey.value))
const canApply = computed(() => {
  if (props.disabled) return false
  if (!selected.value) return revoked.value && target.value
  if (!active.value) return false
  if (selected.value.command === 'retry') return true
  return text.value.trim() && (selected.value.command !== 'revise' || text.value !== props.task.message)
})

function show(row) {
  selected.value = row
  text.value = row?.command === 'revise' ? props.task.message : ''
  targetKey.value = ''
  dialog.value.showModal()
}

function apply() {
  if (!canApply.value) return
  dialog.value.close()
  if (!selected.value) return emit('restart', target.value, props.task.mode)
  const body = { ...selected.value }
  if (body.command !== 'retry') body.message = text.value
  emit('action', body, 'tasks/' + props.task.root_id + '/' + operation.value.path)
}
</script>

<template>
  <div v-if="actions.length || task.blocked" class="task-actions">
    <div v-if="task.blocked" class="limits">
      <span v-if="task.blocked.responsible">维护方为{{ task.blocked.responsible }}</span>
      <span v-if="task.retry_remaining != null">剩余重试额度 {{ task.retry_remaining }} 次</span>
      <span v-if="!actions.some(item => item.command === 'retry')">当前不可重试</span>
    </div>
    <button v-for="row in actions" :key="row.command" :disabled="disabled" type="button"
      @click="show(row)">{{ operations[row.command].label }}</button>
    <button type="button" v-if="revoked" :disabled="disabled" @click="show()">另开目标</button>
  </div>
  <Teleport to="body">
    <dialog ref="dialog" class="chat-dialog" aria-labelledby="operation-title">
      <header>
        <h2 id="operation-title">{{ operation?.label || '另开目标' }}</h2>
        <button type="button" aria-label="关闭操作" @click="dialog.close()"><X /></button>
      </header>
      <form @submit.prevent="apply">
        <template v-if="selected">
          <h3>任务 #{{ selected.task_id }} · 修订 {{ selected.revision_no }} · 第 {{ selected.attempt_no }} 次尝试</h3>
          <p>{{ operation.description }}</p>
          <p v-if="selected.command === 'retry'" class="quota">剩余重试额度 {{ task.retry_remaining }} 次</p>
          <label v-else>{{ operation.label }}内容
            <textarea v-model="text" :placeholder="operation.placeholder" maxlength="32000" rows="5" required />
          </label>
          <p v-if="!active" role="alert">任务状态已变化，本次操作已失效。</p>
        </template>
        <template v-else>
          <p>原任务和记录将保留。请选择可用版本并重新添加材料，不会重放原操作。</p>
          <label>选择新目标
            <select v-model="targetKey" required>
              <option disabled value="">请选择发布版本</option>
              <option v-for="item of allowed" :key="key(item)" :value="key(item)">
                {{ item.name }} · {{ kinds[item.kind].name }} · {{ version(item) }} · #{{ item.resource_id }}
              </option>
            </select>
          </label>
          <p v-if="!allowed.length">暂无可用版本，请联系维护方或发布新的版本。</p>
          <Permissions v-if="target" :summary="target.permissions" />
        </template>
        <footer>
          <button type="button" @click="dialog.close()">返回</button>
          <button class="confirm" :disabled="!canApply">{{ operation?.submit || '使用所选版本' }}</button>
        </footer>
      </form>
    </dialog>
  </Teleport>
</template>

<style scoped>
.task-actions, .limits { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; margin-top: 14px; }
.task-actions button { background: #f0f7f4; border: 1px solid #d9e8e1; color: var(--accent); padding: 7px 12px; font-size: 14px; }
.task-actions button:disabled { opacity: .6; }
.task-actions button:hover:enabled { background: #dcefe7; }
.limits { color: var(--secondary); width: 100%; margin: 0; gap: 4px 16px; font-size: 13px; }
form { overflow-y: auto; padding: 3px; }
label { display: grid; grid-template-columns: minmax(0, 1fr); margin: 18px 0 10px; gap: 8px; }
textarea, select { font: inherit; color: inherit; border: 1px solid var(--border); border-radius: 9px; padding: 10px; font-weight: normal; line-height: 1.6; resize: vertical; max-width: 100%; }
textarea:focus-visible, select:focus-visible { outline: 2px solid var(--accent); }
.quota { margin-top: 10px; }
form p[role=alert] { color: #993619; }
</style>
