import { Bot, Network, Plug } from 'lucide-vue-next'

import { newTeam } from '../team/settings'

export const kinds = {
  native: { name: '原生专家', icon: Bot },
  supervisor: { name: '主管', icon: Network },
  external: { name: '外部专家', icon: Plug },
}

export const origins = { personal: '个人', package: '能力包', shared: '空间共享', preset: '组织预置' }

export function emptyDraft(kind) {
  return {
    kind,
    content: {
      ...(kind === 'supervisor' ? { team: newTeam() } : {}),
      name: '', responsibilities: '', instructions: '', input_description: '', output_description: '',
      model: null, connection: null, tools: [], skills: [], candidates: [],
      limits: { max_output_tokens: null }, is_default: false,
    },
  }
}

export function reference(ref) {
  if (!ref) return ''
  if (!ref.package_id && !ref.origin) return 'native:' + ref.name
  return JSON.stringify(ref.package_id
    ? [ref.package_id, ref.version, ref.name, ref.fingerprint]
    : ref.tool ? [ref.origin, ref.id, ref.version, ref.tool, ref.fingerprint] : [ref.origin, ref.id, ref.version])
}

export function findOption(options, ref) {
  const key = reference(ref)
  return options.find(option => reference(option.ref) === key)
}

export function version(ref) {
  return ref.version == null ? '草稿' : '第 ' + ref.version + ' 版'
}

export function describe(option) {
  if (option.package_source) {
    const source = option.package_source
    return [source.origin === 'personal' && '个人工具', option.label, version(source)].filter(Boolean).join(' · ')
  }
  if (!option.ref.origin && !option.ref.package_id) return option.label
  return [origins[option.ref.origin], option.label, version(option.ref)].filter(Boolean).join(' · ')
}

export const scopes = {
  modalities: '支持模态', writable_objects: '可写对象',
  recipients: '可能接收方', external_targets: '外发范围',
}

export function permissions(content, options) {
  const available = []
  let unavailable = 0
  const selected = {
    models: [content.model].filter(Boolean), connections: [content.connection, content.job_connection].filter(Boolean),
    tools: content.tools, skills: content.skills, candidates: content.candidates,
  }
  for (const [name, refs] of Object.entries(selected)) {
    for (const ref of refs) {
      const option = findOption(options[name], ref)
      if (option) available.push(option)
      else unavailable++
    }
  }
  const result = { unavailable }
  for (const key of Object.keys(scopes)) {
    result[key] = [...new Set(available.flatMap(item => item[key]))]
  }
  return result
}
