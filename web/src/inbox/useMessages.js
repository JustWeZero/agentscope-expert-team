import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { address, command, notice, sameAttempt, token } from './messages'

const endpoint = id => 'tasks/' + id + '/message-subscriptions'

export function useMessages(props, emit, dialog) {
  const tab = ref('inbox')
  const messages = ref([])
  const cursors = ref([''])
  const next = ref()
  const filter = ref('')
  const targets = ref([])
  const more = ref()
  const subscriptions = ref([])
  const busy = ref(false)
  const error = ref('')
  const status = ref('')
  const sourceKey = ref('')
  const recipientKey = ref('')
  const recipientMode = ref('passive')
  const kind = ref('request')
  const text = ref('')
  const reply = ref()
  const pending = ref()
  const source = computed(() => targets.value.find(row => token(row) === sourceKey.value))
  const recipient = computed(() => targets.value.find(row => token(row) === recipientKey.value))
  const destinations = computed(() => targets.value.filter(row => row.instance_id !== source.value?.instance_id))
  const currentMode = computed(() => subscriptions.value.find(row =>
    sameAttempt(row.source, source.value) && sameAttempt(row.recipient, recipient.value))?.mode)
  watch([currentMode, recipientKey], () => { recipientMode.value = currentMode.value || 'passive' })
  const body = computed(() => command(kind.value, text.value, source.value, recipient.value, reply.value))
  let generation = 0

  function clearRows() {
    messages.value = []
    subscriptions.value = []
    targets.value = []
    next.value = more.value = undefined
  }

  function close(force = false) {
    if (!force && (busy.value || (text.value && !confirm(pending.value
      ? '发送状态尚未确认。关闭后请先检查收件箱，确认关闭？' : '关闭后将丢弃未发送的内容，确认关闭？')))) return
    generation++
    window.removeEventListener('focus', refresh)
    document.removeEventListener('visibilitychange', visibility)
    dialog.value?.close()
    clearRows()
    sourceKey.value = recipientKey.value = filter.value = text.value = error.value = status.value = ''
    tab.value = 'inbox'
    reply.value = pending.value = undefined
    kind.value = 'request'
    recipientMode.value = 'passive'
    cursors.value = ['']
    busy.value = false
  }

  onBeforeUnmount(() => close(true))

  // A selected task or either end of a reply can be outside the first page of targets.
  async function resolveTargets(valid, rows, ids) {
    const missing = [...new Set(ids.filter(id => id && !rows.some(row => row.root_id === id)))]
    const results = await Promise.all(missing.map(id =>
      props.request('task-message-targets?limit=1&after=' + (BigInt(id) - 1n))))
    if (!valid()) return
    const exact = results.map(page => page.items[0]).filter((row, i) => row?.root_id === missing[i])
    targets.value = [...rows, ...exact]
  }

  async function read(valid, initial = false) {
    const params = new URLSearchParams({ limit: 50 })
    if (filter.value) params.set('root_id', filter.value)
    if (cursors.value.at(-1)) params.set('after', cursors.value.at(-1))
    const [page, choices] = await Promise.all([
      props.request('task-messages?' + params),
      props.request('task-message-targets?limit=100'),
    ])
    if (!valid()) return
    messages.value = page.items
    next.value = page.next_after
    await resolveTargets(valid, choices.items, [initial && props.root, filter.value,
      sourceKey.value.split('/')[0], recipientKey.value.split('/')[0]])
    if (!valid()) return
    more.value = choices.next_after
    const current = initial && targets.value.find(row => row.root_id === props.root && row.available)
    if (current) sourceKey.value = token(current)
    await loadSubscriptions(valid)
  }

  async function loadSubscriptions(valid) {
    subscriptions.value = []
    if (tab.value !== 'subscriptions' || !source.value?.available) return
    const data = await props.request(endpoint(source.value.root_id))
    if (valid()) subscriptions.value = data.items
  }

  async function run(action) {
    if (busy.value || !dialog.value?.open) return
    busy.value = true
    status.value = error.value = ''
    const id = ++generation
    const valid = () => id === generation && dialog.value?.open
    try {
      await action(valid)
    } catch (e) {
      if (!valid()) return
      if (['unauthenticated', 'forbidden', 'recovery'].includes(e.code)) {
        close(true)
        emit('expired')
        return
      }
      clearRows()
      error.value = pending.value ? '送达状态未确认。可按原键重试，避免重复投递。'
        : e.code ? e.message : '暂时无法读取任务消息，请刷新后重试。'
    } finally {
      if (valid()) busy.value = false
    }
  }

  function open() {
    dialog.value.showModal()
    window.addEventListener('focus', refresh)
    document.addEventListener('visibilitychange', visibility)
    run(valid => read(valid, true))
  }

  function visibility() {
    if (document.hidden) clearRows()
    else refresh()
  }

  function refresh() {
    if (document.hidden || busy.value) return
    clearRows()
    run(read)
  }

  function loadMore() {
    if (!more.value) return
    run(async valid => {
      const page = await props.request('task-message-targets?limit=100&after=' + more.value)
      if (!valid()) return
      targets.value = [...new Map([...targets.value, ...page.items].map(row => [row.root_id, row])).values()]
      more.value = page.next_after
      await loadSubscriptions(valid)
    })
  }

  function filterBy(id) {
    filter.value = id
    cursors.value = ['']
    refresh()
  }

  function turnPage(forward) {
    if (forward) cursors.value.push(next.value)
    else cursors.value.pop()
    refresh()
  }

  function switchTab(name) {
    if (pending.value || busy.value) return
    tab.value = name
    status.value = error.value = ''
    if (name === 'subscriptions') run(loadSubscriptions)
    if (name === 'inbox') refresh()
  }

  function changeSource(key) {
    sourceKey.value = key
    recipientKey.value = ''
    recipientMode.value = 'passive'
    if (tab.value === 'subscriptions') run(loadSubscriptions)
  }

  function respond(item) {
    if (text.value && !confirm('要放弃未发送的内容，改为回复这条请求吗？')) return
    sourceKey.value = token(item.recipient)
    recipientKey.value = token(item.source)
    reply.value = { id: item.id, kind: item.kind, source: item.source, recipient: item.recipient }
    text.value = ''
    kind.value = 'reply'
    switchTab('send')
    if (!source.value || !recipient.value) {
      run(valid => resolveTargets(valid, targets.value, [item.source.root_id, item.recipient.root_id]))
    }
  }

  function send() {
    if (!body.value && !pending.value) return
    run(async valid => {
      const attempt = pending.value ?? { key: crypto.randomUUID(), body: body.value }
      pending.value = attempt
      let result
      try {
        result = await props.request('tasks/' + attempt.body.source.root_id + '/messages', attempt.body, attempt.key)
      } catch (e) {
        if (valid() && e.code && !['internal_error', 'unavailable'].includes(e.code)) pending.value = undefined
        throw e
      }
      if (!valid()) return
      pending.value = reply.value = undefined
      text.value = ''
      kind.value = 'request'
      status.value = notice(result.items.length)
      tab.value = 'inbox'
      filter.value = ''
      cursors.value = ['']
      await read(valid)
    })
  }

  function mark(item) {
    run(async valid => {
      const changed = await props.request('task-messages/' + item.id + '/read', {})
      if (!valid()) return
      messages.value = messages.value.map(row => row.id === item.id ? changed : row)
      status.value = '已标记为已读。'
    })
  }

  function subscribe(to = recipient.value, mode = recipientMode.value) {
    const from = source.value
    run(async valid => {
      const data = { mode, recipient_root_id: to.root_id, source: address(from), recipient: address(to) }
      await props.request(endpoint(from.root_id), data, null, 'PUT')
      if (!valid()) return
      status.value = mode === 'follow' ? '已开启跟进。' : '接收方仅收取消息。'
      recipientKey.value = token(to)
      await loadSubscriptions(valid)
    })
  }

  function remove(item) {
    run(async valid => {
      await props.request(endpoint(item.source.root_id) + '/' + item.recipient.root_id, null, null, 'DELETE')
      if (!valid()) return
      status.value = '已取消订阅。'
      await loadSubscriptions(valid)
    })
  }

  return { tab, messages, cursors, next, filter, targets, more, subscriptions, busy, error, status,
    sourceKey, recipientKey, recipientMode, kind, text, reply, pending, source, recipient, destinations, body,
    open, close, refresh, loadMore, filterBy, turnPage, switchTab, changeSource, respond, send, mark, subscribe, remove }
}
