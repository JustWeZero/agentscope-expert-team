<script setup>
import { nextTick, ref, watch } from 'vue'
import { Copy, FileCode2 } from 'lucide-vue-next'
import { renderAnswer } from './answerMarkdown.js'

const props = defineProps({ text: String, jobs: Array })
const emit = defineEmits(['locate'])
const body = ref()
const manual = ref()
const feedback = ref('')
const fallback = ref('')
const Markdown = () => renderAnswer(props.text || '', props.jobs, job => emit('locate', job))

watch(() => props.text, () => { feedback.value = fallback.value = '' })

async function copy(original) {
  const value = original ? props.text : body.value.innerText
  feedback.value = fallback.value = ''
  try {
    await navigator.clipboard.writeText(value)
    feedback.value = original ? '已复制原文' : '已复制纯文本'
  } catch {
    feedback.value = '请手动复制下方已选内容。'
    fallback.value = value
    await nextTick()
    manual.value?.select()
  }
}
</script>

<template>
  <div ref="body" class="answer" :data-testid="jobs ? 'answer' : undefined"><Markdown /></div>
  <div v-if="text" class="answer-copy">
    <button type="button" @click="copy(false)"><Copy aria-hidden="true" />复制纯文本</button>
    <button type="button" @click="copy(true)"><FileCode2 aria-hidden="true" />复制原文</button>
    <span role="status">{{ feedback }}</span>
    <textarea v-if="fallback" ref="manual" readonly aria-label="待复制内容" :value="fallback" />
  </div>
</template>

<style scoped>
.answer { white-space: normal; overflow-wrap: anywhere; }
.answer :deep(:is(h2, h3, h4, h5, h6)) { font-size: 1.1em; margin: 0; }
.answer :deep(:is(ul, ol, pre, blockquote)) { margin: 0; }
.answer :deep(> :not(:first-child)) { margin-top: .65em; }
.answer :deep(:is(ul, ol)) { padding-left: 1.5em; }
.answer :deep(blockquote) { border-left: 3px solid var(--border); padding-left: 1em; color: var(--secondary); }
.answer :deep(code) { font: 0.9rem/1.55 Consolas, monospace; background: #f2f6f5; border-radius: 5px; padding: .12em .3em; }
.answer :deep(pre) { background: #f2f6f5; padding: .75em 1em; border-radius: 10px; overflow-x: auto; line-height: 1.55; }
.answer :deep(pre code) { padding: 0; }
.answer :deep(.table-scroll) { overflow-x: auto; }
.answer :deep(table) { border-collapse: collapse; font-size: .95em; text-align: left; }
.answer :deep(:is(th, td)) { padding: .4em .9em; border: 1px solid var(--border); min-width: 5rem; max-width: 24rem; }
.answer :deep(th) { background: #f3f7f6; }
.answer :deep(:is(a, .job-link)) { color: var(--accent); text-decoration: underline; text-underline-offset: 3px; }
.answer :deep(.job-link) { display: inline; padding: 0; }
.answer-copy { display: flex; align-items: center; flex-wrap: wrap; gap: 0 10px; margin: 6px 0 0 42px; font-size: 13px; color: var(--secondary); }
.answer-copy button { padding: 7px 4px; gap: 5px; }
.answer-copy button:hover { color: var(--accent); background: #eef7f3; }
.answer-copy svg { width: 16px; height: 16px; }
.answer-copy textarea { width: 100%; max-width: 100%; }
@media (max-width: 800px) {
  .answer-copy { margin-left: 0; }
}
</style>
