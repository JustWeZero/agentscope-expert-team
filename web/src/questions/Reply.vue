<script setup>
import { computed, ref } from 'vue'
import { questionId, questionKey } from './key.js'

const props = defineProps({
  question: Object, disabled: Boolean, epoch: String, guide: Function, jobs: { type: Array, default: () => [] },
})
const emit = defineEmits(['reply'])
const answer = ref('')
const queued = ref(false)
const expired = computed(() => props.jobs.filter(job => job.state === 'timed_out').map(job => job.operation_id))
const ready = computed(() => props.jobs.filter(job => job.state === 'succeeded').length)
const tracking = computed(() => props.jobs.filter(job => job.can_stop).length)

async function append() {
  if (props.disabled || !answer.value.trim()) return
  const receipt = await props.guide({
    ...questionKey(props.question), command: 'guide', stop_epoch: props.epoch, message: answer.value,
  })
  if (receipt) {
    answer.value = ''
    queued.value = true
  }
}

function submit() {
  if (!props.disabled && answer.value.trim()) {
    emit('reply', { command: 'reply', ...questionKey(props.question), answer: answer.value })
  }
}
</script>

<template>
  <form @submit.prevent="submit" data-testid="reply-form">
    <div v-if="jobs.length" class="summary">
      <strong>补充原问题</strong>
      <span>已保留 {{ ready }} 项成果</span>
    </div>
    <small v-if="question.expert">{{ question.expert }} · 任务 #{{ question.task_id }} · 第 {{ question.attempt_no }} 次尝试</small>
    <label :for="'reply-' + questionId(question)">{{ question.text }}</label>
    <textarea :id="'reply-' + questionId(question)" v-model="answer" rows="3" required maxlength="32000"
      placeholder="请补充信息…" :readonly="disabled" />
    <div v-if="jobs.length" class="impact" role="status">
      <strong v-if="expired.length">操作 {{ expired.join('、') }} 已到期，回复不会重发原操作。</strong>
      {{ tracking ? '仍有 ' + tracking + ' 项正在跟踪。' : '' }}回复后将根据可用结果继续处理。
    </div>
    <div class="reply-actions">
      <span v-if="queued" role="status">指令已排队，仍需回答本问题。</span>
      <button v-if="guide" type="button" class="guide" :disabled="disabled || !answer.trim()" @click="append">仅追加指令</button>
      <button type="submit" :disabled="disabled || !answer.trim()">{{ jobs.length ? '回复并继续' : '提交回复' }}</button>
    </div>
  </form>
</template>

<style scoped>
form { margin: 12px 0 0 42px; padding: 16px; border: 1px solid #cce3da; background: #f5faf8; border-radius: 14px; }
label { display: block; margin: 0; white-space: pre-wrap; line-height: 1.6; font-size: 15px; }
textarea { width: 100%; padding: 10px; margin: 10px 0; border: 1px solid #c1d9d1; border-radius: 9px; resize: vertical; color: inherit; font: inherit; }
textarea:focus { outline: 2px solid var(--accent); }
small { color: var(--secondary); }
.summary { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; margin-bottom: 6px; }
.summary span { color: var(--accent); background: #dff1e9; padding: 2px 9px; border-radius: 20px; font-size: 13px; }
.impact { font-size: 14px; line-height: 1.6; margin-bottom: 12px; }
.impact strong { color: #92420e; }
.reply-actions { display: flex; justify-content: flex-end; gap: 8px; align-items: center; flex-wrap: wrap; }
.reply-actions span { margin-right: auto; font-size: 14px; }
.guide { background: white; color: var(--accent); border: 1px solid #c1d9d1; }
button { font-size: 14px; background: var(--accent); color: white; padding: 9px 16px; }
@media (max-width: 800px) { form { margin-left: 0; } }
</style>
