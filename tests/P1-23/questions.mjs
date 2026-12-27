import assert from 'node:assert/strict'
import { pendingFor, questionId, questionKey } from '../../web/src/questions/key.js'

const question = {
  recipient_id: '100', text: '请确认。',
  root_id: '13', task_id: '14', attempt_no: 2, revision_no: 1, question_id: '31', wait_version: 4,
}
const next = { ...question, question_id: '32' }
const view = {
  root_id: '13', revision_no: 1, task: { task_id: '14', attempt_no: 2 }, state: 'waiting',
  questions: [question, next, { ...question, recipient_id: '101' }, { ...question, revision_no: 2 },
    { ...question, attempt_no: 3 }, { ...question, task_id: '15' }, { ...question, root_id: '18' }],
}
assert.deepEqual(pendingFor(view, '100'), [question, next])
assert.deepEqual(pendingFor({ ...view, state: 'cancelled' }, '100'), [])
assert.deepEqual(questionKey(question), {
  root_id: '13', task_id: '14', attempt_no: 2, revision_no: 1, question_id: '31', wait_version: 4,
})
for (const key of Object.keys(questionKey(question))) {
  assert.notEqual(questionId(question), questionId({ ...question, [key]: question[key] + 1 }))
}
console.log(JSON.stringify({ case: 'PASS', reply_fields: 6, inactive: 0, filtered: 5 }))
