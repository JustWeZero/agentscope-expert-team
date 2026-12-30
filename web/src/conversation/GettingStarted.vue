<script setup>
import { onMounted, ref } from 'vue'

const props = defineProps({ space: Object, request: Function, disabled: Boolean })
const emit = defineEmits(['models', 'create', 'expired'])
const step = ref()
const notice = ref('')
const personal = props.space.kind === 'personal'
const actions = {
  bind: '选择可用模型', create: '创建专家', manage: '继续配置模型',
  import: personal ? '导入个人模型' : '导入空间模型',
  help: '复制开通说明', retry: '重新检查',
}

async function load() {
  step.value = undefined
  notice.value = ''
  try {
    const catalog = await props.request(personal ? 'models' : 'space-models')
    const manage = personal || catalog.manage
    if (catalog.models.some(model => model.status === 'published')) {
      step.value = manage ? 'create' : 'bind'
    } else if (manage && catalog.models.some(model => model.status !== 'disabled')) {
      step.value = 'manage'
    } else {
      step.value = manage && catalog.providers.length ? 'import' : 'help'
    }
  } catch (e) {
    if (['unauthenticated', 'session_required'].includes(e.code)) emit('expired')
    else step.value = e.code === 'forbidden' ? 'help' : 'retry'
  }
}

async function act() {
  if (step.value === 'retry') return load()
  if (step.value === 'create') return emit('create')
  if (step.value !== 'help') return emit('models')
  const message = '请为工作空间 #' + props.space.workspace_id + ' 配置模型并发布可用专家，或提供可绑定的模型版本。'
  try {
    await navigator.clipboard.writeText(message)
    notice.value = '已复制，可发送给管理员。'
  } catch { notice.value = message }
}

defineExpose({ load })
onMounted(load)
</script>

<template>
  <div class="next-step">
    <p v-if="step === 'help'">当前空间还没有可用模型。请联系管理员开通。</p>
    <p v-else-if="step === 'bind'">绑定已发布的空间模型，即可使用测试专家。</p>
    <p v-else-if="step === 'create'">用已发布的模型创建专家，或先绑定测试专家。</p>
    <p v-else-if="step === 'retry'">暂时无法读取模型列表。</p>
    <p v-else-if="step">先验证并发布模型，再为对话选择专家。</p>
    <p v-else role="status">正在检查可用模型…</p>
    <div v-if="step">
      <button type="button" :disabled="disabled" @click="act">{{ actions[step] }}</button>
      <button v-if="step === 'create'" type="button" :disabled="disabled" @click="emit('models')">选择可用模型</button>
    </div>
    <p v-if="notice" role="status">{{ notice }}</p>
  </div>
</template>

<style scoped>
.next-step div { display: flex; flex-wrap: wrap; justify-content: center; gap: 8px; margin: 16px 0 8px; }
button { padding: 11px 17px; font-size: 14px; background: #eaf5ef; color: var(--accent); font-weight: 600; }
button:first-child { background: var(--accent); color: white; }
button:first-child:hover:enabled { background: #005c50; }
</style>
