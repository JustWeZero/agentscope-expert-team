<script setup>
import { ref, watch } from 'vue'

const props = defineProps({ request: Function, source: Object })
const emit = defineEmits(['mapped'])
const busy = ref(false)
const error = ref('')
watch(() => props.source, () => { error.value = '' })

async function inspect() {
  const source = props.source
  if (!source || busy.value) return
  busy.value = true
  error.value = ''
  try {
    const option = await props.request('mcp-tools/map', source)
    if (props.source === source) emit('mapped', option)
  } catch (e) {
    if (props.source === source) error.value = e.message || '暂时无法检测此工具。'
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <div class="map-tool">
    <button type="button" :disabled="!source || busy" @click="inspect">
      {{ busy ? '正在检测…' : '检测并绑定单项工具' }}
    </button>
    <span>只读检测，不执行业务。结果仅保留所选能力包授权的字段。</span>
    <span v-if="error" role="alert">{{ error }}</span>
  </div>
</template>

<style scoped>
.map-tool { display: grid; margin-top: 10px; gap: 6px; justify-items: start; font-size: 13px; color: #486760; }
button { color: #096455; background: white; border: 1px solid #9abdb5; border-radius: 8px; padding: 7px 10px; font: inherit; cursor: pointer; }
button:disabled { opacity: .6; cursor: default; }
[role=alert] { color: #a53127; }
</style>
