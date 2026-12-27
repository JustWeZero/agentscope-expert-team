import assert from 'node:assert/strict'
import { applyEvent } from '../../web/src/task/stream.js'

const snapshot = {
  root_id: '13', cursor: '9007199254740993', state: 'active', progress: '',
  task: { task_id: '15', attempt_no: 1, state: 'running' }
}
const delta = {
  event_id: '9007199254740994', previous: snapshot.cursor, kind: 'expert.delta',
  delta: '杭州', v: 1, root_id: '13', task_id: '15', attempt_no: 1
}
assert.equal(applyEvent(snapshot, delta), 'applied')
assert.equal(applyEvent(snapshot, delta), 'ignore')
assert.equal(applyEvent(snapshot, { ...delta, event_id: '9007199254740992' }), 'ignore')
assert.equal(applyEvent(snapshot, { ...delta, event_id: '9007199254740996' }), 'reload')
assert.equal(applyEvent(snapshot, { ...delta, task_id: '17' }), 'reload')
assert.equal(applyEvent(snapshot, { ...delta, attempt_no: 2 }), 'reload')
assert.equal(snapshot.progress, '杭州')
const thinking = { ...snapshot, progress: '', reasoning: '' }
const thought = { ...delta, previous: thinking.cursor, event_id: '9007199254740995', kind: 'expert.reasoning', delta: '片段' }
assert.equal(applyEvent(thinking, thought), 'applied')
assert.equal(applyEvent(thinking, thought), 'ignore')
assert.equal(thinking.reasoning, '片段')
assert.equal(thinking.progress, '')
assert.equal(applyEvent(thinking, { ...delta, previous: thought.event_id, event_id: '9007199254740996' }), 'applied')
assert.equal(thinking.progress, '杭州')
assert.equal(thinking.reasoning, '片段')
const summary = { ...snapshot, context: { compressing: false } }
const start = { ...delta, previous: summary.cursor, event_id: '9007199254740995', kind: 'context.compacting' }
assert.equal(applyEvent(summary, start), 'applied')
assert.equal(summary.context.compressing, true)
assert.equal(applyEvent(summary, { ...start, previous: start.event_id, event_id: '9007199254740996', kind: 'context.compacted' }), 'applied')
assert.equal(summary.context.compressing, false)
const done = { ...delta, event_id: '9007199254740999', previous: delta.event_id, kind: 'task.done' }
assert.equal(applyEvent(snapshot, done), 'reload')
snapshot.state = 'cancelled'
snapshot.progress = null
assert.equal(applyEvent(snapshot, done), 'ignore')
assert.equal(applyEvent(snapshot, delta), 'ignore')
assert.equal(snapshot.progress, null)
console.log(JSON.stringify({ case: 'PASS', duplicate: 1, reversed: 1, gaps: 1, late: 2, wrongTaskOrAttempt: 2, reasoning: true }))
