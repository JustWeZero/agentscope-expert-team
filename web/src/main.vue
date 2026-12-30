<script setup>
import { onMounted, ref, watch } from 'vue'
import { CircleAlert, LoaderCircle, RefreshCw } from 'lucide-vue-next'
import AccessForm from './setup/AccessForm.vue'
import Conversation from './conversation/Conversation.vue'
import Replay from './replay/Replay.vue'
import { clearDrafts } from './conversation/drafts'

const page = ref({ view: 'loading' })
const heading = ref(null)
const policy = ref(null)
function replayTarget() {
  const root = new URLSearchParams(location.search).get('replay')
  return /^[1-9]\d{0,18}$/.test(root) && BigInt(root) < 2n ** 63n ? root : null
}
const titles = {
  loading: '正在检查系统状态',
  setup: '首次设置',
  login: '登录专家团队',
  register: '注册账号',
  home: '工作空间',
  recovery: '系统需要恢复',
  retry: '暂时无法连接服务',
}
const recovery = '组织或账号信息不完整。请联系部署方修复数据，修复后再检查系统状态。'

function requestTimeout(path) {
  if (path === 'mcp-tools/map' || /\/operations\/\d+\/(verify|read|remote-stop)$/.test(path)) return 65000
  if (/^jobs\/[0-9a-f-]+\/(cancel|repair)$/.test(path)) return 65000
  if (/^(space-)?models\/.+\/verify$/.test(path)) return 180000
  if (/^(workspace\/)?agent-connections\/\d+\/(detect|publish|trial)$/.test(path)) return 65000
  return 15000
}

async function request(path, body, key, method = body ? 'POST' : 'GET', user, options = {}) {
  const response = await fetch('./api/v1/' + path, {
    signal: AbortSignal.timeout(requestTimeout(path)),
    cache: 'no-store',
    headers: {
      ...(method !== 'GET' && { 'Content-Type': 'application/json', 'X-Requested-With': 'aet-web' }),
      ...(key && { 'Idempotency-Key': key }),
      ...(options.ifMatch && { 'If-Match': options.ifMatch }),
      ...(user && {
        'X-Expected-Principal-Id': user.principal_id,
        'X-Workspace-Id': user.workspace_id,
      }),
    },
    method,
    body: body ? JSON.stringify(body) : undefined,
  }).catch(error => {
    if (error.name === 'TimeoutError' || error.name === 'AbortError') throw new Error('连接超时，请重新查询。')
    throw error
  })
  if (response.status === 204) return
  if (response.ok && options.as === 'text') {
    return { text: await response.text(), truncated: response.headers.get('X-Truncated') === 'true' }
  }
  if (response.ok && options.as === 'blob') return response.blob()
  const data = await response.json()
  if (!response.ok) {
    if (!data?.error?.code || typeof data.error.message !== 'string') throw new Error()
    throw data.error
  }
  return options.withETag ? { data, etag: response.headers.get('ETag') } : data
}

function home(user) {
  if (!user.workspaces.some(space => space.workspace_id === user.workspace_id)) throw new Error()
  const url = new URL(location.href)
  if (url.searchParams.has('workspace')) {
    if (url.searchParams.get('workspace') !== user.workspace_id) {
      url.searchParams.delete('task')
      url.searchParams.delete('replay')
    }
    url.searchParams.delete('workspace')
    history.replaceState(null, '', url)
  }
  return {
    view: 'home', user, replay: replayTarget(),
    request: (path, body, key, method, options) => request(path, body, key, method, user, options),
  }
}

function linkedSpace() {
  const value = new URLSearchParams(location.search).get('workspace')
  if (/^[1-9]\d{0,18}$/.test(value) && BigInt(value) < 2n ** 63n) return value
}

async function check() {
  const info = await request('system/info')
  switch (info.setup_state) {
    case 'required': return { view: 'setup', needsKey: info.setup_key_required }
    case 'recovery': return { view: 'recovery', error: recovery }
    case 'ready': {
      const user = await request('auth/me')
      const target = linkedSpace()
      if (target && target !== user.workspace_id && user.workspaces.some(s => s.workspace_id === target)) {
        return submit('workspace', { workspace_id: target })
      }
      return home(user)
    }
    default: throw new Error()
  }
}

async function submit(action, body) {
  try {
    if (action === 'login') body = { ...body, workspace_id: linkedSpace() }
    const user = await request('auth/' + action, body)
    if (action === 'logout') clearDrafts()
    if (action === 'workspace' || action === 'logout') history.replaceState(null, '', './')
    return action === 'logout' ? { view: 'login' } : home(user)
  } catch (failure) {
    if (failure.code === 'setup_required') return check()
    if (failure.code === 'forbidden' && action === 'workspace') {
      const current = await check()
      if (current.view === 'home') current.error = failure.message
      return current
    }
    throw failure
  }
}

