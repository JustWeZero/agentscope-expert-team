<script setup>
import { computed } from 'vue'
import { Plus, Trash2 } from 'lucide-vue-next'
import { describe, findOption, reference } from '../agents/definition'
import { budgets, newTeam } from './settings'

const team = defineModel()
const props = defineProps({ selected: Array, options: Array })
const choices = computed(() => props.selected.filter(ref => ref.version != null)
  .map(ref => findOption(props.options, ref)).filter(Boolean))
const fields = text => text.split(/[,，、\n]/).map(x => x.trim()).filter(Boolean)
const tools = step => findOption(choices.value, step.candidate)?.tool_names ?? []

function addStep() {
  const steps = team.value.steps
  let n = steps.length + 1
  while (steps.some(s => s.key === '步骤 ' + n)) n++
  steps.push({
    key: '步骤 ' + n, candidate: choices.value[steps.length % choices.value.length].ref,
    required: true, depends_on: [], read_only: false, allowed_tools: null,
    input_fields: [], output_fields: [], required_files: [],
  })
}

function rename(step, key) {
  const previous = step.key
  step.key = key.trim()
  for (const s of team.value.steps) s.depends_on = s.depends_on.map(k => k === previous ? step.key : k)
}

function assign(step, key) {
  step.candidate = choices.value.find(item => reference(item.ref) === key).ref
  step.allowed_tools = []
}

function blocked(step) {
  return team.value.steps.some(s => s.depends_on.includes(step.key))
}
</script>

