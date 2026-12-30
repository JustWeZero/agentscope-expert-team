<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import {
  ArrowUp, BookOpenText, ChevronDown, CircleAlert, CirclePause, CircleStop, LoaderCircle, Menu,
  Orbit, RefreshCw, SquarePen, X,
} from 'lucide-vue-next'
import Workspace from '../login/Workspace.vue'
import WorkspaceName from '../login/WorkspaceName.vue'
import WorkFiles from '../files/WorkFiles.vue'
import TaskMessages from '../inbox/TaskMessages.vue'
import MemoryPanel from '../memory/MemoryPanel.vue'
import UsagePanel from '../usage/UsagePanel.vue'
import Delivery from '../delivery/Delivery.vue'
import { hasDelivery } from '../delivery/sources'
import Results from '../results/Results.vue'
import SpacePanel from '../spaces/SpacePanel.vue'
import KeyManager from '../keys/KeyManager.vue'
import VariableManager from '../variables/VariableManager.vue'
import Connections from '../connections/Connections.vue'
import CapabilityManager from '../capabilities/CapabilityManager.vue'
import RegistrationManager from '../registration/RegistrationManager.vue'
import SettingsPanel from '../settings/SettingsPanel.vue'
import ModelCenter from '../models/ModelCenter.vue'
import AgentCenter from '../agents/AgentCenter.vue'
import ChatTools from '../chat/ChatTools.vue'
import Review from '../chat/Review.vue'
import { initialFingerprint, modes, same, useChat } from '../chat/session'
import InstanceChoice from '../instances/InstanceChoice.vue'
import RunInfo from '../instances/RunInfo.vue'
import TeamBudget from '../budget/TeamBudget.vue'
import TaskActions from '../instances/TaskActions.vue'
import GoalPanel from '../goals/GoalPanel.vue'
import Health from '../operations/Health.vue'
import Verification from '../operations/Verification.vue'
import TaskGraph from '../task-graph/TaskGraph.vue'
import { operations } from '../instances/commands'
import Inbox from '../questions/Inbox.vue'
import Reply from '../questions/Reply.vue'
import JobCard from '../job-card/JobCard.vue'
import Answer from './Answer.vue'
import Question from './Question.vue'
import GettingStarted from './GettingStarted.vue'
import { useDrafts, clearDrafts } from './drafts'
import { pendingFor, questionId } from '../questions/key.js'
import Sidebar from './Sidebar.vue'
import PersonalSearch from '../search/PersonalSearch.vue'
import ContextMeter from './ContextMeter.vue'
import TurnStats from './TurnStats.vue'
import Reasoning from './Reasoning.vue'
import ToolActivity from './ToolActivity.vue'
import { subscribe } from '../task/stream.js'
import './conversation.css'

const props = defineProps({ user: Object, pending: String, request: Function })
const space = computed(() => props.user.workspaces.find(item => item.workspace_id === props.user.workspace_id))
const emit = defineEmits(['select', 'logout', 'expired'])
const chat = useChat(props.request, failure)
const { targets, ordinary, mode, readOnly, selection, target: expert, files, uploading, blocked } = chat
const defaultUnavailable = ref(false)
const selected = computed(() => ordinary.value.find(item => same(item, expert.value))?.key || '')
const review = ref()
const preparing = ref(false)
const recent = ref([])
const search = ref()
const task = ref(null)
const pinned = ref(false)
const instance = ref()
const instanceContext = computed(() => [
  selection.value?.resource_id, selection.value?.version, mode.value, task.value?.root_id,
].join('/'))
const goal = ref()
watch(instanceContext, () => { instance.value = undefined; goal.value = undefined })
function pinGoal(value) {
  goal.value = value
  if (jobQuestion.value) newGoal.value = true
  instance.value = undefined
  nextTick(() => input.value?.focus())
}
const oneShot = computed(() => expert.value?.kind === 'external' && !expert.value.capability?.continue_context)
const single = computed(() => task.value?.mode === 'once' || (task.value && oneShot.value))
const effort = ref('default')
const drafts = useDrafts(props.user, chat, effort)
const { draft, undo } = drafts
const workspace = ref()
const workFiles = ref()
const agents = ref()
const models = ref()
const onboarding = ref()
const added = ref()
const quoting = ref(false)
const historical = computed(() => pinned.value && !!task.value)
const quote = computed(() => quoting.value && task.value
  ? ['引用第 ' + task.value.turn_number + ' 轮', '问题：' + task.value.message, '答复：' + task.value.answer, '我的问题：'].join('\n')
  : '')
const queued = computed(() => task.value?.inputs?.filter(row => row.kind === 'follow_up' && row.state === 'queued') || [])
const detailsOpen = computed(() => !finalAnswer.value || questions.value.length || task.value?.verification?.length)
const notice = ref('')
const settings = ref()
const inbox = ref()
const questions = computed(() => pendingFor(task.value, props.user.principal_id))
const card = ref()
const jobs = computed(() => card.value?.jobs.filter(job => job.root_id === task.value?.root_id) || [])
const finalAnswer = computed(() => task.value?.state === 'done' || (task.value?.state === 'partial' && !!task.value.answer))
const newGoal = ref(false)
const jobQuestion = computed(() => questions.value.length > 0 && jobs.value.length > 0)
watch(() => task.value?.root_id, () => { newGoal.value = false })
watch(() => questions.value.length, count => { if (!count) newGoal.value = false })
watch([jobQuestion, newGoal], ([pending, composing]) => {
  if (!pending || composing) return
  const form = document.activeElement?.closest('[data-testid="reply-form"]')
    || thread.value?.querySelector('[data-testid="reply-form"]')
  form?.scrollIntoView({ block: 'center' })
}, { flush: 'post' })

function locateJob(job) {
  const row = document.getElementById('job-' + job.job_id)
  row?.focus({ preventScroll: true })
  row?.scrollIntoView({ block: 'center' })
}

