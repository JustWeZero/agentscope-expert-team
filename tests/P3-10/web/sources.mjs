import assert from 'node:assert/strict'
import { hasDelivery, matchesReference, pinnedResult, sourcesOf } from '../../../web/src/delivery/sources.js'

const ref = { root_id: '2', task_id: '4', attempt_no: 1, revision_no: 2, ref: '71', version: 1,
  files: [{ file_id: '11', version: 2 }] }
const item = { ...ref, artifact_id: ref.ref }
assert.ok(matchesReference(item, ref))
const updated = { ...item, files: [...item.files, { file_id: '11', version: 3 }] }
assert.deepEqual(pinnedResult(updated, ref), item)
for (const k of ['root_id', 'task_id', 'attempt_no', 'revision_no', 'artifact_id', 'version']) {
  assert.equal(matchesReference({ ...item, [k]: 37 }, ref), false)
}
assert.equal(matchesReference({ ...item, files: [{ file_id: '11', version: 3 }] }, ref), false)
assert.ok(matchesReference(item, { root_id: '2', ref: '71', version: 1 }))
assert.equal(hasDelivery({ state: 'failed', unmet_requirements: [{ key: '甲' }] }), true)
assert.equal(hasDelivery({ state: 'done', sources: [] }), false)
assert.deepEqual(sourcesOf({ sources: [ref], final_result_ref: ref }), [ref])
assert.deepEqual(sourcesOf({ sources: [], final_result_ref: null }), [])
console.log(JSON.stringify({case:'pinned', stale:7, status:'PASS'}))