async function run(action, body) {
  const previous = page.value
  if (previous.pending) return
  previous.pending = action
  previous.error = ''
  previous.errorCode = ''
  try {
    page.value = await (action === 'check' ? check() : submit(action, body))
  } catch (failure) {
    previous.errorCode = failure.code
    const error = failure.code === 'internal_error'
      ? failure.message + ' 请求号 ' + failure.request_id
      : failure.message
    switch (failure.code) {
      case 'unauthenticated':
        clearDrafts()
        page.value = { view: 'login', error: action === 'check' ? '' : error }
        break
      case 'already_setup':
        page.value = { view: 'login', error: '首次设置已完成。请使用已有账号登录。' }
        break
      case 'registration_closed':
        page.value = { view: 'login', error }
        break
      case 'invite_required':
        policy.value = 'invite_only'
        previous.error = error
        break
      case 'recovery':
        page.value = { view: 'recovery', error: recovery }
        break
      case 'forbidden':
        page.value = { view: 'login', error }
        break
      default:
        if (failure.request_id && action !== 'check') {
          previous.error = error
        } else {
          page.value = {
            view: 'retry',
            error: failure.request_id ? error : '请检查网络连接，再重新查询系统状态。',
          }
        }
    }
  } finally {
    previous.pending = null
  }
}

watch(() => page.value.view, async view => {
  document.title = titles[view] + ' · AgentScope 专家团队'
  heading.value.focus()
  if (view === 'login') {
    policy.value = null
    const login = page.value
    try {
      const { mode } = await request('auth/registration')
      if (login === page.value) policy.value = mode
    } catch {
      if (login === page.value) policy.value = 'unavailable'
    }
  }
}, { flush: 'post' })

watch(() => page.value.error, error => {
  if (error) heading.value.scrollIntoView({ block: 'nearest' })
}, { flush: 'post' })

onMounted(() => run('check'))
</script>

<template>
  <div class="shell" :class="{ signed: page.view === 'home', 'replay-page': !!page.replay }">
    <header class="brand">
      <div class="wordmark">
        <svg width="36" height="36" viewBox="0 0 36 36" fill="none" aria-hidden="true">
          <path d="M18 1 35 10 18 19 1 10Z" fill="#9AF6DE" />
          <path d="M1 14 18 23 35 14V20L18 29 1 20Z" fill="#54D1B9" />
          <path d="M1 24 18 33 35 24" stroke="#54D1B9" stroke-width="3" />
        </svg>
        AgentScope <span>专家团队</span>
      </div>
    </header>
    <main>
      <section :data-testid="page.view" aria-labelledby="title" :aria-busy="!!page.pending">
        <h1 id="title" ref="heading" tabindex="-1">
          <LoaderCircle v-if="page.view === 'loading'" class="spinner" aria-hidden="true" />
          {{ titles[page.view] }}
        </h1>
        <p v-if="page.error" class="error" role="alert" data-testid="error">
          <CircleAlert :size="18" aria-hidden="true" />{{ page.error }}
        </p>
        <AccessForm
          v-if="['setup', 'login', 'register'].includes(page.view)"
          :key="page.view"
          :setup="page.view === 'setup'"
          :register="page.view === 'register'"
          :policy="policy"
          :needs-key="page.needsKey"
          :pending="!!page.pending"
          :error-code="page.errorCode"
          :error="page.error"
          @clear-error="page.error = page.errorCode = ''"
          @submit="run(page.view, $event)"
          @switch="page = { view: $event }"
        />
        <Replay
          v-else-if="page.view === 'home' && page.replay"
          :key="[page.user.principal_id, page.user.workspace_id, page.replay].join('-')"
          :root="page.replay"
          :request="page.request"
          @expired="run('check')"
        />
        <Conversation
          v-else-if="page.view === 'home'"
          :key="[page.user.principal_id, page.user.workspace_id].join('-')"
          :request="page.request"
          :user="page.user"
          :pending="page.pending"
          @expired="run('check')"
          @select="run('workspace', { workspace_id: $event })"
          @logout="run('logout', {})"
        />
        <button v-else-if="page.view !== 'loading'" class="primary" :disabled="!!page.pending" @click="run('check')">
          <RefreshCw :size="18" :class="{ spinner: page.pending }" aria-hidden="true" />
          重新检查
        </button>
      </section>
    </main>
  </div>
</template>
