import { computed, ref } from 'vue'

const path = item => 'files/' + item.root_id + '/' + item.file_id
export const size = bytes => bytes < 1024 ? bytes + ' B' : (bytes / 1024).toFixed(1) + ' KiB'
export const stamp = value => new Date(value).toLocaleString('zh-CN', { hour12: false })
export const status = v => v.status === 'published' ? '已发布' : v.merged_into ? '已合入第 ' + v.merged_into + ' 版' : '待合入'

export function useFiles(props, emit, dialog) {
  const busy = ref(false)
  const error = ref('')
  const notice = ref('')
  const items = ref([])
  const currentOnly = ref(false)
  const file = ref()
  const selected = ref()
  const preview = ref()
  const editor = ref()
  const needle = ref('')
  const search = computed(() => items.value.filter(item => item.name.toLowerCase().includes(needle.value.trim().toLowerCase())))
  const isText = computed(() => file.value?.mime.startsWith('text/'))
  const version = computed(() => file.value?.versions.find(v => v.version === selected.value))
  const length = computed(() => {
    const text = editor.value?.text || ''
    return text.length - (text.match(/[\uD800-\uDBFF][\uDC00-\uDFFF]/g)?.length || 0)
  })
  const pending = computed(() => editor.value && (editor.value.text !== editor.value.initial ||
    (!file.value && editor.value.name.trim()) || editor.value.merge))
  const allowed = () => !pending.value || confirm('还有未发布的修改。确认离开编辑？')
  const content = (item, edition, as) =>
    props.request(path(item) + '/' + edition + (as === 'blob' ? '/download' : '/preview'), null, null, 'GET', { as })

  function reset() {
    file.value = selected.value = preview.value = editor.value = null
  }

  function close() {
    if (busy.value || !allowed()) return
    dialog.value.close()
    reset()
    items.value = []
    needle.value = error.value = notice.value = ''
  }

  async function action(fn) {
    if (busy.value) return
    busy.value = true
    error.value = notice.value = ''
    try {
      await fn()
    } catch (e) {
      if (['unauthenticated', 'forbidden', 'session_required'].includes(e.code)) {
        reset()
        items.value = []
        dialog.value.close()
        emit('expired')
      } else {
        if (['not_found', 'file_unavailable'].includes(e.code)) reset()
        error.value = e.code ? e.message : '请求未确认。请刷新文件列表后核对版本。'
      }
    } finally {
      busy.value = false
    }
  }

  async function list() {
    const url = currentOnly.value && props.root ? 'files?root_id=' + props.root : 'files'
    items.value = (await props.request(url)).items
  }

  function open(item) {
    currentOnly.value = !!props.root
    dialog.value.showModal()
    action(item ? () => read(item, item.version) : list)
  }

  function refresh(filter = currentOnly.value) {
    if (!allowed()) return
    currentOnly.value = filter
    reset()
    items.value = []
    action(list)
  }

  async function read(item, edition) {
    const updated = await props.request(path(item))
    const active = edition ?? updated.version
    const snippet = updated.mime.startsWith('text/') ? await content(updated, active, 'text') : null
    file.value = updated
    selected.value = active
    preview.value = snippet
    editor.value = null
  }

  function select(item, edition) {
    if (allowed()) action(() => read(item, edition))
  }

  function create() {
    if (!props.root || !allowed()) return
    reset()
    editor.value = { root: props.root, name: '', text: '', initial: '', mime: 'text/plain' }
    error.value = notice.value = ''
  }

  function edit(merge) {
    action(async () => {
      const updated = await props.request(path(file.value))
      if (updated.deleted) {
        await read(updated)
        notice.value = '文件已删除，历史版本仍可查看。'
        return
      }
      const load = async id => (await content(updated, id, 'blob')).text()
      const text = await load(updated.version)
      const conflict = merge && await load(merge)
      editor.value = { root: updated.root_id, name: updated.name, text, initial: text,
        mime: updated.mime, base: updated.version, merge, conflict }
      file.value = updated
    })
  }

  function save() {
    const data = editor.value
    if (!data || length.value > 1000000) return
    action(async () => {
      let result
      try {
        result = file.value
          ? await props.request(path(file.value), { expected_version: data.base, text: data.text, merge_version: data.merge || null })
          : await props.request('files/' + data.root, { name: data.name.trim(), mime: data.mime, text: data.text })
      } catch (e) {
        if (e.code !== 'file_conflict' || !e.version) throw e
        result = e
      }
      const conflict = result.status === 'conflict' || result.code === 'file_conflict'
      editor.value = null
      await read({ root_id: data.root, file_id: result.file_id }, result.version)
      await list()
      notice.value = conflict
        ? '其他人已发布新版本。你的修改已保存为第 ' + result.version + ' 版，可与最新版合并。'
        : '已发布第 ' + result.version + ' 版。'
    })
  }

  function download() {
    action(async () => {
      const blob = await content(file.value, selected.value, 'blob')
      const link = document.createElement('a')
      link.download = file.value.name
      link.href = URL.createObjectURL(blob)
      link.click()
      setTimeout(() => URL.revokeObjectURL(link.href), 1000)
    })
  }

  function remove() {
    if (!confirm('删除“' + file.value.name + '”？历史版本仍可读取。删除整个会话才会清理所有版本。')) return
    action(async () => {
      await props.request(path(file.value) + '?expected_version=' + file.value.version, null, null, 'DELETE')
      await read(file.value, selected.value)
      await list()
      notice.value = '已删除。历史版本仍可读取。'
    })
  }

  function back() {
    if (!allowed()) return
    if (editor.value && file.value) return action(() => read(file.value, selected.value))
    reset()
    action(list)
    error.value = notice.value = ''
  }

  return { busy, error, notice, currentOnly, file, selected, preview, editor, needle, search,
    isText, version, length, open, close, refresh, select, create, edit, save, download, remove, back }
}
