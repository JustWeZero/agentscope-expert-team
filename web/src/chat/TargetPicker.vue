<script setup>
import { computed, ref } from 'vue'
import { AtSign, Check, ChevronDown, Search, X } from 'lucide-vue-next'
import Permissions from '../agents/Permissions.vue'
import { kinds, origins, version } from '../agents/definition'
import { modes, same, supports } from './session'

const props = defineProps({
  mode: String, target: Object, items: Array, hasFiles: Boolean, ongoing: Boolean, disabled: Boolean,
})
const emit = defineEmits(['choose'])
const dialog = ref()
const opened = ref(false)
const tab = ref()
const query = ref('')
const selected = ref()
const choices = computed(() => props.items.filter(item => supports(tab.value, item)))
const visible = computed(() => choices.value.filter(item => item.name.toLowerCase().includes(query.value.trim().toLowerCase())))
const choice = computed(() => visible.value.find(item => same(item, selected.value)))
const otherRecipients = computed(() => choice.value.permissions.recipients.filter(name => !choice.value.model_services.includes(name)))
const primary = computed(() => choices.value.find(item => item.is_default))
const switching = computed(() => props.ongoing || tab.value !== props.mode || !same(props.target, choice.value))

function select(mode) {
  tab.value = mode
  query.value = ''
  selected.value = mode === props.mode && !props.ongoing ? props.target : primary.value
}

function open(mode) {
  select(mode)
  opened.value = true
  dialog.value.showModal()
}

function apply() {
  if (!choice.value || choice.value.service_unknown || props.disabled) return
  dialog.value.close()
  if (switching.value) emit('choose', choice.value, tab.value)
}
</script>

<template>
  <button type="button" :disabled="disabled" aria-label="选择对话目标" @click="open(mode)">
    {{ modes[mode] }}<ChevronDown />
  </button>
  <button type="button" :disabled="disabled" aria-label="直接点名" @click="open('mention')"><AtSign />点名</button>
  <Teleport to="body">
    <dialog ref="dialog" class="chat-dialog" aria-labelledby="chat-mode-title" @close="opened = false">
      <header>
        <h2 id="chat-mode-title">选择对话目标</h2>
        <button type="button" aria-label="关闭选择" @click="dialog.close()"><X /></button>
      </header>
      <div class="tabs">
        <button type="button" v-for="(label, key) of modes" :key="key" :aria-pressed="tab === key"
          @click="select(key)">{{ label }}</button>
      </div>
      <div v-if="opened" class="target-list">
        <p v-if="tab === 'supervisor'">{{ primary ? '已标出默认主管，也可以手动选择。' : '尚无默认主管，请选择已发布的主管。' }}</p>
        <p v-else-if="tab === 'mention'">点名后单独开启对话，不带入之前的历史。</p>
        <p v-else-if="tab === 'once'">只运行一次，结束后不能继续追问。</p>
        <p v-else>按所选专家的发布版本开启对话，可以继续追问。</p>
        <div class="search"><Search /><input v-model="query" aria-label="搜索对话目标" placeholder="搜索名称" type="search" /></div>
        <p v-if="!choices.length">暂无可用{{ tab === 'supervisor' ? '主管' : '专家' }}，请先在智能体中心发布。</p>
        <p v-else-if="!visible.length">没有匹配的目标。</p>
        <button v-for="item in visible" :key="item.resource_id + '/' + item.version" class="option"
          type="button" :aria-pressed="!!same(item, choice)" @click="selected = item">
          <component :is="kinds[item.kind].icon" aria-hidden="true" />
          <span>{{ item.name }}
            <small>{{ origins[item.origin] ? origins[item.origin] + ' · ' : '' }}{{ kinds[item.kind].name }} · {{ version(item) }} · #{{ item.resource_id }}{{ item.is_default ? ' · 默认' : '' }}</small>
          </span>
          <Check v-if="same(item, choice)" />
        </button>
        <div v-if="choice" class="summary">
          <h3>{{ choice.name }} · {{ version(choice) }}</h3>
          <dl v-if="choice.model_services.length">
            <dt>接收方</dt><dd><strong>{{ choice.model_services.join('、') }}</strong></dd>
            <dt>外部工具</dt><dd>{{ choice.external_tools.join('、') || '未启用其他外部工具' }}</dd>
            <template v-if="otherRecipients.length">
              <dt>其他接收方</dt><dd>{{ otherRecipients.join('、') }}</dd>
            </template>
            <dt>可写对象</dt><dd>{{ choice.permissions.writable_objects.join('、') || '无' }}</dd>
            <dt>支持模态</dt><dd>{{ choice.permissions.modalities.join('、') }}</dd>
          </dl>
          <Permissions v-else :summary="choice.permissions" />
          <p v-if="choice.service_unknown" role="alert">无法确认接收方，请联系管理员重新发布或选择其他目标。</p>
        </div>
      </div>
      <footer>
        <p v-if="switching && hasFiles">切换后需重新添加附件。</p>
        <p v-else-if="ongoing">将保留输入文字，另开对话。</p>
        <button type="button" class="confirm" :disabled="!choice || choice.service_unknown || disabled" @click="apply">
          {{ switching && hasFiles ? '切换并移除附件' : ongoing ? '另开对话' : '确定' }}
        </button>
      </footer>
    </dialog>
  </Teleport>
</template>

<style scoped>
.tabs { display: flex; background: #edf4f1; border-radius: 11px; padding: 4px; }
.tabs button { flex: 1; color: var(--secondary); padding: 9px 2px; }
.tabs button[aria-pressed=true] { background: white; color: var(--accent); font-weight: 600; box-shadow: 0 2px 4px #18392715; }
.target-list { overflow: auto; min-height: 0; padding: 14px 0 1px; }
.search { display: flex; align-items: center; border: 1px solid var(--border); border-radius: 10px; padding: 0 12px; margin: 14px 0; }
.search:focus-within { outline: 2px solid var(--accent); }
.search svg { color: var(--secondary); }
.search input { font-size: 14px; height: 40px; }
.option { width: 100%; justify-content: flex-start; text-align: left; padding: 12px; font-weight: 600; margin-bottom: 2px; }
.option small { display: block; margin-top: 4px; font-weight: normal; color: var(--secondary); font-size: 13px; }
.option span { flex: 1; overflow-wrap: anywhere; }
.option[aria-pressed=true] { color: var(--accent); background: #e7f5ef; }
.summary { margin-top: 14px; padding: 16px; border-radius: 12px; background: #f5f8f7; }
dl { display: grid; grid-template-columns: auto minmax(0, 1fr); gap: 8px 14px; margin: 0; font-size: 13px; line-height: 1.6; }
dt { color: var(--secondary); }
dd { margin: 0; overflow-wrap: anywhere; }
@media (max-width: 400px) { .tabs button { font-size: 13px; } }
</style>
