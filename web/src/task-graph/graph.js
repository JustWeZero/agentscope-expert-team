const newer = (a, b) => BigInt(a) > BigInt(b)

export function visible(snapshot, root = '', role = '') {
  const unique = new Map()
  for (const node of snapshot.nodes) {
    if ((root && node.root_id !== root) || (role && node.role_id !== role)) continue
    unique.set(node.task_id, node)
  }
  return [...unique.values()]
}

export function timeline(snapshot, nodes) {
  const ids = new Set(nodes.map(node => node.task_id))
  const events = new Map()
  for (const event of snapshot.recent) {
    if (ids.has(event.task_id)) events.set(event.event_id, event)
  }
  return [...events.values()].sort((a, b) => newer(a.event_id, b.event_id) ? -1 : 1).slice(0, 100)
}

export function calls(attempt) {
  const latest = new Map()
  for (const tool of attempt?.tools || []) {
    const key = tool.step_no + '/' + tool.call_id
    const old = latest.get(key)
    if (!old || newer(tool.event_id, old.event_id)) latest.set(key, tool)
  }
  return [...latest.values()]
}

export function stopCommand(node, attempt, scope) {
  if (!node || !attempt || node.revision_no !== attempt.revision_no || node.attempt_no !== attempt.attempt_no
    || !attempt.allowed_actions.includes(scope) || !['attempt', 'branch', 'all'].includes(scope)) return
  const { task_id, attempt_no, revision_no, stop_epoch } = node
  return { task_id, attempt_no, revision_no, stop_epoch, scope }
}

export function group(nodes, edges, instances = false) {
  const groups = new Map()
  const tasks = new Map()
  for (const node of nodes) {
    const key = instances && node.instance_id ? 'i' + node.instance_id : 't' + node.task_id
    if (!groups.has(key)) groups.set(key, { key, nodes: [] })
    groups.get(key).nodes.push(node)
    tasks.set(node.task_id, key)
  }
  const links = new Map()
  for (const edge of edges) {
    if (!instances && edge.kind === 'message') continue
    const source = tasks.get(edge.source)
    const target = tasks.get(edge.target)
    if (!source || !target) continue
    const key = source + '/' + target
    if (!links.has(key)) links.set(key, { key, source, target, count: 0, parts: [] })
    const link = links.get(key)
    const part = link.parts.find(row => row.kind === edge.kind && row.state === edge.state)
    if (part) part.count += edge.count
    else link.parts.push({ kind: edge.kind, state: edge.state, count: edge.count })
    link.count += edge.count
  }
  return { groups: [...groups.values()], links: [...links.values()] }
}

// Assign adjacent columns to dependencies. Cycles in message traffic stay navigable.
export function layout({ groups, links }) {
  const blocks = new Map(groups.map(row => [row.key, { ...row, parents: 0, next: [], level: 0 }]))
  const tree = links.filter(link => link.parts.some(item => item.kind === 'delegate'))
  for (const { source, target } of tree.length ? tree : links) {
    if (source === target) continue
    blocks.get(source).next.push(target)
    blocks.get(target).parents++
  }
  const roots = [...blocks.values()].filter(row => !row.parents)
  for (const block of roots) {
    for (const next of block.next) {
      const child = blocks.get(next)
      child.level = Math.max(child.level, block.level + 1)
      if (--child.parents === 0) roots.push(child)
    }
  }
  const rows = new Map()
  let cycle = 0
  for (const block of blocks.values()) {
    if (block.parents) block.level += cycle++ % 2
    const row = rows.get(block.level) ?? 0
    block.x = 32 + block.level * 264
    block.y = 32 + row * 118
    rows.set(block.level, row + 1)
  }
  return { blocks, width: Math.max(...rows.keys(), 0) * 264 + 248, height: Math.max(...rows.values(), 1) * 118 + 20 }
}
