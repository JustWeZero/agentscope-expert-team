<script setup>
import { computed, ref } from 'vue'
import { BookOpen, LoaderCircle } from 'lucide-vue-next'
import { zipContent } from './SkillZip.js'

const props = defineProps({
  request: Function, run: Function, afterInstall: Function, disabled: Boolean,
  packages: Array, zip: Boolean, shared: Boolean,
})
const emit = defineEmits(['edit'])
const base = 'settings/capabilities/skills/'
const repository = ref('')
const branch = ref('')
const tree = ref(null)
const query = ref('')
const file = ref(null)
const preview = ref(null)
const selected = ref([])
const load = ref('lazy')
const paths = computed(() => {
  const term = query.value.trim().toLowerCase()
  return tree.value.paths.filter(path => path.toLowerCase().includes(term))
})
const existing = computed(() => new Set(props.packages.map(item => item.name)))

const chosen = computed(() => preview.value?.skills.filter(skill => selected.value.includes(skill.path)) || [])
const duplicates = computed(() => {
  const seen = new Set()
  const repeated = new Set()
  for (const { name } of preview.value?.skills || []) {
    if (seen.has(name)) repeated.add(name)
    seen.add(name)
  }
  return repeated
})
const conflict = computed(() => new Set(chosen.value.map(skill => skill.name)).size !== chosen.value.length)
const available = computed(() => (preview.value?.skills || []).filter(skill => !existing.value.has(skill.name)))

const unambiguous = computed(() => available.value.filter(skill => !duplicates.value.has(skill.name)))
const allSelected = computed(() => unambiguous.value.every(skill => selected.value.includes(skill.path)))
function selectAll() {
  selected.value = [...new Set([...selected.value, ...unambiguous.value.map(skill => skill.path)])]
}

function clear() {
  preview.value = null
  selected.value = []
  emit('edit')
}

function reset() {
  clear()
  tree.value = null
  query.value = ''
}

function browse() {
  reset()
  props.run(async () => {
    tree.value = await props.request(base + 'repository', {
      repository: repository.value.trim(), ref: branch.value.trim() || undefined,
    })
  })
}

function inspect(path) {
  clear()
  props.run(async () => {
    const source = props.zip
      ? { content: await zipContent(file.value) }
      : { repository: tree.value.repository, commit: tree.value.commit, path }
    const { skills } = await props.request(base + 'preview', source)
    if (!skills.length) throw new Error('没有找到可安装的 SKILL.md。')
    preview.value = { source, skills }
    selectAll()
    load.value = 'lazy'
  })
}

function install() {
  props.run(async () => {
    const selections = chosen.value.map(({ path, fingerprint }) => ({ path, fingerprint, load: load.value }))
    const batch = selections.length > 1
    try {
      const result = await props.request(base + 'install', {
        ...preview.value.source, ...(batch ? { selections } : selections[0]),
      })
      await props.afterInstall(batch ? result.packages : [result])
    } catch (error) {
      if (error.code === 'source_changed') clear()
      throw error
    }
  })
}
</script>

<template>
  <fieldset :disabled="disabled" class="import">
    <legend>{{ zip ? '从本地 ZIP 安装 Skill' : '从 GitHub 公开仓库安装 Skill' }}</legend>
    <p v-if="zip">自动识别各目录和内嵌 ZIP 里的 SKILL.md。完整保留脚本和资源，安装时不执行脚本。</p>
    <p v-else>仓库安装仅导入 SKILL.md。如需脚本和资源，请从 ZIP 安装。</p>
    <form v-if="zip" @submit.prevent="inspect()">
      <label>Skill ZIP 文件
        <input type="file" accept=".zip,application/zip" required @change="file = $event.target.files[0]; clear()" />
      </label>
      <div class="row">
        <p>最大 4 MiB · 最多 32 个 Skill · 支持 3 层内嵌 ZIP</p>
        <button v-if="!preview" class="solid" :disabled="!file">预览 Skill</button>
      </div>
    </form>
    <template v-else>
      <form class="repo" @submit.prevent="browse">
        <label>GitHub 仓库
          <input v-model="repository" required maxlength="180" placeholder="owner/repo 或 GitHub 仓库网址"
            autocomplete="off" spellcheck="false" @input="reset" />
        </label>
        <label>分支或标签（可选）
          <input v-model="branch" maxlength="255" placeholder="默认分支" spellcheck="false" @input="reset" />
        </label>
        <button class="solid" :disabled="!repository.trim()">浏览仓库</button>
      </form>
      <template v-if="tree">
        <div class="row">
          <p>{{ tree.repository }} · <code :title="tree.commit">{{ tree.commit.slice(0, 8) }}</code></p>
          <p>{{ tree.paths.length }} 项 Skill</p>
        </div>
        <p v-if="!tree.paths.length">该版本没有找到 SKILL.md，请检查仓库或分支。</p>
        <template v-else>
          <input v-model="query" type="search" aria-label="搜索路径" placeholder="搜索路径" @input="clear" />
          <p v-if="!paths.length">没有匹配的路径。</p>
          <div v-else class="choices">
            <button v-for="path in paths" :key="path" :aria-pressed="preview?.skills[0].path === path" @click="inspect(path)">
              <BookOpen />{{ path }}
            </button>
          </div>
        </template>
      </template>
    </template>
    <p v-if="disabled" role="status" class="busy">
      <LoaderCircle class="spinner" />{{ preview ? '正在安装…' : zip || tree ? '正在预览…' : '正在读取仓库…' }}
    </p>
    <template v-if="preview">
      <template v-if="zip">
        <div v-if="preview.skills.length > 1" class="row">
          <strong>已选 {{ chosen.length }} / {{ preview.skills.length }} 个 Skill</strong>
          <button v-if="available.length && (unambiguous.length || selected.length)" class="toggle"
            @click="allSelected ? selected = [] : selectAll()">
            {{ allSelected ? '取消全选' : duplicates.size ? '选择无冲突项' : '全选' }}
          </button>
        </div>
        <p v-if="duplicates.size" class="warning">同名 Skill 请按来源路径选择其中一项。</p>
        <div class="candidates">
          <article v-for="skill in preview.skills" :key="skill.path" :class="{ picked: selected.includes(skill.path) }">
            <label>
              <input v-model="selected" type="checkbox" :value="skill.path" :disabled="existing.has(skill.name)" />
              <strong>{{ skill.name }}</strong>
              <small v-if="existing.has(skill.name)">已安装</small>
              <small v-else-if="duplicates.has(skill.name)">同名</small>
            </label>
            <p>{{ skill.description }}</p>
            <p class="path">{{ skill.path }}</p>
            <details>
              <summary>{{ skill.files.length }} 个文件 · {{ Math.ceil(skill.size / 1024) }} KiB</summary>
              <code v-for="path in skill.files" :key="path">{{ path }}</code>
            </details>
          </article>
        </div>
      </template>
      <div v-else class="summary">
        <strong>{{ preview.skills[0].name }}</strong>
        <p>{{ preview.skills[0].description }}</p>
      </div>
      <p v-if="!available.length" role="alert" class="warning">你已有同名能力包，无法重复安装。</p>
      <p v-else-if="conflict" role="alert" class="warning">同名 Skill 只能选一个，请取消重复项。</p>
      <p v-else class="scope">{{ shared
        ? (zip ? '安装后立即发布，公共空间所有成员均可下载全部文件。请先移除密钥和隐私信息。'
          : '安装后立即发布，公共空间所有成员都能使用此 Skill。')
        : '安装后立即发布，仅自己可用。' }}</p>
      <div class="row">
        <label class="load">加载方式
          <select v-model="load">
            <option value="lazy">按需</option>
            <option value="preload">预加载</option>
          </select>
        </label>
        <button class="solid" :disabled="!chosen.length || conflict" @click="install">
          {{ chosen.length > 1 ? '安装并发布 ' + chosen.length + ' 个 Skill' : '安装 Skill' }}
        </button>
      </div>
    </template>
  </fieldset>