async function changeComposer(show) {
  newGoal.value = show
  await nextTick()
  if (show) input.value?.focus()
  else thread.value?.querySelector('[data-testid="reply-form"] textarea')?.focus({ preventScroll: true })
}
const sendMode = ref(null)
const error = ref('')
const loading = ref(true)
const busy = ref(false)
const offline = ref(false)
const menu = ref(false)
const input = ref(null)
const thread = ref(null)
const running = computed(() => task.value?.state === 'active')
const waiting = computed(() => task.value?.state === 'waiting')
const unfinished = computed(() => running.value || waiting.value)
const parallel = computed(() => !!(unfinished.value && !single.value && task.value.instance_id && instance.value))
const paused = computed(() => unfinished.value && (!task.value.instance_id || single.value))
const placeholder = computed(() => {
  if (loading.value) return '正在读取对话…'
  if (historical.value) return quoting.value ? '围绕引用的本轮内容提问…' : '可先写下追问，再选择上下文…'
  if (expert.value?.kind === 'external') return '请用 JSON 对象填写本次工具参数…'
  if (!task.value) return '输入你的问题…'
  if (!expert.value) return '专家不可用，请新建对话'
  if (goal.value) return '输入新目标，可附上补充材料…'
  if (unfinished.value && !paused.value) return '另发新任务，原任务会保留…'
  if (waiting.value) return '任务暂停，暂时无法追问'
  if (paused.value) return single.value ? '单次运行中…' : '任务进行中，可选择并行提问'
  return '继续追问…'
})
const activity = computed(() => task.value?.activity || [])
const querying = computed(() => running.value && ['tool.started', 'tool.delta'].includes(activity.value.at(-1)?.kind))
const canCancel = computed(() => !offline.value && !pendingReceipt.value && unfinished.value && task.value.allowed_actions.find(a => a.command === 'cancel'))
const title = computed(() => {
  if (expert.value) return expert.value.name
  const old = recent.value.find(r => r.conversation_id === task.value?.conversation_id)?.expert
  return old && !old.startsWith('catalog/') ? old : '已选目标'
})
const suggestions = ['解释一个概念', '整理一段文字', '帮我拟个计划']
const prompts = ['请用通俗的语言解释', '请整理下面的文字，提炼要点。\n', '请帮我制定一份计划，目标是']
const locked = computed(() => props.pending || busy.value || preparing.value || uploading.value)
const cannotSend = computed(() => !!(locked.value || loading.value || !expert.value || !draft.value.trim()
  || offline.value || (historical.value && !quoting.value) || expert.value?.service_unknown
  || blocked.value || pendingReceipt.value || paused.value || single.value))
let generation = 0
let close = () => {}
let timer
let accessTimer
let backoff = 800
const receiptKey = ['aet.receipt', props.user.org_id, props.user.principal_id, props.user.workspace_id].join('.')
const draftId = () => task.value?.conversation_id || history.state?.composer
const changes = typeof BroadcastChannel === 'function' ? new BroadcastChannel(receiptKey + '.changes') : null
const pendingReceipt = ref(readReceipt())
const receiptMissing = ref(false)

function readReceipt() {
  try {
    const saved = JSON.parse(sessionStorage.getItem(receiptKey))
    if (['submit', 'reopen', 'cancel', 'reply', ...Object.keys(operations)].includes(saved?.command)
      && /^[0-9a-f-]{36}$/.test(saved.key)) return saved
  } catch { /* Private browsing can disable storage. */ }
  return null
}

function remember(receipt) {
  receiptMissing.value = false
  pendingReceipt.value = receipt
  try {
    if (receipt) sessionStorage.setItem(receiptKey, JSON.stringify(receipt))
    else sessionStorage.removeItem(receiptKey)
  } catch { /* Keep the receipt in memory for the lifetime of this page. */ }
}

async function checkAccess() {
  const id = generation
  try {
    const user = await props.request('auth/me')
    if (id === generation && (user.org_id !== props.user.org_id || user.principal_id !== props.user.principal_id
      || user.workspace_id !== props.user.workspace_id)) clearAccess()
    else if (id === generation && JSON.stringify(user) !== JSON.stringify(props.user)) emit('expired')
    else if (id === generation) inbox.value?.refresh()
  } catch (e) {
    if (id === generation && ['unauthenticated', 'forbidden', 'recovery'].includes(e.code)) clearAccess()
  }
}

function stop() {
  generation++
  review.value?.finish()
  close()
  clearTimeout(timer)
}

function clearAccess() {
  drafts.leave()
  clearDrafts()
  stop()
  search.value?.close()
  inbox.value?.clear()
  task.value = null
  recent.value = []
  targets.value = []
  chat.reset()
  draft.value = ''
  remember(null)
  history.replaceState(null, '', './')
  error.value = '当前空间的访问权限已变化，请重新登录或切换空间。'
  emit('expired')
}

async function resultDenied(source) {
  if (!task.value) return
  const { root_id, conversation_id } = task.value
  for (const turn of [task.value, ...task.value.history]) {
    for (const row of turn.activity) {
      if (row.tool?.result_ref?.ref === source.ref) {
        row.tool = { name: row.tool.name, access_lost: true }
      }
    }
  }
  await open(root_id, true, conversation_id)
  if (task.value?.root_id === root_id) error.value = '此结果已不可访问，已清除读取的内容。'
}

function uncertain(e) {
  return typeof e.code !== 'string' || ['internal_error', 'unavailable'].includes(e.code)
}

function failure(e) {
  if (['unauthenticated', 'forbidden'].includes(e.code)) return clearAccess()
  if (['draft_unavailable', 'invalid_attachment'].includes(e.code)) chat.expired()
  error.value = typeof e.code === 'string' ? e.message : '连接已中断，请重新查看任务状态。'
}

async function list(id) {
  const [data, available] = await Promise.all([props.request('conversations'), props.request('chat/targets')])
  if (id !== generation) return
  recent.value = data.recent
  targets.value = available.items
  defaultUnavailable.value = !!available.default_unavailable
  if (!task.value && !selection.value && !defaultUnavailable.value) {
    chat.reset(ordinary.value.find(item => item.is_default) || ordinary.value.find(item => item.key === item.resource_id))
  }
  const latest = task.value && data.recent.find(r => r.conversation_id === task.value.conversation_id)
  if (!pinned.value && latest && latest.root_id !== task.value.root_id) {
    history.replaceState(null, '', './?task=' + latest.root_id)
    await open(latest.root_id, false, latest.conversation_id)
  }
}

