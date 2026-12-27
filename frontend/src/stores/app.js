// =====================================================================
// stores/app.js —— 全局状态 + 业务动作（单例 store）
//
// 用 Vue 的 reactive() 做轻量状态管理，不引入 Pinia，保持依赖极简。
// 组件只负责渲染与交互，所有数据请求/流转都收敛到本文件的导出函数。
// =====================================================================

import { reactive, ref, watch } from 'vue'
import { api, importProject, streamChat } from '../api.js'

// ---------------------------------------------------------------------
// 全局响应式状态
// ---------------------------------------------------------------------
export const store = reactive({
  // 当前选中的项目 / 对话
  pid: null,
  convId: null,

  // 项目树数据
  projects: [],        // 项目列表 [{ id, title, version_count }]
  convMap: {},         // pid -> 对话列表（懒加载缓存）
  expanded: {},        // pid -> 是否展开

  // 全局对话（不绑定项目；在对话里创建项目后自动归档到该项目组下）
  // 工作区文件树
  projectFiles: null,  // 当前作品在工作目录里的真实目录（/projects/{id}/files）

  // 对话与版本
  messages: [],        // 当前对话消息 [{ role, content, events, payloads, streaming }]
  chatQueue: { active: null, waiting: [], capacity: 5 },
  assetIndex: [],      // 可被 @ 引用的资产清单 [{ kind, id, name, sub }]
  assetRefs: {},       // 资产引用索引 { char_xxx / loc_xxx → { name, image, kind } }
                       // 提示词里的 @引用 要显示成「小图 + 名字」，靠它
  assetPreview: null,  // 正在预览的资产（@引用 / 侧栏 / 资产库卡片都打开它）
  assetRefreshSeq: 0,  // 素材入库后 +1：侧栏资产视图跟着刷（跨组件不共享 ref）
  versions: [],        // 当前项目的版本列表

  // 应用模式：home=品牌首页（作品列表） / workspace=创作工作区（三栏）
  mode: 'home',
  // 场景聚焦模式（点击左侧场景时设置，第二栏显示单个场景详情）
  // 第二列上下文栏开关（即梦式：大纲 / 镜头 / 资产 / 白模）：默认开
  rightOpen: localStorage.getItem('sw-layout:rightOpen') !== '0',
  // 剧本页左侧「脚本修改历史」是否展开（2026-11-26 用户要求可收起）
  ctxOpen: localStorage.getItem('sw-ctx-open') !== '0',

  // 工作台主区视图（D-73 对标即梦四栏）：null=作品总览；script/clips/roles/episodes=工作台。
  // 对话是右侧常驻面板（AgentPanel），主区让给工作台——即梦式布局。
  wbView: null,
  // 右侧 Agent 对话面板（即梦式常驻右栏）：默认开，记忆在 localStorage
  agentOpen: localStorage.getItem('sw-agent-open') !== '0',
  storyPlan: null,     // 当前作品的故事规划（理解卡 + 分集提案，D-71）
  viewerScript: null,  // 当前查看版本的结构化剧本（默认最新版，历史预览时是所选版本）
  viewerCoverage: {},  // 当前查看版本的事件覆盖映射 {ev_id: [scene_id]}（事件底线判据）
  viewerVersionId: null, // 当前查看的版本 id（与 versions[0] 不同表示正在预览历史版本）

  // 杂项标记
  streaming: false,            // 是否正在流式生成
  statusPhase: '',             // 顶部状态条：这一轮正在做什么
  statusActive: false,         // 是否正在工作（结束后条子淡出）
  statusElapsed: 0,            // 本轮已用时长（毫秒）
  streamingStage: '',          // 当前生成阶段（来自工具事件的用户可读文案，如「拆解镜头方案」）
  statusPhase: '',             // 顶部状态条的文案（思考 / 正在做什么 / 正在写）
  statusActive: false,         // 是否正在工作（结束后条子会淡出）
  statusElapsed: 0,            // 本轮已用时长（毫秒）
  focusSeq: 0,                 // 「聚焦输入框」信号：开始页主按钮等递增它，输入区 watch 后 focus
  checked: reactive(new Map()), // runId -> Set(已勾选 patch 下标)
  showNewProject: false,        // 新建作品弹窗开关
  showSettings: false,
  overlay: null,   // 全屏页面：assets | skills | output | tasks（null=关闭）
  assets: [],          // 当前项目的资产（角色/场景/素材/成片）——最终归宿
  providers: [],       // 可用模型列表（输入区「模型」胶囊下拉用）
  chatPref: null,       // 对话模型偏好 {provider_id, model_name} —— 下拉里标出当前选中
  modelInfo: null,                  // {available, provider, name, source} —— 顶栏徽标用
  hint: '',                     // 输入区下方提示文字
  workspace: null,              // 当前工作目录信息 { root, configured, exists }
  toast: null,                  // 非阻塞通知 { id, message, type }

  // 改编提议审阅抽屉（对话里只显示摘要，细节在抽屉里看）
  drawer: { open: false, payload: null },

  // 后台任务面板
  // ---- v3.0 视频制作 ----
  // 镜头数据
  shots: [],              // 当前项目的镜头列表
  videoVersions: [],      // 视频版本列表
  videoVersionId: null,   // 当前镜头列表所属的视频版本
  videoJobs: [],          // 视频生成任务列表
  overview: null,         // 作品「消耗/产出」概览（C7：场/镜/成片计数 + 出片用量：秒数/参考）
  videoBatch: null,       // 批量生成批次状态（null/对象）
  videoMode: localStorage.getItem('sw_video_mode') || 'auto',   // 生成模式：auto | approval
  videoResolution: localStorage.getItem('sw_video_resolution') || '',  // 空=全局默认(768P)
  videoAspect: localStorage.getItem('sw_video_aspect') || '16:9',  // 画幅：默认横屏 16:9（工作台可切竖屏）
  videoSubtitle: localStorage.getItem('sw_video_subtitle') === 'on',  // 成片烧台词字幕（默认关，D-88；用户显式开）
  videoAudioMode: localStorage.getItem('sw_video_audio_mode') || 'native',  // native 音画同生（默认）/ dub TTS / silent
  videoFinalize: null,    // 成片合成任务状态（null/对象）
  // 视频播放器
  playingVideo: null,     // { url, title, meta }
  // Prompt 编辑
  editingPrompt: null,    // 正在编辑的 shot 对象
  promptHistory: [],      // 当前镜头沿视频版本父链的审阅历史
  promptHistoryLoading: false,

  // 开始页建议卡片 -> 输入框的填充通道（draftSeq 变化触发 ChatComposer 取稿）
  draft: '',
  draftSeq: 0,
  skills: [],            // 主 Agent 可用的技能清单（/api/skills）
  // 待发送的技能引用 {name, title}：用户在输入框里引用了某个技能（D-XX）。
  // 发送时正文前置「【技能：name】」标记，界面渲染成带图标高亮的 chip。
  pendingSkill: null,
})

// ---------------------------------------------------------------------
// 非阻塞通知（替代 alert()：不打断、自动消失、可点关闭）
// ---------------------------------------------------------------------
let _toastTimer = null
export function notify(message, type = 'error') {
  store.toast = { id: Date.now(), message, type }
  clearTimeout(_toastTimer)
  _toastTimer = setTimeout(() => { store.toast = null }, 3800)
}
export function dismissToast() {
  clearTimeout(_toastTimer)
  store.toast = null
}

// 输入区提示：瞬时通知，几秒后自动消退；聚焦输入框也会立即清掉（见 ChatComposer）。
// 不要直接给 store.hint 赋值——那会让「对话已切换」这类提示永久挂在输入框里。
let _hintTimer = null
export function setHint(message) {
  store.hint = message
  clearTimeout(_hintTimer)
  _hintTimer = setTimeout(() => { store.hint = '' }, 4000)
}
export function clearHint() {
  clearTimeout(_hintTimer)
  store.hint = ''
}

// ---------------------------------------------------------------------
// 镜头组的提示词口径（与后端 app/video/service.py:unit_prompt 同一口径）
//
// 镜头组 = 一次生成 = 一条视频里的几个切镜。组头持有折叠后的「组提示词」，
// 那才是最终提交给视频模型的原文；组头的 video_prompt 只是它自己那一机位的
// 单镜版本，不会被提交。
//
// 曾经前端展示/编辑的是单镜提示词、后端提交的是组提示词——用户改的是 A、
// 系统发的是 B，等值校验直接 409。两边必须走同一个口径。
// ---------------------------------------------------------------------

/** 这一镜展示给人看的提示词：组头显示折叠后的组提示词，其余显示自己的。 */
export function shownPrompt(shot) {
  if (!shot) return ''
  return shot.group_prompt || shot.video_prompt || ''
}

/** 这一镜所属镜头组的组头（组提示词挂在组头上，提交也是投组头）。 */
export function groupHeadOf(shot) {
  if (!shot) return null
  if (shot.group_prompt) return shot
  if (!shot.group_id) return null
  const members = (store.shots || []).filter(s =>
    s.group_id === shot.group_id && s.scene_id === shot.scene_id)
  if (members.length < 2) return null
  return members.find(s => s.group_prompt) || members[0] || null
}

/** 提交这一镜时真正会发出去的提示词：组内机位按组头算（投的是整段）。 */
export function submitPromptOf(shot) {
  if (!shot) return ''
  if (shot.group_prompt) return shot.group_prompt
  const head = groupHeadOf(shot)
  return (head && head.group_prompt) || shot.video_prompt || ''
}

