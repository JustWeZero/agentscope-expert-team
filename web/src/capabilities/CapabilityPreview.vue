<script setup>
import { describe } from '../agents/definition'

defineProps({
  capability: { type: Object, required: true },
  fields: Array,
  files: { type: Array, default: () => [] },
})
</script>

<template>
  <section v-if="capability" class="capability-preview" aria-label="本次外发范围">
    <div class="heading">
      <strong>{{ capability.package_source ? describe(capability) : capability.tool }}</strong>
      <span>
        <template v-if="!capability.package_source">连接 v{{ capability.version }} · </template>
        {{ capability.protocol || 'MCP' }} {{ capability.protocol_version }} {{ capability.binding || '' }}
      </span>
    </div>
    <dl>
      <template v-if="capability.protocol === 'A2A'"><dt>允许技能</dt><dd>{{ capability.skill }}</dd></template>
      <dt>接收方</dt>
      <dd>{{ capability.subject }}<br>{{ capability.endpoint }}</dd>
      <dt>写入范围</dt>
      <dd>{{ capability.read_only ? '只读，不写入外部数据' : '允许执行 ' + capability.tool }}</dd>
      <dt>{{ fields ? '本次外发' : '可外发字段' }}</dt>
      <dd>{{ (fields || capability.fields).join('、') || '无' }}</dd>
      <template v-if="capability.protocol === 'A2A'">
        <dt>上下文</dt><dd>{{ capability.continue_context ? '可续接同一目标或点名对话' : '只在原任务内补答' }}</dd>
        <template v-if="capability.fields.includes('task')"><dt>子任务</dt><dd>task 可包含主管分配的子任务指令</dd></template>
      </template>
      <template v-else-if="!capability.read_only">
        <dt>关联字段</dt><dd>系统生成原操作号 operation_id，请勿手动填写。</dd>
      </template>
      <dt>文件版本</dt>
      <dd>{{ files.map(f => '#' + f.file_id + ' v' + f.version).join('、') || '不发送文件' }}</dd>
      <dt>结果核实</dt>
      <dd v-if="capability.protocol === 'A2A'">取得远端任务标识后可核实{{ capability.actions.includes('stop') ? '，可请求取消' : '' }}</dd>
      <dd v-else>{{ capability.actions.includes('query') ? '可按原操作号查询' : '服务未提供按原操作号核实的途径' }}</dd>
    </dl>
  </section>
</template>

<style scoped>
.capability-preview { min-width: 0; padding: 12px 14px; background: #f3f8f6; border-radius: 10px; font-size: 14px; line-height: 1.5; color: #163d35; overflow-wrap: anywhere; }
.heading { display: flex; justify-content: space-between; flex-wrap: wrap; gap: 4px 12px; }
.heading span { font-size: 13px; }
dl { display: grid; grid-template-columns: max-content minmax(0, 1fr); gap: 6px 14px; margin: 10px 0 0; }
dt { color: #486760; }
dd { margin: 0; }
</style>