async function modelChanged(binding) {
  const id = generation
  try {
    await list(id)
    if (id === generation && task.value && !expert.value) {
      await open(task.value.root_id, true, task.value.conversation_id)
    }
    if (id === generation && !task.value && binding && ordinary.value.some(item => same(item, binding))) {
      if (!files.value.length) chat.reset(binding)
      else if (!same(binding, expert.value)) added.value = binding
    }
  } catch (e) {
    if (id === generation) failure(e)
  }
}

function changed(event, publish = true) {
  if (publish) changes?.postMessage(event)
  if (event.removed) {
    drafts.discard(event.id)
    search.value?.close()
    inbox.value?.clear()
    inbox.value?.refresh()
    recent.value = recent.value.filter(item => item.conversation_id !== event.id)
  }
  if (event.removed && task.value?.conversation_id === event.id) {
    draft.value = ''
    chat.reset()
    remember(null)
    history.replaceState(null, '', './')
    open(null)
  } else list(generation).catch(failure)
}

async function open(root, keep = false, conversation) {
  stop()
  if (!keep) offline.value = false
  if (!root) pinned.value = false
  if (pinned.value) conversation = undefined
  const id = generation
  const path = conversation ? 'conversations/' + conversation : 'tasks/' + root
  menu.value = false
  error.value = ''
  if (!keep) {
    backoff = 800
    task.value = null
    loading.value = true
  }
  const reload = () => open(root, true, conversation)
  function reconnect() {
    offline.value = true
    clearTimeout(timer)
    timer = setTimeout(reload, backoff)
    backoff = Math.min(8000, backoff * 2)
  }
  function connect() {
    if (id !== generation) return
    const current = fn => () => { if (id === generation) fn() }
    close = subscribe(task.value, path, {
      reload: current(reload),
      lost: current(() => {
        recent.value = []
        targets.value = []
        changed({ id: task.value.conversation_id, removed: true }, false)
      }),
      connected: current(() => { offline.value = false; backoff = 800 }),
      disconnected: current(() => {
        if (unfinished.value) return reconnect()
        // The confirmed answer is usable even if the background conversation feed is down.
        clearTimeout(timer)
        timer = setTimeout(connect, backoff)
        backoff = Math.min(8000, backoff * 2)
      }),
    })
  }
  try {
    const snapshot = root && await props.request(path)
    if (id !== generation) return
    if (snapshot && !conversation && !pinned.value && !['active', 'waiting'].includes(snapshot.state)) {
      return open(root, keep, snapshot.conversation_id)
    }
    if (snapshot?.questions?.length || questions.value.length) inbox.value?.refresh()
    if (snapshot && (!same(selection.value, snapshot.task) || mode.value !== (snapshot.mode || 'chat'))) {
      chat.reset(snapshot.task, snapshot.mode || 'chat')
    }
    task.value = snapshot || null
    offline.value = false
    if (snapshot && root !== snapshot.root_id) history.replaceState(null, '', './?task=' + snapshot.root_id)
    if (!keep || (snapshot && root !== snapshot.root_id)) effort.value = snapshot?.effort || 'default'
    if (snapshot && (!pinned.value || unfinished.value)) connect()
    await list(id)
    if (id === generation) {
      drafts.restore(draftId(), !snapshot)
      if (!keep && draft.value) nextTick(() => input.value?.focus({ preventScroll: true }))
    }
  } catch (e) {
    if (id !== generation) return
    if (root && uncertain(e)) return reconnect()
    offline.value = false
    if (e.code === 'not_found') {
      drafts.leave()
      task.value = null
      draft.value = ''
      chat.reset()
      if (keep) remember(null)
      inbox.value?.clear()
      inbox.value?.refresh()
      recent.value = []
      history.replaceState(null, '', './')
      await list(id).catch(() => {})
      if (id !== generation) return
      drafts.restore()
    }
    failure(e)
  } finally {
    if (id === generation) loading.value = false
  }
}

function leaveComposer() {
  drafts.leave()
  instance.value = goal.value = added.value = undefined
  quoting.value = readOnly.value = false
  notice.value = ''
  effort.value = 'default'
}

function locationChanged() {
  const params = new URLSearchParams(location.search)
  const root = params.get('task')
  pinned.value = params.get('view') === 'task'
  leaveComposer()
  return open(/^[1-9]\d{0,18}$/.test(root) ? root : null)
}

function navigate(root, conversation, exact = false) {
  menu.value = false
  if (!root && !task.value && !loading.value && !location.search) {
    input.value?.focus()
    return
  }
  leaveComposer()
  pinned.value = exact
  history.pushState(null, '', root ? './?task=' + root + (exact ? '&view=task' : '') : './')
  return open(root, false, conversation)
}

async function latest() {
  await navigate(task.value.root_id, task.value.conversation_id)
  input.value?.focus()
}

function quoteTurn() {
  quoting.value = !quoting.value
  instance.value = goal.value = undefined
  nextTick(() => input.value?.focus())
}

function switchAdded() {
  if (!confirm('切换到新专家后需重新添加附件，确认切换？')) return
  choose(added.value)
}

async function chooseQuestion(item) {
  const latest = recent.value.find(row => row.conversation_id === item.conversation_id)
  await navigate(item.root_id, item.conversation_id, latest?.root_id !== item.root_id)
  if (task.value?.conversation_id !== item.conversation_id) return
  await nextTick()
  const field = document.getElementById('reply-' + questionId(item))
  if (field) field.focus()
  else {
    error.value = '这个问题已失效，请查看最新的待补充信息。'
    inbox.value?.refresh()
  }
}

function guideQuestion(body) {
  return action(body, 'tasks/' + body.root_id + '/guides')
}

