<script setup>
import { ref } from 'vue'
import { File, LoaderCircle, Paperclip, X } from 'lucide-vue-next'
import TargetPicker from './TargetPicker.vue'
import './chat.css'

defineProps({
  files: Array, target: Object, mode: String, items: Array, ongoing: Boolean,
  disabled: Boolean, uploading: Boolean, blocked: Boolean, unfinished: Boolean,
})
const emit = defineEmits(['choose', 'upload', 'remove'])
const input = ref()

function upload(event) {
  const files = [...event.target.files]
  event.target.value = ''
  emit('upload', files)
}
</script>

<template>
  <div class="target-row">
    <TargetPicker :target="target" :mode="mode" :items="items" :ongoing="ongoing" :disabled="disabled"
      :has-files="!!files.length" @choose="(choice, tab) => emit('choose', choice, tab)" />
    <input hidden ref="input" type="file" aria-label="选择附件" multiple
      accept=".txt,.md,.png,.jpg,.jpeg,text/plain,text/markdown,image/png,image/jpeg" @change="upload" />
    <button v-if="!unfinished" type="button" :disabled="disabled || !target || blocked || files.length >= 8"
      title="最多 8 个 TXT、Markdown、PNG 或 JPEG 文件，每个不超过 4 MiB" @click="input.click()">
      <LoaderCircle v-if="uploading" class="spinner" /><Paperclip v-else />{{ uploading ? '上传中' : '附件' }}
    </button>
  </div>
  <ul v-if="files.length" aria-label="待发送附件" aria-live="polite">
    <li v-for="(file, i) in files" :key="i" :class="{ invalid: file.error }">
      <File /><span>{{ file.name }}<small v-if="file.error" role="alert">{{ file.error }}</small>
        <small v-else>{{ file.version ? '第 ' + file.version + ' 版' : '上传中' }}</small>
      </span>
      <button type="button" :disabled="disabled" :aria-label="'移除 ' + file.name" @click="emit('remove', i)"><X /></button>
    </li>
  </ul>
</template>

<style scoped>
.target-row, li, ul { display: flex; align-items: center; flex-wrap: wrap; gap: 6px; }
.target-row { margin: -5px 0 6px -5px; }
.target-row :deep(button), li button { padding: 6px; gap: 4px; font-size: 13px; color: var(--accent); }
.target-row :deep(button:hover:enabled), li button:hover:enabled { background-color: #edf5f2; }
.target-row :deep(button:disabled) { opacity: .6; }
.target-row :deep(svg), li svg { width: 16px; height: 16px; }
ul { overflow: auto; max-height: 16vh; margin: 0 0 8px; padding: 0; }
li { background: #f0f6f4; max-width: 100%; padding: 4px 0 4px 9px; border-radius: 8px; font-size: 13px; flex-wrap: nowrap; }
li span { overflow-wrap: anywhere; }
li small { display: block; margin-top: 2px; color: var(--secondary); }
li.invalid, li.invalid small { background-color: #fff3ed; color: #9a3613; }
</style>
