<script setup>
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { ChevronRight, Expand, Minimize, Network, RefreshCw, Square, X } from 'lucide-vue-next'
import Artifact from './Artifact.vue'
import Relations from './Relations.vue'
import { labels } from './labels'
import { calls, stopCommand, timeline, visible } from './graph'

const props = defineProps({ task: Object, request: Function, disabled: Boolean })
const emit = defineEmits(['expired', 'changed'])
const expanded = ref(false)
const full = ref(false)
const english = ref(false)
const l = computed(() => labels(english.value))
const dialog = ref()
const snapshot = ref()
const mode = ref('tasks')
const selected = ref('')
const edition = ref()
const root = ref('')
const role = ref('')
const zoom = ref(100)
const loading = ref(false)
const error = ref('')
const pending = ref()
const stopping = ref(false)
const nodes = computed(() => snapshot.value?.nodes || [])
const roots = computed(() => [...new Set(nodes.value.map(row => row.root_id))])
const roles = computed(() => [...new Map(nodes.value.map(row => [row.role_id, row.name]))])
const matches = computed(() => snapshot.value ? visible(snapshot.value, root.value, role.value) : [])
const current = computed(() => matches.value.find(row => row.task_id === selected.value))
const attempt = computed(() => current.value?.attempts.find(row => row.attempt_no === edition.value))
const tools = computed(() => calls(attempt.value))
const recent = computed(() => snapshot.value ? timeline(snapshot.value, matches.value) : [])
const candidates = computed(() => snapshot.value?.candidates.filter(row => !row.called
  && matches.value.some(node => node.task_id === row.task_id)) || [])
const canStop = computed(() => pending.value && JSON.stringify(stopCommand(current.value, attempt.value, pending.value.scope))
  === JSON.stringify(pending.value))
let serial = 0
let timer

function pick(node) {
  pending.value = undefined
  selected.value = node?.task_id
  edition.value = node?.attempt_no
}

function dispose() {
  serial++
  clearTimeout(timer)
  window.removeEventListener('focus', refresh)
}
onBeforeUnmount(dispose)

function leave() {
  if (stopping.value) return
  dialog.value.close()
  pending.value = undefined
  if (!expanded.value) {
    dispose()
    snapshot.value = undefined
    loading.value = false
  }
}

function expired() {
  dispose()
  snapshot.value = undefined
  dialog.value?.close()
  emit('expired')
}

async function refresh() {
  const id = ++serial
  loading.value = true
  error.value = ''
  try {
    const data = await props.request('tasks/' + props.task.root_id + '/graph')
    if (id !== serial) return
    snapshot.value = data
    if (root.value && !roots.value.includes(root.value)) root.value = ''
    if (role.value && !roles.value.some(([key]) => key === role.value)) role.value = ''
    if (!current.value || !attempt.value) {
      pick(matches.value.find(row => row.task_id === props.task.task.task_id) || matches.value[0])
    }
  } catch (e) {
    if (id !== serial) return
    snapshot.value = pending.value = undefined
    if (['forbidden', 'unauthenticated'].includes(e.code)) return expired()
    error.value = 'unavailable'
  } finally {
    if (id === serial) loading.value = false
  }
}

function toggle() {
  expanded.value = !expanded.value
  if (expanded.value) {
    window.addEventListener('focus', refresh)
    refresh()
  } else leave()
}

function open(item) {
  if (item) {
    root.value = role.value = ''
    pick(item)
  }
  dialog.value.showModal()
  window.addEventListener('focus', refresh)
  refresh()
}

watch([role, root], () => {
  if (!current.value) pick(matches.value[0])
})
watch(() => [props.task.cursor, props.task.state], () => {
  if (!dialog.value?.open && !expanded.value) return
  clearTimeout(timer)
  timer = setTimeout(refresh, 260)
})

function chooseStop(scope) {
  pending.value = stopCommand(current.value, attempt.value, scope)
}