async function action(body, path) {
  if (locked.value || pendingReceipt.value) return
  const id = generation
  const key = crypto.randomUUID()
  busy.value = true
  error.value = ''
  remember({ command: body.command, key, conversation: draftId() })
  try {
    let receipt
    try {
      receipt = await props.request(path, body, key)
    } catch (e) {
      if (!uncertain(e)) {
        remember(null)
        throw e
      }
      receipt = await props.request('task-receipts?command=' + body.command, null, key)
    }
    remember(null)
    if (id !== generation) return
    if (body.command === 'submit' || body.command === 'reopen') {
      drafts.discard(draftId())
      navigate(receipt.root_id)
    } else {
      inbox.value?.refresh()
      await open(receipt.root_id, true)
    }
    return receipt
  } catch (e) {
    if (id !== generation) return
    if (['unauthenticated', 'forbidden'].includes(e.code)) clearAccess()
    else if (pendingReceipt.value) error.value = '发送状态未确认。请查询收据，避免重复发送。'
    else if (body.command === 'reopen' && ['source_changed', 'not_found'].includes(e.code)) {
      goal.value = undefined
      failure(e)
    }
    else if (['permissions_changed', 'release_revoked'].includes(e.code)) {
      if (task.value && body.command !== 'submit') {
        const root = task.value.root_id
        await open(root, true)
        if (task.value?.root_id === root) failure(e)
      } else {
        await list(id).catch(failure)
        if (id === generation) failure(e)
      }
    }
    else if (body.command === 'cancel' || body.command === 'reply' || operations[body.command]) {
      const root = task.value.root_id
      await open(root, true)
      if (body.command !== 'cancel' && task.value?.root_id === root) failure(e)
    }
    else failure(e)
  } finally {
    busy.value = false
  }
}

async function refresh() {
  if (!pendingReceipt.value) {
    if (task.value) return open(task.value.root_id, true, task.value.conversation_id)
    return locationChanged()
  }
  const id = generation
  const { command, key, conversation } = pendingReceipt.value
  busy.value = true
  try {
    const receipt = await props.request('task-receipts?command=' + command, null, key)
    if (id !== generation) return
    remember(null)
    const created = command === 'submit' || command === 'reopen'
    if (created) drafts.discard(conversation)
    navigate(receipt.root_id, undefined, !created && pinned.value)
  } catch (e) {
    if (id !== generation) return
    if (e.code === 'not_found') {
      receiptMissing.value = true
      error.value = '暂未查到收据。请稍后再查，或联系部署方确认。'
    } else failure(e)
  } finally {
    if (id === generation) loading.value = false
    busy.value = false
  }
}

function dismissReceipt() {
  if (confirm('上一次操作仍可能已生效。停止查询后，请先检查最近对话，以免重复发送。')) {
    remember(null)
    locationChanged()
  }
}

function choose(item, next = 'chat') {
  if (locked.value || !item) return
  added.value = undefined
  error.value = ''
  if (task.value) {
    const text = draft.value
    leaveComposer()
    pinned.value = false
    history.pushState({ composer: crypto.randomUUID() }, '', './')
    drafts.restore(history.state.composer, true)
    draft.value = text
    open(null)
  }
  chat.reset(item, next)
  nextTick(() => input.value?.focus())
}

function selectOrdinary(event) {
  const item = ordinary.value.find(t => t.key === event.target.value)
  if (same(item, expert.value)) return
  if (files.value.length && !confirm('切换目标后需重新添加附件，确认切换？')) {
    event.target.value = selected.value
    return
  }
  choose(item)
}

async function send() {
  if (cannotSend.value) return
  const id = generation
  const original = draft.value
  const message = quote.value + original
  if (message.length > 32000) {
    error.value = '引用和问题合计超过 32000 字，请缩短问题或选取部分原文。'
    return
  }
  const body = chat.payload(quoting.value ? undefined : task.value?.conversation_id)
  const source = goal.value
  if (source) body.instance = { mode: 'new' }
  else if (instance.value) body.instance = instance.value
  preparing.value = true
  error.value = ''
  try {
    let fingerprint = !body.instance && initialFingerprint(body, expert.value)
    if (!fingerprint) {
      const preview = await props.request('chat/preview', source?.sources.length ? { ...body, source } : body)
      if (id !== generation || !same(body, expert.value)) return
      if (!preview.fingerprint) throw new Error()
      if (!await review.value.review(preview)) {
        nextTick(() => input.value?.focus())
        return
      }
      fingerprint = preview.fingerprint
    }
    if (id !== generation || !same(body, expert.value) || original !== draft.value) return
    preparing.value = false
    if (source) {
      delete body.mode
      delete body.instance
      await action({ command: 'reopen', ...body, ...source, fingerprint,
        message, effort: effort.value }, 'tasks/' + source.source_root_id + '/reopen')
    } else {
      await action({ command: 'submit', ...body, fingerprint,
        message, effort: effort.value }, 'tasks')
    }
  } catch (e) {
    if (id === generation) failure(e)
  } finally {
    preparing.value = false
  }
}

async function applyExample(index) {
  const field = input.value
  const before = draft.value
  const prefix = prompts[index].trimEnd() + (before ? '\n' : '')
  if (prefix.length + before.length > 32000) {
    notice.value = '添加示例会超出 32000 字，已保留原文。'
    return
  }
  const start = field.selectionStart
  const end = field.selectionEnd
  draft.value = prefix + before
  undo.value = { before, start, end, after: draft.value }
  await nextTick()
  field.focus()
  field.setSelectionRange(start + prefix.length, end + prefix.length)
}

async function undoExample() {
  const { before, start, end } = undo.value
  draft.value = before
  undo.value = undefined
  await nextTick()
  input.value.focus()
  input.value.setSelectionRange(start, end)
}

async function insertPrompt(body) {
  if (draft.value.length + body.length + (draft.value ? 1 : 0) > 32000) {
    notice.value = '合并后超过 32000 字，请先缩短草稿。'
    return
  }
  if (jobQuestion.value) newGoal.value = true
  draft.value = draft.value ? draft.value + '\n' + body : body
  menu.value = false
  await nextTick()
  input.value?.focus()
}

function dropFiles(event) {
  if (locked.value || paused.value || pendingReceipt.value || !event.dataTransfer.files.length) return
  if (!expert.value || (expert.value.capability && !expert.value.capability.fields.includes('files'))) {
    notice.value = '请先选择可接收附件的目标。'
    return
  }
  chat.upload([...event.dataTransfer.files])
}