/** 这一镜能不能出片：组内机位按组头的批准状态算。 */
export function isSubmittable(shot) {
  const target = groupHeadOf(shot) || shot
  return Boolean(target && target.prompt_status === 'approved' && submitPromptOf(target))
}

// ---------------------------------------------------------------------
// 导航时序守卫：快速切换项目/对话时，慢响应不得覆盖新选中的数据。
// 每次导航（选项目/选对话）取一个自增 token，await 返回后 token 已过期
// 就直接丢弃本次结果。
// ---------------------------------------------------------------------
let _navSeq = 0
function _isCurrent(token) { return token === _navSeq }

/** 删除项目及其所有对话、版本。 */
export async function deleteProject(pid) {
  try {
    await api(`/projects/${pid}`, 'DELETE')
    // 清除本地状态
    if (store.pid === pid) { store.pid = null; store.convId = null; store.messages = [] }
    delete store.convMap[pid]
    delete store.expanded[pid]
    await loadTree()
    notify('已删除项目', 'ok')
  } catch (e) { notify('删除失败：' + e.message) }
}

// ---------------------------------------------------------------------
// 右侧查看面板开关
// ---------------------------------------------------------------------
/** 恢复面板偏好（App 挂载时调用）。
 *  上下文侧栏 2026-11-21 起常驻不可关：rightOpen 只剩窄屏抽屉的自动开合用，
 *  桌面永远为 true、不再读旧记忆。Agent 面板仍记忆开关偏好。 */
export function restorePanelPrefs() {
  store.rightOpen = true
  store.agentOpen = localStorage.getItem('sw-agent-open') !== '0'
}

/** 开/关右侧 Agent 对话面板（即梦式常驻右栏）。 */
export function toggleAgentPanel() {
  store.agentOpen = !store.agentOpen
  localStorage.setItem('sw-agent-open', store.agentOpen ? '1' : '0')
}

/** 开/关剧本页左侧「脚本修改历史」。 */
export function setCtxOpen(open) {
  store.ctxOpen = !!open
  localStorage.setItem('sw-ctx-open', store.ctxOpen ? '1' : '0')
  // 窄屏下历史栏是覆盖式抽屉，开合同时驱动 rightOpen
  if (typeof window !== 'undefined' && window.innerWidth < 1024) {
    store.rightOpen = store.ctxOpen
  }
}

// ---------------------------------------------------------------------
// 项目树（项目 -> 对话）
// ---------------------------------------------------------------------
/** 拉取项目列表；当前项目保持展开并刷新其对话。 */
export async function loadTree() {
  try {
    store.projects = await api('/projects')
  } catch (e) {
    notify('加载项目列表失败：' + e.message)
    return
  }
  // 当前选中项目保证处于展开态并加载对话
  if (store.pid && store.expanded[store.pid] !== false) {
    store.expanded[store.pid] = true
    await loadConversations(store.pid)
  }
}

/** 展开时懒加载某项目下的对话列表。 */
export async function loadConversations(pid, token = null) {
  try {
    const conversations = await api(`/projects/${pid}/conversations`)
    if (token !== null && !_isCurrent(token)) return
    store.convMap[pid] = conversations
  } catch {
    if (token === null || _isCurrent(token)) store.convMap[pid] = []
  }
}

/** 在当前作品下新建一个会话并切进去（AgentPanel 头部「＋」用）。 */
export async function createConversation(pid) {
  if (!pid) return null
  try {
    const conv = await api(`/projects/${pid}/conversations`, 'POST', { title: '新对话' })
    await loadConversations(pid)
    await selectConversation(pid, conv.id)
    notify('已开新会话（上下文独立）', 'ok')
    return conv
  } catch (e) {
    notify(`新建会话失败：${e.message}`, 'error')
    return null
  }
}

/** 选中项目：重置对话选择，自动选第一个对话，刷新右侧面板。进入工作区模式。 */
export async function selectProject(pid) {
  const token = ++_navSeq
  store.mode = 'workspace'
  // 从「我的作品」这类整页进来时，把整页关掉——否则工作区被盖在下面
  store.overlay = null
  // 切作品回对话主栏：工作台视图不跨作品保留（每个作品的镜头方案不同）
  store.wbView = null
  // 中止进行中的流式回复：流属于旧会话，继续写只会产生孤儿数据。
  if (_streamAbort) _streamAbort.abort()
  store.pid = pid
  store.convId = null
  store.expanded[pid] = true
  store.messages = [] // 先清空旧内容，避免等待期间显示上一个项目的消息
  await loadConversations(pid, token)
  if (!_isCurrent(token)) return
  const convs = store.convMap[pid] || []
  if (convs.length) await selectConversation(pid, convs[0].id, token)
  else {
    setHint('已选择作品，可以直接提改编需求')
    await loadViewer(token)
  }
}

/** 退出工作区回首页。中止进行中的流：流属于工作区上下文，回首页不再消费。 */
export function exitWorkspace() {
  if (_streamAbort) _streamAbort.abort()
  store.mode = 'home'
}

/** 选中对话：加载历史消息并刷新右侧面板。token 沿用发起导航时的值。 */
export async function selectConversation(pid, convId, token = ++_navSeq) {
  // 已经在这个对话里：不打断进行中的生成、不清屏。
  // 此前再点一次当前对话会 abort 流 + 清空消息，而生成中的内容尚未落库，
  // 拉回历史为空，看起来像「整个对话消失」。
  if (store.pid === pid && store.convId === convId && (store.streaming || store.messages.length)) {
    setHint('已在该对话中')
    return
  }
  _navSeq = token
  if (_streamAbort) _streamAbort.abort()
  store.pid = pid
  store.convId = convId
  setHint('对话已切换，各自独立上下文')
  store.messages = [] // 先清空旧对话内容，避免等待期间/失败时残留造成「串话」
  await loadHistory(token)
  await refreshChatQueue()
  if (!_isCurrent(token)) return
  await loadViewer(token)
}

// ---------------------------------------------------------------------
// 工作区文件树
// ---------------------------------------------------------------------

/** 加载当前作品在工作目录里的真实目录结构（磁盘上有哪些文件）。 */
export async function loadProjectFiles() {
  if (!store.pid) { store.projectFiles = null; return }
  try {
    store.projectFiles = await api(`/projects/${store.pid}/files`)
  } catch {
    store.projectFiles = null
  }
}

// ---------------------------------------------------------------------
// 对话历史
// ---------------------------------------------------------------------
/** 拉取对话的历史消息；token 过期（用户已切走）时不写入，避免旧响应覆盖新会话。 */
export async function loadHistory(token = _navSeq) {
  // 首页首轮在全局线程，建作品后才有会话 ID。历史和队列必须指向同一线程。
  const path = queuePath()
  let messages
  try { messages = await api(`/chat/history${path}`) } catch { return false }
  if (!_isCurrent(token) || path !== queuePath()) return false
  store.messages = messages.map((m) => ({
    role: m.role, content: m.content, created_at: m.created_at,
    events: m.events || [], payloads: m.payloads || [], images: m.images || [], streaming: false,
  }))
  pruneDetachedTypewriters()
  return true
}

let _queueTimer = null
let _queueWatching = false
let _fastTimer = null
let _watchedTurn = null
let _eventOffset = 0
let _lastQueueThread = ''
let _lastQueueRevision = -1
let _queuePolling = false
let _refreshPending = false
let _queueOwnedStreaming = false
// 紧跟服务端 token 事件的高频轮询间隔（空闲状态仍 700ms 一次）
const ACTIVE_POLL_MS = 60

function queuePath() {
  const q = new URLSearchParams()
  if (store.convId) q.set('conversation_id', store.convId)
  else if (store.pid) q.set('project_id', store.pid)
  return `?${q}`
}

// 切换会话后，新状态返回之前不能用旧会话的停止、引导和撤回按钮。
watch(queuePath, () => {
  store.chatQueue = { active: null, waiting: [], capacity: 5 }
  _lastQueueThread = ''
}, { flush: 'sync' })

function queueChanged() {
  if (_queuePolling) _refreshPending = true
  else return refreshChatQueue()
}

export function watchChatQueue() {
  if (_queueTimer) return
  _queueWatching = true
  refreshChatQueue()
  _queueTimer = setInterval(refreshChatQueue, 700)
}

/** 当前有轮次在流式输出时追加高频轮询，尽快把 token 增量搬进消息里（打字机观感）。 */
function scheduleFastEvents() {
  if (!_queueWatching || _fastTimer) return
  _fastTimer = setTimeout(() => {
    _fastTimer = null
    if (_queueWatching && store.chatQueue?.active) void refreshChatQueue()
  }, ACTIVE_POLL_MS)
}

