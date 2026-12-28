import { computed, onBeforeUnmount, ref, watch } from 'vue'

export function useTrials(props, emit) {
  const items = ref([])
  const plan = ref()
  const active = ref()
  const initialMode = props.draft.kind === 'supervisor' ? 'live' : 'simulate'
  const mode = ref(initialMode)
  const readOnly = ref(false)
  const message = ref('')
  const pending = ref(false)
  const error = ref('')
  const notice = ref('')
  const hidden = ref(false)
  const retry = ref(null)
  const snapshot = computed(() => active.value?.snapshot)
  const running = computed(() => ['active', 'waiting'].includes(snapshot.value?.state))
  const current = computed(() => active.value?.trial)
  const sameDraft = computed(() => !current.value || current.value.revision === props.draft.revision)
  const canContinue = computed(() => sameDraft.value && !running.value &&
    (!current.value || snapshot.value.state === 'done'))
  let timer
  let sequence = 0
  let open = false

  function resetPlan() {
    plan.value = null
    error.value = notice.value = ''
  }
  watch([message, mode, readOnly], resetPlan)

  function close() {
    open = false
    sequence++
    clearTimeout(timer)
    active.value = plan.value = null
    items.value = []
    pending.value = false
    message.value = ''
  }
  onBeforeUnmount(close)

  function schedule() {
    clearTimeout(timer)
    if (open && running.value && !error.value) {
      timer = setTimeout(() => action(() => read(current.value.id), true), 1500)
    }
  }

  async function action(fn, quiet = false) {
    if (pending.value) return
    clearTimeout(timer)
    const version = ++sequence
    if (!quiet) {
      pending.value = true
      error.value = notice.value = ''
    }
    try {
      await fn(() => open && version === sequence)
    } catch (e) {
      if (!open || version !== sequence) return
      if (['unauthenticated', 'forbidden', 'session_required', 'recovery'].includes(e.code)) {
        close()
        emit('expired')
        return
      }
      if (quiet || e.code === 'not_found') active.value = null
      if (e.request_id && e.code !== 'unavailable') {
        plan.value = retry.value = null
        error.value = e.message
      } else {
        error.value = retry.value ? '提交结果未确认。可用同一消息键核对收据。' : '读取中断，请刷新后再试。'
      }
    } finally {
      if (version === sequence) {
        pending.value = false
        schedule()
      }
    }
  }

  async function list() {
    const version = sequence
    const response = await props.request('trials' + (hidden.value ? '?include_hidden=true' : ''))
    if (open && version === sequence) items.value = response.items.filter(item => item.agent_id === props.draft.id
      && (item.origin || 'personal') === (props.shared ? 'shared' : 'personal'))
  }

  async function read(id) {
    const version = sequence
    const result = await props.request('trials/' + id)
    if (!open || version !== sequence) return
    active.value = result
    mode.value = result.trial.mode
    readOnly.value = !!result.trial.read_only
    const item = items.value.find(item => item.id === id)
    if (item) item.status = result.snapshot.state
  }

  function fresh() {
    clearTimeout(timer)
    sequence++
    active.value = null
    resetPlan()
    message.value = ''
    mode.value = initialMode
    readOnly.value = false
  }

  function start() {
    open = true
    hidden.value = false
    fresh()
    action(list)
  }

  function select(id) {
    fresh()
    action(() => read(id))
  }

  function refresh() {
    action(async valid => {
      await list()
      if (valid() && current.value) await read(current.value.id)
    })
  }

  function inspect() {
    action(async valid => {
      const result = await props.request('trials/plan', {
        agent_id: props.draft.id, revision: props.draft.revision, mode: mode.value,
          ...(mode.value === 'live' && readOnly.value && { read_only: true }),
        trial_id: current.value?.id ?? null, message: message.value.trim(),
      })
      if (valid()) plan.value = result
    })
  }

  function send(command = retry.value) {
    if (!command) return
    retry.value = command
    action(async valid => {
      const result = await props.request(command.path, command.body, command.key)
      retry.value = null
      if (!valid()) return
      message.value = ''
      resetPlan()
      const id = command.id ?? result?.id
      if (id) await read(id)
      if (valid()) await list()
    })
  }

  function submit() {
    if (!plan.value || !canContinue.value) return
    const id = current.value?.id
    send({ path: id ? 'trials/' + id + '/continue' : 'trials', id, key: crypto.randomUUID(),
      body: { plan_id: plan.value.plan_id, message: message.value.trim() } })
  }

  function stop() {
    const sub = snapshot.value
    const id = current.value.id
    if (!sub.allowed_actions?.length || !confirm('停止试跑 #' + id + '？已发出的操作可能仍会完成。')) return
    send({ path: 'trials/' + id + '/stop', id, key: crypto.randomUUID(),
      body: { ...sub.allowed_actions[0], root_id: sub.root_id } })
  }

  function clear() {
    action(async valid => {
      await props.request('trials/' + current.value.id + '/clear', {})
      if (!valid()) return
      active.value = plan.value = null
      message.value = ''
      await list()
      if (valid()) notice.value = '已清空显示。任务不会因此停止，可从全部历史中打开。'
    })
  }

  return { items, plan, active, mode, readOnly, message, pending, error, notice, hidden, retry,
    snapshot, running, current, sameDraft, canContinue, close, fresh, start, select, refresh,
    inspect, send, submit, stop, clear, resetPlan }
}