function disconnected() {
  if (!unfinished.value || pendingReceipt.value) return
  close()
  offline.value = true
  clearTimeout(timer)
  timer = setTimeout(refresh, backoff)
}

function online() {
  if (offline.value && !busy.value) refresh()
}

function keydown(event) {
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'z' && !event.shiftKey
      && !event.isComposing && undo.value?.after === draft.value) {
    event.preventDefault()
    return undoExample()
  }
  if (event.key !== 'Enter' || event.shiftKey || event.isComposing) return
  if (sendMode.value === 'enter' || (sendMode.value === 'ctrl_enter' && (event.ctrlKey || event.metaKey))) {
    event.preventDefault()
    send()
  }
}

watch(() => [loading.value, task.value?.progress, task.value?.reasoning, task.value?.answer, task.value?.state,
  activity.value.at(-1)?.event_id, questions.value.map(questionId).join(',')], async () => {
  await nextTick()
  if (loading.value || !thread.value) return
  if (questions.value.length) thread.value.querySelector('[data-testid="waiting"]')?.scrollIntoView({ block: 'start' })
  else thread.value.scrollTop = thread.value.scrollHeight
})
onMounted(() => {
  if (changes) changes.onmessage = e => changed(e.data, false)
  refresh()
  accessTimer = setInterval(checkAccess, 15000)
  window.addEventListener('focus', checkAccess)
  window.addEventListener('offline', disconnected)
  window.addEventListener('online', online)
  window.addEventListener('popstate', locationChanged)
})
onBeforeUnmount(() => {
  changes?.close()
  stop()
  clearInterval(accessTimer)
  window.removeEventListener('focus', checkAccess)
  window.removeEventListener('offline', disconnected)
  window.removeEventListener('online', online)
  window.removeEventListener('popstate', locationChanged)
})
</script>

