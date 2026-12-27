<script setup>
import { computed } from 'vue'
import { ChevronRight, Search, Users } from 'lucide-vue-next'
import { kinds, origins, version } from './definition'

const props = defineProps({ items: Array, busy: Boolean, shared: Boolean })
const emit = defineEmits(['select'])
const filters = defineModel()
const duplicates = computed(() => {
  const counts = new Map()
  for (const { name } of props.items) counts.set(name, (counts.get(name) || 0) + 1)
  return counts
})
const visible = computed(() => {
  const { query, origin, kind } = filters.value
  const keyword = query.trim().toLowerCase()
  return props.items.filter(row => (!origin || origin === row.origin) && (!kind || kind === row.kind)
    && row.name.toLowerCase().includes(keyword))
})
</script>

<template>
  <div class="agent-body">
    <div class="filters">
      <div class="search-box">
        <Search aria-hidden="true" />
        <input type="search" aria-label="搜索智能体" placeholder="搜索智能体名称" v-model="filters.query" />
      </div>
      <span v-if="shared" class="source">空间共享</span>
      <select v-else v-model="filters.origin" aria-label="来源">
        <option value="">全部来源</option>
        <option v-for="(title, key) in origins" :key="key" :value="key">{{ title }}</option>
      </select>
      <select v-model="filters.kind" aria-label="智能体类型">
        <option value="">全部类型</option>
        <option v-for="(kind, key) in shared ? {native: kinds.native, supervisor: kinds.supervisor} : kinds" :key="key" :value="key">{{ kind.name }}</option>
      </select>
    </div>
    <ul v-if="visible.length" aria-label="智能体目录">
      <li v-for="row in visible" :key="[row.origin, row.id, row.version].join('/')">
        <button :disabled="busy" @click="emit('select', row)">
          <span class="agent-icon"><component :is="kinds[row.kind].icon" aria-hidden="true" /></span>
          <span class="title">
            <strong>{{ row.name }}<small v-if="duplicates.get(row.name) > 1"> #{{ row.id }}</small></strong>
            <span>{{ kinds[row.kind].name }} · {{ origins[row.origin] }}{{ !row.can_edit ? ' · 只读' : '' }}</span>
          </span>
          <span class="state">{{ row.can_edit ? '草稿 · 修订 ' + row.revision : (row.status === 'disabled' ? '已停用' : row.available === false ? '依赖不可用' : '已发布') + ' · ' + version(row) }}</span>
          <ChevronRight aria-hidden="true" />
        </button>
      </li>
    </ul>
    <div v-else-if="items.length" class="agent-empty">
      <p>没有符合条件的智能体。</p>
      <button @click="filters = { query: '', kind: '', origin: '' }">清除筛选</button>
    </div>
    <div v-else class="agent-empty">
      <Users aria-hidden="true" />
      <h3>当前空间暂无智能体</h3>
      <p v-if="shared">可新建主管和原生专家。发布后，空间成员可以直接使用。</p>
      <p v-else>新建主管、原生专家或外部专家。个人草稿仅对你可见。</p>
    </div>
  </div>
</template>

<style scoped>
.source { align-self: center; text-align: center; color: var(--secondary); }
.filters { display: grid; gap: 10px; grid-template-columns: minmax(0, 1fr) 148px 148px; }
ul { padding: 0; margin: 20px 0 0; list-style: none; }
li + li { border-top: 1px solid #e3ece9; }
li button { width: 100%; display: grid; grid-template-columns: auto minmax(0, 1fr) auto auto; padding: 17px 12px; text-align: left; gap: 14px; }
.agent-icon { display: grid; place-items: center; width: 44px; height: 44px; border-radius: 12px; background: #e6f6f0; color: var(--accent); }
.title { display: grid; gap: 6px; min-width: 0; overflow-wrap: anywhere; }
.title span, .state { font-size: 13px; color: var(--secondary); }
.state { padding: 5px 9px; border-radius: 6px; background: #eff5f3; }
.agent-empty button { color: var(--accent); }
@media (max-width: 620px) {
  .filters { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .search-box { grid-column: 1/-1; }
  li button { grid-template-columns: auto minmax(0, 1fr) auto; padding: 15px 0; gap: 8px; }
  .agent-icon { width: 36px; height: 36px; }
  .state { grid-row: 2; grid-column: 2; justify-self: start; }
}
</style>
