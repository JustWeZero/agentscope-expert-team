import assert from 'node:assert/strict'
import test from 'node:test'
import { answerParts } from '../../web/src/job-card/references.js'

const job = { job_id: '411d9b88-94f7-41c2-807e-07786f843aa2', operation_id: '17', result_version: 2 }

test('only verified references become operation links, preserving surrounding answer text', () => {
  const text = '清单\n' + job.job_id + '（版本 2）4 件\n' + job.job_id.toUpperCase()
  assert.deepEqual(answerParts(text, [job]), [
    { text: '清单\n' }, { text: '操作 17', job }, { text: '4 件\n' }, { text: '操作 17', job },
  ])
})

test('stale versions, other jobs and inaccessible tasks remain plain text', () => {
  const text = job.job_id + '（版本 3）\n411d9b88-94f7-41c2-807e-07786f843aa1'
  assert.deepEqual(answerParts(text, [job]), [{ text }])
  assert.deepEqual(answerParts(job.job_id, []), [{ text: job.job_id }])
})