<template>
  <button v-if="menu" class="shade" aria-label="收起菜单" @click="menu = false" />
  <aside :class="{ expanded: menu }">
    <div class="side-top">
      <button class="start" :disabled="locked" @click="navigate(null)"><SquarePen />新对话</button>
      <button class="compact" aria-label="关闭菜单" @click="menu = false"><X /></button>
    </div>
    <PersonalSearch ref="search" :request="request" :disabled="!!locked" @expired="clearAccess"
      @select="navigate" />
    <Sidebar :recent="recent" :current="task?.conversation_id" :disabled="!!locked" :request="request"
      @navigate="navigate" @changed="changed" @expired="clearAccess">
      <TaskMessages :space="space" :root="task?.root_id" :request="request" :disabled="!!locked" @expired="clearAccess" />
      <WorkFiles ref="workFiles" :space="space" :root="task?.root_id" :request="request" :disabled="!!locked" @expired="clearAccess" />
      <AgentCenter ref="agents" :space="space" :manage="space.kind !== 'personal' && user.managed_workspace_ids.includes(space.workspace_id)" :request="request" :disabled="!!locked" @expired="clearAccess" @changed="modelChanged" />
      <UsagePanel :space="space" :root="task?.root_id" :request="request" :disabled="!!locked"
        :admin="user.managed_workspace_ids.includes(user.workspace_id)" @open="navigate($event, undefined, true)" @expired="clearAccess" />
      <details>
        <summary>个人偏好</summary>
        <SettingsPanel ref="settings" :request="request" :disabled="!!locked"
          :remaining="32000 - draft.length - (draft ? 1 : 0)"
          @expired="clearAccess" @mode="sendMode = $event" @insert="insertPrompt" />
        <KeyManager :space="space" :request="request" :disabled="!!pending" @expired="clearAccess" />
        <Connections :key="space.workspace_id" :request="request" :disabled="!!locked" @expired="clearAccess" @changed="modelChanged" />
        <CapabilityManager :space="space" :request="request" :disabled="!!pending" @expired="clearAccess" />
      </details>
      <details>
        <summary>空间管理</summary>
        <ModelCenter ref="models" @published="onboarding?.load()" :space="space" :request="request" :disabled="!!locked" @expired="clearAccess"
          @bound="modelChanged" @disabled="modelChanged" />
        <SpacePanel :user="user" :space="space" :request="request" :disabled="!!locked"
          @select="emit('select', $event)" @expired="clearAccess" />
        <VariableManager :user="user" :request="request" :disabled="!!pending" @expired="clearAccess" />
        <Connections v-if="space.kind !== 'personal' && user.managed_workspace_ids.includes(space.workspace_id)"
          :key="'shared-' + space.workspace_id" shared :request="request" :disabled="!!locked" @expired="clearAccess" @changed="modelChanged" />
        <Health v-if="space.kind === 'public' && ['admin', 'owner'].includes(user.role)"
          :request="request" :disabled="!!locked" @expired="clearAccess" />
        <RegistrationManager v-if="['owner', 'admin'].includes(user.role)" :request="request"
          :disabled="!!pending" @expired="clearAccess" />
      </details>
    </Sidebar>
    <Workspace ref="workspace" :user="user" :pending="pending" @select="emit('select', $event)" @logout="emit('logout')" />
  </aside>
  <div class="conversation">
    <div class="toolbar">
      <button class="compact" aria-label="打开菜单" @click="menu = true"><Menu /></button>
      <div class="conversation-title">
        <button class="switch-space" type="button" aria-label="切换工作空间" :disabled="!!locked" @click="workspace.open()">
          <WorkspaceName :space="space" current data-testid="active-workspace" /><ChevronDown />
        </button>
        <div v-if="ordinary.length && !task && mode === 'chat'" class="choose">
          <select aria-label="选择预置专家" :value="selected" @change="selectOrdinary" :disabled="!!(locked || pendingReceipt)">
            <option v-if="!expert" value="" disabled>请选择可用专家</option>
            <option v-for="item in ordinary" :key="item.key" :value="item.key">{{ item.label }}</option>
          </select>
          <ChevronDown />
        </div>
        <strong v-else-if="task || expert" :title="title">{{ title }}</strong>
      </div>
      <span class="tag" v-if="task || (expert && mode !== 'chat')">{{ mode !== 'chat' ? modes[mode] + ' · ' : '' }}第 {{ selection?.version }} 版</span>
      <a v-if="task" class="replay-link" :href="`./?replay=${encodeURIComponent(task.root_id)}`">历史回放</a>
      <Inbox ref="inbox" :space="space" :request="request" :principal="user.principal_id" :recent="recent"
        :disabled="!!locked" @expired="clearAccess" @select="chooseQuestion" />
      <button class="compact right" aria-label="开始新对话" title="开始新对话" :disabled="locked" @click="navigate(null)"><SquarePen />新对话</button>
    </div>
    <div class="scroll" ref="thread">
      <div v-if="loading" class="welcome" role="status"><LoaderCircle class="spinner" />正在读取对话…</div>
      <div v-else-if="!task" class="welcome">
        <div class="orbit"><Orbit /></div>
        <h2>{{ expert ? '今天想聊点什么？' : defaultUnavailable ? '默认目标已不可用' : '暂无可用专家' }}</h2>
        <p v-if="expert" class="greeting">向{{ expert.name }}提问，{{ mode === 'once' || oneShot ? '仅运行一次。' : '可在同一对话中继续追问。' }}</p>
        <template v-else>
          <p v-if="defaultUnavailable">当前绑定已失效，请手动选择其他可用版本。</p>
          <p v-else-if="space.kind === 'public'">所有成员共用这个空间，每个人的对话仅自己可见。</p>
          <p v-else-if="space.kind === 'personal'">只有你能进入这个个人空间。</p>
          <GettingStarted v-if="!targets.length" ref="onboarding" :space="space" :request="request" :disabled="!!locked"
            @models="models.open()" @create="agents.startExpert()" @expired="clearAccess" />
          <p v-else>请选择可用的对话目标。</p>
        </template>
        <div v-if="expert" class="ideas">
          <button v-for="(label, i) in suggestions" :key="label" :disabled="!!(locked || pendingReceipt)"
            @click="applyExample(i)">{{ label }}</button>
        </div>
      </div>
      <article v-else :data-state="task.state" :data-cursor="task.cursor" data-testid="dialogue">
        <div v-for="turn in task.history" :key="turn.root_id" class="past-turn" data-testid="history">
          <Question :turn="turn" @preview="workFiles.open" />
          <div class="byline"><Orbit />{{ title }}</div>
          <ToolActivity v-if="turn.activity?.length" :turn="turn" historical :request="request" @denied="resultDenied" />
          <template v-if="turn.state === 'done'">
            <Reasoning v-if="turn.reasoning" :text="turn.reasoning" />
            <Answer :text="turn.answer" />
            <Results v-if="!hasDelivery(turn)" :request="request" :root="turn.root_id" @expired="clearAccess" />
            <TurnStats v-if="!turn.unmet_requirements?.length" :stats="turn.stats" />
          </template>
          <p v-else-if="turn.state === 'active' || turn.state === 'waiting'" class="activity">{{ turn.state === 'active' ? '正在处理' : '等待中' }}</p>
          <p v-else-if="!hasDelivery(turn)" class="activity">{{ turn.state === 'cancelled' ? '已取消生成' : '未完成' }} · 未加入上下文</p>
          <Delivery v-if="hasDelivery(turn)" :turn="turn" :request="request" @expired="clearAccess" />
          <Verification v-for="item in task.pending_operations?.filter(op => op.root_id === turn.root_id)"
            :key="turn.root_id + '/' + item.operation_id" :item="item" :root="turn.root_id" :request="request"
            :disabled="!!(locked || pendingReceipt)" @expired="clearAccess" @changed="refresh" />
          <details class="run-details">
            <summary>运行详情 · 任务 #{{ turn.root_id }}</summary>
            <RunInfo :turn="turn" expanded :disabled="!!locked" @restore="insertPrompt" />
          </details>
          <a class="replay-link" :href="`./?replay=${encodeURIComponent(turn.root_id)}`">回放此任务</a>
          <button v-if="turn.instance_id" type="button" class="insert"
            :disabled="!!(locked || pendingReceipt)" @click="navigate(turn.root_id, undefined, true)">查看任务 #{{ turn.root_id }}</button>
        </div>
        <Question :turn="task" data-testid="question" @preview="workFiles.open" />
        <div class="byline"><Orbit />{{ title }}</div>
        <Verification v-for="item in task.verification" :key="task.root_id + '/' + item.operation_id"
          :item="item" :root="task.root_id" :request="request" :disabled="!!(locked || pendingReceipt)"
          @expired="clearAccess" @changed="refresh" />
        <Reasoning v-if="task.reasoning && (running || task.state === 'done')" :key="task.root_id"
          :text="task.reasoning" :active="running && !querying && !task.progress" />
        <ToolActivity v-if="activity.length" :key="task.root_id" :turn="task" :request="request" @denied="resultDenied" />
        <Answer v-if="finalAnswer" :text="task.answer" :jobs="jobs" @locate="locateJob" />
        <JobCard ref="card" :key="'jobs-' + task.root_id" :root="task.root_id" :snapshot="task" :request="request"
          :pending="questions.length > 0" :final="finalAnswer"
          :disabled="!!(locked || pendingReceipt || offline)" @expired="clearAccess" @changed="refresh" />
        <div v-if="running && !questions.length">
          <p v-if="task.progress" class="answer progress" data-testid="progress">{{ task.progress }}</p>
          <p v-if="!offline && !querying && (!task.reasoning || task.progress)" role="status" class="activity">
            <LoaderCircle class="spinner" />{{ task.task.state === 'ready' ? '正在排队…' : task.context?.compressing ? '正在压缩上下文…' : activity.length ? '正在继续回答…' : '正在生成…' }}
          </p>
        </div>
        <template v-else-if="waiting || questions.length">
          <p role="status" class="activity" data-testid="waiting">
            <template v-if="jobQuestion">原问题待回复，作业结果会独立保留。</template>
            <template v-else-if="questions.length">请补充原问题。其他等待项会继续按各自状态处理。</template>
            <template v-else>
              <CirclePause />{{ task.blocked?.reason || '工具结果待核实，任务已暂停。' }}系统不会自动重发。{{ task.blocked?.next_step }}
            </template>
          </p>
          <Reply v-for="q in questions" v-show="!jobQuestion || !newGoal" :key="questionId(q)" :question="q"
            :jobs="jobs" :disabled="!!(locked || pendingReceipt || offline || (jobQuestion && newGoal))"
            :epoch="task.stop_epoch" :guide="task.instance_id ? guideQuestion : undefined"
            @reply="action($event, 'tasks/' + task.root_id + '/replies')" />
        </template>
        <p v-else-if="task.state === 'cancelled'" class="activity" role="status"><CircleStop />已取消生成</p>
        <div v-else-if="!finalAnswer && task.blocked && !task.unmet_requirements?.length" class="error" role="alert">
          <CircleAlert />
          <div>
            <p>{{ task.blocked.reason }}</p>
            <p v-if="task.budget" data-testid="budget">
              停在第 {{ task.budget.step_no }} 步，剩余 {{ task.budget.remaining_steps }} 步、{{ task.budget.remaining_ms / 1000 }} 秒。
            </p>
            <p>{{ task.blocked.next_step }}</p>
          </div>
        </div>
        <Delivery v-if="hasDelivery(task)" :turn="task" :request="request" @expired="clearAccess" />
        <Results v-else-if="task.state === 'done' || task.state === 'failed' && activity.length && task.mode !== 'supervisor'"
          :request="request" :root="task.root_id" :key="'result-' + task.root_id" @expired="clearAccess" />
        <TurnStats v-if="task.state === 'done' && !task.unmet_requirements?.length" :stats="task.stats" />
        <details class="run-details" :key="task.root_id + '/' + task.state" :open="!!detailsOpen">
          <summary>运行详情 · 任务 #{{ task.root_id }}</summary>
          <p v-if="task.stats?.output_tokens" class="speed">平均 {{ (task.stats.elapsed_ms / task.stats.output_tokens).toFixed(1) }} 毫秒/输出 Token，含首字等待</p>
          <TaskGraph :key="'graph-' + task.root_id" :task="task" :request="request"
            :disabled="!!(locked || pendingReceipt)" @expired="clearAccess" @changed="refresh" />
          <MemoryPanel v-if="task.instance_id" :root="task.root_id" :key="'memory-' + task.root_id" :request="request" @expired="clearAccess" />
          <RunInfo :turn="task" expanded :disabled="!!locked" @restore="insertPrompt" :key="'run-' + task.root_id" />
          <TeamBudget v-if="task.team_budget" :budget="task.team_budget" :task="task.task.task_id" />
        </details>
        <GoalPanel v-if="task.instance_id && !single && expert && !historical" :key="'goal-' + task.root_id + task.state"
          :task="task" :request="request" :disabled="!!(locked || pendingReceipt || offline)"
          @pin="pinGoal" @expired="clearAccess" @open="navigate($event, undefined, true)" />
        <TaskActions :task="task" :targets="targets" :key="'actions-' + task.root_id"
          :disabled="!!(locked || pendingReceipt || offline)" @action="action" @restart="choose" />
      </article>
    </div>
    <div class="compose">
      <ContextMeter v-if="task && !historical" :context="task.context" :limit="expert?.context_limit" />
      <div v-if="offline" class="info" role="status">
        <LoaderCircle class="spinner" />连接中断，正在查询原任务结果，请勿重复提交。
        <button type="button" @click="refresh">查询结果</button>
      </div>
      <div v-if="expert?.service_unknown" class="error" role="alert">无法确认模型接收方，请联系管理员重新发布或选择其他目标。</div>
      <div v-if="added" class="info" role="status">
        已添加专家，当前草稿未切换。
        <button type="button" @click="added = undefined">保留当前目标</button>
        <button type="button" :disabled="!!locked" @click="switchAdded">切换并重新添加附件</button>
      </div>
      <div v-if="notice" class="info" role="status">{{ notice }}<button type="button" @click="notice = ''">关闭</button></div>
      <div v-if="historical" class="info history-scope">
        <span v-if="quoting">新对话只引用第 {{ task.turn_number }} 轮的问答，不带入其他轮次或原附件。</span>
        <span v-else>正在查看第 {{ task.turn_number }} 轮，{{ task.later_turns ? '之后还有 ' + task.later_turns + ' 轮更新' : '这是当前最新一轮' }}。</span>
        <button v-if="!quoting" type="button" class="resume" :disabled="!!(locked || pendingReceipt)" @click="latest">回到最新继续问</button>
        <button v-if="finalAnswer && task.answer && !single && expert?.kind === 'native'" type="button"
          :disabled="!!(locked || pendingReceipt)" @click="quoteTurn">{{ quoting ? '取消引用' : '仅引用本轮另开' }}</button>
        <details v-if="quoting" open><summary>将带入的原文</summary><p>{{ quote }}</p></details>
      </div>
      <div v-if="canCancel && queued.length" class="info impact" role="status">
        做完再问 · 已排队 {{ queued.length }} 条。取消后追问将失效，可放回草稿。
      </div>
      <div v-if="error || (pendingReceipt && !busy)" role="alert" class="error">
        <CircleAlert />{{ error || '上一次操作的状态未确认。' }}
        <button :disabled="busy" @click="refresh"><RefreshCw />{{ pendingReceipt ? '查询收据' : '刷新' }}</button>
        <button v-if="receiptMissing && pendingReceipt" :disabled="busy" @click="dismissReceipt">停止查询</button>
      </div>
      <div v-if="questions.length && (paused || (jobQuestion && !newGoal))" class="controls pause-controls">
        <button v-if="jobQuestion && !paused" type="button" class="insert" :disabled="!!locked"
          @click="changeComposer(true)">另开新目标</button>
        <button v-if="canCancel" type="button" class="cancel" data-testid="cancel" :disabled="!!(locked || pendingReceipt)"
          @click="action(canCancel, 'tasks/' + task.root_id + '/cancel')"><CircleStop />取消任务</button>
      </div>
      <div v-else-if="single && !unfinished" class="controls">
        <span>单次运行已结束，无法继续追问。</span>
        <button class="insert" :disabled="!!locked" @click="navigate(null)">开始新对话</button>
      </div>
      <form v-else @submit.prevent="send" @dragover.prevent @drop.prevent="dropFiles">
        <button type="button" v-if="undo && draft === undo.after" class="insert" :disabled="!!locked" @click="undoExample">撤销示例</button>
        <div v-if="jobQuestion" class="other-goal">
          <strong>新目标 · 原问题仍待回复</strong>
          <button type="button" class="insert" :disabled="!!locked" @click="changeComposer(false)">返回补答</button>
        </div>
        <div v-if="!loading" class="target-controls">
          <ChatTools :target="expert" :mode="mode" :items="targets" :files="files" :unfinished="paused"
            :ongoing="!!task" :disabled="!!(locked || pendingReceipt)" :uploading="uploading"
            @choose="choose" @upload="chat.upload" @remove="chat.remove" />
          <label v-if="expert && !paused" class="read-only" title="仅开放读取和计算，不会改写文件、记忆或创建待答问题">
            <input v-model="readOnly" type="checkbox" :disabled="!!(locked || pendingReceipt)" />本次只读
          </label>
          <InstanceChoice v-if="task && !historical && !goal && expert && expert.kind !== 'external' && (!unfinished || (task.instance_id && !single))"
            v-model="instance" :key="instanceContext" :running="unfinished"
            :conversation="task?.conversation_id" :current="task?.instance_id" :target="expert" :request="request"
            :disabled="!!(locked || pendingReceipt)" @expired="clearAccess" />
          <button type="button" class="insert" v-if="parallel" :disabled="!!(locked || pendingReceipt)"
            @click="instance = undefined">退出并行提问</button>
          <button type="button" class="insert" v-if="goal" :disabled="!!(locked || pendingReceipt)"
            @click="goal = undefined">{{ goal.sources.length ? '引用 ' + goal.sources.length + ' 份成果 · 取消引用' : '另开任务 · 取消另开' }}</button>
        </div>
        <small v-if="expert?.capability && !paused">请用 JSON 对象填写参数 · {{ expert.capability.fields.join('、') }} · 仅执行一次</small>
        <textarea ref="input" aria-label="消息" data-testid="message" rows="2" v-model="draft" :readonly="!!(loading || locked || pendingReceipt)"
          maxlength="32000" :placeholder="placeholder" @input="undo = undefined" @keydown="keydown" />
        <div class="controls">
          <label class="effort">思考强度
            <select v-model="effort" aria-label="思考强度" :disabled="!!(locked || loading || paused)">
              <option value="default">默认</option>
              <option value="off">关闭</option>
              <option value="low">低</option>
              <option value="medium">中</option>
              <option value="high">高</option>
            </select>
          </label>
          <button type="button" class="insert" aria-label="插入提示词" :disabled="!!locked"
            @click="settings.open(true)"><BookOpenText aria-hidden="true" />提示词</button>
          <span v-if="sendMode === 'ctrl_enter'">Ctrl / ⌘ + Enter 发送 · Enter 换行</span>
          <span v-else-if="sendMode">Enter 发送 · Shift + Enter 换行</span>
          <span v-else>点击按钮发送</span>
          <button v-if="canCancel && !parallel" type="button" class="cancel" data-testid="cancel" :disabled="locked"
            @click="action(canCancel, 'tasks/' + task.root_id + '/cancel')"><CircleStop />{{ task.mode === 'supervisor' ? '取消整棵任务树' : waiting ? '取消任务' : task.task.state === 'ready' ? '取消排队' : '取消生成' }}</button>
          <button v-if="!paused && (!historical || quoting)" type="submit" class="send" :class="{ separate: unfinished }"
            :aria-label="unfinished ? '另发新任务' : '发送消息'" data-testid="send"
            :disabled="cannotSend">{{ unfinished ? '另发新任务' : '' }}<ArrowUp /></button>
        </div>
      </form>
      <Review ref="review" :target="expert" :mode="mode" :files="files" :quoted-turn="quoting ? task?.turn_number : undefined" />
    </div>
  </div>
