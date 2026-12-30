<script setup>
import { ref } from 'vue'
import { ArrowLeft, Download, FileText, FolderOpen, GitMerge, Pencil, Plus, RefreshCw, Trash2, X } from 'lucide-vue-next'
import WorkspaceName from '../login/WorkspaceName.vue'
import { size, stamp, status, useFiles } from './useFiles'

const props = defineProps({ space: Object, root: String, request: Function, disabled: Boolean })
const emit = defineEmits(['expired'])
const dialog = ref()
const { busy, error, notice, currentOnly, file, selected, preview, editor, needle, search, isText,
  version, length, open, close, refresh, select, create, edit, save, download, remove, back } = useFiles(props, emit, dialog)
defineExpose({ open })
</script>

<template>
  <button class="space" :disabled="disabled" @click="open()"><FolderOpen />工作文件</button>
  <Teleport to="body">
    <dialog ref="dialog" class="agent-center work-files" aria-labelledby="work-title" @cancel.prevent="close">
      <header class="agent-heading">
        <button v-if="file || editor" :disabled="busy" aria-label="返回" @click="back"><ArrowLeft /></button>
        <div class="agent-heading-title">
          <h2 id="work-title">工作文件</h2>
          <div class="agent-scope"><WorkspaceName :space="space" /><span v-if="file || editor">任务 #{{ file?.root_id || editor.root }}</span></div>
        </div>
        <template v-if="!editor">
          <button v-if="!file" :disabled="busy" aria-label="刷新工作文件" @click="refresh()"><RefreshCw :class="{ spinner: busy }" /></button>
          <button v-if="root && !file" class="solid" :disabled="busy" @click="create"><Plus />新建文件</button>
        </template>
        <button aria-label="关闭工作文件" :disabled="busy" @click="close"><X /></button>
      </header>
      <p v-if="error" class="error" role="alert">{{ error }}</p>
      <p v-else-if="notice" class="notice" role="status">{{ notice }}</p>
      <div class="body" :aria-busy="busy">
        <form v-if="editor" @submit.prevent="save">
          <fieldset :disabled="busy">
            <div class="file-actions" v-if="!file">
              <label>文件名<input v-model="editor.name" maxlength="160" placeholder="例如 收入明细.txt" required /></label>
              <label>格式<select v-model="editor.mime"><option value="text/plain">纯文本</option><option value="text/markdown">Markdown</option></select></label>
            </div>
            <h3 v-else>{{ file.name }}</h3>
            <div :class="{ compare: editor.merge }">
              <label v-if="editor.merge">待合入的第 {{ editor.merge }} 版
                <textarea readonly :value="editor.conflict" rows="15" />
              </label>
              <label>{{ file ? '基于第 ' + editor.base + ' 版编辑' : '文件内容' }}
                <textarea v-model="editor.text" rows="15" spellcheck="false" />
              </label>
            </div>
            <div class="file-actions">
              <small :class="{ limit: length > 1000000 }">{{ length.toLocaleString() }} / 1,000,000 字符</small>
              <button type="button" @click="back">取消编辑</button>
              <button type="submit" class="solid" :disabled="length > 1000000 || !editor.name.trim() || (file && editor.text === editor.initial)">
                {{ editor.merge ? '合入并发布' : '发布版本' }}
              </button>
            </div>
          </fieldset>
        </form>
        <article v-else-if="file && version">
          <h3>{{ file.name }}<small v-if="file.deleted">已删除</small></h3>
          <div class="file-actions">
            <label>版本历史
              <select :value="selected" :disabled="busy" @change="select(file, Number($event.target.value))">
                <option v-for="v in file.versions" :key="v.version" :value="v.version">第 {{ v.version }} 版 · {{ status(v) }}{{ file.version === v.version ? ' · 最新' : '' }}</option>
              </select>
            </label>
            <button :disabled="busy" @click="download"><Download />下载</button>
            <template v-if="!file.deleted">
              <button v-if="isText && version.status === 'conflict' && !version.merged_into" :disabled="busy" @click="edit(selected)"><GitMerge />与最新版合并</button>
              <button v-if="isText && file.version === selected" :disabled="busy" @click="edit()"><Pencil />编辑</button>
              <button v-if="file.version === selected" class="limit" :disabled="busy" @click="remove"><Trash2 />删除文件</button>
            </template>
          </div>
          <p>{{ version.author }} · {{ stamp(version.created_at) }} · {{ size(version.size_bytes) }} · {{ file.mime }}</p>
          <p v-for="service of version.model_services" :key="service">{{ service }}</p>
          <p>接收方　{{ version.recipients.join('、') || (version.model_services?.length ? version.model_services.join('、') : '无外发记录') }}</p>
          <template v-if="preview">
            <p v-if="preview.truncated">仅预览前 64 KiB。下载可查看完整文件。</p>
            <pre aria-label="文件预览">{{ preview.text || '（空文件）' }}</pre>
          </template>
          <p v-else>此类型请下载原件查看。</p>
        </article>
        <template v-else>
          <div class="file-actions">
            <button v-if="root" :disabled="busy" :aria-pressed="currentOnly" @click="refresh(true)">当前任务 #{{ root }}</button>
            <button :disabled="busy" :aria-pressed="!currentOnly" @click="refresh(false)">全部任务</button>
            <input type="search" aria-label="搜索文件名" v-model="needle" placeholder="搜索文件名" />
          </div>
          <p v-if="!root">打开对话后，可为当前任务新建文本文件。</p>
          <div v-if="search.length" class="entries">
            <button v-for="row in search" :key="row.root_id + '/' + row.file_id" :disabled="busy" @click="select(row)">
              <FileText />
              <span><strong>{{ row.name }}</strong><small>任务 #{{ row.root_id }} · 第 {{ row.version }} 版 · {{ size(row.size_bytes) }} · {{ stamp(row.updated_at) }}</small></span>
              <small v-if="row.deleted">已删除</small>
              <small class="limit" v-else-if="row.conflicts">{{ row.conflicts }} 份待合入</small>
            </button>
          </div>
          <p class="empty" v-else-if="!error">{{ busy ? '正在读取工作文件…' : needle ? '没有匹配的文件' : '暂无工作文件' }}</p>
        </template>
      </div>
    </dialog>
  </Teleport>
