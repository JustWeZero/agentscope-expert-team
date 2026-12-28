export function endpointError(value) {
  if (typeof value !== 'string' || !value.trim()) return '请填写 MCP 服务地址。'
  const address = value.trim()
  const malformed = '请输入完整的 HTTP 或 HTTPS 地址，例如 https://example.com/mcp。'
  if (address.length > 1024) return '服务地址不能超过 1024 个字符。'
  if (/[?#]/.test(address)) return '服务地址不能包含查询参数或片段。'
  if (!/^https?:\/\/[^/]/i.test(address) || /[\s\\{}<>"\x00-\x1f\x7f]|%(?![\da-f]{2})/i.test(address)) return malformed
  const authority = address.split('/')[2]
  if (authority.includes('@')) return '服务地址不能包含用户名或密码。'
  if (authority.endsWith(':') || authority.includes('%')) return malformed
  let url
  try {
    url = new URL(address)
  } catch {
    return malformed
  }
  if (url.pathname === '/') return '请填写服务路径，例如 /mcp。'
  if (url.protocol === 'http:') {
    const host = authority.replace(/:\d+$/, '')
    const ipv4 = /^127(?:\.\d+){3}$/.test(host) && url.hostname === host
    if (!ipv4 && url.hostname !== '[::1]') {
      return 'HTTP 仅支持回环 IP，如 127.0.0.1 或 [::1]。远程服务请使用 HTTPS。'
    }
  }
  return ''
}

function isObject(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
}

function serverEntry(name, config) {
  if (!isObject(config)) return { error: '服务配置应为包含 url 的对象。' }
  if ('command' in config || 'args' in config || config.type === 'stdio') {
    return { error: '不支持 stdio 或本地命令，请使用 Streamable HTTP 服务。' }
  }
  if ('type' in config && !['http', 'streamable-http'].includes(config.type)) {
    return { error: '仅支持 Streamable HTTP，不支持 SSE 等其他传输方式。' }
  }
  if (Object.keys(config).some(key => !['url', 'type', 'name'].includes(key))) {
    return { error: '请移除 headers、env、密钥等额外字段，仅保留 url、type 和 name。' }
  }
  const error = endpointError(config.url)
  if (error) return { error }
  const endpoint = config.url.trim()
  const label = name ?? config.name ?? new URL(endpoint).hostname
  if (typeof label !== 'string' || !label.trim() || label.trim().length > 60 || /[\r\n]/.test(label)) {
    return { error: '服务名称应为 1 至 60 个字符，不能换行。' }
  }
  return { name: label.trim(), endpoint }
}

export const configLimit = 256 * 1024
export const sizeError = 'MCP 配置不能超过 256 KiB。'

export function configTooLarge(text) {
  return text.length > configLimit || new Blob([text]).size > configLimit
}

export function parseMcpConfig(text) {
  if (configTooLarge(text)) throw new Error(sizeError)
  if (!text.trim()) throw new Error('请粘贴 MCP 配置或选择 JSON 文件。')
  let config
  try {
    config = JSON.parse(text.trim())
  } catch {
    throw new Error('JSON 格式有误，请检查双引号、逗号和括号。')
  }
  if (!isObject(config)) throw new Error('请输入包含 mcpServers 或 url 的 JSON 对象。')
  if (!('mcpServers' in config)) return [serverEntry(null, config)]
  if (Object.keys(config).length !== 1) throw new Error('请只保留 mcpServers，移除其他顶层字段。')
  if (!isObject(config.mcpServers) || !Object.keys(config.mcpServers).length) {
    throw new Error('mcpServers 应为至少包含一个服务的对象。')
  }
  return Object.entries(config.mcpServers).map(([name, server]) => serverEntry(name, server))
}