</template>

<style scoped>
.toolbar .right { margin-left: 0; }
.send.separate { width: auto; padding: 0 10px; gap: 2px; font-size: 13px; }
.send.separate svg { width: 16px; }
.replay-link { color: var(--accent); font-size: 13px; white-space: nowrap; }
.greeting { overflow-wrap: anywhere; }
.target-controls { display: flex; align-items: center; flex-wrap: wrap; gap: 0 6px; }
.target-controls :deep(ul) { order: 1; width: 100%; }
.controls > span:first-child { display: inline; }
.pause-controls { justify-content: end; }
.other-goal { display: flex; justify-content: space-between; align-items: center; font-size: 14px; }
.switch-space { max-width: 100%; gap: 4px; padding: 3px 0; color: #42615a; }
.switch-space svg { width: 14px; height: 14px; }
.run-details { margin: 9px 0 0; color: var(--secondary); font-size: 13px; }
.run-details > summary, .history-scope summary { cursor: pointer; width: fit-content; padding: 5px; }
.run-details[open] { padding: 8px 12px; border-radius: 10px; background: #f7faf9; }
.speed { margin: 5px; }
.info { margin-top: 8px; background: #edf7f3; padding: 8px 12px; display: flex; gap: 4px 10px; align-items: center; flex-wrap: wrap; border-radius: 10px; color: #244f47; font-size: 14px; }
.info button { color: #006251; font-weight: 600; padding: 6px; }
.info button:hover { background: #d6ede5; }
.info .resume { margin-left: auto; background: var(--accent); color: white; padding: 8px 12px; }
.info .resume:hover { background: #005c50; }
.info.impact { color: #7e490e; background: #fff5e4; }
.history-scope details { width: 100%; }
.history-scope p { white-space: pre-wrap; overflow-wrap: anywhere; max-height: 14dvh; overflow: auto; }
.controls { flex-wrap: wrap; }
.insert { flex: none; gap: 4px; font-size: 13px; padding: 6px; color: var(--accent); }
.insert:hover:enabled { background: #eef7f3; }
.insert svg { width: 16px; height: 16px; }
@media (max-width: 640px), (min-width: 801px) and (max-width: 980px) {
  .controls span, .insert svg { display: none; }
}
</style>
