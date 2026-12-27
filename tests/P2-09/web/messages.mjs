import assert from 'node:assert/strict'
import { test } from 'node:test'
import { address, command, sameAttempt, token } from '../../../web/src/inbox/messages.js'

const source = { root_id: '9007199254740993', instance_id: '41', task_id: '12', revision_no: 2, attempt_no: 1,
  name: '甲', available: true }
const receiver = { ...source, root_id: '9007199254740992', instance_id: '42', task_id: '13', name: '乙' }
const request = { kind: 'request', id: '9007199254740994', source: address(source), recipient: address(receiver) }

test('publish and request use only the selected exact addresses', () => {
  assert.notEqual(token(source), token({ ...source, root_id: receiver.root_id }))
  assert.deepEqual(command('publish', '结论', source, receiver), {
    kind: 'publish', message: '结论', source: request.source,
  })
  const directed = command('request', '哪一页？', source, receiver)
  assert.equal(directed.recipient_root_id, receiver.root_id)
  assert.deepEqual(Object.keys(directed.recipient).sort(), ['attempt_no', 'instance_id', 'revision_no', 'root_id', 'task_id'])
  for (const target of [undefined, source, { ...receiver, available: false }, { ...receiver, instance_id: source.instance_id }]) {
    assert.equal(command('request', '测试', source, target), undefined)
  }
  assert.equal(command('publish', ' ', source), undefined)
  assert.equal(command('publish', 'x'.repeat(32001), source), undefined)
})

test('a reply binds to the previous request and both original attempts in reverse order', () => {
  const reply = command('reply', '第八页', receiver, source, request)
  assert.deepEqual(reply, {
    kind: 'reply', message: '第八页', source: request.recipient, recipient: request.source, in_reply_to: request.id,
  })
  assert.equal(command('reply', '第八页', source, receiver, request), undefined)
  for (const change of [{ root_id: '100' }, { task_id: '100' }, { revision_no: 3 }, { attempt_no: 2 }, { instance_id: '100' }]) {
    assert.equal(sameAttempt(receiver, { ...receiver, ...change }), false)
    assert.equal(command('reply', '回复', { ...receiver, ...change }, source, request), undefined)
    assert.equal(command('reply', '回复', receiver, { ...source, ...change }, request), undefined)
  }
})
