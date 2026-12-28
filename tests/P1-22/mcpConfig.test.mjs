import assert from 'node:assert/strict'
import test from 'node:test'
import { endpointError, parseMcpConfig } from '../../web/src/capabilities/mcpConfig.js'

const url = 'https://example.com/mcp'

test('CC Switch entries and single URLs produce only names and endpoints', () => {
  const mcpServers = {
    reports: { type: 'http', url },
    local: { type: 'streamable-http', url: 'http://127.0.0.1:8765/mcp' },
  }
  assert.deepEqual(parseMcpConfig(JSON.stringify({ mcpServers })), [
    { name: 'reports', endpoint: url },
    { name: 'local', endpoint: 'http://127.0.0.1:8765/mcp' },
  ])
  assert.deepEqual(parseMcpConfig(JSON.stringify({ url })), [{ name: 'example.com', endpoint: url }])
})

test('one bad service does not block others or echo sensitive data', () => {
  const mcpServers = {
    valid: { url },
    exec: { command: 'sensitive', args: [] },
    stdio: { type: 'stdio', url },
    stream: { type: 'sse', url },
    auth: { url, headers: { Authorization: 'sensitive' } },
    env: { url, env: { TOKEN: 'sensitive' } },
    token: { url, apiKey: 'sensitive' },
    query: { url: url + '?token=sensitive' },
    user: { url: 'https://sensitive@example.com/mcp' },
    empty: null,
  }
  const [first, ...errors] = parseMcpConfig(JSON.stringify({ mcpServers }))
  assert.deepEqual(first, { name: 'valid', endpoint: url })
  assert.equal(errors.length, 9)
  for (const entry of errors) {
    assert.ok(entry.error)
    assert.doesNotMatch(JSON.stringify(entry), /sensitive/)
    assert.equal(entry.endpoint, undefined)
  }
})

test('malformed documents report a safe error', () => {
  assert.throws(() => parseMcpConfig('中'.repeat(90000)), /256 KiB/)
  for (const text of ['', '{"sensitive":', 'null', '[]', '{"mcpServers":{}}', '{"mcpServers":[]}']) {
    assert.throws(() => parseMcpConfig(text), e => !!e.message && !e.message.includes('sensitive'))
  }
})

test('addresses require a path, HTTPS or an explicit HTTP loopback IP', () => {
  for (const value of [url, 'http://127.3.2.1:8000/mcp', 'http://[::1]:8765/tools']) {
    assert.equal(endpointError(value), '')
  }
  for (const value of [
    undefined, '', 1, 'https://', 'https://example.com/', 'https:example.com/mcp',
    'https:///example.com/mcp', 'https://example.com:bad/mcp', 'ftp://example.com/mcp',
    'http://localhost/mcp', 'http://127.1/mcp', 'http://127.example.org/mcp',
    'http://[::2]/mcp', 'http://example.com/mcp', url + '#secret', url + '?token=secret',
    'https://name:secret@example.com/mcp', 'https://bad host/mcp', url + 'x'.repeat(1024),
    'https://{SERVER}/mcp', url + '/%zz',
  ]) {
    assert.ok(endpointError(value), String(value))
    assert.doesNotMatch(endpointError(value), /secret/)
  }
})