export async function refreshChatQueue() {
  if (_queuePolling) return
  _queuePolling = true
  const thread = queuePath()
  const token = _navSeq
  const current = () => _isCurrent(token) && thread === queuePath()
  try {
    const data = await api(`/chat/turns${thread}`)
    if (!current()) return
    store.chatQueue = data
    const active = data.active
    const activeId = active?.id ?? null
    // 等待列表变化也会增加 revision。当前轮没换时，保留已收到的文字、步骤和事件位置。
    const needHistory = _lastQueueThread !== thread || _watchedTurn !== activeId ||
      (!active && _lastQueueRevision !== data.revision) ||
      (active && !store.messages.some(m => m.queueTurnId === activeId))
    if (needHistory) {
      // 两次轮询之间可能已结束：先补收尾部事件（token/done），再决定读历史。
      if (_lastQueueThread === thread && _watchedTurn && _watchedTurn !== activeId) {
        const tail = await api(`/chat/turns/${encodeURIComponent(_watchedTurn)}${thread}&after=${_eventOffset}`).catch(() => null)
        if (!current()) return
        if (tail) {
          _eventOffset = tail.next
          const oldReply = store.messages.find(m => m.queueTurnId === _watchedTurn)
          if (oldReply) {
            for (const ev of tail.events || []) handleStreamEvent(ev, oldReply)
            // 服务端已结束但没收到 done（异常路径）：按已到达正文收尾，别让逐字卡住。
            if (_typingReplies.has(oldReply) && !oldReply._typeDone) oldReply._typeDone = {}
          } else {
            const done = (tail.events || []).find(ev => ev.event === 'done')
            if (done?.data.project_id && done.data.project_id !== store.pid) {
              await afterAgentDone(done.data)
              if (!current()) return
            }
          }
        }
      }
      // 上一轮正在前端逐字展示：先不用整段历史把它盖掉，逐字收完会自己触发刷新。
      if (!active && hasVisibleTypewriter()) return
      // 历史读取失败时保留屏幕上的内容和旧版本号，下一次轮询重试。
      if (!await loadHistory(token) || !current()) return
      _lastQueueThread = thread
      _lastQueueRevision = data.revision
      _watchedTurn = activeId
      _eventOffset = 0
      if (active) {
        // 后台已开始准备上下文时，用户消息可能还没写入历史。
        const last = store.messages.at(-1)
        if (active.message && (last?.role !== 'user' || last.content !== active.message)) {
          store.messages.push({ role: 'user', content: active.message, events: [], payloads: [] })
        }
        store.messages.push({ role: 'assistant', content: '', events: [], payloads: [], streaming: true, queueTurnId: active.id })
        store.statusPhase = '正在思考'
        store.streamingStage = ''
      }
    }
    if (active) {
      const result = await api(`/chat/turns/${encodeURIComponent(active.id)}${thread}&after=${_eventOffset}`)
      if (!current()) return
      _eventOffset = result.next
      const reply = store.messages.find(m => m.queueTurnId === active.id)
      if (reply) for (const ev of result.events) handleStreamEvent(ev, reply)
    }
    if (active) {
      _queueOwnedStreaming = true
      store.streaming = true
      store.statusActive = true
      if (active.stopping) store.statusPhase = '正在停止当前回复'
      else if (!store.statusPhase) store.statusPhase = '正在思考'
      scheduleFastEvents()
    } else if (_queueOwnedStreaming) {
      _queueOwnedStreaming = false
      store.streaming = false
      store.statusActive = false
      store.statusPhase = ''
      store.streamingStage = ''
    }
  } catch { /* 断线期间保留已知状态；重连后从服务端恢复 */ }
  finally {
    _queuePolling = false
    if (_refreshPending) {
      _refreshPending = false
      void refreshChatQueue()
    }
  }
}

export async function guideQueuedMessage(id) {
  const active = store.chatQueue.active
  if (!active || active.stopping) return
  try {
    await api(`/chat/turns/${encodeURIComponent(id)}/guide${queuePath()}&active_id=${encodeURIComponent(active.id)}`, 'POST')
  } catch (e) {
    notify(`引导失败：${e.message}`, 'error')
  } finally {
    await queueChanged()
  }
}

export async function withdrawQueuedMessage(id) {
  try {
    await api(`/chat/turns/${encodeURIComponent(id)}${queuePath()}`, 'DELETE')
  } catch (e) {
    notify(`撤回失败：${e.message}`, 'error')
  } finally {
    await queueChanged()
  }
}

export async function stopActiveChatTurn() {
  const id = store.chatQueue?.active?.id
  if (!id) return
  try {
    await api(`/chat/turns/${encodeURIComponent(id)}/stop${queuePath()}`, 'POST')
    notify('停止请求已发出，当前操作结束后停止', 'ok')
  } catch (e) { notify(`停止失败：${e.message}`, 'error') }
  finally { await queueChanged() }
}

// ---------------------------------------------------------------------
// 右侧查看面板
// ---------------------------------------------------------------------
/** 加载最新版本全文 + 结构化剧本；token 过期时不写入。 */
export async function loadViewer(token = _navSeq) {
  if (!store.pid) { store.viewerScript = null; store.viewerCoverage = {}; store.viewerVersionId = null; return }
  try {
    const versions = await api(`/projects/${store.pid}/versions`)
    if (!_isCurrent(token)) return
    store.versions = versions
    if (versions.length) {
      try {
        const full = await api(`/versions/${versions[0].id}`)
        if (!_isCurrent(token)) return
        store.viewerScript = full.script || null
        store.viewerCoverage = full.event_coverage || {}
        store.viewerVersionId = versions[0].id
      } catch { store.viewerScript = null; store.viewerCoverage = {}; store.viewerVersionId = null }
    } else {
      store.viewerScript = null
      store.viewerCoverage = {}
      store.viewerVersionId = null
    }
  } catch (e) {
    if (!_isCurrent(token)) return
    store.viewerScript = null
    store.viewerCoverage = {}
    store.viewerVersionId = null
    notify('剧本内容加载失败：' + e.message)
  }
}

/** 切到某个历史版本查看（只读预览，不改变作品当前生效版本）。 */
export async function selectScriptVersion(versionId) {
  if (!store.pid || !versionId) return false
  if (store.viewerVersionId === versionId) return true
  const pid = store.pid
  const seq = _navSeq
  try {
    const full = await api(`/versions/${versionId}`)
    if (store.pid !== pid || _navSeq !== seq) return false
    store.viewerScript = full.script || null
    store.viewerCoverage = full.event_coverage || {}
    store.viewerVersionId = versionId
    return true
  } catch (e) {
    notify('版本内容加载失败：' + e.message)
    return false
  }
}

/** 拉当前作品的故事规划（理解卡 + 分集提案，D-71）。工作台剧本页与提案卡都读它。 */
export async function loadStoryPlan(token = _navSeq) {
  if (!store.pid) { store.storyPlan = null; return }
  try {
    const p = await api(`/projects/${store.pid}`)
    if (!_isCurrent(token)) return
    store.storyPlan = p.story_plan && Object.keys(p.story_plan).length ? p.story_plan : null
  } catch {
    if (!_isCurrent(token)) return
    store.storyPlan = null
  }
}

/** 切换工作台主栏视图（D-73）：null=回对话，其余进对应工作台。 */
export function setWbView(view) {
  store.wbView = store.wbView === view ? null : view
}

// ---------------------------------------------------------------------
// 导出剧本（.txt / .md / .docx）+ 工作目录
// ---------------------------------------------------------------------
const EXPORT_EXT = { txt: 'txt', md: 'md', docx: 'docx' }

/** 加载可用模型列表（输入区「模型」胶囊的下拉用）。 */
export async function loadProviders() {
  try {
    const list = await api('/providers?kind=llm')
    store.providers = list || []
  } catch {
    store.providers = []
  }
  return store.providers
}

/** 加载「对话模型」的偏好（当前用哪个供应商 / 哪个模型）。 */
export async function loadChatPref() {
  try {
    const prefs = await api('/models/preferences')
    // 必须取 is_default 那一行：同一个 task_type 下可能有多行历史偏好
    // （切过一次厂商就多一行），取「第一条」会永远显示第一次选的厂商，
    // 点了「设为默认」界面纹丝不动——看着像切换不了（2026-11-22 实测）。
    const chatPrefs = (prefs || []).filter((x) => x.task_type === 'chat' && x.provider_id)
    store.chatPref = chatPrefs.find((x) => x.is_default) || chatPrefs[0] || null
  } catch {
    store.chatPref = null
  }
  return store.chatPref
}

/** 拉一份「资产引用索引」：编号 → { name, image, kind }。
    提示词里的 @林然(char_005) 要渲染成小图，靠它把编号对上定妆照。 */
export async function loadAssetRefs(pid = store.pid) {
  if (!pid) { store.assetRefs = {}; return }
  const map = {}
  try {
    const lib = await api(`/projects/${pid}/library`)
    for (const c of lib.characters || []) {
      if (c.char_id) map[c.char_id] = { name: c.name, image: c.image || '', kind: 'character' }
    }
    for (const l of lib.locations || []) {
      if (l.loc_id) map[l.loc_id] = { name: l.name, image: l.image || '', kind: 'location' }
    }
  } catch { /* 没有剧本时索引为空，不影响显示 */ }
  store.assetRefs = map
}

/** 加载项目资产（侧边栏「资产」视图 / 资产库页共用）。 */
export async function loadAssets(projectId) {
  const pid = projectId || store.pid
  if (!pid) { store.assets = []; return [] }
  try {
    const list = await api(`/projects/${pid}/assets`)
    store.assets = list || []
  } catch {
    store.assets = []
  }
  return store.assets
}

/** 加载技能清单（侧边栏「技能」段渲染用）。 */
export async function loadSkills() {
  try {
    const data = await api('/skills')
    store.skills = data.skills || []
  } catch {
    store.skills = []
  }
}

