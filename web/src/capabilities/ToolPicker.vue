<script setup>
import { computed, ref } from 'vue'

const props = defineProps({ tools: Array, disabled: Boolean, count: Number })
const query = ref('')
const visible = computed(() => {
  const term = query.value.trim().toLowerCase()
  return props.tools.filter(t => (t.name + ' ' + t.description).toLowerCase().includes(term))
})
const all = computed(() => visible.value.every(tool => tool.include))

function toggleVisible() {
  const include = !all.value
  for (const tool of visible.value) tool.include = include
}
</script>

<template>
  <fieldset :disabled="disabled">
    <legend>只读工具 · 已选 {{ count }} / {{ tools.length }}</legend>
    <div v-if="tools.length > 1" class="filter">
      <input v-model="query" type="search" aria-label="搜索工具" placeholder="搜索工具名称或说明" @keydown.enter.prevent />
      <button type="button" :disabled="!visible.length" @click="toggleVisible">
        {{ all && visible.length ? '取消全选' : '全选' }}{{ query.trim() ? '匹配项' : '' }}
      </button>
    </div>
    <p v-if="!visible.length">没有匹配的工具。</p>
    <p v-if="tools.length > 32" :class="{ limit: count > 32 }">每个包最多选择 32 个工具。</p>
    <p>返回字段用逗号分隔。留空时，模型看不到该工具的结果字段。</p>
    <div v-for="tool in visible" :key="tool.name" class="tool" :class="{ chosen: tool.include }">
      <label class="check"><input v-model="tool.include" type="checkbox" />{{ tool.name }}</label>
      <p v-if="tool.description">{{ tool.description }}</p>
      <div v-if="tool.include" class="options">
        <label>加载方式
          <select v-model="tool.load">
            <option value="lazy">按需</option><option value="preload">预加载</option>
          </select>
        </label>
        <label>允许返回的字段<input v-model="tool.fields" placeholder="status, number" /></label>
      </div>
    </div>
  </fieldset>
</template>

<style scoped>
fieldset { min-width: 0; border: 0; margin: 18px 0 0; padding: 0; }
legend { padding: 0; font-weight: 600; }
p { color: var(--secondary); font-size: 13px; margin-top: 6px; }
.limit { color: #a63227; }
.filter, .check { display: flex; align-items: center; gap: 8px; }
.filter, .options { margin-top: 10px; }
button { flex: none; min-height: 36px; color: var(--accent); }
button:hover { background: #edf5f2; }
.tool { padding: 12px 14px; border: 1px solid #dfe8e6; margin-top: 10px; border-radius: 10px; }
.chosen { background: #f6fbf9; border-color: #aed3ca; }
.options { display: grid; grid-template-columns: 1fr 2fr; gap: 12px; }
label { margin: 0; min-width: 0; font-size: 13px; color: #42615a; }
.options label { display: grid; grid-template-columns: minmax(0, 1fr); gap: 5px; font-weight: 500; }
.check { justify-content: flex-start; cursor: pointer; color: #142b30; font-size: 14px; }
input[type=checkbox] { flex: none; width: 16px; height: 16px; margin: 0; accent-color: var(--accent); cursor: pointer; }
input:not([type=checkbox]), select {
  width: 100%;
  height: 36px;
  min-width: 0;
  padding: 0 9px;
  font: inherit;
  color: inherit;
  font-weight: 400;
  border: 1px solid var(--border);
  border-radius: 8px;
  background: white;
}
input::placeholder { font-size: 13px; }
input:focus-visible, select:focus-visible { outline: 2px solid var(--accent); outline-offset: 1px; }
@media (max-width: 480px) {
  .options { grid-template-columns: minmax(0, 1fr); }
}
</style>
