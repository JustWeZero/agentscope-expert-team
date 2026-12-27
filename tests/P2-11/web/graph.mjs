import test from 'node:test'
import assert from 'node:assert/strict'
import { calls, group, layout, stopCommand, timeline, visible } from '../../../web/src/task-graph/graph.js'

const a = { task_id: '1', instance_id: '10', root_id: '21', role_id: '6', revision_no: 2, attempt_no: 3, stop_epoch: '9007199254740999' }
const b = { ...a, task_id: '2', instance_id: '11', role_id: '7' }
const c = { ...b, task_id: '3', root_id: '22' }
const hidden = { ...b, task_id: '4', root_id: '23' }

test('visible roles and roots do not reconstruct inaccessible links', () => {
  const snapshot = { nodes: [a, b, c, b] }
  assert.deepEqual(visible(snapshot, '21', '7'), [b])
  const edges = [
    { source: '1', target: '2', kind: 'delegate', count: 2, state: 'done' },
    { source: '1', target: '3', kind: 'delegate', count: 1, state: 'failed' },
    { source: '1', target: '3', kind: 'delegate', count: 4, state: 'done' },
    { source: '2', target: '1', kind: 'message', count: 5, state: 'sent' },
    { source: hidden.task_id, target: '1', kind: 'depends', count: 1, state: 'waiting' },
  ]
  const task = group(visible(snapshot), edges)
  assert.equal(task.groups.length, 3)
  assert.equal(task.links.length, 2)
  const instances = group(visible(snapshot), edges, true)
  assert.equal(instances.groups.length, 2)
  const [delegated, replies] = instances.links
  assert.deepEqual([delegated.source, delegated.target, delegated.count], ['i10', 'i11', 7])
  assert.deepEqual(delegated.parts, [
    { kind: 'delegate', state: 'done', count: 6 }, { kind: 'delegate', state: 'failed', count: 1 },
  ])
  assert.deepEqual([replies.source, replies.target, replies.count], ['i11', 'i10', 5])
  for (const graph of [task, instances]) {
    const { blocks } = layout(graph)
    assert.equal(new Set([...blocks.values()].map(row => [row.x, row.y].join('/'))).size, blocks.size)
  }
})

test('only 100 unique visible events are rendered, newest first and without integer rounding', () => {
  const recent = Array.from({ length: 138 }, (_, i) => ({ task_id: '1', event_id: String(9007199254740992n + BigInt(i)) }))
  const stream = [recent[137], ...recent, recent[0], { ...recent[137], task_id: '4', event_id: '999999999999999999' }]
  const values = timeline({ recent: stream }, [a])
  assert.deepEqual(values, recent.slice(-100).reverse())
})

test('two same-name tool rounds keep independent calls and earlier completion of B', () => {
  const startA = { step_no: 1, call_id: 'a', event_id: '1', state: 'started', name: 'search' }
  const startB = { ...startA, call_id: 'b', event_id: '2' }
  const finishB = { ...startB, event_id: '4', state: 'finished' }
  const finishA = { ...startA, event_id: '5', state: 'finished' }
  const later = { ...startA, event_id: '7', step_no: 2 }
  const tools = [startA, finishB, startB, finishB]
  assert.deepEqual(calls({ tools }), [startA, finishB])
  assert.deepEqual(calls({ tools: [...tools, finishA, later, finishA] }), [finishA, finishB, later])
})

test('a stop action retains exactly the selected attempt, revision and epoch', () => {
  const attempt = { revision_no: 2, attempt_no: 3, allowed_actions: ['attempt', 'branch', 'all'] }
  for (const scope of attempt.allowed_actions) {
    assert.deepEqual(stopCommand(a, attempt, scope), { task_id: '1', revision_no: 2, attempt_no: 3, stop_epoch: a.stop_epoch, scope })
    for (const diff of [{ attempt_no: 2 }, { revision_no: 1 }, { allowed_actions: [] }]) {
      assert.equal(stopCommand(a, { ...attempt, ...diff }, scope), undefined)
    }
  }
  assert.equal(stopCommand(a, attempt, 'cancel'), undefined)
})
