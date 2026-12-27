<script setup>
import { ref } from 'vue'
import { questionId, questionKey } from './key.js'

const props = defineProps({ question: Object, disabled: Boolean })
const emit = defineEmits(['reply'])
const answer = ref('')

function submit() {
  if (!props.disabled && answer.value.trim()) {
    emit('reply', { command: 'reply', ...questionKey(props.question), answer: answer.value })
  }
}
</script>

<template>
  <form @submit.prevent="submit" data-testid="reply-form">
    <label :for="'reply-' + questionId(question)">{{ question.text }}</label>
    <textarea :id="'reply-' + questionId(question)" v-model="answer" rows="3" required maxlength="32000"
      placeholder="请补充信息…" :readonly="disabled" />
    <button type="submit" :disabled="disabled || !answer.trim()">提交回复</button>
  </form>
</template>

<style scoped>
form { margin: 12px 0 0 42px; padding: 16px; border: 1px solid #cce3da; background: #f5faf8; border-radius: 14px; }
label { display: block; margin: 0; white-space: pre-wrap; line-height: 1.6; font-size: 15px; }
textarea { width: 100%; padding: 10px; margin: 10px 0; border: 1px solid #c1d9d1; border-radius: 9px; resize: vertical; color: inherit; font: inherit; }
textarea:focus { outline: 2px solid var(--accent); }
button { margin-left: auto; font-size: 14px; background: var(--accent); color: white; padding: 9px 16px; }
@media (max-width: 800px) { form { margin-left: 0; } }
</style>
