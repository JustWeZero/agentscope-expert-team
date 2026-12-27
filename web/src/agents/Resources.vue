<script setup>
import { computed } from 'vue'
import { X } from 'lucide-vue-next'
import { describe, findOption, reference } from './definition'

const props = defineProps({ title: String, options: Array })
const selected = defineModel()
const choices = computed(() => props.options.filter(option => !selected.value.some(ref =>
  props.title === '工具' ? ref.name === option.ref.name : reference(ref) === reference(option.ref))))
function add(event) {
  const choice = choices.value.find(option => reference(option.ref) === event.target.value)
  if (choice && selected.value.length < 32) selected.value = [...selected.value, choice.ref]
  event.target.value = ''
}
</script>

<template>
  <div class="resource">
    <label>
      {{ title }}<span>已选 {{ selected.length }} / 32</span>
      <select :aria-label="'添加' + title" :disabled="!choices.length || selected.length >= 32" @change="add">
        <option value="">{{ choices.length ? '选择' + title : options.length ? '已全部选择' : '暂无可用' + title }}</option>
        <option v-for="choice in choices" :key="reference(choice.ref)" :value="reference(choice.ref)">
          {{ describe(choice) }}
        </option>
      </select>
    </label>
    <ul v-if="selected.length">
      <li v-for="(ref, i) in selected" :key="reference(ref)">
        <span v-if="findOption(options, ref)">{{ describe(findOption(options, ref)) }}</span>
        <span v-else class="stale">{{ title }}已不可用</span>
        <button type="button" :aria-label="'移除第 ' + (i + 1) + ' 项' + title" @click="selected.splice(i, 1)"><X /></button>
      </li>
    </ul>
  </div>
</template>

<style scoped>
ul { list-style: none; margin: 8px 0 0; padding: 0; }
li { display: flex; align-items: center; justify-content: space-between; padding-left: 10px; font-size: 14px; border-bottom: 1px solid #e9eeed; }
li span { overflow-wrap: anywhere; }
li button { flex: none; }
li svg { height: 16px; width: 16px; }
</style>
