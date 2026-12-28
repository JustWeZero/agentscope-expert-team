<script setup>
import { computed, ref } from 'vue'
import { configLimit, configTooLarge, parseMcpConfig, sizeError } from './mcpConfig.js'

const props = defineProps({ packages: Array, disabled: Boolean })
const emit = defineEmits(['choose'])
const text = ref('')
const entries = ref([])
const selected = ref(null)
const error = ref('')
const reading = ref(false)
const existing = computed(() => new Set(props.packages?.map(item => item.name)))

function clearResults() {
  entries.value = []
  selected.value = null
  error.value = ''
}

function parse(source) {
  clearResults()
  try {
    entries.value = parseMcpConfig(source)
    selected.value = entries.value.find(entry => !entry.error && !existing.value.has(entry.name)) ?? null
  } catch (e) {
    error.value = e.message
  }
}

function checkPaste(event) {
  if (!configTooLarge(event.clipboardData.getData('text/plain'))) return
  event.preventDefault()
  clearResults()
  error.value = sizeError
}

async function readFile(event) {
  const file = event.target.files[0]
  if (!file) return
  event.target.value = ''
  clearResults()
  text.value = ''
  if (file.size > configLimit) {
    error.value = sizeError
    return
  }
  reading.value = true
  try {
    parse(await file.text())
  } catch {
    error.value = '无法读取文件，请重新选择或粘贴 JSON。'
  } finally {
    reading.value = false
  }
}
</script>

<template>
  <fieldset class="mcp-config" :disabled="disabled || reading">
    <label for="mcp-json">MCP 配置 JSON</label>
    <p>粘贴 CC Switch 配置，或选择文件在本地解析。请先移除密钥和请求头。选定服务后可配置 Bearer Token。</p>
    <textarea id="mcp-json" v-model="text" rows="4" spellcheck="false" autocomplete="off"
      placeholder='{"mcpServers":{"示例":{"type":"http","url":"https://example.com/mcp"}}}'
      @paste="checkPaste" @input="clearResults"></textarea>
    <div class="actions">
      <label class="file">
        选择 JSON 文件
        <input type="file" accept=".json,application/json" @change="readFile" />
      </label>
      <button type="button" :disabled="!text.trim()" @click="parse(text)">解析配置</button>
    </div>
    <p v-if="error" role="alert" class="problem">{{ error }}</p>
    <template v-if="entries.length">
      <p v-if="entries.some(entry => !entry.error)" role="status">共 {{ entries.length }} 项，选择一个服务继续。</p>
      <p v-else role="status">没有可用的服务，请修改配置后重新解析。</p>
      <div class="servers">
        <template v-for="(entry, index) in entries" :key="index">
          <p v-if="entry.error" class="problem" role="alert">第 {{ index + 1 }} 项，{{ entry.error }}</p>
          <label v-else class="server">
            <input v-model="selected" type="radio" name="mcp-server" :value="entry" />
            <span>
              <strong>{{ entry.name }}</strong>
              <span v-if="existing.has(entry.name)" class="warning">已有同名能力包，继续后请改名，不会覆盖。</span>
              <span>{{ entry.endpoint }}</span>
            </span>
          </label>
        </template>
      </div>
      <button type="button" class="choose" :disabled="!selected" @click="emit('choose', selected)">使用所选服务</button>
    </template>
  </fieldset>
</template>

<style scoped>
.mcp-config { display: grid; grid-template-columns: minmax(0, 1fr); gap: 9px; margin: 0; padding: 0; min-width: 0; border: 0; font-size: 14px; }
label { margin: 0; font: inherit; justify-content: flex-start; }
p, .server span span { color: var(--secondary); line-height: 1.5; overflow-wrap: anywhere; }
textarea, .file, button, .server { border: 1px solid var(--border); border-radius: 9px; padding: 8px 12px; }
textarea { width: 100%; resize: vertical; font: inherit; line-height: 1.55; }
.actions, .server { display: flex; align-items: center; gap: 8px; }
.actions { flex-wrap: wrap; justify-content: space-between; }
.file, .server { position: relative; cursor: pointer; }
.file input { position: absolute; inset: 0; width: 100%; height: 100%; margin: 0; opacity: 0; cursor: pointer; }
.file:focus-within, textarea:focus-visible, .server:focus-within { outline: 2px solid #149883; outline-offset: 1px; }
.servers { display: grid; gap: 6px; max-height: 32vh; overflow-y: auto; padding: 3px; }
.server input { flex: none; width: 16px; height: 16px; margin: 0; accent-color: #067564; }
.server span { display: block; min-width: 0; font: inherit; overflow-wrap: anywhere; }
.server strong { color: #142b30; }
.server:has(:checked), .server:hover, .file:hover, button:enabled:hover { background: #edf7f4; border-color: #067564; }
.server span.warning { color: #914110; }
.problem { color: #a0222d; }
.choose { justify-self: end; background: #067564; border-color: #067564; color: white; }
.choose:enabled:hover { background: #005c50; }
button:disabled { cursor: default; }
</style>
