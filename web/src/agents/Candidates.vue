<script setup>
import { computed, ref } from 'vue'
import { ArrowDown, ArrowUp, List, Network, Plus, Search, X } from 'lucide-vue-next'
import { describe, findOption, kinds, origins, reference, version } from './definition'
import Permissions from './Permissions.vue'

const props = defineProps({ name: String, options: Array })
const selected = defineModel()
const view = ref('canvas')
const query = ref('')
const nodes = computed(() => selected.value.map((ref, i) => ({ ref, i, option: findOption(props.options, ref) })))
const matches = computed(() => {
  const needle = query.value.trim().toLowerCase()
  const keys = new Set(selected.value.map(reference))
  return props.options.filter(option => !(option.protocol === 'A2A' && !option.ref.version) && !keys.has(reference(option.ref))
    && [describe(option), option.protocol, kinds[option.kind]?.name].join(' ').toLowerCase().includes(needle))
})

function move(index, shift) {
  const dest = index + shift
  if (dest < 0 || dest >= selected.value.length) return
  const [item] = selected.value.splice(index, 1)
  selected.value.splice(dest, 0, item)
}
</script>

<template>
  <div class="candidates">
    <div class="layout-switch">
      <h3>主管候选 <span aria-live="polite">{{ selected.length }} / 32</span></h3>
      <div class="segments" role="group" aria-label="候选视图">
        <button type="button" :aria-pressed="view === 'canvas'" @click="view = 'canvas'"><Network />画布</button>
        <button type="button" :aria-pressed="view === 'list'" @click="view = 'list'"><List />列表</button>
      </div>
    </div>
    <div :class="[view, { tree: nodes.length > 3 }]" data-testid="candidate-view">
      <strong v-if="view === 'canvas'" class="root"><Network />{{ name || '新主管' }}</strong>
      <ol v-if="nodes.length" aria-label="已选候选">
        <li v-for="{ ref, i, option } in nodes" :key="reference(ref)" @keydown.alt.up.prevent="move(i, -1)" @keydown.alt.down.prevent="move(i, 1)">
          <div class="node">
            <div class="details">
              <strong>{{ i + 1 }}. {{ option?.label || '候选已不可用' }}</strong>
              <p v-if="option">{{ option.kind === 'external' ? (option.protocol || 'MCP') + ' 外部专家' : kinds[option.kind]?.name }} · {{ origins[ref.origin] }} · {{ version(ref) }}</p>
              <details v-if="option">
                <summary>能力与范围</summary>
                <p v-if="option.kind === 'external'">允许技能或工具 · {{ option.tool_names.join('、') }}</p>
                <Permissions :summary="option" />
              </details>
            </div>
            <div class="actions">
              <button type="button" :aria-label="'上移候选 ' + (i+1)" :disabled="i === 0" @click="move(i, -1)"><ArrowUp /></button>
              <button type="button" :aria-label="'下移候选 ' + (i+1)" :disabled="i === nodes.length-1" @click="move(i, 1)"><ArrowDown /></button>
              <button type="button" :aria-label="'移除候选 ' + (i+1)" @click="selected.splice(i, 1)"><X /></button>
            </div>
          </div>
        </li>
      </ol>
      <p v-else class="no-candidates">从下方选择专家，安排候选顺序。</p>
    </div>
    <p class="explanation" v-if="view === 'list' && nodes.length">聚焦候选后，按 Alt + ↑ 或 Alt + ↓ 调整顺序。</p>
    <div class="search-box"><Search /><input type="search" aria-label="搜索候选" placeholder="按名称、类型或来源搜索候选" v-model="query" @keydown.enter.prevent /></div>
    <ul v-if="matches.length" aria-label="可选专家">
      <li v-for="option in matches" :key="reference(option.ref)">
        <div class="details">
          <strong>{{ option.label }}</strong>
          <p>{{ option.kind === 'external' ? (option.protocol || 'MCP') + ' 外部专家' : kinds[option.kind]?.name }} · {{ origins[option.ref.origin] }} · {{ version(option.ref) }}</p>
          <details>
            <summary>能力与范围</summary>
            <p v-if="option.kind === 'external'">允许技能或工具 · {{ option.tool_names.join('、') }}</p>
                <Permissions :summary="option" />
          </details>
        </div>
        <button type="button" class="add" :disabled="nodes.length >= 32" :aria-label="'加入候选 ' + option.label"
          @click="selected.push(option.ref)"><Plus />加入</button>
      </li>
    </ul>
    <p v-else class="explanation">{{ !options.length ? '暂无候选。请先创建专家，或联系管理员获取使用权限。' : query ? '未找到可添加的候选。' : '已加入全部可用专家。' }}</p>
  </div>
</template>

<style scoped>
.layout-switch, .actions, ul li, .list .node { display: flex; gap: 8px; justify-content: space-between; align-items: center; }
.layout-switch { flex-wrap: wrap; margin-bottom: 14px; }
h3 span, .details p { font-size: 13px; color: var(--secondary); font-weight: 400; }
.details p { margin-top: 5px; }
.canvas { background: radial-gradient(#dbe8e4 1px, transparent 1px) 0 0 / 14px 14px, #f5f9f8; border: 1px solid #d7e6e1; border-radius: 12px; padding: 18px; }
.root { display: flex; justify-content: center; align-items: center; gap: 9px; margin: auto; width: fit-content; max-width: 100%; padding: 12px 20px; border-radius: 10px; background: var(--accent); color: white; overflow-wrap: anywhere; }
ul, ol { list-style: none; padding: 0; margin: 0; }
.canvas ol { position: relative; display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 175px),1fr)); gap: 13px; padding-top: 24px; }
.canvas li { position: relative; }
.canvas ol::before, .canvas li::before { content: ''; position: absolute; background: #96bdb0; width: 1px; height: 12px; top: 0; left: 50%; }
.canvas li::before { top: -12px; }
.canvas li::after { content: ''; position: absolute; background: #96bdb0; height: 1px; top: -12px; left: -7px; right: -7px; }
.canvas li:first-child::after { left: 50%; }
.canvas li:last-child::after { right: 50%; }
.canvas.tree ol { display: flex; flex-direction: column; }
.canvas.tree .root { margin-left: 0; }
.canvas.tree ol { padding-left: 26px; }
.canvas.tree ol::before, .canvas.tree li::after { display: none; }
.canvas.tree li::before { width: 12px; height: 1px; left: -12px; top: 22px; }
.canvas.tree li::after { display: block; left: -12px; top: -24px; bottom: -13px; width: 1px; height: auto; }
.canvas.tree li:last-child::after { bottom: auto; height: 47px; }
@media (max-width: 650px) {
  .canvas ol { grid-template-columns: 1fr; }
  .canvas:not(.tree) li::after { display: none; }
}
.canvas .node { border: 1px solid #cfe1da; border-radius: 10px; padding: 12px; background: white; }
.canvas .actions { justify-content: flex-end; margin-top: 8px; }
.actions { gap: 2px; }
.actions svg { width: 16px; height: 16px; }
.details { min-width: 0; overflow-wrap: anywhere; }
.details strong { font-size: 15px; }
summary { color: var(--accent); font-size: 13px; padding: 8px 0; cursor: pointer; }
ul li, .list li { padding: 12px 1px; border-bottom: 1px solid #e2ebe8; flex-wrap: wrap; }
.list .node { flex-wrap: wrap; }
.search-box { margin-top: 17px; }
.add { color: var(--accent); flex: none; }
.no-candidates { color: var(--secondary); text-align: center; padding: 18px 0 0; font-size: 14px; }
</style>
