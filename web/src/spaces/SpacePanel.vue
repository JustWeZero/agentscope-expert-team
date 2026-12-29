<script setup>
import { computed, ref, watch } from 'vue'
import { Copy, Dices, Upload, UserRound, UsersRound, X } from 'lucide-vue-next'
import WorkspaceName from '../login/WorkspaceName.vue'
import { avatarPixels } from './avatar.js'

const props = defineProps({ user: Object, space: Object, request: Function, disabled: Boolean })
const emit = defineEmits(['expired', 'select'])
const dialog = ref()
const input = ref()
const tab = ref('members')
const entries = ref([])
const pending = ref(false)
const message = ref('')
const error = ref('')
const name = ref('')
const replacement = ref('')
const path = computed(() => 'spaces/' + props.space.workspace_id)
const canCreate = computed(() => props.user.role !== 'member')
const isAdmin = computed(() => props.user.managed_workspace_ids.includes(props.space.workspace_id))
const canArchive = computed(() => isAdmin.value && (props.space.kind !== 'public' || canCreate.value))
const choices = computed(() => props.user.workspaces.filter(s =>
  s.kind === 'shared' && props.user.managed_workspace_ids.includes(s.workspace_id)))
const link = computed(() => location.origin + location.pathname + '?workspace=' + props.space.workspace_id)

watch([isAdmin, () => props.user.role], () => dialog.value.close())

async function run(action) {
  if (pending.value) return
  pending.value = true
  error.value = message.value = ''
  try {
    await action()
  } catch (e) {
    if (['unauthenticated', 'forbidden'].includes(e.code)) {
      dialog.value.close()
      emit('expired')
      return
    }
    if (e.code === 'space_forbidden') entries.value = []
    error.value = e.code || e.name === 'Error' ? e.message : '连接中断，请重新打开后检查结果。'
  } finally {
    pending.value = false
  }
}

async function load() {
  const data = await props.request(path.value + '/' + tab.value)
  entries.value = data[tab.value]
}

function show(next) {
  tab.value = next
  entries.value = []
  error.value = message.value = ''
  if (next !== 'settings') run(load)
}

function open() {
  name.value = replacement.value = ''
  dialog.value.showModal()
  show('members')
}

function change(endpoint, body, method, success) {
  run(async () => {
    await props.request(path.value + endpoint, body, null, method)
    await load()
    message.value = success
  })
}

function setRole(row) {
  const role = row.is_admin ? 'member' : 'admin'
  change('/members/' + row.principal_id, { role }, 'PATCH', '已更新空间权限。')
}

function remove(row) {
  if (confirm('确定移除用户 #' + row.principal_id + '？对方将失去本空间的访问权。')) {
    change('/members/' + row.principal_id, null, 'DELETE', '已移除该成员。')
  }
}

function invite(row) {
  if (row.invited) change('/invitations/' + row.principal_id, null, 'DELETE', '已撤回邀请。')
  else change('/invitations', { principal_id: row.principal_id }, 'POST', '邀请已生效，请告知对方在 24 小时内重新登录。')
}

function setAvatar(file) {
  run(async () => {
    const rgba = await avatarPixels(file)
    await props.request('auth/avatar', { rgba })
    await load()
    message.value = '头像已更新，所有空间均可见。'
  })
}

function upload() {
  const [file] = input.value.files
  input.value.value = ''
  if (file) setAvatar(file)
}

function create() {
  run(async () => {
    const space = await props.request('spaces', { name: name.value.trim() })
    dialog.value.close()
    emit('select', space.workspace_id)
  })
}

function archive() {
  const prompt = props.space.kind === 'public'
    ? '归档后，所有有效成员都将加入所选空间，原公共空间将无法访问。确认更换？'
    : '归档后，所有成员都将失去本空间的访问权。确认归档？'
  if (!confirm(prompt)) return
  run(async () => {
    await props.request(path.value + '/archive', { replacement_id: replacement.value || null })
    dialog.value.close()
    emit('expired')
  })
}

async function copy() {
  try {
    await navigator.clipboard.writeText(link.value)
    message.value = '已复制空间链接，仅当前有效成员可打开。'
  } catch {
    message.value = '请手动复制空间链接 ' + link.value
  }
}
</script>

