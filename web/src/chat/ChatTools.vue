<script setup>
import { computed, ref } from 'vue'
import { File, LoaderCircle, Paperclip, X } from 'lucide-vue-next'
import TargetPicker from './TargetPicker.vue'
import './chat.css'

const props = defineProps({
  files: Array, target: Object, mode: String, items: Array, ongoing: Boolean,
  disabled: Boolean, uploading: Boolean, unfinished: Boolean,
})
const emit = defineEmits(['choose', 'upload', 'remove'])
const input = ref()
const replacement = ref()
const formats = computed(() => props.target?.images ? 'TXT、MD、PNG、JPEG' : 'TXT、MD')
const available = computed(() => props.target && (!props.target.capability || props.target.capability.fields.includes('files')))

function pick(index) {
  replacement.value = index
  input.value.multiple = index == null
  input.value.click()
}

function upload(event) {
  const files = [...event.target.files]
  event.target.value = ''
  emit('upload', files, replacement.value)
}
</script>

<template>
  <div class="target-row">
    <TargetPicker :target="target" :mode="mode" :items="items" :ongoing="ongoing" :disabled="disabled"
      :has-files="!!files.length" @choose="(choice, tab) => emit('choose', choice, tab)" />
    <input hidden ref="input" type="file" aria-label="选择附件" multiple
      :accept="'.txt,.md,text/plain,text/markdown' + (target?.images ? ',.png,.jpg,.jpeg,image/png,image/jpeg' : '')" @change="upload" />
    <button v-if="!unfinished" type="button" :disabled="disabled || !available || files.filter(f => f.file_id).length >= 8"
      :title="available ? '最多 8 个 ' + formats + ' 文件，每个不超过 4 MiB' : '请先选择可接收附件的目标'" @click="pick()">
      <LoaderCircle v-if="uploading" class="spinner" /><Paperclip v-else />{{ uploading ? '上传中' : '附件' }}
    </button>
    <small v-if="!unfinished && available">支持 {{ formats }}</small>
  </div>
  <ul v-if="files.length" aria-label="待发送附件" aria-live="polite">
    <li v-for="(file, i) in files" :key="i" :class="{ invalid: file.error }">
      <File /><span>{{ file.name }}<small v-if="file.error" role="alert">{{ file.error }}</small>
        <small v-else>{{ file.version ? '第 ' + file.version + ' 版' : '上传中' }}</small>
      </span>
      <button v-if="file.error" type="button" :disabled="disabled || !available" @click="pick(i)">换文件</button>
      <button type="button" :disabled="disabled" :aria-label="'移除 ' + file.name" @click="emit('remove', i)"><X /></button>
    </li>
  </ul>
</template>

<style scoped>
.target-row, li, ul { display: flex; align-items: center; flex-wrap: wrap; gap: 6px; }
.target-row { margin: -5px 0 6px -5px; }
.target-row small { color: var(--secondary); font-size: 12px; }
li button { flex: none; }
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
