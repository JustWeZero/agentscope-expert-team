<script setup>
import { ref, watch } from 'vue'
import { Search } from 'lucide-vue-next'

const props = defineProps({ providers: Array, initial: Object, pending: String, discovered: Array, shared: Boolean })
const emit = defineEmits(['cancel', 'discover', 'save', 'reset'])
const credential = ref()
const params = ref({
  provider: props.initial?.provider ?? props.providers[0].id,
  model: props.initial?.model ?? '',
  protocol: props.initial?.protocol ?? 'chat',
  stream: props.initial?.stream ?? true,
  context_limit: props.initial?.context_limit ?? 8192,
  temperature: props.initial?.temperature ?? '',
  max_output_tokens: props.initial?.max_output_tokens ?? '',
  effort: props.initial?.effort ?? 'default',
})

watch(() => props.discovered, options => {
  if (options.length && !options.includes(params.value.model)) params.value.model = ''
})

function resetProvider() {
  credential.value.value = ''
  params.value.model = ''
  emit('reset')
}

function discover() {
  if (!credential.value.reportValidity()) return
  emit('discover', { provider: params.value.provider, credential: credential.value.value })
}

function save() {
  const data = params.value
  emit('save', {
    ...data,
    model: data.model.trim(),
    temperature: data.temperature === '' ? null : data.temperature,
    max_output_tokens: data.max_output_tokens === '' ? null : data.max_output_tokens,
    credential: credential.value.value,
  })
}
</script>

<template>
  <form @submit.prevent="save" autocomplete="off">
    <fieldset :disabled="!!pending">
      <label>供应商
        <select v-model="params.provider" required @change="resetProvider">
          <option v-for="option in providers" :key="option.id" :value="option.id">{{ option.label }}</option>
        </select>
      </label>
      <label>访问密钥
        <input ref="credential" type="password" autocomplete="new-password" required minlength="12" maxlength="4096"
          pattern="[!-~]{12,4096}" title="请输入 12 至 4096 位可见 ASCII 字符，不含空格。"
          placeholder="保存后不再显示" />
      </label>
      <div class="full">
        <label for="model-name">模型 ID</label>
        <div v-if="discovered.length" class="discover">
          <select id="model-name" aria-label="已发现的模型" v-model="params.model" required>
            <option value="" disabled>
              从 {{ discovered.length }} 个模型中选择
            </option>
            <option v-for="model in discovered" :key="model" :value="model">{{ model }}</option>
          </select>
          <button type="button" class="muted" @click="emit('reset')">手动填写</button>
        </div>
        <div v-else class="discover">
          <input id="model-name" v-model="params.model" required maxlength="200" spellcheck="false"
            placeholder="输入模型名，或先发现模型" />
          <button type="button" class="muted" @click="discover">
            <Search aria-hidden="true" />{{ pending === 'discover' ? '正在发现…' : '发现模型' }}
          </button>
        </div>
      </div>
      <label>调用协议
        <select v-model="params.protocol">
          <option value="chat">Chat Completions</option>
          <option value="responses">Responses</option>
        </select>
      </label>
      <label>推理强度
        <select v-model="params.effort">
          <option value="default">默认</option>
          <option value="off">关闭</option>
          <option value="low">低</option>
          <option value="medium">中</option>
          <option value="high">高</option>
        </select>
      </label>
      <label>上下文窗口（Token）
        <input v-model.number="params.context_limit" type="number" required min="2048" max="10000000" />
      </label>
      <label>最大输出（Token）
        <input v-model.number="params.max_output_tokens" type="number" min="1" :max="params.context_limit"
          placeholder="使用供应商默认值" />
      </label>
      <label>温度
        <input v-model.number="params.temperature" type="number" min="0" max="2" step="any"
          placeholder="默认，范围 0 至 2" />
      </label>
      <label class="stream"><input type="checkbox" v-model="params.stream" />流式输出</label>
    </fieldset>
    <p class="hint">相同供应商和模型 ID 会创建新版本。保存草稿后，须验证通过才能发布。</p>
    <p class="hint" v-if="shared && initial.id">轮换密钥时请填写新密钥。发布后旧版本仍可使用，确认影响后可手动停用。</p>
    <footer>
      <button type="button" :disabled="!!pending" @click="emit('cancel')">取消</button>
      <button class="solid" :disabled="!!pending || !params.model.trim()">
        {{ pending === 'save' ? '正在保存…' : '保存草稿' }}
      </button>
    </footer>
  </form>
</template>

<style scoped>
form { margin: 0; }
fieldset { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 16px 20px;
  margin: 20px 0 0; padding: 0; border: 0; min-width: 0; }
label { display: grid; grid-template-columns: minmax(0, 1fr); gap: 8px; margin: 0; font-size: 14px; }
select, input:not([type=checkbox]) {
  width: 100%; min-width: 0; height: 42px; border-radius: 9px; padding: 0 10px;
  font: inherit; color: inherit; border: 1px solid var(--border); background: white;
}
input:focus-visible, select:focus-visible { outline: 2px solid var(--accent); }
.full { grid-column: 1 / -1; }
.discover, footer, .stream { display: flex; gap: 10px; align-items: center; }
.discover { margin-top: 8px; font-size: 14px; }
.stream { align-self: end; height: 42px; justify-content: flex-start; }
.stream input { flex: none; width: 17px; height: 17px; accent-color: var(--accent); margin: 0; }
footer { justify-content: flex-end; margin-top: 20px; }
@media (max-width: 500px) {
  fieldset { gap: 12px; }
  fieldset label:nth-child(-n+2) { grid-column: 1 / -1; }
  label, .discover { font-size: 13px; }
  input::placeholder { font-size: 13px; }
  .discover svg { display: none; }
}
@media (max-width: 365px) {
  fieldset { grid-template-columns: minmax(0, 1fr); }
}
</style>