/** 引用技能 = 在这条消息里挂一个技能（D-XX）。

    以前是「把技能的适用场景塞进输入框」，用户还得删改那段散文才能发；
    现在是**引用**：输入框上方出现一个带图标高亮的 chip（✦ 切换作品），
    发送时正文前置「【技能：project-switch】」标记——
    模型看得懂这是技能调用（去 load_skill），界面上渲染成同一个 chip。 */
export function useSkill(skill) {
  if (!skill) return
  store.pendingSkill = { name: skill.name, title: skill.title || skill.name }
}

/** 取消技能引用（输入框 chip 上的 ✕）。 */
export function clearSkillRef() {
  store.pendingSkill = null
}

/** 给版本打里程碑标记（draft/candidate/final / null 清除）。用于定稿管理。 */
export async function setVersionMilestone(versionId, milestone) {
  return api(`/versions/${versionId}/milestone`, 'POST', { milestone })
}

/** 把剧本编辑器的字段级改动应用到版本上，生成一个新的「手动编辑」版本。 */
export async function applyEdits(versionId, ops) {
  return api(`/versions/${versionId}/apply`, 'POST', { ops })
}

/** 触发浏览器下载某版本文本；成功后刷新工作目录（文件也会落盘到 03_导出）。 */
export async function exportVersion(versionId, fmt) {
  fmt = EXPORT_EXT[fmt] || 'txt'
  const res = await fetch(`/api/versions/${versionId}/export?fmt=${fmt}`)
  if (!res.ok) {
    const j = await res.json().catch(() => ({}))
    throw new Error(j.detail || res.statusText)
  }
  const disp = res.headers.get('Content-Disposition') || ''
  let filename = `剧本.${fmt}`
  // 优先取 RFC 5987 的 filename*（保留中文名），退回 ASCII filename。
  const star = disp.match(/filename\*=UTF-8''([^;]+)/i)
  if (star) {
    try { filename = decodeURIComponent(star[1]) } catch { filename = star[1] }
  } else {
    const m = disp.match(/filename="?([^";]+)"?/)
    if (m) filename = m[1]
  }
  const blob = await res.blob()
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = filename
  document.body.appendChild(a)
  a.click()
  a.remove()
  URL.revokeObjectURL(url)
  await loadWorkspace() // 导出后工作目录里多了 03_导出 文件
}

/** 导出提示词包（POSITIONING P0）：md 人读 / json 给工具 / jianying 剪映草稿。 */
export async function exportPromptPack(fmt = 'md') {
  if (!store.videoVersionId) { notify('还没有镜头方案', 'info'); return }
  try {
    const res = await fetch(
      `/api/video-versions/${store.videoVersionId}/export-prompt-pack?fmt=${fmt}`)
    if (!res.ok) {
      const j = await res.json().catch(() => ({}))
      throw new Error(j.detail || res.statusText)
    }
    const disp = res.headers.get('Content-Disposition') || ''
    let filename = `提示词包.${fmt === 'jianying' ? 'json' : fmt}`
    const star = disp.match(/filename\*=UTF-8''([^;]+)/i)
    if (star) {
      try { filename = decodeURIComponent(star[1]) } catch { filename = star[1] }
    } else {
      const m = disp.match(/filename="?([^";]+)"?/)
      if (m) filename = m[1]
    }
    const blob = await res.blob()
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = filename
    document.body.appendChild(a)
    a.click()
    a.remove()
    URL.revokeObjectURL(url)
    notify('提示词包已导出', 'ok')
  } catch (e) {
    notify(`导出失败：${e.message}`, 'error')
  }
}

/* ---- 演员库（跨项目复用的角色身份，D-64）---- */
export const castProfiles = ref([])

export async function loadCastProfiles() {
  try { castProfiles.value = await api('/cast-profiles') } catch { castProfiles.value = [] }
}

export async function saveCastProfile(payload) {
  try {
    await api('/cast-profiles', 'POST', payload)
    await loadCastProfiles()
    notify('已存进演员库', 'ok')
    return true
  } catch (e) {
    notify(`保存失败：${e.message}`, 'error')
    return false
  }
}

export async function deleteCastProfile(id) {
  try {
    await api(`/cast-profiles/${id}`, 'DELETE')
    await loadCastProfiles()
    notify('已从演员库删除', 'ok')
  } catch (e) {
    notify(`删除失败：${e.message}`, 'error')
  }
}

/** 把演员库里的一条应用到本作的某个角色（外貌锚 / 音色 / 定妆照一起落）。 */
export async function applyCastProfile(projectId, profileId, entity) {
  try {
    await api(`/projects/${projectId}/library/apply-profile`, 'POST', {
      profile_id: profileId, entity,
    })
    await loadAssetIndex()
    notify(`已把演员库里的「${entity}」套用到这个角色`, 'ok')
    return true
  } catch (e) {
    notify(`套用失败：${e.message}`, 'error')
    return false
  }
}

/** 拉取当前工作目录配置。 */
export async function loadWorkspace() {
  try { store.workspace = await api('/workspace') } catch { store.workspace = null }
}

/** 设置工作目录根路径与落盘模式；成功后刷新配置与右侧面板。persist=false 表示仅应用内、不落盘。 */
export async function setWorkspace(root, persist = true) {
  const r = await api('/workspace', 'POST', { root: root || '', persist })
  store.workspace = r
  await loadViewer()
}

/** 弹出系统原生文件夹选择对话框（Windows）；选择即设为工作目录。返回选中的路径。
 *  用户取消或弹出失败时返回 null（失败会抛出 Error，由调用方提示手动输入）。 */
export async function selectWorkspaceDirectory() {
  const r = await api('/workspace/select')
  if (r.cancelled) return null
  store.workspace = r
  await loadViewer()
  return r.path
}

/** 在本机文件管理器里打开工作目录（sub 是根内相对路径，留空开根目录）。 */
export async function openWorkspaceFolder(sub = '') {
  try {
    await api('/workspace/open', 'POST', { sub })
  } catch (e) {
    notify(`打开文件夹失败：${e.message}`)
  }
}

/** 把当前项目落盘到工作目录（原稿 + 最新版本），返回目录树文本。 */
export async function syncProjectToWorkspace() {
  if (!store.pid) throw new Error('请先选择项目')
  const r = await api(`/projects/${store.pid}/structure`, 'POST')
  await loadWorkspace()
  return r.structure || ''
}

// ---------------------------------------------------------------------
// 发送消息（SSE 流式）
// ---------------------------------------------------------------------
/** 进行中的流式请求控制器：切换项目/对话时中止，避免流写进已离开的会话。 */
let _streamAbort = null

/** 工具名 → 生成阶段（用户可读）。唯一来源：输入区的阶段状态条与
 *  消息流的工作步骤面板都从这里取文案，未登记的工具显示「正在处理」。 */
export const STAGE_LABELS = {
  generate_script: '撰写剧本初稿',
  run_adaptation: '按你的要求改编剧本',
  get_script_overview: '通读剧本结构',
  ask: '查阅剧本内容',
  breakdown_scenes: '拆解镜头方案',
  generate_style_guide: '统一全片视觉风格',
  generate_video_prompts: '撰写镜头提示词',
  generate_reference_assets: '生成定妆图与环境参考图',
  get_scene_detail: '细读场景',
  get_source_text: '查阅原著',
  search_source: '在原著中查找资料',
  get_author_style: '分析作者文风',
  list_versions: '整理版本历史',
  validate_tool: '检查剧本一致性',
  list_video_shots: '盘点镜头与出片进度',
  approve_video_prompts: '批准镜头提示词',
  submit_videos: '提交视频生成',
  get_video_jobs: '查询视频任务状态',
  rerun_video: '重新生成镜头',
  ask_user_choice: '整理分叉，请你拍板',
  check_background_tasks: '查看后台任务进度',
  finalize_film: '合成完整成片',
  check_finalize: '查询成片进度',
  map_novel: '建立章节地图',
  propose_arcs: '挑选改编段落',
  create_project: '新建作品',
  get_status: '查看项目状态',
  start_production: '启动制作流水线',
  load_skill: '读取技能细则',
  remember: '记住这条偏好',
  recall: '回忆你的偏好',
  forget: '删除这条记忆',
  edit_shot_prompt: '修改镜头提示词',
  cancel_video_job: '取消出片任务',
  list_assets: '盘点资产库',
  approve_video_prompts: '发起批准请求',
}

/** 聚焦底部输入框（开始页主按钮等调用）。 */
export function focusComposer() {
  store.focusSeq++
}

/** 发送一条用户消息（可带图片 id 列表），流式接收回复并实时更新最后一条 assistant 消息。 */
/** 拉一份「可 @ 引用的资产清单」：角色 / 场景 / 成片素材。
    输入框里打 @ 会用它做候选列表。 */
export async function loadAssetIndex(pid = store.pid) {
  if (!pid) { store.assetIndex = []; return }
  const out = []
  try {
    const lib = await api(`/projects/${pid}/library`)
    for (const c of lib.characters || []) {
      out.push({
        kind: 'character', id: c.char_id || '', name: c.name || '',
        sub: c.image ? '定妆照' : '缺定妆照',
      })
    }
    for (const l of lib.locations || []) {
      out.push({
        kind: 'location', id: l.loc_id || '', name: l.name || '',
        sub: l.image ? '场景图' : '缺场景图',
      })
    }
  } catch { /* 没有剧本时资产库是空的，不影响对话 */ }
  try {
    const assets = await api(`/projects/${pid}/assets`)
    for (const a of assets || []) {
      out.push({
        kind: 'asset', id: a.id || '', name: a.name || '未命名',
        sub: a.kind === 'video' ? '成片' : a.kind === 'audio' ? '音频' : '图片',
      })
    }
  } catch { /* 素材接口失败不影响角色/场景引用 */ }
  store.assetIndex = out
}