</template>

<style scoped>
.work-files { width: min(960px, 96vw); }
.body { padding: 20px var(--pad) 32px; overflow-y: auto; color: inherit; font-size: 14px; line-height: 1.6; overflow-wrap: anywhere; }
.body .file-actions { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; }
.file-actions input[type=search] { flex: 1 1 195px; }
.body .file-actions label { flex: 1 1 180px; margin: 0; }
.file-actions button[aria-pressed=true] { background: #e1f2ec; color: #066753; font-weight: 650; }
.file-actions small { margin-right: auto; }
.entries { display: grid; margin-top: 14px; }
.entries button { text-align: left; padding: 14px 4px; border-radius: 0; border-bottom: 1px solid #e1eae7; }
.entries span { flex: 1; min-width: 0; }
small { display: block; color: var(--secondary); font-size: 13px; font-weight: 400; }
strong { display: block; margin-bottom: 6px; overflow-wrap: anywhere; }
form, fieldset { border: none; padding: 0; margin: 0; min-width: 0; }
textarea, pre { font: 14px/1.65 ui-monospace, monospace; white-space: pre-wrap; overflow-wrap: anywhere; }
textarea { resize: vertical; min-height: 180px; }
pre { margin: 16px 0 0; padding: 18px; background: #f4f8f7; border-radius: 12px; }
.compare { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; }
.compare textarea[readonly] { background: #f4f8f7; }
form .file-actions:last-child { margin-top: 16px; }
article .file-actions { margin-block: 16px; align-items: end; }
article p { margin-block: 7px; color: var(--secondary); }
.empty { text-align: center; padding-top: 66px; color: var(--secondary); }
.limit { color: #a53d23; }
.notice { margin: 14px var(--pad) 0; line-height: 1.5; font-size: 14px; color: #066753; }
@media (max-width: 630px) {
  .compare { grid-template-columns: 1fr; }
  .compare textarea { height: 190px; }
  .body article .file-actions label { flex-basis: 100%; }
}
</style>