async function stop() {
  if (stopping.value || loading.value || props.disabled || !canStop.value) return
  stopping.value = true
  const path = 'tasks/' + current.value.root_id + '/graph/stop'
  const body = pending.value
  let issue
  try {
    await props.request(path, body, crypto.randomUUID())
  } catch (e) {
    if (['unauthenticated', 'forbidden'].includes(e.code)) return expired()
    issue = e.code === 'stale_action' ? 'changed' : 'uncertain'
  } finally {
    stopping.value = false
    pending.value = undefined
  }
  await refresh()
  if (issue && !error.value) error.value = issue
  emit('changed')
}

function listKey(event) {
  const rows = [...event.currentTarget.querySelectorAll('button')]
  const index = rows.indexOf(event.target)
  const move = { ArrowUp: index - 1, ArrowDown: index + 1, Home: 0, End: rows.length - 1 }[event.key]
  if (move != null) {
    event.preventDefault()
    rows[Math.max(0, Math.min(rows.length - 1, move))]?.focus()
  }
}

const stamp = value => new Date(value).toLocaleString(english.value ? 'en-GB' : 'zh-CN', { hour12: false })
</script>

<template>
  <div class="task-cards" data-testid="task-cards">
    <div class="card-bar">
      <button type="button" :aria-expanded="expanded" @click="toggle"><ChevronRight />{{ l.cards }}</button>
      <button type="button" :disabled="disabled" @click="open()"><Network />{{ l.open }}</button>
    </div>
    <template v-if="expanded">
      <p v-if="!snapshot" role="status">{{ error ? l[error] : l.loading }}</p>
      <div class="cards">
        <button type="button" v-for="row in nodes" :key="row.task_id" :disabled="disabled" @click="open(row)">
          <strong>{{ row.name }}</strong>
          <span>{{ l.task }} #{{ row.task_id }} · {{ l.attempt }} {{ row.attempt_no }}</span>
          <span>{{ l[row.state] || row.state }}</span>
        </button>
      </div>
    </template>
  </div>
  <Teleport to="body">
    <dialog ref="dialog" class="agent-center task-view" :class="{ full }" :lang="english ? 'en' : 'zh-CN'"
      aria-labelledby="graph-title" @cancel.prevent="leave">
      <header class="agent-heading">
        <div class="agent-heading-title"><h2 id="graph-title">{{ l.title }}</h2></div>
        <button :disabled="loading || stopping" :aria-label="l.refresh" @click="refresh"><RefreshCw :class="{ spinner: loading }" /></button>
        <button @click="english = !english">{{ english ? '中文' : 'English' }}</button>
        <button :aria-label="full ? l.restore : l.full" @click="full = !full"><Minimize v-if="full" /><Expand v-else /></button>
        <button :aria-label="l.close" :disabled="stopping" @click="leave"><X /></button>
      </header>
      <div class="filters">
        <div class="segments">
          <button v-for="item in ['tasks','instances','list']" :key="item"
            :aria-pressed="mode === item" @click="mode = item">{{ l[item] }}</button>
        </div>
        <select v-model="root" :aria-label="l.byRoot">
          <option value="">{{ l.roots }}</option>
          <option v-for="id in roots" :key="id" :value="id">{{ l.root }} #{{ id }}</option>
        </select>
        <select v-model="role" :aria-label="l.byRole">
          <option value="">{{ l.roles }}</option>
          <option v-for="[id, name] in roles" :key="id" :value="id">{{ name }} #{{ id }}</option>
        </select>
      </div>
      <p v-if="error" class="error" role="alert">{{ l[error] }}</p>
      <p class="agent-empty" v-if="!snapshot && loading" role="status">{{ l.loading }}</p>
      <p class="agent-empty" v-else-if="snapshot && !matches.length">{{ l.empty }}</p>
      <div v-else-if="snapshot" class="workspace">
        <div class="map">
          <div v-if="mode === 'list'" class="task-list" @keydown="listKey">
            <button v-for="row of matches" :key="row.task_id" :aria-pressed="row.task_id === selected"
              :data-node="row.task_id" @click="pick(row)">
              <strong>{{ row.name }} · {{ l.task }} #{{ row.task_id }}</strong>
              <span>{{ l.root }} #{{ row.root_id }} · {{ l.instance }} #{{ row.instance_id || '—' }} · {{ l[row.state] }}</span>
            </button>
          </div>
          <Relations v-else v-model="zoom" :instances="mode === 'instances'" :nodes="matches" :edges="snapshot.edges"
            :selected="selected" :labels="l" @select="pick" />
          <template v-if="candidates.length">
            <h3>{{ l.uncalled }}</h3>
            <p class="candidate" v-for="item of candidates" :key="[item.task_id,item.role_id,item.version].join('/')">
              {{ item.name }} · {{ l.version }} {{ item.version }} · {{ l.task }} #{{ item.task_id }}
            </p>
          </template>
          <details class="recent-events">
            <summary>{{ l.recent }} · {{ recent.length }}</summary>
            <ol>
              <li v-for="event of recent" :key="event.event_id" :data-event="event.event_id">
                <button @click="pick(matches.find(row => row.task_id === event.task_id)); edition = event.attempt_no">
                  <strong>#{{ event.event_id }} · {{ event.kind }}</strong>
                  <span>{{ l.task }} #{{ event.task_id }} · {{ l.attempt }} {{ event.attempt_no }} · {{ stamp(event.occurred_at) }}</span>
                  <span v-if="event.call_id">{{ event.call_id }}</span>
                </button>
              </li>
            </ol>
          </details>
        </div>
        <div v-if="current" class="task-side" data-testid="task-side" :data-task="selected">
          <h3>{{ current.name }}</h3>
          <p>{{ l.root }} #{{ current.root_id }} · {{ l.task }} #{{ selected }} · {{ l.instance }} #{{ current.instance_id || '—' }}</p>
          <p>{{ l.role }} #{{ current.role_id }} · {{ l.version }} {{ current.version }} · {{ l.revision }} {{ current.revision_no }}</p>
          <label>{{ l.select }}
            <select v-model="edition" @change="pending = undefined">
              <option v-for="row of current.attempts" :key="row.attempt_no" :value="row.attempt_no">
                {{ l.attempt }} {{ row.attempt_no }} · {{ l[row.state] || row.state }}
              </option>
            </select>
          </label>
          <template v-if="attempt">
            <p>{{ stamp(attempt.created_at) }}</p>
            <div v-if="pending" class="confirm" role="alert">
              <p>{{ canStop ? l['ask_' + pending.scope] : l.changed }}</p>
              <button :disabled="stopping" @click="pending = undefined">{{ l.cancel }}</button>
              <button class="danger" :disabled="!canStop || stopping || loading || disabled" @click="stop">
                {{ stopping ? l.stopping : l.confirm }}
              </button>
            </div>
            <div class="stops" v-else>
              <button v-for="scope in attempt.allowed_actions" :key="scope"
                :disabled="loading || stopping || disabled || !stopCommand(current, attempt, scope)" @click="chooseStop(scope)">
                <Square />{{ l['stop_' + scope] }}
              </button>
            </div>
            <template v-if="tools.length">
              <h3>{{ l.tools }} · {{ tools.length }}</h3>
              <details v-for="tool of tools" :key="tool.step_no + '/' + tool.call_id" :data-call="tool.call_id">
                <summary>{{ l.step }} {{ tool.step_no }} · {{ tool.name }} · {{ l[tool.state] }}</summary>
                <p>#{{ tool.event_id }} · {{ tool.call_id }}</p>
                <p v-if="tool.started_at">{{ l.startedAt }} {{ stamp(tool.started_at) }}</p>
                <p v-if="tool.finished_at">{{ l.finishedAt }} {{ stamp(tool.finished_at) }}</p>
              </details>
            </template>
            <template v-if="attempt.files.length || attempt.results.length">
              <h3>{{ l.artifacts }}</h3>
              <Artifact v-for="item of [...attempt.files, ...attempt.results]"
                :key="[selected,edition,item.file_id,item.ref,item.version].join('/')"
                :item="item" :node="current" :attempt="attempt" :labels="l" :request="request" @expired="expired" />
            </template>
          </template>
        </div>
      </div>
    </dialog>
  </Teleport>
</template>

<style scoped src="./graph.css"></style>
