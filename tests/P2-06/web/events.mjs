import assert from 'node:assert/strict'
import { test } from 'node:test'
import { matches } from '../../../web/src/instances/commands.js'
import { applyEvent } from '../../../web/src/task/stream.js'

test('task input and new attempts reload in all task states only for unseen events', () => {
  const task = { task_id: '12', attempt_no: 1 }
  const snapshot = { root_id: '11', cursor: '9007199254740998', task }
  for (const state of ['active', 'waiting', 'failed', 'done']) {
    for (const kind of ['input.queued', 'input.applied', 'input.discarded', 'task.submitted']) {
      const event = { ...task, kind, v: 1, root_id: '11', previous: snapshot.cursor, event_id: '9007199254740999' }
      assert.equal(applyEvent({ ...snapshot, state }, event), 'reload')
      assert.equal(applyEvent({ ...snapshot, state, cursor: event.event_id }, event), 'ignore')
    }
  }
})

test('an old operation does not match after a revision, attempt, target, command or stop change', () => {
  const row = { command: 'revise', task_id: '12', attempt_no: 1, revision_no: 1, stop_epoch: '0' }
  assert.ok(matches(row, { ...row }))
  for (const patch of [{ command: 'retry' }, { task_id: '14' }, { attempt_no: 2 },
    { revision_no: 2 }, { stop_epoch: '1' }]) {
    assert.equal(matches(row, { ...row, ...patch }), false)
  }
})
