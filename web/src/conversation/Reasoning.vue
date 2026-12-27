<script setup>
import { nextTick, ref, watch } from 'vue'
import { Brain, ChevronDown, LoaderCircle } from 'lucide-vue-next'

const props = defineProps({ text: String, active: Boolean })
const expanded = ref(props.active)
const body = ref(null)

watch(() => props.active, active => { expanded.value = active })
watch(() => [props.text, expanded.value], async () => {
  if (!props.active || !expanded.value) return
  const el = body.value
  if (el && el.scrollHeight - el.scrollTop - el.clientHeight > 30) return
  await nextTick()
  if (body.value) body.value.scrollTop = body.value.scrollHeight
}, { immediate: true })
</script>

<template>
  <div class="thought" data-testid="reasoning">
    <button type="button" :aria-expanded="expanded" @click="expanded = !expanded">
      <LoaderCircle v-if="active" class="spinner" /><Brain v-else />
      {{ active ? '正在思考…' : '思考过程' }}
      <ChevronDown class="arrow" />
    </button>
    <div v-if="expanded" ref="body" class="body" tabindex="0" data-testid="reasoning-text">{{ text }}</div>
  </div>
</template>

<style scoped>
.thought { margin: 0 0 12px 42px; font-size: 14px; color: #516865; }
button { gap: 7px; padding: 3px 6px; margin-left: -6px; font-weight: 500; }
button:hover { background: #f1f6f4; }
button svg { width: 16px; height: 16px; }
button svg:first-child { color: var(--accent); }
.arrow { transition: transform .16s; }
button[aria-expanded="true"] .arrow { transform: rotate(180deg); }
.body { max-height: min(30dvh, 270px); overflow: auto; margin: 9px 0 5px 7px; border-left: 2px solid #d4e6e1;
  padding: 0 15px; white-space: pre-wrap; overflow-wrap: anywhere; line-height: 1.75; }
@media (max-width: 800px) { .thought { margin-left: 0; } }
</style>
