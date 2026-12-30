import { computed, ref } from 'vue'

export const modes = {
  chat: '普通对话', supervisor: '主管对话', mention: '直接点名', once: '单次运行',
}

export function same(a, b) {
  return a && b && a.resource_id === b.resource_id && a.version === b.version
}

export function supports(mode, target) {
  if (target.kind === 'external') return mode === 'once' || mode === 'mention'
  return (mode === 'supervisor') === (target.kind === 'supervisor')
}

export function initialFingerprint(body, target) {
  if (body.read_only || body.mode !== 'chat' || body.conversation_id || body.attachments || body.draft_id
    || !same(target, body) || target.kind !== 'native') return
  const scope = target.permissions
  if (!scope.writable_objects.length && !scope.recipients.length && !scope.external_targets.length) {
    return target.fingerprint
  }
}

function ordinaryOptions(items) {
  const latest = new Map()
  const counts = new Map()
  const available = items.filter(item => supports('chat', item))
  for (const { resource_id, name, version } of available) {
    latest.set(resource_id, Math.max(latest.get(resource_id) || 0, version))
    counts.set(name, (counts.get(name) || 0) + 1)
  }
  return available.map(item => ({
    ...item,
    key: latest.get(item.resource_id) === item.version ? item.resource_id : item.resource_id + '/' + item.version,
    label: (item.origin === 'shared' ? '空间共享 · ' : '') + (counts.get(item.name) === 1
      ? item.name : item.name + ' · 第 ' + item.version + ' 版 #' + item.resource_id),
  }))
}

function encode(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onerror = reject
    reader.onload = () => resolve(reader.result.split(',')[1])
    reader.readAsDataURL(file)
  })
}

const types = { txt: 'text/plain', md: 'text/markdown', png: 'image/png', jpg: 'image/jpeg', jpeg: 'image/jpeg' }

function mimeOf(file) {
  if (Object.values(types).includes(file.type)) return file.type
  return !file.type || file.type === 'application/octet-stream' ? types[file.name.split('.').pop().toLowerCase()] : null
}

async function textTooLong(file) {
  if (file.size <= 1000000) return false
  let length = 0
  for (const _ of await file.text()) if (++length > 1000000) return true
  return false
}

export function useChat(request, failure) {
  const targets = ref([])
  const mode = ref('chat')
  const readOnly = ref(false)
  const selection = ref()
  const target = computed(() => targets.value.find(item => same(item, selection.value)))
  const ordinary = computed(() => ordinaryOptions(targets.value))
  const files = ref([])
  const uploading = ref(false)
  const blocked = computed(() => files.value.some(file => !file.file_id))
  let draftId, epoch = 0

  function reset(item, next = 'chat') {
    epoch++
    selection.value = item && { resource_id: item.resource_id, version: item.version }
    mode.value = next
    files.value = []
    draftId = undefined
    uploading.value = false
  }

  function restore(saved) {
    const compatible = same(saved.target, target.value)
    files.value = saved.files.map(file => {
      if (!compatible) return { name: file.name, error: '原目标不可用，请选择目标后重新添加。' }
      if (!file.file_id) return { name: file.name, error: file.error || '上次上传未完成，请重新添加。' }
      return file
    })
    draftId = files.value.find(file => file.file_id)?.draft_id
  }

  function remove(index) {
    files.value.splice(index, 1)
    if (!files.value.some(file => file.file_id)) draftId = undefined
  }

  async function upload(batch, replace) {
    if (!target.value || uploading.value || !batch.length) return
    if (replace != null) remove(replace)
    if (batch.length + files.value.filter(file => file.file_id).length > 8) {
      files.value.push({ name: '本次所选附件', error: '最多 8 件，请移除此项后重新选择。' })
      return
    }
    const current = epoch
    uploading.value = true
    try {
      for (const file of batch) {
        const mime = mimeOf(file)
        const index = files.value.push({ name: file.name, mime }) - 1
        let error
        if (!mime) error = target.value?.images ? '仅支持 TXT、MD、PNG 和 JPEG。' : '当前目标仅支持 TXT 和 MD。'
        else if (file.size > 4 * 1024 ** 2) error = '文件超过 4 MiB。'
        else if (mime.startsWith('image/') && !target.value?.images) error = '当前目标不支持图片，请移除或更换目标。'
        if (error) {
          files.value[index].error = error
          continue
        }
        try {
          if (mime.startsWith('text/') && await textTooLong(file)) {
            if (current !== epoch) return
            files.value[index].error = '文字超过 100 万字符。'
            continue
          }
          const content = await encode(file)
          if (current !== epoch) return
          const saved = await request('chat/attachments', {
            ...selection.value, draft_id: draftId, name: file.name, mime, content,
          })
          if (current !== epoch) return
          if (!saved.draft_id || !saved.file_id || !saved.version || (draftId && draftId !== saved.draft_id)) throw new Error()
          draftId = saved.draft_id
          files.value[index] = saved
        } catch (e) {
          if (current !== epoch) return
          if (['unauthenticated', 'forbidden'].includes(e.code)) return failure(e)
          files.value[index].error = e.code ? e.message : '无法确认上传结果，请移除后重新选择。'
        }
      }
    } finally {
      if (current === epoch) uploading.value = false
    }
  }

  function payload(conversation) {
    return {
      ...selection.value, mode: mode.value, conversation_id: conversation,
      ...(readOnly.value && { read_only: true }),
      ...(files.value.length && {
        draft_id: draftId,
        attachments: files.value.map(({ file_id, version }) => ({ file_id, version })),
      }),
    }
  }

  function expired() {
    draftId = undefined
    files.value = files.value.map(({ name }) => ({ name, error: '上传凭据已失效，请重新添加。' }))
  }

  return { targets, ordinary, mode, readOnly, target, selection, files, uploading, blocked, reset, restore, expired, remove, upload, payload }
}
