<script setup>
import { computed } from 'vue'
import { CircleAlert, Files } from 'lucide-vue-next'
import Results from '../results/Results.vue'
import { sourcesOf } from './sources'

const props = defineProps({ turn: Object, request: Function })
defineEmits(['expired'])
const partial = computed(() => props.turn.partial || props.turn.state === 'partial')
const failed = computed(() => !partial.value && (props.turn.failed || props.turn.state === 'failed'))
const sources = computed(() => sourcesOf(props.turn))
</script>

<template>
  <div role="region" aria-label="交付情况" class="delivery" :class="{ partial, failed }" data-testid="delivery" :data-root="turn.root_id">
    <h3 v-if="partial || failed"><CircleAlert />{{ partial ? '部分完成' : '未能交付' }}</h3>
    <h3 v-else-if="turn.unmet_requirements?.length"><CircleAlert />来源不可用</h3>
    <p v-if="failed && !sources.length">本次没有可用成果。</p>
    <ul v-if="turn.unmet_requirements?.length" aria-label="未满足项">
      <li v-for="(gap, index) of turn.unmet_requirements" :key="index">
        <strong v-if="!gap.reason.startsWith(gap.key + ' ')">{{ gap.key }}</strong>
        <span>{{ gap.reason }}</span>
        <p>下一步 · {{ gap.next_step }}</p>
      </li>
    </ul>
    <p v-if="partial && sources.length">此目标已结束。补件另开不会改变原记录。</p>
    <template v-if="sources.length">
      <h4><Files />交付来源</h4>
      <div v-for="item of sources" :key="[item.root_id, item.ref, item.version].join('/')"
        class="source" :data-ref="item.ref">
        <div>
          <strong>{{ item.key }}</strong>
          <small><template v-if="item.root_id !== turn.root_id">原目标 #{{ item.root_id }} · </template>任务 #{{ item.task_id }} · 尝试 {{ item.attempt_no }} · 成果 #{{ item.ref }} · 第 {{ item.version }} 版</small>
          <small v-for="file of item.files" :key="file.file_id + '/' + file.version">{{ file.name }} · 第 {{ file.version }} 版</small>
        </div>
        <Results :root="item.root_id" :reference="item" :request="request" @expired="$emit('expired')" />
      </div>
    </template>
  </div>
</template>

<style scoped>
.delivery { margin: 14px 0 12px 42px; padding: 14px 16px; border: 1px solid #d6e6e0; border-radius: 12px; color: #183732; font-size: 14px; line-height: 1.55; overflow-wrap: anywhere; }
.partial { background: #fffbf1; border-color: #edd9af; }
.failed { background: #fff7f5; border-color: #efd2cb; }
h3, h4, .source { display: flex; gap: 8px; align-items: center; margin: 0; }
h3 { font-size: 16px; color: #815118; }
.failed h3 { color: #9d3927; }
h4 { color: var(--accent); font-size: 14px; }
svg { height: 17px; width: 17px; }
ul { margin: 10px 0; padding: 0; list-style: none; }
li { margin-top: 8px; }
li strong { margin-right: 8px; }
p { margin: 6px 0; }
li p, small { color: #49645e; }
p + h4, ul + h4 { margin-top: 16px; }
.source { margin-top: 9px; padding-top: 9px; border-top: 1px solid #dee7e3; justify-content: space-between; flex-wrap: wrap; }
.source > div { min-width: 0; }
.source :deep(.result-open) { color: var(--accent); }
small { display: block; font-size: 13px; }
@media (max-width: 720px) { .delivery { margin-left: 0; } }
</style>
