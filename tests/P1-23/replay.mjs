import assert from 'node:assert/strict'
import { applyEvent } from '../../web/src/task/stream.js'

const view = {
  root_id: '13', conversation_id: '8', cursor: '9007199254740993', state: 'active',
  task: { task_id: '15', attempt_no: 1, state: 'running' }, activity: [], answer: null,
}
const frame = (kind, fields = {}) => ({
  v: 1, root_id: view.root_id, previous: view.cursor, event_id: String(BigInt(view.cursor) + 9n),
  task_id: view.task.task_id, attempt_no: 1, kind, ...fields,
})
for (const step_no of [2, 4]) {
  const call = { step_no, call_no: 1, call_ref: 'lookup-' + step_no, call_path: 'main',
    tool: { name: 'read_record' } }
  const note = frame('expert.intermediate', { delta: '我会查询记录。', step_no: step_no - 1 })
  const start = frame('tool.started', { ...call, ordinal: 0 })
  assert.equal(applyEvent(view, { ...start, previous: note.event_id }), 'reload')
  assert.equal(applyEvent(view, note), 'applied')
  let ordinal = 0
  for (const kind of ['tool.started', 'tool.delta', 'tool.finished']) {
    const data = frame(kind, { ...call, ordinal: ordinal++, delta: kind === 'tool.delta' ? '正在读取' : null })
    assert.equal(applyEvent(view, data), 'applied')
    assert.equal(applyEvent(view, note), 'ignore')
    assert.equal(applyEvent(view, data), 'ignore')
    const row = view.activity.at(-1)
    for (const key of ['event_id', 'task_id', 'attempt_no', 'step_no', 'call_path', 'call_ref', 'call_no', 'ordinal', 'delta']) {
      assert.equal(row[key], data[key])
    }
  }
  assert.equal(view.state, 'active')
  assert.equal(view.answer, null)
}
assert.equal(view.activity.length, 6)
assert.equal(view.activity.filter(row => row.kind === 'tool.delta').length, 0)
for (const kind of ['question.waiting', 'question.resumed', 'task.waiting', 'task.done', 'task.cancelled']) {
  assert.equal(applyEvent(view, frame(kind)), 'reload')
}
view.state = 'cancelled'
assert.equal(applyEvent(view, frame('expert.delta', { delta: '迟到答复' })), 'ignore')
assert.equal(applyEvent(view, frame('task.started', { root_id: '19' })), 'reload')
assert.equal(applyEvent(view, frame('task.done', { root_id: '11', event_id: '55' })), 'ignore')
assert.equal(view.activity.length, 6)
assert.equal(view.answer, null)
console.log(JSON.stringify({ case: 'PASS', calls: 2, activities: view.activity.length, duplicates: 0, late_answers: 0 }))
