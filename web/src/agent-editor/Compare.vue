<script setup>
import { computed, ref } from 'vue'
import { describeTeam } from '../team/settings'
import { describe, findOption, origins, version } from '../agents/definition'

const props = defineProps({ other: Object, local: Object, options: Object, base: Object })
const emit = defineEmits(['merge'])
const labels = {
  name: '名称', responsibilities: '职责', instructions: '提示词', input_description: '输入说明',
  output_description: '输出说明', model: '模型', connection: '外部连接', tools: '工具', skills: 'Skill',
  candidates: '候选顺序', team: '团队约束', limits: '执行限制', is_default: '默认主管',
}
const different = (a, b) => JSON.stringify(a) !== JSON.stringify(b)
const fields = computed(() => Object.keys(labels).filter(key => different(props.other[key], props.local[key])))
const localFields = ref(props.base ? fields.value.filter(key => different(props.base[key], props.local[key])) : [])

function resource(options, ref) {
  if (!ref) return '未绑定'
  const option = findOption(options, ref)
  if (!option) return [origins[ref.origin], ref.name || '#' + ref.id, version(ref), '不可用'].filter(Boolean).join(' · ')
  return describe(option) + (ref.id && !option.package_source ? ' #' + ref.id : '')
}

function text(key, value) {
  if (key === 'team') return describeTeam(value, ref => resource(props.options.candidates, ref))
  if (key === 'limits') return '最大输出 ' + (value.max_output_tokens ?? '沿用模型设置')
    + '\n超时 ' + (value.timeout_seconds ? value.timeout_seconds + ' 秒' : '沿用默认值')
  if (key === 'is_default') return value ? '是' : '否'
  if (key === 'model' || key === 'connection') return resource(props.options[key + 's'], value)
  if (Array.isArray(value)) return value.map(ref => resource(props.options[key], ref)).join('\n') || '未选择'
  return value || '未填写'
}

function merge() {
  const content = { ...props.other }
  for (const key of localFields.value) content[key] = props.local[key]
  emit('merge', content)
}
</script>

<template>
  <div aria-label="比较内容" class="differences">
    <p v-if="!fields.length" class="explanation">两份内容一致。</p>
    <p v-else-if="base" class="explanation">已勾选你修改过的字段。合并时保留勾选项的本地内容，其余采用最新稿。</p>
    <section v-for="key of fields" :key="key">
      <h4>{{ labels[key] }}</h4>
      <div class="values">
        <div><strong>{{ base ? '最新稿' : '发布版' }}</strong>{{ text(key, other[key]) }}</div>
        <div><strong>{{ base ? '本地稿' : '当前草稿' }}</strong>{{ text(key, local[key]) }}</div>
      </div>
      <label v-if="base"><input type="checkbox" v-model="localFields" :value="key" />保留我的{{ labels[key] }}</label>
    </section>
    <button v-if="base" class="solid" type="button" @click="merge">按选择合并到草稿</button>
  </div>
</template>

<style scoped>
section { max-width: none; }
h4 { margin: 16px 0 8px; font-size: 14px; }
.values { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
.values > div { min-width: 0; padding: 12px; background: #f4f6f8; border-radius: 9px; font-size: 14px; line-height: 1.6; white-space: pre-wrap; overflow-wrap: anywhere; }
.values > div:last-child { background: #eef7f3; }
strong { display: block; margin-bottom: 4px; font-size: 13px; color: var(--secondary); }
section label { margin-top: 8px; justify-content: flex-start; }
input[type=checkbox] { flex: none; width: 17px; height: 17px; margin: 0; accent-color: var(--accent); }
input:focus-visible { outline: 2px solid var(--accent); outline-offset: 3px; }
button { margin: 22px 0 0 auto; }
@media (max-width: 590px) { .values { grid-template-columns: 1fr; } }
</style>
