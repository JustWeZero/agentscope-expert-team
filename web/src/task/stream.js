const snapshotEvents = new Set(['task.done', 'task.failed', 'task.cancelled', 'task.waiting'])
const toolEvents = new Set(['tool.started', 'tool.finished'])

// IDs can exceed Number.MAX_SAFE_INTEGER. Only compare canonical decimal strings.
export function applyEvent(task, event) {
  if (task.state !== 'active' && task.state !== 'waiting') return 'ignore'
  if (event.v !== 1 || event.root_id !== task.root_id || event.task_id !== task.task.task_id
    || event.attempt_no !== task.task.attempt_no || !/^[1-9]\d*$/.test(event.event_id)) return 'reload'
  if (BigInt(event.event_id) <= BigInt(task.cursor)) return 'ignore'
  if (task.cursor !== event.previous || snapshotEvents.has(event.kind) || task.state === 'waiting') return 'reload'
  if (event.kind === 'task.started') {
    if (task.task.state === 'running') return 'reload'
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
    if (toolEvents.has(kind) || modelStep) {
      if (!Number.isSafeInteger(step_no) || step_no < 1 || delta != null) return 'reload'
    } else if (typeof delta !== 'string') return 'reload'
    const item = { kind, event_id, step_no, delta }
    if (modelStep) item.purpose = event.purpose
    if (event.tool) item.tool = event.tool
    task.activity.push(item)
  }
  task.cursor = event.event_id
  return 'applied'
}

export function subscribe(task, { reload, lost, connected, disconnected }) {
  const source = new EventSource('/api/v1/tasks/' + task.root_id + '/stream?after=' + task.cursor)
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
    if (JSON.parse(frame.data).code === 'access_lost') lost()
    else reload()
  })
  source.onerror = () => {
    close()
    disconnected()
  }
  return close
}
