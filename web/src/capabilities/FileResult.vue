<script setup>
defineProps({ name: String, result: Object })
</script>

<template>
  <div class="file-result">
    <template v-if="name === 'file_list' && Array.isArray(result.files)">
      <strong>本任务可用文件 · {{ result.files.length }}</strong>
      <ul>
        <li v-for="file in result.files" :key="file.path">
          <code>{{ file.path }}</code> · {{ file.bytes }} 字节
          <small :title="file.sha256">版本 {{ file.sha256?.slice(0, 12) }}</small>
        </li>
      </ul>
    </template>
    <template v-else-if="name === 'file_search' && Array.isArray(result.matches)">
      <strong>命中行号</strong>
      <p>{{ result.matches.join('、') || '没有匹配的行' }}{{ result.has_more ? '（仅列出部分行）' : '' }}</p>
    </template>
    <template v-else-if="name === 'file_read'">
      <strong>从第 {{ result.start }} 行开始，共 {{ result.total }} 行</strong>
      <pre tabindex="0">{{ result.text }}</pre>
    </template>
    <template v-else-if="name === 'file_command'">
      <strong>命令输出</strong>
      <pre tabindex="0">{{ result.stdout }}</pre>
      <small v-if="result.output">完整输出已保存到 {{ result.output.path }}</small>
    </template>
    <template v-else-if="name === 'file_edit'">
      <strong>已保存新版本</strong>
      <code>{{ result.sha256 }}</code>
    </template>
  </div>
</template>

<style scoped>
.file-result { margin: 10px 0; overflow-wrap: anywhere; }
ul { margin: 4px 0; padding-inline-start: 20px; }
code, small { font-size: 13px; }
small { display: block; color: var(--secondary); }
pre { margin: 4px 0; padding: 8px; max-height: 30dvh; overflow: auto; font: 13px/1.6 ui-monospace, Consolas, monospace; white-space: pre-wrap; background: #f2f7f5; }
</style>
