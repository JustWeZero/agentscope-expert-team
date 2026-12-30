<script setup>
import CapabilityPreview from '../capabilities/CapabilityPreview.vue'
import { computed, ref } from 'vue'
import { X } from 'lucide-vue-next'
import { version } from '../agents/definition'
import { modes } from './session'

defineProps({ target: Object, files: Array, mode: String, quotedTurn: Number })
const dialog = ref()
const scope = ref()
const otherRecipients = computed(() => scope.value.recipients.filter(name => !scope.value.model_services.includes(name)))
const modelFields = computed(() => scope.value.external_fields
  .filter(field => !['authorized_mcp_arguments', 'conversation_history'].includes(field))
  .map(field => fields[field] || field))
const fields = {
  team_policy: '团队分工和限制', step_receipts: '子任务状态与回执',
  instructions: '提示词', message: '本次输入',
  attachments: '已选附件', referenced_results: '引用的成果', referenced_files: '引用的文件',
  permitted_tool_definitions: '已授权工具说明', tool_results: '工具结果',
}
let done

function review(value) {
  if (!value.capability && !value.verification_notice && !value.recipients.length && !value.writable.length && !value.permissions.external_targets.length) return true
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
        <p v-if="scope.verification_notice" class="warning" data-testid="verification-notice">{{ scope.verification_notice }}</p>
        <CapabilityPreview v-if="scope.capability" :capability="scope.capability" :files="files" />
        <dl v-else>
          <template v-if="scope.model_services.length">
            <dt>接收方</dt><dd><strong>{{ scope.model_services.join('、') }}</strong></dd>
            <dt>模型接收</dt><dd>{{ modelFields.join('、') }}</dd>
            <dt>对话历史</dt>
            <dd v-if="quotedTurn">第 {{ quotedTurn }} 轮问答作为本次输入，不带入其他轮次或原附件。</dd>
            <dd v-else-if="scope.history">
              当前实例已完成的 {{ scope.history.rounds.length }} 轮问答或摘要，最近为任务 #{{ scope.history.rounds.at(-1)[0] }}。
            </dd>
            <dd v-else>不带入历史问答</dd>
          </template>
          <template v-if="files.length">
            <dt>已选附件</dt><dd>{{ files.map(file => '《' + file.name + '》' + version(file)).join('、') }}</dd>
          </template>
          <template v-if="scope.source?.sources.length">
            <dt>引用来源</dt>
            <dd>任务 #{{ scope.source.source_root_id }} · 修订 {{ scope.source.source_revision_no }}
              <div v-for="result of scope.source.sources" :key="result.artifact_id">
                {{ result.producer }} · {{ result.tool || '最终答复' }} #{{ result.artifact_id }} · {{ version(result) }}
                <div v-for="file of result.files" :key="file.file_id">《{{ file.name }}》{{ version(file) }}</div>
              </div>
            </dd>
          </template>
          <dt>外部工具</dt><dd>{{ scope.external_tools.join('、') || '未启用其他外部工具' }}</dd>
          <template v-if="scope.external_fields.includes('authorized_mcp_arguments')">
            <dt>工具接收</dt><dd>已授权的 MCP 参数</dd>
          </template>
          <template v-if="otherRecipients.length">
            <dt>其他接收方</dt><dd>{{ otherRecipients.join('、') }}</dd>
          </template>
          <dt>可写对象</dt><dd>{{ scope.writable.join('、') || '无' }}</dd>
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
.scope { overflow: auto; min-height: 0; overflow-wrap: anywhere; }
dl { display: grid; grid-template-columns: auto 1fr; gap: 12px 20px; padding: 16px; margin: 18px 0 2px; border-radius: 12px; font-size: 14px; line-height: 1.6; background: #f2f7f5; }
dt { color: var(--secondary); }
dd { margin: 0; overflow-wrap: anywhere; }
</style>