let _statusTimer = null

export async function sendMessage(text, imageIds = [], refs = [], guide = false, requestId = crypto.randomUUID()) {
  const skill = store.pendingSkill
  if (!text && !imageIds.length && !skill) return false
  const active = store.chatQueue.active
  if (guide && (!active || active.stopping)) return false
  const thread = queuePath()
  // 技能引用进正文：标记用英文名（模型 load_skill 的参数），界面上渲染成
  // 带图标高亮的 chip（中文名）。标记随消息落库，回放时一样能认出来。
  const body = skill
    ? `【技能：${skill.name}】${text ? ' ' + text : ''}`.trim()
    : text
  const payload = {
    request_id: requestId, guide, project_id: store.pid, conversation_id: store.convId,
    active_id: guide ? active.id : undefined,
    message: body, images: imageIds,
    refs: (refs || []).map((r) => ({ kind: r.kind || '', id: r.id || '', name: r.name || '' })),
  }
  try {
    try {
      await api('/chat/turns', 'POST', payload)
    } catch (e) {
      if (guide || !String(e.message).includes('等待消息已满') || !active || active.stopping) throw e
      if (thread !== queuePath() || !window.confirm('等待消息已满。停止当前回复，优先处理这条消息？')) return false
      await api('/chat/turns', 'POST', { ...payload, guide: true, active_id: active.id })
    }
    if (store.pendingSkill === skill) store.pendingSkill = null
    return true
  } catch (e) {
    notify(`发送失败：${e.message}`, 'error')
    return false
  } finally {
    void queueChanged()
  }
}

// ---------------------------------------------------------------------
// 零配置演示链路
// ---------------------------------------------------------------------
// 首页「导入小说做剧」会预填这句。没有对话模型时不能把它发给明知无法执行的
// Agent；直接复用项目导入 + /generate 的本地回退，才能兑现「不配模型也能体验」。
const HOME_NOVEL_LEAD = '我想把一部小说改编成短剧，这是原文：'

function novelTextFromHomeDraft(text) {
  const value = String(text || '').trim()
  if (!value.startsWith(HOME_NOVEL_LEAD)) return ''
  return value.slice(HOME_NOVEL_LEAD.length).trim()
}

