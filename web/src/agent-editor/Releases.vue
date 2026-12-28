<script setup>
import { computed, ref } from 'vue'
import CapabilityPreview from '../capabilities/CapabilityPreview.vue'
import { Eye, History, Upload } from 'lucide-vue-next'
import Compare from './Compare.vue'
import Permissions from '../agents/Permissions.vue'
import { version } from '../agents/definition'

const props = defineProps({ shared: Boolean, draft: Object, options: Object, blocked: Boolean, releases: Array, preview: Object })
const emit = defineEmits(['action'])
const name = ref('')
const comparing = ref()
const needsMapping = computed(() => props.draft.kind === 'external' && !props.draft.content.connection?.tool)

function publish() {
  if (props.blocked || needsMapping.value || !name.value.trim()) return
  emit('action', { type: 'publish', name: name.value.trim() })
}

function modify(type, release) {
  const title = version(release) + '「' + release.name + '」'
  const prompt = type === 'restore' ? '将' + title + '还原为新的草稿修订？已发布版本将保留。'
    : '确认停用' + title + '？使用此版本的任务将无法继续调用。'
  if (confirm(prompt)) emit('action', { type, version: release.version })
}
</script>

<template>
  <section class="releases">
    <div class="row">
      <h3>草稿修订 {{ draft.revision }}</h3>
      <button type="button" :disabled="blocked" @click="emit('action', { type: 'preview' })">
        <Eye />无工具预览
      </button>
    </div>
    <p class="explanation">{{ shared ? '发布后本空间成员可用，成员对话保持独立。' : '发布后仅本人可用。' }}已发布的模型和工具版本会固定，后续修改需另行发布。</p>
    <p v-if="needsMapping" class="stale">请在资源与限制中选择已验证的单项工具，保存后再发布。</p>
    <CapabilityPreview v-if="preview?.capability" :capability="preview.capability" />
    <div v-else-if="preview" class="preview">
      <h4>修订 {{ preview.revision }} 的提示词</h4>
      <p class="explanation">仅展示生效的提示词，不调用模型和工具。</p>
      <pre>{{ preview.instructions || '未填写提示词' }}</pre>
      <Permissions :summary="preview.permissions" />
    </div>
    <div class="publish">
      <label>版本名称
        <input v-model="name" maxlength="80" placeholder="例如，增加来源校验"
          @keydown.enter.prevent="!$event.isComposing && publish()" />
      </label>
      <button type="button" class="solid" :disabled="blocked || needsMapping || !name.trim() || !!draft.permissions.unavailable"
        @click="publish"><Upload />发布版本</button>
    </div>
    <div class="row">
      <h3><History />发布记录</h3>
      <button type="button" :disabled="blocked" @click="emit('action', { type: 'history' })">刷新记录</button>
    </div>
    <p v-if="releases && !releases.length" class="explanation">还没有发布版本。</p>
    <article v-for="entry of releases" :key="entry.version" :aria-label="version(entry)">
      <div class="row">
        <div>
          <h4>{{ version(entry) }} · {{ entry.name }}</h4>
          <p class="explanation">来自修订 {{ entry.source_revision }} · {{ new Date(entry.created_at).toLocaleString('zh-CN') }}</p>
        </div>
        <span :class="{ stale: !entry.available }">{{ entry.status === 'disabled' ? '已停用' : entry.available ? '已发布' : '依赖不可用' }}</span>
      </div>
      <p class="stale" v-for="gap of entry.unavailable_steps" :key="gap">{{ gap }}</p>
      <p v-if="entry.impact" class="explanation">
        引用此版本的个人定义 {{ entry.impact.personal }} 个，空间定义 {{ entry.impact.spaces.length }} 个。
        <span v-for="row of entry.impact.spaces" :key="row.id + '/' + row.version">{{ row.name }} · {{ version(row) }}　</span>
      </p>
      <div class="actions">
        <button type="button" @click="comparing = comparing === entry.version ? null : entry.version">{{
          comparing === entry.version ? '收起比较' : '比较草稿' }}</button>
        <button type="button" :disabled="blocked" @click="modify('restore', entry)">还原为草稿</button>
        <button v-if="entry.status !== 'disabled'" type="button" class="stale" :disabled="blocked"
          @click="modify('disable', entry)">停用</button>
      </div>
      <Compare v-if="comparing === entry.version" :other="entry.content" :local="draft.content" :options="options" />
    </article>
  </section>
</template>

<style scoped>
.releases { max-width: none; }
.row, .publish, .actions { display: flex; align-items: center; justify-content: space-between; gap: 10px; }
.row, .actions { flex-wrap: wrap; }
.row > div, label { min-width: 0; }
.row span { font-size: 13px; }
.row button, .actions button:not(.stale) { color: var(--accent); }
.preview { margin-top: 12px; background: #f1f7f5; border-radius: 12px; padding: 16px; }
pre { font: inherit; font-size: 14px; white-space: pre-wrap; overflow-wrap: anywhere; line-height: 1.7; }
.publish { align-items: flex-end; border-bottom: 1px solid #dee9e4; padding-bottom: 24px; margin-bottom: 16px; }
.publish button { flex: none; min-height: 42px; }
label { flex: 1; }
article { border-top: 1px solid #dee9e4; margin-top: 12px; padding-top: 16px; }
h4 { margin: 0; overflow-wrap: anywhere; }
article .explanation { margin-top: 5px; font-size: 13px; }
.actions { gap: 4px; margin-top: 6px; justify-content: flex-end; }
</style>
