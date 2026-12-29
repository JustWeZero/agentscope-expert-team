const snapshotEvents = new Set([
  'task.done', 'task.failed', 'task.cancelled', 'task.waiting', 'question.waiting', 'question.resumed',
])
const instanceEvents = new Set(['task.submitted', 'input.queued', 'input.applied', 'input.discarded'])
const toolEvents = new Set(['tool.started', 'tool.delta', 'tool.finished'])

// IDs can exceed Number.MAX_SAFE_INTEGER. Only compare canonical decimal strings.
export function applyEvent(task, event) {
  if (event.v !== 1 || typeof event.event_id !== 'string' || !/^[1-9]\d*$/.test(event.event_id)) return 'reload'
  const seen = BigInt(event.event_id) <= BigInt(task.cursor)
  if (event.root_id !== task.root_id) return seen ? 'ignore' : 'reload'
  if (!seen && instanceEvents.has(event.kind)) return 'reload'
  if (task.state !== 'active' && task.state !== 'waiting') return 'ignore'
  if (event.task_id !== task.task.task_id || event.attempt_no !== task.task.attempt_no) return 'reload'
  if (seen) return 'ignore'
  if (task.cursor !== event.previous || snapshotEvents.has(event.kind) || task.state === 'waiting') return 'reload'
  if (event.kind === 'task.started') {
    if (task.task.state === 'running' || task.activity?.some(a => a.kind === 'question.resumed')) return 'reload'
    task.task.state = 'running'
    task.progress = ''
    task.reasoning = ''
    task.activity = []
  }
  if (event.kind === 'context.compacting' || event.kind === 'context.compacted') {
    if (!task.context) return 'reload'
    task.context.compressing = event.kind === 'context.compacting'
  }
  if (event.kind === 'expert.delta' || event.kind === 'expert.reasoning') {
    if (typeof event.delta !== 'string') return 'reload'
    const field = event.kind === 'expert.reasoning' ? 'reasoning' : 'progress'
    task[field] = (task[field] || '') + event.delta
  }
  const modelStep = event.kind === 'step.completed' && event.purpose != null
  if (event.kind === 'expert.intermediate' || toolEvents.has(event.kind) || modelStep) {
    const { kind, event_id, step_no, delta } = event
    if (!Array.isArray(task.activity)) return 'reload'
    if (modelStep && !['initial', 'summary', 'continuation'].includes(event.purpose)) return 'reload'
    if ((toolEvents.has(kind) || modelStep) && (!Number.isSafeInteger(step_no) || step_no < 1)) return 'reload'
    if (kind === 'expert.intermediate' || kind === 'tool.delta') {
      if (typeof delta !== 'string') return 'reload'
    } else if (delta != null) return 'reload'
    const { task_id, attempt_no, call_ref, call_path, call_no, ordinal, wait_version } = event
    const item = { kind, event_id, step_no, delta, task_id, attempt_no, call_ref, call_path, call_no, ordinal, wait_version }
    if (modelStep) item.purpose = event.purpose
    if (event.tool) item.tool = event.tool
    if (kind === 'tool.finished' && call_ref) {
      task.activity = task.activity.filter(row => row.kind !== 'tool.delta' || row.call_ref !== call_ref)
    }
    task.activity.push(item)
  }
  task.cursor = event.event_id
  return 'applied'
}

export function subscribe(task, path, { reload, lost, connected, disconnected }) {
  const source = new EventSource('./api/v1/' + path + '/stream?after=' + task.cursor)
  const close = () => source.close()
  source.onopen = connected
  source.addEventListener('task', frame => {
    if (source.readyState === EventSource.CLOSED) return
    try {
      if (applyEvent(task, JSON.parse(frame.data)) !== 'reload') return
    } catch { /* Recover from a malformed event using the authoritative snapshot. */ }
    close()
    reload()
  })
  source.addEventListener('reset', frame => {
    close()
    try {
      if (JSON.parse(frame.data)?.code === 'access_lost') return lost()
    } catch { /* Unknown reset frames also require a fresh snapshot. */ }
    reload()
  })
  source.onerror = () => {
    close()
    disconnected()
  }
  return close
}