function demoTitleFromNovel(raw) {
  const quoted = raw.match(/《\s*([^》\n]{1,120})\s*》/)
  if (quoted?.[1]) return quoted[1].trim()
  const first = raw.split(/\r?\n/).map((line) => line.trim()).find(Boolean) || ''
  return first.replace(/^#+\s*/, '').slice(0, 40) || '未命名短剧'
}

async function generateDemoDraft(project) {
  const result = await api(`/projects/${project.id}/generate`, 'POST', {})
  for (const warning of result.warnings || []) notify(warning, 'info')
  // /generate 已落库了版本；总览在初次挂载时可能已经读到旧的 0 计数，
  // 所以要与剧本查看器一起刷新，不能等用户切换作品才更新。
  await Promise.all([loadViewer(), loadOverview()])
  store.wbView = 'script'
  // 自动切入工作台后，仍让用户看得到当前作品和下一步；不要把对话默默收起来。
  store.agentOpen = true
  return result
}

/**
 * 无对话模型时，首页的「导入小说」草稿走本地演示初稿。
 * 返回 true 表示已经接管；false 让调用方按普通对话发送。
 */
export async function tryCreateDemoProjectFromHome(text) {
  if (store.modelInfo?.available !== false) return false
  const raw = novelTextFromHomeDraft(text)
  if (raw.length < 20) return false

  const fd = new FormData()
  fd.append('title', demoTitleFromNovel(raw))
  fd.append('adaptation_type', 'short_drama')
  fd.append('visual_style', 'realistic')
  fd.append('raw_text', raw)
  const project = await importProject(fd)
  await loadTree()
  await selectProject(project.id)
  if (project.conversation_id) await selectConversation(project.id, project.conversation_id)
  await generateDemoDraft(project)
  notify(`已创建《${project.title}》的演示初稿；配置模型后可生成正式版本。`, 'ok')
  return true
}

// ---------------------------------------------------------------------
// 打字机：服务端 token 到达很快（实测几十到几百字/秒），一次性写进气泡
// 看起来像整段蹦出。这里按约 50 字/秒的固定节奏逐字揭示，积压过多时
// 每拍多吐 1~4 个字，既保留逐字观感又不至于落后正文太久。
// ---------------------------------------------------------------------
const TYPE_TICK_MS = 20
const TYPE_BACKLOG_STEP = 120
const TYPE_MAX_CHARS_PER_TICK = 4
const _typingReplies = new Set()
let _typingTimer = null

function startTypewriter(reply) {
  if (!reply || typeof reply !== 'object') return
  _typingReplies.add(reply)
  if (_typingTimer) return
  _typingTimer = setInterval(typeTick, TYPE_TICK_MS)
  // Node 测试环境里不让定时器把进程吊住；浏览器没有 unref。
  if (typeof _typingTimer === 'object' && typeof _typingTimer.unref === 'function') {
    _typingTimer.unref()
  }
}

function stopTypewriterIfIdle() {
  if (_typingReplies.size || !_typingTimer) return
  clearInterval(_typingTimer)
  _typingTimer = null
}

function cancelTypewriter(reply) {
  _typingReplies.delete(reply)
  stopTypewriterIfIdle()
}

function pruneDetachedTypewriters() {
  for (const reply of [..._typingReplies]) {
    if (!store.messages.includes(reply)) cancelTypewriter(reply)
  }
}

function hasVisibleTypewriter() {
  for (const reply of _typingReplies) {
    if (store.messages.includes(reply)) return true
  }
  return false
}

function finalizeTypedReply(reply) {
  const done = reply._typeDone || null
  reply.content = reply._typeRaw ?? reply.content ?? ''
  if (done) {
    reply.created_at = new Date().toISOString()
    reply.payloads = done.payloads || reply.payloads || []
    if (done.turn_meta) reply.events.unshift({ type: 'meta', ...done.turn_meta })
  }
  reply.streaming = false
  delete reply._typeRaw
  delete reply._typeDone
  cancelTypewriter(reply)
  // 逐字收完后再让历史回填接手，避免整段结算把逐字过程一刀切断。
  if (store.messages.includes(reply)) void refreshChatQueue()
}

function typeTick() {
  for (const reply of [..._typingReplies]) {
    const raw = reply._typeRaw ?? reply.content ?? ''
    const shown = reply.content || ''
    if (shown.length < raw.length) {
      const backlog = raw.length - shown.length
      const take = Math.min(
        backlog,
        Math.min(TYPE_MAX_CHARS_PER_TICK, 1 + Math.floor(backlog / TYPE_BACKLOG_STEP)),
      )
      reply.content = shown + raw.slice(shown.length, shown.length + take)
    }
    if (reply._typeDone && (reply.content || '').length >= raw.length) {
      finalizeTypedReply(reply)
    } else if (!reply._typeDone && !reply.streaming) {
      cancelTypewriter(reply)
    }
  }
  stopTypewriterIfIdle()
}

function feedTypewriter(reply, delta) {
  if (typeof delta !== 'string' || !delta) return
  if (reply._typeRaw == null) reply._typeRaw = reply.content || ''
  reply._typeRaw += delta
  startTypewriter(reply)
}

/** 处理单帧 SSE 事件，更新回复消息对象。 */
function handleStreamEvent(ev, reply) {
  if (ev.event === 'tool_call' || ev.event === 'tool_result') {
    // 必须带上 type：SSE 的类型在 ev.event 上，而事件体本身没有 type。
    // 少了它，步骤面板按 type 分派时就匹配不到任何分支（历史回放的消息
    // 因为服务端存了 type 所以正常，只有正在流式的那条会显示「已完成 0 步」）。
    reply.events.push({ type: ev.event, ...ev.data })
    // 阶段状态：工具开始即更新文案，供输入区状态条实时展示。
    if (ev.event === 'tool_call') {
      store.streamingStage = STAGE_LABELS[ev.data.name] || '正在处理'
      store.statusPhase = `正在${store.streamingStage}`
    }
  } else if (ev.event === 'token') {
    feedTypewriter(reply, ev.data.delta)
    if (!store.statusPhase || store.statusPhase === '正在思考') store.statusPhase = '正在写回复'
  } else if (ev.event === 'thinking') {
    // 推理模型的思考增量：实时展示，流结束后折叠；不进正文。
    reply.thinking = (reply.thinking || '') + ev.data.delta
    if (!store.statusPhase) store.statusPhase = '正在思考'
  } else if (ev.event === 'done') {
    // 最终正文以 done 为准（可能含服务端追加的更正说明）；先交给打字机收尾，
    // 等最后一个字揭示完再提交 payloads / 消息头 / streaming 状态。
    if (reply._typeRaw == null) reply._typeRaw = reply.content || ''
    if (typeof ev.data.reply === 'string' && ev.data.reply) reply._typeRaw = ev.data.reply
    reply._typeDone = ev.data
    startTypewriter(reply)
    afterAgentDone(ev.data)
  } else if (ev.event === 'error') {
    cancelTypewriter(reply)
    reply.content = `出错：${ev.data.message}`
    reply.streaming = false
  }
}

/** done 事件后的收尾：首轮对话时挂上项目/对话，并刷新右侧面板与后台任务。 */
async function afterAgentDone(data) {
  if (data.project_id && !store.pid) {
    store.pid = data.project_id
    store.convId = data.thread_id || store.convId
    store.expanded[store.pid] = true
    await loadConversations(store.pid)
    await loadTree()
  } else if (data.project_id && data.project_id !== store.pid) {
    // 对话里换了作品（切换作品技能）：后端已把会话改挂过去，这里跟着切。
    // 轻量切换：不重载会话、不清消息——这段对话要留在屏幕上，
    // 换的只是它归属哪部作品。
    await switchToProject(data.project_id)
  }
  if (store.pid) await loadViewer()
}

/** 换作品（对话里触发）：换归属 + 刷作品树与右栏，不动当前消息流。 */
export async function switchToProject(pid) {
  if (!pid || pid === store.pid) return
  const title = (store.projects || []).find((p) => p.id === pid)?.title || ''
  store.pid = pid
  store.expanded[pid] = true
  await loadTree()
  await loadViewer()
  notify(`已切到《${title || '新作品'}》`, 'ok')
}

// ---------------------------------------------------------------------
// 审阅动作（接受 / 拒绝 / 重新生成 / 编辑 patch）
// ---------------------------------------------------------------------
/** 勾选/取消某个 patch 操作。 */
export function toggleCheck(runId, i) {
  const set = store.checked.get(runId) || new Set()
  set.has(i) ? set.delete(i) : set.add(i)
  store.checked.set(runId, set)
}

/** 打开/关闭审阅详情抽屉（payload 为 patch_review 消息载荷）。 */
export function openPatchDrawer(payload) {
  store.drawer.payload = payload
  store.drawer.open = true
}
export function closePatchDrawer() {
  store.drawer.open = false
}

/** 向后端恢复审阅流程（resume）；完成后关闭抽屉并刷新右侧面板。 */
export async function resumeReview(runId, action, opts = {}) {
  if (store.streaming) return
  // 在对话里补一条用户操作记录 + 打字中气泡
  const summary = action === 'accept'
    ? (opts.patch_indexes?.length ? `接受改编提议（勾选 ${opts.patch_indexes.length} 项）` : '接受全部改编提议')
    : action === 'reject' ? '拒绝这次改编提议'
    : action === 'regenerate' ? `重新生成（反馈：${opts.feedback || '换个思路'}）`
    : '编辑 patch 后接受'
  store.messages.push({ role: 'user', content: summary, events: [], payloads: [], streaming: false })
  const reply = reactive({ role: 'assistant', content: '', events: [], payloads: [], streaming: true })
  store.messages.push(reply)

  store.streaming = true
  const meta = { intent: 'resume', run_id: runId, action, patch_indexes: opts.patch_indexes ?? null, feedback: opts.feedback ?? null, patch: opts.patch ?? null }
  try {
    const r = await api('/chat', 'POST', { project_id: store.pid, conversation_id: store.convId, message: '', meta })
    reply.content = r.reply
    reply.events = r.events || []
    reply.payloads = r.payloads || []
    await loadViewer()
  } catch (e) {
    reply.content = '操作失败：' + e.message
  } finally {
    reply.streaming = false
    store.streaming = false
    store.drawer.open = false
  }
}

// ---------------------------------------------------------------------
// 批准硬闸门（D-43）：确认卡片 → /chat 确定性路径（不经过 LLM）
// ---------------------------------------------------------------------
/** 用户点批准卡片的「确认批准 / 先不批准」：走 meta 确定性路径，
 *  卡片本身就地更新状态（后端把请求置 confirmed/cancelled，历史回放按此渲染）。 */
export async function resolveApproval(approvalId, action) {
  if (store.streaming || !approvalId) return
  const meta = { intent: 'approve_prompts', approval_id: approvalId, action }
  const reply = reactive({ role: 'assistant', content: '', events: [], payloads: [], streaming: true })
  store.messages.push(reply)
  store.streaming = true
  try {
    const r = await api('/chat', 'POST', { project_id: store.pid, conversation_id: store.convId, message: '', meta })
    reply.content = r.reply
    reply.events = r.events || []
    reply.payloads = r.payloads || []
    // 卡片就地终结：把对应 pending 卡片的状态改掉（历史里旧卡不再显示按钮）。
    // confirm 成功与否以后端正文为准（「已批准 N 个镜头」才是成功），成功失败都终结卡片。
    const confirmed = action === 'confirm' && (r.reply || '').includes('已批准')
    for (const m of store.messages) {
      for (const p of m.payloads || []) {
        if (p.type === 'prompt_approval' && p.approval_id === approvalId) {
          p.status = confirmed ? 'confirmed' : (action === 'cancel' ? 'cancelled' : 'expired')
        }
      }
    }
    await loadViewer()  // 批准会产生新镜头版本：刷新右栏镜头清单（与 resumeReview 同款）
  } catch (e) {
    reply.content = '操作失败：' + e.message
  } finally {
    reply.streaming = false
    store.streaming = false
  }
}

// ---------------------------------------------------------------------
/** 分叉确认卡（D-76）：用户点选 + 确认 → /chat 确定性路径落账（不进 LLM）。
 *  选择写进项目记忆；后端确认成功后会把「按选择继续」的下一轮自动排进队列，
 *  这里随即刷新队列接上流式回复；卡片只在服务端确认成功后就地终结（status 回填）。 */
export async function resolveOptions(choiceId, choices, note = '') {
  if (store.streaming || !choiceId) return null
  const reply = reactive({ role: 'assistant', content: '', events: [], payloads: [], streaming: true })
  store.messages.push({ role: 'user', content: '在确认卡上拍板', events: [], payloads: [], streaming: false })
  store.messages.push(reply)
  store.streaming = true
  let result = null
  try {
    const r = await api('/chat', 'POST', {
      project_id: store.pid, conversation_id: store.convId, message: '',
      meta: { intent: 'confirm_options', choice_id: choiceId, choices, note },
    })
    reply.content = r.reply
    reply.events = r.events || []
    reply.payloads = r.payloads || []
    result = r
    await loadViewer()
    return r
  } catch (e) {
    reply.content = '操作失败：' + e.message
    result = null
    return null
  } finally {
    reply.streaming = false
    store.streaming = false
    if (result?.choice_confirmed) void queueChanged()
  }
}

// ---------------------------------------------------------------------
// 新建作品（导入项目）
// ---------------------------------------------------------------------
/** 提交新建作品表单；成功后选中新作品（及其首个对话）。 */
export async function submitNewProject({ title, adapt, visual, file, raw }) {
  const fd = new FormData()
  fd.append('title', title)
  fd.append('adaptation_type', adapt)
  // 画风与改编类型正交：short_drama 可以是实拍，也可以是二次元（漫剧）。
  fd.append('visual_style', visual || 'realistic')
  if (file) fd.append('file', file)
  else fd.append('raw_text', raw)
  const r = await importProject(fd)
  store.showNewProject = false
  await loadTree()
  await selectProject(r.id)
  if (r.conversation_id) await selectConversation(r.id, r.conversation_id)
  for (const w of r.warnings || []) notify(w)
  // 作品已导入但没有模型时，不能再让用户去对话里说「生成初稿」：那条路必然失败。
  // 复用同一份 /generate 回退，让手动导入与首页入口的体验一致。
  if (store.modelInfo?.available === false) await generateDemoDraft(r)
}

// =====================================================================
// v3.0 视频制作相关函数
// =====================================================================

/** 加载项目的镜头列表（从最新 video version 读取）。 */
export async function loadShots() {
  if (!store.pid) {
    store.shots = []
    store.videoVersions = []
    store.videoVersionId = null
    return
  }
  try {
    const versions = await api(`/projects/${store.pid}/video-versions`)
    store.videoVersions = versions
    if (versions.length > 0) {
      const latest = await api(`/video-versions/${versions[0].id}`)
      store.videoVersionId = latest.id
      store.shots = latest.shots || []
    } else {
      store.shots = []
      store.videoVersionId = null
    }
  } catch {
    store.shots = []
    store.videoVersionId = null
  }
}

/** 加载当前镜头的 Prompt 审阅历史与版本差异。 */
export async function loadPromptHistory(shotId) {
  if (!store.pid || !store.videoVersionId || !shotId) {
    store.promptHistory = []
    return
  }
  store.promptHistoryLoading = true
  try {
    const data = await api(
      `/projects/${store.pid}/video-versions/${store.videoVersionId}/shots/${encodeURIComponent(shotId)}/prompt-history`,
    )
    store.promptHistory = data.history || []
  } catch {
    store.promptHistory = []
  } finally {
    store.promptHistoryLoading = false
  }
}

/** 拉取当前生效的对话模型信息（顶栏徽标 + 设置弹窗展示）。 */
export async function loadModelStatus() {
  try {
    const d = await api('/status')
    store.modelInfo = d.model || null
  } catch { store.modelInfo = null }
}

/** 加载项目的视频生成任务列表。 */
export async function loadVideoJobs() {
  if (!store.pid) { store.videoJobs = []; return }
  try {
    store.videoJobs = await api(`/projects/${store.pid}/video/jobs`)
  } catch { store.videoJobs = [] }
}

/** 加载作品的「消耗/产出」概览（C7）。失败留空：小卡整块不显示，不骗数字。 */
export async function loadOverview() {
  if (!store.pid) { store.overview = null; return }
  try {
    store.overview = await api(`/projects/${store.pid}/overview`)
  } catch { store.overview = null }
}

/** 用户手动点「生成样片/生成成片/重出」时：当前提示词若还没批准，先按当前原文
 *  自动批准再提交。硬闸门（批准 + 确认卡）只约束 Agent 环节；用户自己在界面里
 *  两个确认步骤已经表达了「就按这条出」，不该再逼用户先去点一次「批准」。
 *  返回提交用的 (prompt, version_id)。 */
async function approveForManualSubmit(target) {
  const prompt = submitPromptOf(target)
  if (!prompt) return null
  if (target.prompt_status === 'approved' || !store.videoVersionId) {
    return { prompt, versionId: store.videoVersionId }
  }
  try {
    const r = await api(
      `/projects/${store.pid}/video-versions/${store.videoVersionId}/shots/${encodeURIComponent(target.id)}/prompt`,
      'PUT',
      {
        prompt,
        decision: 'approve',
        note: '用户手动提交出片，按当前提示词自动批准',
        reference_asset_ids: [...(target.reference_asset_ids || [])],
      },
    )
    await loadShots()
    return { prompt, versionId: r.version_id || store.videoVersionId }
  } catch (e) {
    notify(`自动批准当前提示词失败：${e.message}`, 'error')
    return null
  }
}

/** 提交视频生成任务（用户手动操作；未批准时自动按当前提示词批准后提交）。 */
export async function submitVideoJob(shot) {
  if (!store.pid || !shot) return
  // 镜头组的机位不能单独出片——组是一条视频里的几个切镜，逐机位提交会把
  // 一段戏生成 N 遍（N 倍计费）。统一投组头。
  const target = groupHeadOf(shot) || shot
  const approved = await approveForManualSubmit(target)
  if (!approved) return
  const { prompt, versionId } = approved
  // 视频生成固定走 MiniMax；模型名取设置里配置的，缺省 H3
  let provider = 'minimax'
  let model = 'MiniMax-H3'
  try {
    const providers = await api('/providers?kind=video')
    const minimax = providers.find(p => p.name === 'minimax' && p.configured && p.enabled)
      || providers.find(p => p.configured && p.enabled)
    if (minimax) {
      provider = minimax.name
      model = minimax.config?.model || model
    }
  } catch {}

  try {
    const job = await api(`/projects/${store.pid}/video/generate`, 'POST', {
      shot_id: target.id,
      provider,
      model,
      prompt,
      version_id: versionId,
      params: { aspect_ratio: store.videoAspect || null },
    })
    notify(`视频任务已提交：${target.subject || target.id}`, 'ok')
    await loadVideoJobs()
    return job
  } catch (e) {
    notify(`提交失败：${e.message}`, 'error')
  }
}

/** 单镜重出片（工作台「重新生成」按钮，B1 后端）。
 *  组内任何机位都能发起，服务端归到组头投整段；返回 note 说明实际重出的是哪条。
 *  用户手动点击同样视为批准当前提示词（Agent 侧仍需确认卡）。 */
export async function rerollShot(shotOrId) {
  if (!store.pid || !shotOrId) return null
  const shotId = typeof shotOrId === 'string' ? shotOrId : shotOrId.id
  const shot = typeof shotOrId === 'string'
    ? (store.shots || []).find(s => s.id === shotId)
    : shotOrId
  let versionId = store.videoVersionId
  if (shot && shot.prompt_status !== 'approved') {
    const target = groupHeadOf(shot) || shot
    const approved = await approveForManualSubmit(target)
    if (!approved) return null
    versionId = approved.versionId
  }
  try {
    const qs = versionId ? `?version_id=${encodeURIComponent(versionId)}` : ''
    const r = await api(
      `/projects/${store.pid}/video/shots/${encodeURIComponent(shotId)}/reroll${qs}`,
      'POST',
    )
    notify(r.reused ? r.note || '已有在途任务，复用' : r.note || '已提交重出片', 'ok')
    await loadVideoJobs()
    return r
  } catch (e) {
    notify(`重出片失败：${e.message}`, 'error')
    return null
  }
}

/** 改镜头结构化参数（时长/景别/运镜/开口时刻），走提示词写接口的参数面（B1）。
 *  后端会建新版本；组内改时长会连带整组打回待审（note 里有说明）。 */
export async function saveShotParams(shot, params) {
  if (!store.pid || !shot || !store.videoVersionId) return null
  try {
    const r = await api(
      `/projects/${store.pid}/video-versions/${store.videoVersionId}/shots/${encodeURIComponent(shot.id)}/prompt`,
      'PUT',
      {
        prompt: shot.prompt || shownPrompt(shot),
        decision: 'save',
        note: '',
        ...params,
      },
    )
    if (r.group_refold_note) notify(r.group_refold_note, 'info')
    else notify('镜头参数已保存', 'ok')
    await loadShots()
    return r
  } catch (e) {
    notify(`参数保存失败：${e.message}`, 'error')
    return null
  }
}

/** 确认并启动生产流水线（预算闸门的确认动作）。 */
export async function confirmProduction(approvalId) {
  if (!approvalId) return null
  try {
    const r = await api(`/production/approvals/${approvalId}/confirm`, 'POST')
    notify('生产流水线已启动，完成后提示词进入待审状态', 'ok')
    return r
  } catch (e) {
    notify(`启动失败：${e.message}`, 'error')
    return null
  }
}

/** 设置视频版本里程碑（终稿标记）。剧本版本有「定为终稿」，视频版本此前没有。 */
export async function setVideoVersionMilestone(versionId, milestone = 'final') {
  if (!versionId) return
  try {
    await api(
      `/video-versions/${versionId}/milestone?milestone=${encodeURIComponent(milestone)}`,
      'POST',
    )
    await loadShots()
    notify(milestone === 'final' ? '已标记为终稿' : '已更新标记', 'ok')
  } catch (e) {
    notify(`标记失败：${e.message}`, 'error')
  }
}

/** 取消在途的视频生成任务。
 *  远端不一定真能取消（MiniMax V2 没有取消端点）——服务端会把这件事
 *  写进 note，这里照原话转给用户，别让「已取消」被理解成「不花钱了」。 */
export async function cancelVideoJob(jobId) {
  try {
    const r = await api(`/video/jobs/${jobId}/cancel`, 'POST')
    await loadVideoJobs()
    notify(r.note || '已取消', r.remote_cancelled ? 'ok' : 'info')
    return r
  } catch (e) {
    notify(`取消失败：${e.message}`, 'error')
    return null
  }
}

/** 重试失败 / 已取消的视频生成任务。 */
export async function retryVideoJob(jobId) {
  try {
    await api(`/video/jobs/${jobId}/retry`, 'POST')
    await loadVideoJobs()
    notify('已重新提交', 'ok')
  } catch (e) {
    notify(`重试失败：${e.message}`, 'error')
  }
}

/** 设置生成模式（持久化到本地，下次进入记住选择）。 */
export function setVideoMode(mode) {
  store.videoMode = mode
  localStorage.setItem('sw_video_mode', mode)
}

/** 设置分辨率覆盖（空串 = 跟随全局默认 768P）。 */
export function setVideoResolution(res) {
  store.videoResolution = res
  localStorage.setItem('sw_video_resolution', res)
}

/** 设置视频画幅（9:16 竖屏 / 16:9 横屏 / 1:1 等）。 */
export function setVideoAspect(ratio) {
  store.videoAspect = ratio
  localStorage.setItem('sw_video_aspect', ratio)
}

/** 设置成片声音模式（native 音画同生 / dub TTS / silent 静片；默认 native）。 */
export function setVideoAudioMode(mode) {
  store.videoAudioMode = ['native', 'dub', 'silent'].includes(mode) ? mode : 'native'
  localStorage.setItem('sw_video_audio_mode', store.videoAudioMode)
}

/** 设置成片字幕烧录开关（合成成片时生效，默认关，D-88）。 */
export function setVideoSubtitle(on) {
  store.videoSubtitle = !!on
  localStorage.setItem('sw_video_subtitle', on ? 'on' : 'off')
}

/** 启动批量生成（自动/审批模式由 store.videoMode 决定）。
 *  episodeId 只提交该集的生成单元；不传 = 全片。 */
export async function startVideoBatch(episodeId = '') {
  if (!store.pid) return { ok: false, error: '没有选定作品' }
  const approved = store.shots.filter((shot) => shot.video_prompt && shot.prompt_status === 'approved')
  if (!approved.length) {
    notify('请先逐镜批准视频 Prompt，再开始批量生成', 'info')
    return { ok: false, error: '没有已批准的 Prompt' }
  }
  try {
    const batch = await api(`/projects/${store.pid}/video/generate-batch`, 'POST', {
      mode: store.videoMode,
      resolution: store.videoResolution || null,
      aspect_ratio: store.videoAspect || null,
      episode_id: episodeId || null,
    })
    store.videoBatch = batch
    notify(`批量生成已启动（${store.videoMode === 'auto' ? '自动' : '审批'}模式）`, 'ok')
    await loadVideoJobs()
    ensureBatchPolling()
    return { ok: true, batch }
  } catch (e) {
    notify(`批量生成启动失败：${e.message}`, 'error')
    return { ok: false, error: e.message }
  }
}

/** 批准卡上的「出片」按钮专用：不依赖本地镜头缓存（卡片出现时右栏可能还没加载），
 *  服务端 generate_batch 本来就只投「已批准且未出片」的单元，没有可投的会 400 说清楚。
 *  返回 {ok, batch}，调用方（卡片）自己渲染进度态。 */
export async function submitApprovedBatch() {
  if (!store.pid) return { ok: false, error: '没有选定作品' }
  try {
    const b = await api(`/projects/${store.pid}/video/generate-batch`, 'POST', {
      mode: store.videoMode,
      resolution: store.videoResolution || null,
      aspect_ratio: store.videoAspect || null,
    })
    store.videoBatch = b
    ensureBatchPolling()
    return { ok: true, batch: b }
  } catch (e) {
    return { ok: false, error: e.message }
  }
}

/** 查询最新批次进度。 */
export async function pollVideoBatch() {
  if (!store.pid) return
  try {
    const b = await api(`/projects/${store.pid}/video/batch`)
    store.videoBatch = b.id ? b : null
    if (b.id && (b.status === 'running' || b.status === 'awaiting_approval')) await loadVideoJobs()
  } catch { /* 忽略轮询错误 */ }
}

let batchPollTimer = null
/**
 * 全局批次轮询：只要批次在跑（running / awaiting_approval），不管用户
 * 停在哪个视图都持续跟进，并在状态跃迁时给出通知。幂等——重复调用只
 * 会保留一个定时器；批次进入终态（done/failed/aborted）后自动停止。
 */
export function ensureBatchPolling() {
  if (batchPollTimer) return
  batchPollTimer = setInterval(async () => {
    const b = store.videoBatch
    if (!store.pid || !b || (b.status !== 'running' && b.status !== 'awaiting_approval')) {
      clearInterval(batchPollTimer)
      batchPollTimer = null
      return
    }
    const before = b.status
    await pollVideoBatch()
    const after = store.videoBatch
    if (before === 'running' && after?.status === 'awaiting_approval') {
      notify('镜头成片完成，等待审批', 'info')
    }
    if (after?.status === 'done' && before !== 'done') {
      notify(`批次完成（${after.total} 镜）`, 'ok')
      await loadShots()
    }
  }, 3000)
}

/** 向批次下达命令：approve / reroll / abort。 */
export async function batchCommand(command) {
  const b = store.videoBatch
  if (!b?.id) return
  try {
    store.videoBatch = await api(`/video/batches/${b.id}/command`, 'POST', { command })
    const zh = { approve: '已放行下一镜', reroll: '正在重跑当前镜', abort: '批次已终止' }
    notify(zh[command] || '命令已执行', 'ok')
    await loadVideoJobs()
  } catch (e) {
    notify(`命令失败：${e.message}`, 'error')
  }
}

/** 发起成片合成（拼装 + 配音 + 字幕按当前开关，后台执行）。 */
export async function startFinalize() {
  if (!store.pid) return
  const done = (store.videoJobs || []).filter((j) => j.status === 'succeeded' && j.video_url).length
  if (!done) {
    notify('还没有已生成的镜头，先出片再合成成片', 'info')
    return
  }
  try {
    store.videoFinalize = await api(`/projects/${store.pid}/video/finalize`, 'POST', {
      subtitles: store.videoSubtitle,
      audio_mode: store.videoAudioMode,
    })
    notify('成片合成已开始（后台执行）', 'ok')
    ensureFinalizePolling()
  } catch (e) {
    notify(`成片合成启动失败：${e.message}`, 'error')
  }
}

/** 查询成片合成进度；进程重启后内存任务丢失，从素材库恢复最近一次成片。 */
export async function pollFinalize() {
  if (!store.pid) return
  try {
    const rec = await api(`/projects/${store.pid}/video/finalize/latest`)
    if (rec.id) {
      store.videoFinalize = rec
      return
    }
    const assets = await api(`/projects/${store.pid}/assets`)
    const byNew = (a, b) => (b.created_at || '').localeCompare(a.created_at || '')
    const film = assets.filter((a) => a.source === 'finalize' && a.kind === 'video').sort(byNew)[0]
    if (!film) {
      store.videoFinalize = null
      return
    }
    const srt = assets.filter((a) => a.source === 'finalize' && a.kind === 'subtitle').sort(byNew)[0]
    store.videoFinalize = {
      id: `asset:${film.id}`, status: 'succeeded',
      messages: [], error: null,
      result: {
        video_url: film.url, video_asset_id: film.id,
        srt_url: srt?.url || null, srt_asset_id: srt?.id || null,
        duration_sec: null, dubbed: null, subtitled: null,
        shots_used: null, shots_total: null, warnings: [],
      },
    }
  } catch { /* 忽略轮询错误 */ }
}

let finalizePollTimer = null
/**
 * 成片合成轮询：running 时全局跟进（与批次轮询同模式），终态自动停止并通知。
 */
export function ensureFinalizePolling() {
  if (finalizePollTimer) return
  finalizePollTimer = setInterval(async () => {
    const rec = store.videoFinalize
    if (!store.pid || !rec || rec.status !== 'running') {
      clearInterval(finalizePollTimer)
      finalizePollTimer = null
      return
    }
    await pollFinalize()
    const after = store.videoFinalize
    if (after?.status === 'succeeded') {
      notify('成片已合成完成，可在作品工作台播放', 'ok')
    } else if (after?.status === 'failed') {
      notify(`成片合成失败：${after.error || '未知原因'}`, 'error')
    }
  }, 3000)
}

/** 打开视频播放器。 */
export function playVideo(shot) {
  if (shot?.video_url) {
    store.playingVideo = { url: shot.video_url, title: shot.subject || shot.id, meta: { provider: shot.video_job_id } }
  }
}

/** 关闭视频播放器。 */
export function closeVideo() {
  store.playingVideo = null
}

/** 提交「样片」：低分辨率（480P）快速验证运镜/人物/台词是否到位，比成片便宜快。
 *  用户手动点击时未批准的提示词自动按当前原文批准后再提交（Agent 侧确认卡不变），
 *  只把分辨率钉到 480P。 */
export async function submitSampleVideo(shot) {
  if (!store.pid || !shot) return
  const target = groupHeadOf(shot) || shot
  const approved = await approveForManualSubmit(target)
  if (!approved) { notify('这个片段还没有提示词', 'info'); return }
  const { prompt, versionId } = approved
  let provider = 'minimax'
  let model = 'MiniMax-H3'
  try {
    const providers = await api('/providers?kind=video')
    const picked = providers.find(p => p.configured && p.enabled)
    if (picked) { provider = picked.name; model = picked.config?.model || model }
  } catch {}
  try {
    const job = await api(`/projects/${store.pid}/video/generate`, 'POST', {
      shot_id: target.id, provider, model, prompt,
      version_id: versionId,
      params: { aspect_ratio: store.videoAspect || null, resolution: '480P' },
    })
    notify(`样片已提交（480P 快速验证）：${target.subject || target.id}`, 'ok')
    await loadVideoJobs()
    return job
  } catch (e) {
    notify(`样片提交失败：${e.message}`, 'error')
  }
}

/** 打开一个 URL 的播放器（不依赖 shot 对象，供工作台按 job 播放）。 */
export function playUrl(url, title = '', meta = null) {
  if (!url) return
  store.playingVideo = { url, title, meta }
}

/** 打开 Prompt 编辑器。 */
export function openPromptEditor(shot) {
  store.editingPrompt = shot
  store.promptHistory = []
}

/** 关闭 Prompt 编辑器。 */
export function closePromptEditor() {
  store.editingPrompt = null
  store.promptHistory = []
}

/** 批量应用 Prompt 审阅决定，服务端会创建新的可回滚视频版本。 */
export async function bulkReviewPrompts(shotIds, decision = 'approve', note = '') {
  if (!store.pid || !store.videoVersionId || !shotIds?.length) return
  try {
    const result = await api(
      `/projects/${store.pid}/video-versions/${store.videoVersionId}/prompts/review`,
      'POST',
      { shot_ids: shotIds, decision, note },
    )
    await loadShots()
    notify(`已批量处理 ${result.reviewed_count} 个镜头`, 'ok')
    return result
  } catch (e) {
    notify(`批量审阅失败：${e.message}`, 'error')
    throw e
  }
}

/** 保存并审阅镜头 Prompt，服务端会创建新的可回滚视频版本。 */
export async function saveShotPrompt(shot, decision = 'save', note = '') {
  if (!store.pid || !shot || !store.videoVersionId) return
  try {
    await api(
      `/projects/${store.pid}/video-versions/${store.videoVersionId}/shots/${encodeURIComponent(shot.id)}/prompt`,
      'PUT',
      {
        // 组头存的是折叠后的组提示词（后端按组头/单镜自动选字段），
        // 前端必须把用户看到的那条原文发过去。编辑器改过的原文优先。
        prompt: shot.prompt || shownPrompt(shot),
        decision,
        note,
        // 用户从参考素材里挑的参考视频（素材 id，≤3）；无则传空数组清空
        reference_asset_ids: [...(shot.reference_asset_ids || [])],
      },
    )
    await loadShots()
    const labels = {
      save: 'Prompt 草稿已保存',
      approve: 'Prompt 已批准，可以出片',
      needs_revision: '已标记为需要修改',
    }
    notify(labels[decision] || 'Prompt 已保存', 'ok')
    if (store.editingPrompt?.id === shot.id) closePromptEditor()
  } catch (e) {
    notify(`Prompt 保存失败：${e.message}`, 'error')
  }
}

