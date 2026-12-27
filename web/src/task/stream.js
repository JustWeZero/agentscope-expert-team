const terminal = new Set(['task.done', 'task.failed', 'task.cancelled'])

// IDs can exceed Number.MAX_SAFE_INTEGER. Only compare canonical decimal strings.
export function applyEvent(task, event) {
  if (task.state !== 'active') return 'ignore'
  if (event.v !== 1 || event.root_id !== task.root_id || event.task_id !== task.task.task_id
    || event.attempt_no !== task.task.attempt_no || !/^[1-9]\d*$/.test(event.event_id)) return 'reload'
  if (BigInt(event.event_id) <= BigInt(task.cursor)) return 'ignore'
  if (task.cursor !== event.previous || terminal.has(event.kind)) return 'reload'
  if (event.kind === 'task.started') {
    task.task.state = 'running'
    task.progress = ''
    task.reasoning = ''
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