</template>

<style scoped>
.import, form, label { display: grid; min-width: 0; grid-template-columns: minmax(0, 1fr); gap: 10px; margin: 0; }
.import { border: 0; padding: 0; }
legend { padding: 0 0 4px; font-size: 16px; font-weight: 600; }
p { color: var(--secondary); font-size: 13px; }
label { gap: 5px; font-size: 14px; }
input, select {
  min-width: 0;
  height: 38px;
  border: 1px solid var(--border);
  border-radius: 8px;
  background: white;
  padding: 0 10px;
  font: inherit;
  font-weight: 400;
  color: inherit;
}
input::placeholder { font-size: 13px; }
input[type=file] { height: auto; padding: 12px; border-style: dashed; background: #f7fbfa; }
input::file-selector-button { border: 1px solid var(--border); border-radius: 7px; padding: 7px 12px; background: white; color: var(--accent); margin-right: 10px; cursor: pointer; }
input:focus-visible, select:focus-visible, button:focus-visible { outline: 2px solid var(--accent); outline-offset: -2px; }
.repo { grid-template-columns: minmax(0, 2fr) minmax(0, 1fr) auto; align-items: end; }
.row, .load, .busy { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.row { justify-content: space-between; }
button { min-height: 38px; padding: 6px 12px; border-radius: 8px; }
button:disabled { opacity: .55; cursor: default; }
.solid { color: white; background: var(--accent); font-weight: 600; }
.solid:enabled:hover { background: #005c50; }
.choices { max-height: min(24vh, 200px); overflow-y: auto; border: 1px solid var(--border); border-radius: 10px; }
.choices button { display: flex; width: 100%; align-items: center; justify-content: start; text-align: left; padding: 8px 12px; overflow-wrap: anywhere; cursor: pointer; }
.choices button:hover, .choices button[aria-pressed=true] { color: var(--accent); background: #edf7f4; }
.toggle, summary { color: var(--accent); cursor: pointer; }
.toggle { min-height: 30px; padding: 2px 6px; }
.toggle:enabled:hover { background: #edf7f4; }
.candidates { display: grid; gap: 8px; max-height: min(42vh, 410px); overflow-y: auto; }
article { min-width: 0; border: 1px solid var(--border); border-radius: 10px; padding: 10px 12px; }
article.picked { border-color: #aed3ca; background: #f6fbf9; }
article label { display: flex; justify-content: flex-start; gap: 8px; align-items: center; cursor: pointer; }
article small { flex: none; margin-left: auto; color: #914110; }
article input { flex: none; width: 16px; height: 16px; margin: 0; accent-color: var(--accent); }
article p, details { margin: 3px 0 0 24px; }
.path, details { font-size: 12px; }
details code { display: block; margin-top: 3px; }
.summary { padding: 12px; border: 1px solid #aed3ca; background: #f6fbf9; border-radius: 10px; }
.summary p { margin-top: 4px; white-space: pre-line; }
.scope { color: var(--accent); font-weight: 600; }
.warning { color: #914110; }
@media (max-width: 570px) {
  .candidates { max-height: 36vh; }
  .repo { grid-template-columns: minmax(0, 1fr) auto; }
  .repo label:first-child { grid-column: 1 / -1; }
}
</style>
