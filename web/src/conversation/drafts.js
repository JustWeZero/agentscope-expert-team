import { ref, watch } from 'vue'
import { same } from '../chat/session'

const prefix = 'aet.composer.'
const memory = new Map()

export function clearDrafts() {
  memory.clear()
  try {
    for (const key of Object.keys(sessionStorage)) {
      if (key.startsWith(prefix)) sessionStorage.removeItem(key)
    }
  } catch { /* The browser may disable storage. */ }
}

export function useDrafts(user, chat, effort) {
  const scope = prefix + [user.org_id, user.principal_id, user.workspace_id].join('.') + '.'
  const draft = ref('')
  const undo = ref()
  let current
  const key = conversation => scope + (conversation || 'new')

  function write(id, value) {
    if (value) memory.set(id, value)
    else memory.delete(id)
    try {
      if (value) sessionStorage.setItem(id, value)
      else sessionStorage.removeItem(id)
    } catch { /* Navigation still works in memory when session storage is unavailable. */ }
  }

  function save() {
    if (!current) return
    const files = chat.files.value
    write(current, draft.value || files.length ? JSON.stringify({
      text: draft.value, files, target: chat.selection.value, mode: chat.mode.value,
      effort: effort.value, readOnly: chat.readOnly.value,
    }) : null)
  }

  function leave() {
    save()
    current = undefined
    undo.value = undefined
    draft.value = ''
    chat.reset()
  }

  function discard(conversation) {
    write(key(conversation), null)
    if (current === key(conversation)) {
      current = undefined
      leave()
    }
  }

  function restore(conversation, blank = !conversation) {
    if (current === key(conversation)) return
    current = key(conversation)
    let saved
    try {
      saved = JSON.parse(memory.get(current) ?? sessionStorage.getItem(current))
    } catch { return }
    if (typeof saved?.text !== 'string' || !Array.isArray(saved.files)) return
    draft.value = saved.text
    effort.value = saved.effort
    chat.readOnly.value = saved.readOnly
    if (blank && saved.target) {
      const target = chat.targets.value.find(t => same(t, saved.target))
      chat.reset(target, saved.mode)
    }
    chat.restore(saved)
  }

  watch([draft, chat.files, chat.selection, chat.readOnly, effort], save, { deep: true })
  return { draft, undo, leave, restore, discard }
}
