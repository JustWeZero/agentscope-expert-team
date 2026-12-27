<script setup>
import { reactive } from 'vue'

defineProps({ busy: Boolean })
const emit = defineEmits(['save'])
const skill = reactive({ name: '', description: '', text: '', load: 'lazy' })
</script>

<template>
  <form class="agent-body" @submit.prevent="emit('save', { ...skill })">
    <h3>共享操作说明</h3>
    <p class="explanation">添加后可在空间智能体的资源中绑定。请勿填入凭据或个人信息。</p>
    <label>Skill 名称
      <input required v-model="skill.name" maxlength="64" pattern="[A-Za-z0-9_\-]{1,64}"
        title="使用英文字母、数字、下划线或连字符" placeholder="例如 report_summary" />
    </label>
    <label>用途说明<input required v-model="skill.description" maxlength="512" /></label>
    <label>加载方式
      <select v-model="skill.load">
        <option value="lazy">按需加载</option>
        <option value="preload">随任务加载</option>
      </select>
    </label>
    <label>操作说明<textarea required v-model="skill.text" rows="8" maxlength="32768"></textarea></label>
    <button class="solid" :disabled="busy || !skill.text.trim()">添加到空间</button>
  </form>
</template>

<style scoped>
button { margin-top: 20px; }
</style>
