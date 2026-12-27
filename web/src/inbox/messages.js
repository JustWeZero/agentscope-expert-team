// The visible root can stay the same after a revision or a technical retry.
export function address({ root_id, instance_id, task_id, revision_no, attempt_no }) {
  return { root_id, instance_id, task_id, revision_no, attempt_no }
}

export const token = item => Object.values(address(item)).join('/')
export const sameAttempt = (a, b) => !!(a && b && token(a) === token(b))
export const label = item => '根 #' + item.root_id + ' · 实例 #' + item.instance_id
  + ' · 任务 #' + item.task_id + ' · 修订 ' + item.revision_no + ' · 尝试 ' + item.attempt_no
export const labels = { publish: '发布', request: '定向请求', reply: '关联回复', result: '成果通知' }

export function command(kind, message, source, recipient, reply) {
  if (!source?.available || !message.trim() || message.length > 32000) return
  const body = { kind, message, source: address(source) }
  if (kind === 'publish') return body
  if (!recipient?.available || recipient.root_id === source.root_id || recipient.instance_id === source.instance_id) return
  body.recipient = address(recipient)
  if (kind === 'request') return { ...body, recipient_root_id: recipient.root_id }
  if (kind === 'reply' && reply?.kind === 'request'
    && sameAttempt(source, reply.recipient) && sameAttempt(recipient, reply.source)) {
    return { ...body, in_reply_to: reply.id }
  }
}

export function notice(count) {
  return count ? '已送达 ' + count + ' 条消息。' : '当前没有可投递的订阅者，本次未送达。'
}