<template>
  <button class="space" :disabled="disabled" @click="open"><UsersRound aria-hidden="true" />空间与成员</button>
  <Teleport to="body">
    <dialog ref="dialog" aria-labelledby="space-title" @cancel="pending && $event.preventDefault()"
      @close="entries = []">
      <header>
        <div>
          <h2 id="space-title">空间与成员</h2>
          <WorkspaceName :space="space" />
        </div>
        <button aria-label="关闭窗口" :disabled="pending" @click="dialog.close()"><X /></button>
      </header>
      <nav>
        <button :aria-pressed="tab === 'members'" :disabled="pending" @click="show('members')">成员</button>
        <button v-if="isAdmin" :aria-pressed="tab === 'candidates'" :disabled="pending"
          @click="show('candidates')">邀请</button>
        <button v-if="canCreate || canArchive" :aria-pressed="tab === 'settings'" :disabled="pending"
          @click="show('settings')">空间管理</button>
        <button v-if="space.kind !== 'personal'" class="copy" :disabled="pending" @click="copy">
          <Copy aria-hidden="true" />复制链接
        </button>
      </nav>
      <p v-if="error" role="alert" class="error">{{ error }}</p>
      <p v-else-if="pending" class="hint" role="status">正在处理…</p>
      <p v-else-if="message" class="success" role="status">{{ message }}</p>
      <template v-if="tab === 'settings'">
        <form v-if="canCreate" @submit.prevent="create">
          <label for="new-space">创建共享空间</label>
          <div class="row">
            <input id="new-space" v-model="name" maxlength="40" placeholder="输入空间名称" :disabled="pending" />
            <button class="solid" :disabled="pending || !name.trim()">创建并进入</button>
          </div>
          <p class="hint">创建后，可按用户编号邀请已有账号加入。</p>
        </form>
        <form v-if="canArchive" @submit.prevent="archive">
          <template v-if="space.kind === 'public'">
            <label for="replacement">替代公共空间</label>
            <select id="replacement" v-model="replacement" :disabled="pending || !choices.length">
              <option value="">请选择你管理的共享空间</option>
              <option v-for="item in choices" :key="item.workspace_id" :value="item.workspace_id">
                {{ item.name || '共享空间' }} #{{ item.workspace_id }}
              </option>
            </select>
            <p class="hint">更换后，现有公共成员及以后注册的用户都能进入所选空间。</p>
          </template>
          <p class="hint">归档后，所有人都将无法访问原空间及其中的对话。</p>
          <button class="danger" :disabled="pending || (space.kind === 'public' && !replacement)">归档当前空间</button>
        </form>
      </template>
      <template v-else>
        <p v-if="tab === 'members'" class="hint">每个人的对话、任务和文件仅自己可见。</p>
        <p v-else class="hint">邀请已有账号。对方在 24 小时内重新登录即可加入，无需邮箱或邀请码。</p>
        <p v-if="!entries.length && !pending && !error" class="empty">暂无可邀请的用户</p>
        <ul>
          <li v-for="row in entries" :key="row.principal_id">
            <img v-if="row.avatar" :src="row.avatar" alt="" />
            <span v-else class="portrait"><UserRound aria-hidden="true" /></span>
            <div class="member">
              <strong>用户 #{{ row.principal_id }}</strong>
              <small v-if="row.principal_id === user.principal_id">我</small>
              <small v-if="row.is_admin">空间管理员</small>
              <p v-if="row.email">{{ row.email }}</p>
            </div>
            <div v-if="row.principal_id === user.principal_id" class="actions">
              <button :disabled="pending" @click="input.click()"><Upload />上传头像</button>
              <button :disabled="pending" @click="setAvatar()"><Dices />生成头像</button>
            </div>
            <div v-else-if="tab === 'candidates'" class="actions">
              <button :disabled="pending" @click="invite(row)">{{ row.invited ? '撤回邀请' : '邀请加入' }}</button>
            </div>
            <div v-else-if="isAdmin" class="actions">
              <button :disabled="pending" @click="setRole(row)">{{ row.is_admin ? '设为成员' : '设为管理员' }}</button>
              <button :disabled="pending" class="danger" @click="remove(row)">移除</button>
            </div>
          </li>
        </ul>
      </template>
      <input ref="input" type="file" hidden accept="image/png,image/jpeg,image/webp" @change="upload" />
    </dialog>
  </Teleport>
</template>

<style scoped>
dialog { color: inherit; width: min(620px, calc(100% - 24px)); max-height: calc(100dvh - 32px);
  border: 0; border-radius: 18px; padding: clamp(18px, 4vw, 28px); box-shadow: 0 16px 68px #082f3045; }
dialog::backdrop { background: #0b282d61; }
header, nav, .row, .actions, li { display: flex; align-items: center; gap: 10px; }
header { align-items: flex-start; justify-content: space-between; }
header div { min-width: 0; }
h2 { font-size: 21px; margin: 0 0 6px; }
.space-name, .member p { font-size: 14px; color: var(--secondary); }
nav { margin-top: 20px; gap: 4px; border-bottom: 1px solid #dfe8e6; padding-bottom: 10px; flex-wrap: wrap; }
dialog button { min-height: 36px; padding: 6px 10px; font-size: 14px; flex: none; gap: 5px; }
button svg { width: 16px; height: 16px; }
.copy, .actions { margin-left: auto; color: var(--accent); }
button[aria-pressed=true], dialog button:hover:enabled { background: #eaf5f2; color: var(--accent); }
button[aria-pressed=true] { font-weight: 600; }
ul { padding: 0; margin: 8px 0 0; }
li { padding: 14px 0; flex-wrap: wrap; }
li + li, form + form { border-top: 1px solid #e4ece9; }
.member { flex: 1; min-width: min(164px, 70%); font-size: 14px; overflow-wrap: anywhere; }
.member p { margin-top: 4px; font-size: 13px; }
small { margin-left: 6px; color: var(--accent); }
.actions { gap: 4px; }
.actions button { font-size: 13px; padding: 6px; }
img, .portrait { width: 40px; height: 40px; border-radius: 50%; background: #eaf2f1; }
.portrait { display: grid; place-items: center; color: #4c716b; }
.hint, .success { margin: 14px 0 0; line-height: 1.6; font-size: 14px; }
.success { color: var(--accent); overflow-wrap: anywhere; }
.empty { padding: 30px; text-align: center; color: var(--secondary); }
form { margin-top: 20px; }
input, select { min-width: 0; width: 100%; font: inherit; padding: 10px; background: white;
  color: inherit; border: 1px solid var(--border); border-radius: 10px; }
button.solid { background: var(--accent); color: white; min-height: 44px; }
button.danger { color: #a3402d; }
button.danger:hover:enabled { color: #913019; background: #fff2ef; }
form .danger { margin-top: 12px; border: 1px solid #e6c1b9; }
@media (max-width: 470px) {
  dialog button { padding-inline: 7px; }
  .copy svg { display: none; }
  .member { min-width: 72%; }
}
</style>