<template>
  <div data-panel="team" class="team">
    <div class="row">
      <h3>调度模式</h3>
      <div class="segments">
        <button type="button" :aria-pressed="team?.mode === 'autonomous'" @click="team = team ? { ...team, mode: 'autonomous' } : newTeam()">自主调度</button>
        <button type="button" :aria-pressed="team?.mode !== 'autonomous'" :disabled="!!(team?.steps.length || team?.common_conditions.length)"
          @click="team = { ...(team || newTeam()), mode: 'summary_only' }">只读汇总</button>
      </div>
    </div>
    <p v-if="team?.mode !== 'autonomous'" class="explanation">仅按要求汇总已有成果，不委派任务或调用工具。</p>
    <template v-else>
      <p class="explanation">发布后固定候选版本和约束。每次委派都要重新核对授权。切换到只读汇总前，请清空步骤和共同条件。</p>
      <details class="limits" open>
        <summary>执行规则</summary>
        <p class="explanation">同一目标最多并行 4 个任务。只有主管可以向直属专家派工，专家不能继续委派。执行步数和主动执行时间不限。</p>
        <div class="grid">
          <label v-for="([title, , max], key) in budgets" :key="key">{{ title }}
            <input required type="number" :min="key === 'retries' ? 0 : 1" :max="max" step="1" v-model.number="team.budget[key]" />
          </label>
        </div>
      </details>
      <label>共同条件
        <input :value="team.common_conditions.join('，')" @change="team.common_conditions = fields($event.target.value)"
          placeholder="所有步骤必须相同的输入字段，多个用逗号分隔" />
      </label>
      <div class="row">
        <h3>步骤与交付要求</h3>
        <button type="button" class="add" @click="addStep" :disabled="!choices.length"><Plus />添加步骤</button>
      </div>
      <p class="explanation" v-if="!choices.length">在候选编排中选择已发布的专家，即可安排步骤。</p>
      <p class="explanation" v-else>未设步骤时由主管从候选中安排。添加后仅可按这些步骤派工。输入和输出字段用逗号分隔。</p>
      <article v-for="(step, i) in team.steps" :key="i">
        <div class="row">
          <strong>第 {{ i + 1 }} 步</strong>
          <label><input type="checkbox" v-model="step.required" />必须交付</label>
          <label><input type="checkbox" v-model="step.read_only" />只读</label>
          <button type="button" :aria-label="'移除步骤 ' + (i+1)" :disabled="blocked(step)" @click="team.steps.splice(i, 1)"><Trash2 /></button>
        </div>
        <div class="pair">
          <label>步骤名称
            <input required maxlength="80" :value="step.key" @change="rename(step, $event.target.value)" />
          </label>
          <label>执行专家
            <select required :value="findOption(choices, step.candidate) ? reference(step.candidate) : ''" @change="assign(step, $event.target.value)">
              <option value="" disabled>请重新选择候选</option>
              <option v-for="opt in choices" :key="reference(opt.ref)" :value="reference(opt.ref)">{{ describe(opt) }}</option>
            </select>
          </label>
        </div>
        <p role="alert" v-if="team.steps.some(other => other !== step && other.key === step.key)">步骤名称不能重复。</p>
        <p v-if="blocked(step)" class="explanation">其他步骤依赖这一步，解除关联后才能移除。</p>
        <div v-if="i || step.depends_on.length" class="checks">
          <strong>等待成果</strong>
          <label v-for="s in team.steps.filter((s, j) => j < i || step.depends_on.includes(s.key))" :key="s.key">
            <input type="checkbox" v-model="step.depends_on" :value="s.key" />{{ s.key }}
          </label>
        </div>
        <div class="checks">
          <strong>可用工具</strong>
          <label><input type="checkbox" :checked="step.allowed_tools == null" @change="step.allowed_tools = $event.target.checked ? null : []" />继承专家授权</label>
          <template v-if="step.allowed_tools != null">
            <label v-for="name in tools(step)" :key="name"><input v-model="step.allowed_tools" type="checkbox" :value="name" />{{ name }}</label>
            <span v-if="!step.allowed_tools.length">已禁用全部工具</span>
          </template>
        </div>
        <div class="pair">
          <label>必需输入<input :value="step.input_fields.join('，')" @change="step.input_fields = fields($event.target.value)" /></label>
          <label>必需输出<input :value="step.output_fields.join('，')" @change="step.output_fields = fields($event.target.value)" /></label>
        </div>
        <p v-if="findOption(choices, step.candidate)?.protocol === 'A2A'" class="explanation">
          向该技能发送附件时，需在连接中授权文件，在必需输入填 files，并让主管用该字段指定本轮选中的一个完整文件名。同名文件会拒绝发送。
        </p>
        <div v-for="(file, index) in step.required_files" :key="index" class="file">
          <label>文件名<input required maxlength="80" v-model.trim="file.name" /></label>
          <label>必须包含的内容<textarea rows="2" placeholder="每行一项" :value="file.must_contain.join('\n')" @change="file.must_contain = $event.target.value.split('\n').filter(Boolean)" /></label>
          <button type="button" :aria-label="'移除文件 ' + (index+1)" @click="step.required_files.splice(index, 1)"><Trash2 /></button>
        </div>
        <button type="button" class="add" :disabled="step.required_files.length >= 16" @click="step.required_files.push({ name: '', must_contain: [] })"><Plus />添加必需文件</button>
      </article>
    </template>
  </div>
</template>

<style scoped>
.row, .checks { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; }
.row { justify-content: space-between; margin-top: 8px; }
.row h3, .row label, .checks label { margin: 0; }
article, .limits { display: block; margin: 14px 0; border: 1px solid #dbe5e1; border-radius: 12px; padding: 14px 18px; }
article .row { margin: 0; border-bottom: 1px solid #dee9e6; padding-bottom: 10px; }
strong, summary { font-size: 14px; font-weight: 650; }
summary { cursor: pointer; }
.grid, .pair, .file { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%,150px),1fr)); gap: 0 16px; }
.file { grid-template-columns: minmax(0, 1fr) minmax(0, 2fr) auto; align-items: center; }
.checks, .row label { font-size: 13px; }
.checks { padding-top: 14px; }
.team input[type=checkbox] { flex: none; width: 16px; height: 16px; margin: 0; accent-color: var(--accent); }
.row label, .checks label { display: flex; flex-direction: row; align-items: center; gap: 7px; }
.add { color: var(--accent); margin-top: 10px; }
[role=alert] { color: #9d3824; }
.team svg { width: 16px; height: 16px; }
@media (max-width: 550px) {
  .file { grid-template-columns: 1fr; }
  .team article { padding: 12px; }
}
</style>
