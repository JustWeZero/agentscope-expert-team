import assert from 'node:assert/strict'
import { applyEvent } from '../../../web/src/task/stream.js'

const snapshot = {
  root_id: '1', state: 'active', cursor: '9007199254740993',
  task: { task_id: '3', state: 'running', attempt_no: 1 },
  activity: [], progress: null, answer: null,
}

function frame(kind, step_no, delta = null) {
  return {
    kind, step_no, delta, v: 1, root_id: '1', task_id: '3', attempt_no: 1,
    previous: snapshot.cursor, event_id: String(BigInt(snapshot.cursor) + 1n),
  }
}

const note = frame('expert.intermediate', 1, '正在查找编号。')
assert.equal(applyEvent(snapshot, note), 'applied')
assert.equal(applyEvent(snapshot, note), 'ignore')
assert.equal(snapshot.progress, null)
const start = frame('tool.started', 2)
for (const invalid of [
  { ...start, step_no: null },
  { ...start, previous: '1' },
  { ...start, attempt_no: 2 },
  { ...start, delta: 'private' },
  { ...start, kind: 'expert.intermediate' },
]) assert.equal(applyEvent(snapshot, invalid), 'reload')
assert.equal(snapshot.activity.length, 1)
assert.equal(applyEvent(snapshot, start), 'applied')
assert.equal(snapshot.activity.at(-1).kind, 'tool.started')

const paused = structuredClone(snapshot)
assert.equal(applyEvent(paused, frame('task.waiting')), 'reload')
paused.state = 'waiting'
assert.equal(applyEvent(paused, start), 'ignore')
assert.equal(applyEvent(paused, frame('task.cancelled')), 'reload')
assert.equal(applyEvent(paused, frame('tool.finished', 2)), 'reload')
assert.deepEqual(paused.activity, snapshot.activity)

const finish = { ...frame('tool.finished', 2), tool: { name: 'lookup', field: 'short', value: 'sample' } }
assert.equal(applyEvent(snapshot, finish), 'applied')
assert.equal(applyEvent(snapshot, finish), 'ignore')
assert.equal(snapshot.activity.at(-1).tool.value, 'sample')
const summary = { ...frame('step.completed', 3), purpose: 'summary' }
assert.equal(applyEvent(snapshot, summary), 'applied')
assert.equal(snapshot.activity.at(-1).purpose, 'summary')
assert.equal(snapshot.state, 'active')
assert.equal(snapshot.answer, null)
assert.equal(applyEvent(snapshot, frame('tool.started', 4)), 'applied')
const rows = snapshot.activity
assert.deepEqual(rows.map(item => item.kind), ['expert.intermediate', 'tool.started', 'tool.finished', 'step.completed', 'tool.started'])
assert.equal(rows[0].delta, note.delta)
assert.equal(rows[1].step_no, 2)
assert.equal(rows[2].step_no, 2)
assert.equal(rows[4].step_no, 4)
for (const kind of ['task.failed', 'task.done', 'task.cancelled']) {
  assert.equal(applyEvent(snapshot, frame(kind)), 'reload')
}
assert.equal(applyEvent(snapshot, frame('task.started')), 'reload')
assert.deepEqual(snapshot.activity, rows)
snapshot.task.state = 'ready'
assert.equal(applyEvent(snapshot, frame('task.started')), 'applied')
assert.deepEqual(snapshot.activity, [])
snapshot.state = 'cancelled'
assert.equal(applyEvent(snapshot, frame('tool.finished', 4)), 'ignore')
assert.equal(snapshot.answer, null)
console.log(JSON.stringify({ case: 'PASS', activity: true, duplicate: true, stale: true, wait: true, reset: true }))
