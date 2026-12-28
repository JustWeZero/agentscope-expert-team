<script setup>
import CapabilityPreview from '../capabilities/CapabilityPreview.vue'
import { ref } from 'vue'
import { X } from 'lucide-vue-next'
import { version } from '../agents/definition'
import { modes } from './session'

defineProps({ target: Object, files: Array, mode: String })
const dialog = ref()
const scope = ref()
const fields = {
  team_policy: '团队分工和限制', step_receipts: '子任务状态与回执',
  instructions: '提示词', message: '本次输入', conversation_history: '当前实例历史或摘要', attachments: '已选附件',
  permitted_tool_definitions: '已授权工具说明', tool_results: '工具结果', authorized_mcp_arguments: '已授权的 MCP 参数',
}
let done

function review(value) {
  if (!value.verification_notice && !value.recipients.length && !value.writable.length && !value.permissions.external_targets.length) return true
  scope.value = value
  dialog.value.showModal()
  return new Promise(resolve => { done = resolve })
}

function finish(allow = false) {
  dialog.value.close()
  scope.value = null
  done?.(allow)
  done = null
}

defineExpose({ review, finish })
</script>

<template>
  <Teleport to="body">
    <dialog ref="dialog" class="chat-dialog" aria-labelledby="confirm-chat-title" @cancel.prevent="finish()">
      <header>
        <h2 id="confirm-chat-title">确认发送范围</h2>
        <button type="button" aria-label="取消发送" @click="finish()"><X /></button>
      </header>
      <div class="scope" v-if="scope && target">
        <h3>{{ target.name }} · {{ version(target) }} · {{ modes[mode] }}</h3>
        <p v-if="scope.read_only">本次只读，所有委派步骤都受此限制。</p>
        <p v-if="scope.capability">仅向下列服务发送授权参数，不附带对话历史。</p>
        <p v-else>发送后，目标可在以下范围内处理本次消息和附件。</p>
        <p v-if="scope.verification_notice" class="warning" data-testid="verification-notice">{{ scope.verification_notice }}</p>
        <CapabilityPreview v-if="scope.capability" :capability="scope.capability" :files="files" />
        <dl v-else>
          <dt>可写对象</dt><dd>{{ scope.writable.join('、') || '无' }}</dd>
          <dt>可能接收方</dt><dd>{{ scope.recipients.join('、') || '无' }}</dd>
          <dt>外发范围</dt><dd>{{ scope.permissions.external_targets.join('、') || '无' }}</dd>
          <dt>{{ scope.delegated?.length ? '模型接收' : '外发字段' }}</dt><dd>{{ scope.external_fields.map(field => fields[field] || field).join('、') || '无' }}</dd>
          <template v-if="files.length">
            <dt>附件</dt><dd>{{ files.map(file => file.name + ' · ' + version(file)).join('、') }}</dd>
          </template>
        </dl>
        <template v-if="scope.delegated?.length">
          <p>主管可委派以下工具。仅发送获准的步骤参数。</p>
          <section v-for="entry in scope.delegated" :key="JSON.stringify(entry.candidate)">
            <h4>{{ entry.name }} · {{ version(entry.candidate) }}</h4>
            <CapabilityPreview :capability="entry" :files="entry.protocol === 'A2A' && entry.fields.includes('files') ? files : []" />
          </section>
        </template>
      </div>
      <footer>
        <button type="button" autofocus @click="finish()">返回编辑</button>
        <button type="button" class="confirm" :disabled="!target" @click="finish(true)">确认发送</button>
      </footer>
    </dialog>
  </Teleport>
</template>

<style scoped>
.warning { border-left: 3px solid #b27818; background: #fff7e5; padding: 10px 14px; color: #754612; line-height: 1.6; }
.scope { overflow: auto; min-height: 0; }
dl { display: grid; grid-template-columns: auto 1fr; gap: 12px 20px; padding: 16px; margin: 18px 0 2px; border-radius: 12px; font-size: 14px; line-height: 1.6; background: #f2f7f5; }
dt { color: var(--secondary); }
dd { margin: 0; overflow-wrap: anywhere; }
</style>
