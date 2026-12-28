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
const selected = ref(null)
const load = ref('lazy')
const paths = computed(() => {
  const term = query.value.trim().toLowerCase()
  return tree.value.paths.filter(path => path.toLowerCase().includes(term))
})
const existing = computed(() => new Set(props.packages.map(item => item.name)))

function clear() {
  preview.value = selected.value = null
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
      ? { content: await zipContent(file.value, 4096) }
      : { repository: tree.value.repository, commit: tree.value.commit, path }
    const { skills } = await props.request(base + 'preview', source)
    if (!skills.length) throw new Error('没有找到可安装的 SKILL.md。')
    preview.value = { source, skills }
    selected.value = skills.find(skill => !existing.value.has(skill.name)) || skills[0]
    load.value = 'lazy'
  })
}

function install() {
  props.run(async () => {
    const { path, fingerprint } = selected.value
    try {
      const item = await props.request(base + 'install', {
        ...preview.value.source, path, fingerprint, load: load.value,
      })
      await props.afterInstall(item)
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
    <p>只导入 SKILL.md，不包含脚本或其他附件。请确认来源可信。</p>
    <form v-if="zip" @submit.prevent="inspect()">
      <label>Skill ZIP 文件
        <input type="file" accept=".zip,application/zip" required @change="file = $event.target.files[0]; clear()" />
      </label>
      <div class="row">
        <p>最大 4 MiB，每次安装一项。</p>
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
            <button v-for="path in paths" :key="path" :aria-pressed="selected?.path === path" @click="inspect(path)">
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
      <div v-if="preview.skills.length > 1" class="choices">
        <label v-for="skill in preview.skills" :key="skill.path">
          <input v-model="selected" type="radio" name="skill" :value="skill" />
          <span><strong>{{ skill.name }}</strong> · {{ skill.path }}</span>
          <small v-if="existing.has(skill.name)">已安装</small>
        </label>
      </div>
      <div class="summary">
        <strong>{{ selected.name }}</strong>
        <p>{{ selected.description }}</p>
        <p v-if="zip && preview.skills.length === 1">{{ selected.path }}</p>
      </div>
      <p v-if="existing.has(selected.name)" role="alert" class="warning">你已有同名能力包，无法重复安装。</p>
      <p v-else class="scope">{{ shared ? '安装后立即发布，本公共空间所有成员都能使用此 Skill。' : '安装后立即发布，仅自己可用。' }}</p>
      <div class="row">
        <label class="load">加载方式
          <select v-model="load">
            <option value="lazy">按需</option>
            <option value="preload">预加载</option>
          </select>
        </label>
        <button class="solid" :disabled="existing.has(selected.name)" @click="install">安装 Skill</button>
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
.choices button, .choices label { display: flex; width: 100%; align-items: center; justify-content: start; text-align: left; padding: 8px 12px; overflow-wrap: anywhere; cursor: pointer; }
.choices button:hover, .choices button[aria-pressed=true], .choices label:has(:checked) { color: var(--accent); background: #edf7f4; }
.choices input { flex: none; width: 16px; height: 16px; margin: 0 6px 0 0; accent-color: var(--accent); }
.choices small { flex: none; margin-left: auto; }
.summary { padding: 12px; border: 1px solid #aed3ca; background: #f6fbf9; border-radius: 10px; }
.summary p { margin-top: 4px; white-space: pre-line; }
.scope { color: var(--accent); font-weight: 600; }
.warning { color: #914110; }
@media (max-width: 570px) {
  .repo { grid-template-columns: minmax(0, 1fr) auto; }
  .repo label:first-child { grid-column: 1 / -1; }
}
</style>
