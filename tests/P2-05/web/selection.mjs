import assert from 'node:assert/strict'
import { test } from 'node:test'
import { initialFingerprint, useChat } from '../../../web/src/chat/session.js'

const native = { name: '核验员', kind: 'native', resource_id: '7', version: 1, images: false }
const supervisor = { name: '主管', kind: 'supervisor', resource_id: '8', version: 1 }

test('only an ordinary first message with no attachments or transfers uses the directory fingerprint', () => {
  const permissions = { recipients: [], writable_objects: [], external_targets: [] }
  const target = { ...native, permissions, fingerprint: 'test' }
  const first = { mode: 'chat', resource_id: native.resource_id, version: native.version }
  assert.equal(initialFingerprint(first, target), 'test')
  for (const patch of [{ mode: 'mention' }, { mode: 'once' }, { conversation_id: '9' }, { version: 2 },
    { draft_id: '6', attachments: [{ file_id: '7', version: 1 }] }]) {
    assert.equal(initialFingerprint({ ...first, ...patch }, target), undefined)
  }
  for (const field of Object.keys(permissions)) {
    assert.equal(initialFingerprint(first, { ...target, permissions: { ...permissions, [field]: ['one'] } }), undefined)
  }
})

test('an existing target stays on its original version and cannot fall forward after removal', () => {
  const chat = useChat()
  chat.targets.value = [native, supervisor, { ...native, version: 2 }]
  chat.reset(native)
  assert.equal(chat.target.value.version, 1)
  assert.deepEqual(chat.ordinary.value.map(item => item.key), ['7/1', '7'])
  assert.notEqual(chat.ordinary.value[0].label, chat.ordinary.value[1].label)
  chat.targets.value.shift()
  assert.equal(chat.target.value, undefined)
})

test('unsupported files and oversized batches block sending until removed', async () => {
  const attempts = []
  const chat = useChat((...args) => attempts.push(args))
  chat.targets.value = [native]
  chat.reset(native)
  const text = (data) => new File([data], 'sample.txt', { type: 'text/plain' })
  const png = new File(['x'], 'sample.png', { type: 'image/png' })
  for (const [batch, expected] of [
    [[png], /不支持图片/], [[text('字'.repeat(1000001))], /100 万/],
    [[text('a'.repeat(4 * 1024 ** 2 + 1))], /4 MiB/], [Array(9).fill(png), /8 件/],
  ]) {
    await chat.upload(batch)
    assert.equal(chat.blocked.value, true)
    assert.match(chat.files.value[0].error, expected)
    chat.remove(0)
    assert.equal(chat.blocked.value, false)
  }
  assert.equal(attempts.length, 0)
})
