<script setup>
// =====================================================================
// ClipsView.vue —— 工作台·分镜页（即梦「分集视频」形态，整集同页）
//
// 与即梦对齐的三个决定（2026-11-21 用户拍板，取代前一天的「单片段视图」，
// 理由：逐个点片段才能看到提示词太低效——「每一集的分段的提示词应该
// 放在同一页里面」）：
//   1. 整集同页：当前集的全部片段竖排在一列里，每张卡 = 片段头 +
//      资产 chip + 场景锚 + 各分镜提示词（AssetRefText 行内渲染）+
//      审计 + 出片按钮。胶片条降级为「锚点导航」：点缩略图滚到对应卡。
//   2. 出片流程状态条：剧本 → 分镜 → 提示词审阅（仅提醒）→ 可出片。
//      提示词审批是 Agent 环节的权限护栏，不挡用户自己；用户有分镜即可出片/合成，
//      单张卡保留两步确认（第一下变红）防误点。
//   3. 右侧预览 = **当前集全部已出片片段连着放**：播放列表按片段顺序
//      接力，进度条带章节刻度。
// 文案禁费用/积分字样（D-53），只报「项 / 秒」。
// =====================================================================
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import AppIcon from '../AppIcon.vue'
import { api } from '../../api'
import AssetRefText from '../AssetRefText.vue'
import {
  store, notify,
  shownPrompt, groupHeadOf,
  loadShots, loadVideoJobs, loadAssetRefs,
  openPromptEditor, saveShotParams,
  rerollShot, submitVideoJob, submitSampleVideo,
  startFinalize, ensureFinalizePolling, pollFinalize,
  setVideoSubtitle, setVideoAudioMode,
  pollVideoBatch, ensureBatchPolling, batchCommand, ACTIVE_JOB_STATUSES,
} from '../../stores/app'

// ---------------------------------------------------------------------
// 数据：分组卡片 → 集 → 选中片段（选中 = 高亮 + 连播锚点，不再切视图）
// ---------------------------------------------------------------------
const loading = ref(true)
const loadError = ref('')
const activeNo = ref(1)
const lookLibrary = ref([])
const lookSelections = ref({ scenes: {}, shots: {} })
const sceneCharacters = ref({})
const recoveryIds = reactive({})
const recoveringJobs = reactive({})
async function recoverVideoJob(job) {
  const taskId = (recoveryIds[job.id] || '').trim()
  if (!taskId) { notify('请填写服务商任务号', 'error'); return }
  recoveringJobs[job.id] = true
  try {
    await api(`/video/jobs/${job.id}/recover`, 'POST', { external_task_id: taskId })
    await loadVideoJobs()
    notify('已保存任务号，正在查询原任务', 'ok')
  } catch (e) { notify(`无法查询：${e.message}`, 'error') }
  finally { recoveringJobs[job.id] = false }
}
async function releaseUnknownJob(job) {
  if (!window.confirm('请先在服务商处核对。解除后可重新生成，若原任务已接收可能重复扣费。确定解除？')) return
  recoveringJobs[job.id] = true
  try {
    await api(`/video/jobs/${job.id}/release-unknown`, 'POST')
    await loadVideoJobs()
    notify('已解除占位，可重新生成', 'ok')
  } catch (e) { notify(`无法解除：${e.message}`, 'error') }
  finally { recoveringJobs[job.id] = false }
}
async function loadLooks() {
  if (!store.pid) return
  const lib = await api(`/projects/${store.pid}/library`)
  lookLibrary.value = lib.characters || []
  lookSelections.value = lib.look_selections || { scenes: {}, shots: {} }
  sceneCharacters.value = lib.scene_characters || {}
}
function looksFor(characterId) { return lookLibrary.value.find(c => c.char_id === characterId)?.looks || [] }
function lookValue(shot, characterId) {
  return lookSelections.value.shots?.[shot.id]?.[characterId]
    || lookSelections.value.scenes?.[shot.scene_id]?.[characterId]
    || looksFor(characterId).find(l => l.id === `look_${characterId}_base`)?.id || ''
}
async function setLook(shot, characterId, lookId) {
  try {
    await api(`/projects/${store.pid}/shot/${shot.id}/look`, 'PUT', { character_id: characterId, look_id: lookId })
    await loadLooks()
    notify('镜头造型已更新', 'ok')
  } catch (e) { notify(`造型选择失败：${e.message}`, 'error') }
}
async function setSceneLook(sceneId, characterId, lookId) {
  try {
    await api(`/projects/${store.pid}/scene/${sceneId}/look`, 'PUT', { character_id: characterId, look_id: lookId })
    await loadLooks()
    notify('场景默认造型已更新', 'ok')
  } catch (e) { notify(`场景造型选择失败：${e.message}`, 'error') }
}
function characterName(id) { return lookLibrary.value.find(c => c.char_id === id)?.name || id }
async function refreshAll() {
  loading.value = true
  loadError.value = ''
  try {
    // assetRefs 是 @引用 chip 的数据源：本页自己兜底拉一次，别依赖别的视图先加载
    await Promise.all([loadShots(), loadVideoJobs(), loadAssetRefs(), loadLooks(), pollFinalize()])
    await pollVideoBatch()
    ensureBatchPolling()
    try {
      const eps = await api(`/projects/${store.pid}/episode`)
      activeNo.value = eps?.active || 1
    } catch { /* 闸门状态拿不到不挡页面 */ }
  } catch (e) {
    loadError.value = e?.message || '分镜数据加载失败'
  } finally {
    loading.value = false
  }
}
onMounted(refreshAll)

const cards = computed(() => {
  const shots = store.shots || []
  const map = new Map()
  for (const s of shots) {
    const key = s.group_id ? `g:${s.scene_id}|${s.group_id}` : `s:${s.id}`
    if (!map.has(key)) map.set(key, [])
    map.get(key).push(s)
  }
  const out = []
  for (const [key, members] of map) {
    members.sort(
      (a, b) => (a.group_index ?? 0) - (b.group_index ?? 0) || (a.order ?? 0) - (b.order ?? 0),
    )
    const head = members.find(m => m.group_prompt) || groupHeadOf(members[0]) || members[0]
    out.push({
      key,
      members,
      head,
      episode: head.episode_id || 'ep_1',
      order: head.order ?? Math.min(...members.map(m => m.order ?? 0)),
    })
  }
  out.sort((a, b) => a.order - b.order)
  return out.map((c, i) => ({ ...c, no: i + 1 }))
})

const episodes = computed(() => {
  const seen = new Map()
  for (const c of cards.value) {
    if (!seen.has(c.episode)) seen.set(c.episode, [])
    seen.get(c.episode).push(c)
  }
  return [...seen.entries()].map(([id, cs], i) => ({ id, no: i + 1, cards: cs }))
})

// ---------------------------------------------------------------------
// 当前集（父页 EpisodesView 负责选集；这里只按 API 返回的当前集工作）
// ---------------------------------------------------------------------
const epId = ref('')
const ep = computed(() => {
  const eps = episodes.value
  if (!eps.length) return null
  return eps.find(e => e.id === epId.value) || eps[0]
})
watch(ep, e => { if (e && e.id !== epId.value) epId.value = e.id })

const cardKey = ref('')
const card = computed(() => {
  const cs = ep.value?.cards || []
  if (!cs.length) return null
  return cs.find(c => c.key === cardKey.value) || cs[0]
})
watch(card, c => { if (c && c.key !== cardKey.value) cardKey.value = c.key })

// ---------------------------------------------------------------------
// 片段卡口径（同页多卡：全部按「传入卡片」取值，不再只有一张卡）
// ---------------------------------------------------------------------
function groupTotal(c) {
  return c.members.reduce((a, m) => a + Math.max(0, Number(m.duration_sec) || 0), 0)
}
function latestJob(id) {
  // 取**最新**一条：接口按 created_at 倒序返回时，旧写法循环到最后一
  // 条会拿到最旧的失败任务——重试成功后退回的镜头仍显示「失败」，
  // 分集卡片的已出片数也跟着少算（2026-11-27 实测 6/13 vs 闸门 9/13）。
  let found
  for (const j of store.videoJobs || []) {
    if (j.shot_id !== id) continue
    if (!found || String(j.created_at || '') > String(found.created_at || '')) found = j
  }
  return found
}
function playableUrl(c) {
  const job = latestJob(c.head.id)
  if (job && job.status === 'succeeded' && job.video_url) return job.video_url
  return c.head.video_url || ''
}
function videoBadge(c) {
  const job = latestJob(c.head.id)
  const st = job && job.status
  if (job && st === 'succeeded' && job.video_url) return { label: '已出片', cls: 'ok' }
  if (st === 'submission_unknown') return { label: '结果待核对', cls: 'warn' }
  if (st === 'pending') return { label: '等待提交', cls: 'warn' }
  if (st === 'submitting') return { label: '提交中', cls: 'warn' }
  if (st === 'queued') return { label: '排队中', cls: 'warn' }
  if (st === 'generating') return { label: '生成中', cls: 'warn' }
  if (st === 'failed') return { label: '失败', cls: 'bad' }
  if (st === 'cancelled') return { label: '已取消', cls: 'dim' }
  return { label: '未生成', cls: 'dim' }
}
function jobHint(c) {
  const j = latestJob(c.head.id)
  if (!j) return ''
  const bits = []
  if (j.stage_label && j.status !== 'succeeded') bits.push(j.stage_label)
  if (j.elapsed_sec != null) {
    bits.push(ACTIVE_JOB_STATUSES.includes(j.status)
      ? `已等待 ${fmtDuration(j.elapsed_sec)}`
      : `用时 ${fmtDuration(j.elapsed_sec)}`)
  }
  if (j.error_message) bits.push(j.error_message)
  return bits.join(' · ')
}

// ---------------------------------------------------------------------
// 出片队列（用户要求：调用视频接口后能看队列位置 / 是否卡住）
// 数据源：GET /video/batch（阶段、当前任务耗时、卡住判定、队列顺序）；
// 单镜出片或进程重启后没有内存批次时，退回任务表里仍在途的任务。
// ---------------------------------------------------------------------
function fmtDuration(value) {
  const s = Math.max(0, Math.floor(Number(value) || 0))
  if (s >= 3600) {
    return `${Math.floor(s / 3600)}:${String(Math.floor((s % 3600) / 60)).padStart(2, '0')}:${String(s % 60).padStart(2, '0')}`
  }
  return `${String(Math.floor(s / 60)).padStart(2, '0')}:${String(s % 60).padStart(2, '0')}`
}
const activeJobs = computed(() =>
  (store.videoJobs || [])
    .filter(j => ACTIVE_JOB_STATUSES.includes(j.status))
    .slice()
    .sort((a, b) => String(a.created_at || '').localeCompare(String(b.created_at || ''))),
)
const queue = computed(() => {
  const b = store.videoBatch
  if (b && (b.status === 'running' || b.status === 'awaiting_approval')) return b
  const jobs = activeJobs.value
  if (!jobs.length) return null
  const first = jobs[0]
  return {
    id: null,
    mode: 'active',
    recovered: true,
    status: 'running',
    total: jobs.length,
    current_index: 0,
    completed: 0,
    shot_ids: jobs.map(j => j.shot_id),
    results: {},
    current_shot_id: first.shot_id,
    job_id: first.id,
    current_job: first,
    active_jobs: jobs,
    stage_label: jobs.length > 1 ? `${jobs.length} 个片段在途` : (first.stage_label || '生成中'),
    progress: jobs.length ? Math.max(0, Math.min(1, Number(first.progress || 0) / jobs.length)) : 0,
    elapsed_sec: first.elapsed_sec ?? null,
    stuck: jobs.some(j => j.stuck),
    stuck_reason: (jobs.find(j => j.stuck) || {}).stuck_reason || '',
    error: null,
    created_at: first.created_at,
  }
})
const cardByShot = computed(() => {
  const m = new Map()
  for (const c of cards.value) m.set(c.head.id, c)
  return m
})
const queueItems = computed(() => {
  const q = queue.value
  if (!q) return []
  if (Array.isArray(q.active_jobs) && q.active_jobs.length) {
    return q.active_jobs.map(j => ({
      key: j.id || j.shot_id,
      shotId: j.shot_id,
      card: cardByShot.value.get(j.shot_id) || null,
      state: 'active',
      label: j.stage_label || '生成中',
      job: j,
    }))
  }
  const results = q.results || {}
  const hasResult = sid => Object.prototype.hasOwnProperty.call(results, sid)
  const awaiting = q.status === 'awaiting_approval'
  return (q.shot_ids || []).map((sid, idx) => {
    const card = cardByShot.value.get(sid) || null
    if (sid === q.current_shot_id && awaiting) {
      return { key: sid, shotId: sid, card, state: 'await', label: '等待确认' }
    }
    if (sid === q.current_shot_id) {
      return { key: sid, shotId: sid, card, state: 'current', label: q.stage_label || '生成中' }
    }
    if (hasResult(sid)) return { key: sid, shotId: sid, card, state: 'done', label: '已出片' }
    return { key: `${sid}:${idx}`, shotId: sid, card, state: 'waiting', label: '排队' }
  })
})
const queueDone = computed(() => {
  const q = queue.value
  if (!q) return 0
  return q.completed ?? Object.keys(q.results || {}).length
})
const queuePos = computed(() => {
  const q = queue.value
  if (!q) return 0
  return Math.min((q.current_index ?? 0) + 1, q.total || 0)
})
const queuePercent = computed(() => {
  const q = queue.value
  if (!q) return 0
  return Math.max(0, Math.min(100, Math.round(Number(q.progress || 0) * 100)))
})
const queueTitle = computed(() => (queue.value?.mode === 'active' ? '在途任务' : '出片队列'))
const queueSummary = computed(() => {
  const q = queue.value
  if (!q) return ''
  const job = q.current_job
  const elapsed = job?.elapsed_sec ?? q.elapsed_sec
  const wait = elapsed != null ? ` · 已等待 ${fmtDuration(elapsed)}` : ''
  if (q.mode === 'active') {
    const actives = (q.active_jobs || []).length || 1
    if (actives > 1) return `${actives} 个片段在途 · 每 3 秒自动刷新`
    return `${job?.stage_label || q.stage_label || '生成中'}${wait}`
  }
  const total = q.total || 0
  if (q.status === 'awaiting_approval') {
    return `已完成 ${queueDone.value}/${total} · 当前第 ${queuePos.value} 个等待确认`
  }
  return `已完成 ${queueDone.value}/${total} · 当前第 ${queuePos.value} 个 · ${q.stage_label || '生成中'}${wait}`
})
function queueShotLabel(it) {
  const c = it.card
  return c ? `片段 ${String(c.no).padStart(2, '0')}` : '片段'
}
function jumpQueueItem(it) {
  const c = it.card
  if (!c) return
  if (c.episode !== ep.value?.id) {
    notify('该片段在其他分集，请先进入对应分集', 'info')
    return
  }
  selectCard(c)
}
const queueBusy = ref(false)
async function queueAction(cmd) {
  if (!queue.value?.id || queueBusy.value) return
  queueBusy.value = true
  try { await batchCommand(cmd) } finally { queueBusy.value = false }
}
async function abortQueue() {
  if (!queue.value?.id || queueBusy.value) return
  if (!armed['queue-abort']) { arm('queue-abort'); return }
  disarm('queue-abort')
  queueBusy.value = true
  try { await batchCommand('abort') } finally { queueBusy.value = false }
}

// 资产 chip：从片段全部文本扫 @名(char_xxx)/@名(loc_xxx)
const REF_RE = /@[^@\s]{1,20}\((?:char|loc)_[a-z0-9_]+\)/gi
function assetChipsOf(c) {
  if (!c) return []
  const text = [shownPrompt(c.head), ...c.members.map(m => `${m.subject || ''} ${m.action || ''} ${m.video_prompt || ''}`)].join(' ')
  const ids = new Set()
  for (const m of text.matchAll(REF_RE)) {
    const id = m[0].match(/\(([a-z]+_[a-z0-9_]+)\)$/)?.[1]
    if (id) ids.add(id)
  }
  const refs = store.assetRefs || {}
  const out = [...ids].map(id => ({ id, ...refs[id] })).filter(r => r.name)
  return [...out.filter(r => r.kind !== 'location'), ...out.filter(r => r.kind === 'location')]
}
// 场景锚行：提示词里第一个 loc 引用原样交给 AssetRefText
function sceneAnchorOf(c) {
  if (!c) return ''
  return shownPrompt(c.head).match(/@[^@\s，。；;、（）()]{1,20}\(loc_[a-z0-9_]+\)/)?.[0] || ''
}

// ---------------------------------------------------------------------
// ---------------------------------------------------------------------
// 出片流程状态：剧本 → 分镜 → 可出片。提示词审批只约束 Agent，用户界面不展示审阅状态。
// ---------------------------------------------------------------------
const gate = computed(() => {
  const cs = ep.value?.cards || []
  const total = cs.length
  const scripted = (store.versions || []).length > 0
  const boarded = cards.value.length > 0
  const steps = [
    {
      key: 'script', label: '剧本',
      state: scripted ? 'done' : 'todo',
      note: scripted ? '已就绪' : '先生成剧本',
    },
    {
      key: 'board', label: '分镜',
      state: boarded ? 'done' : scripted ? 'todo' : 'locked',
      note: boarded ? `${total} 个片段` : '先拆解镜头',
    },
    {
      key: 'render', label: '可出片',
      state: boarded ? 'ready' : 'locked',
      note: boarded ? '可直接出片' : '先完成分镜',
    },
  ]
  return { steps, total, boarded }
})
const showGate = computed(() => cards.value.length > 0 || (store.versions || []).length > 0)

// 合成全片（即梦分镜页顶栏同款）：把已出片段拼成整集成片（配音/字幕按设置）。
// 有分镜就能合成，不再要求提示词全部点过批准；没有已出片段由 startFinalize 自己提示。
const finalizing = computed(() => store.videoFinalize?.status === 'running')
// 最新合成好的合集成片（用于「下载合集」入口）；页面刷新后 pollFinalize 也会恢复。
const finalFilm = computed(() => {
  const rec = store.videoFinalize
  if (!rec || rec.status !== 'succeeded') return null
  const res = rec.result || {}
  const assetId = res.video_asset_id
    || (String(rec.id || '').startsWith('asset:') ? String(rec.id).slice(6) : '')
  const url = res.video_url || (assetId ? `/api/assets/file/${assetId}` : '')
  if (!url) return null
  return { assetId, url, episode: res.episode }
})
const finalDownloadUrl = computed(() =>
  finalFilm.value?.assetId
    ? `/api/assets/${encodeURIComponent(finalFilm.value.assetId)}/download`
    : (finalFilm.value?.url || ''))
const finalDownloadName = computed(() => {
  const project = (store.projects || []).find(p => p.id === store.pid)
  const ep = finalFilm.value?.episode
  return `成片·${project?.title || '合集'}${ep != null ? `·第${ep}集` : ''}.mp4`
})
function composeAll() {
  if (!gate.value.boarded || finalizing.value) return
  startFinalize()
  ensureFinalizePolling()
}
// 合成设置：声音模式与字幕开关（D-88 字幕默认关，用户显式开）
function onAudioMode(e) {
  setVideoAudioMode(e.target.value)
}

// ---------------------------------------------------------------------
// 花钱动作：在途锁 + 两步确认（第一下变红问「确认？」，5 秒内再点才提交）。
// 同页多卡：armed/busy 的 key 带「动作:片段」，各卡互不干扰。
// ---------------------------------------------------------------------
const busy = reactive({})
async function run(key, fn) {
  if (busy[key]) return
  busy[key] = true
  try { await fn() } finally { busy[key] = false }
}
const armed = reactive({})
const armTimers = {}
function arm(key) {
  armed[key] = true
  clearTimeout(armTimers[key])
  armTimers[key] = setTimeout(() => { armed[key] = false }, 5000)
}
function disarm(key) { armed[key] = false; clearTimeout(armTimers[key]) }
async function confirmRun(key, fn) {
  if (!armed[key]) { arm(key); return }
  disarm(key)
  await run(key, fn)
}
onBeforeUnmount(() => Object.values(armTimers).forEach(clearTimeout))

function moneyAct(c, kind, fn) {
  const key = `${kind}:${c.key}`
  return () => {
    // 手动点击本身就是用户确认：未批准的提示词由提交函数自动按当前内容批准。
    // 只有 Agent 工具链仍需先走「批准确认卡」的硬闸门。
    confirmRun(key, fn)
  }
}

// ---------------------------------------------------------------------
// 整集连播播放器：已出片片段按顺序接力，章节刻度；点胶片条/卡片跳位
// ---------------------------------------------------------------------
function clipDownloadName(c) {
  const subject = String(c?.head?.subject || '').replace(/[\\/:*?"<>|\r\n]+/g, ' ').trim().slice(0, 40)
  const no = String(c?.no || 0).padStart(2, '0')
  return `片段${no}${subject ? `_${subject}` : ''}.mp4`
}
function clipDownloadUrl(c) {
  const job = latestJob(c.head.id)
  if (!job || job.status !== 'succeeded' || !job.video_url) return ''
  const qs = new URLSearchParams({ name: clipDownloadName(c) })
  return `/api/projects/${encodeURIComponent(store.pid || '')}/video/jobs/${encodeURIComponent(job.id)}/download?${qs}`
}
const clips = computed(() => {
  const cs = (ep.value?.cards || []).filter(c => playableUrl(c))
  return cs.map(c => ({
    key: c.key, no: c.no, url: playableUrl(c), sec: groupTotal(c),
    dl: clipDownloadUrl(c), dlName: clipDownloadName(c),
  }))
})
const segStart = computed(() => {
  const out = []
  let t = 0
  for (const c of clips.value) { out.push(t); t += c.sec }
  return out
})
const totalSec = computed(() =>
  clips.value.length
    ? segStart.value[segStart.value.length - 1] + clips.value[clips.value.length - 1].sec
    : 0)

const videoEl = ref(null)
const scrubEl = ref(null)
const idx = ref(0)
const playing = ref(false)
const muted = ref(false)
const curIn = ref(0)          // 当前片段内秒数
const scrubbing = ref(false)   // 正在拖动进度条
const scrubTime = ref(0)       // 拖动中的全局目标秒数
const cur = computed(() => (segStart.value[idx.value] ?? 0) + curIn.value)
const displayCur = computed(() => (scrubbing.value ? scrubTime.value : cur.value))
const displayPct = computed(() =>
  totalSec.value > 0
    ? Math.min(100, Math.max(0, (displayCur.value / totalSec.value) * 100))
    : 0)
// 连播接力状态：切到下一段时暂停事件/旧播放 promise 不能把 playing 意图打掉。
let mediaEpoch = 0
let awaitingMedia = false
let pendingPlay = false
let pendingSeek = null
let scrubPointerId = null
let scrubStartX = 0
let scrubMoved = false
let scrubWasPlaying = false

function attemptPlay(v) {
  if (!v || !playing.value) return
  const epoch = mediaEpoch
  try {
    const p = v.play()
    if (p && typeof p.catch === 'function') {
      p.catch(() => { if (epoch === mediaEpoch) playing.value = false })
    }
  } catch {
    if (epoch === mediaEpoch) playing.value = false
  }
}

function finishPendingMedia(v) {
  const epoch = mediaEpoch
  awaitingMedia = false
  if (pendingSeek != null) {
    const target = pendingSeek
    pendingSeek = null
    try { v.currentTime = target } catch { /* metadata 未就绪时忽略 */ }
    curIn.value = target
  } else {
    curIn.value = 0
  }
  const shouldPlay = pendingPlay && playing.value
  pendingPlay = false
  if (shouldPlay && epoch === mediaEpoch) attemptPlay(v)
}

function onLoadedMetadata() {
  const v = videoEl.value
  if (!v) return
  if (!awaitingMedia && !pendingPlay && pendingSeek == null) return
  finishPendingMedia(v)
}

function clipOfCard(key) { return clips.value.findIndex(c => c.key === key) }
watch(card, c => {
  const i = c ? clipOfCard(c.key) : -1
  if (i >= 0 && i !== idx.value) {
    idx.value = i
    curIn.value = 0
  }
})
watch(idx, (n, o) => {
  if (o === undefined || n === o) return
  mediaEpoch += 1
  if (!awaitingMedia) {
    awaitingMedia = true
    pendingSeek = null
    pendingPlay = playing.value
  }
  const epoch = mediaEpoch
  // 同一 URL / 已缓存时 loadedmetadata 可能不重复触发，兜底一拍直接完成接力。
  nextTick(() => {
    if (epoch !== mediaEpoch) return
    const v = videoEl.value
    if (v && v.readyState >= 1) finishPendingMedia(v)
  })
})
function onTimeUpdate() { curIn.value = videoEl.value?.currentTime || 0 }
function onEnded() {
  if (idx.value < clips.value.length - 1) {
    // 保持 playing=true；watch(idx) 会在新片段元数据就绪后自动续播。
    idx.value += 1
  } else {
    playing.value = false
    awaitingMedia = false
    pendingPlay = false
    pendingSeek = null
  }
}
function togglePlay() {
  const v = videoEl.value
  if (!v) return
  if (playing.value) {
    // 暂停意图（含仍在校验媒体就绪的瞬间）：旧播放 promise 不允许再改回 playing。
    playing.value = false
    pendingPlay = false
    mediaEpoch += 1
    if (!v.paused) v.pause()
    return
  }
  playing.value = true
  if (v.readyState >= 1) {
    if (awaitingMedia) finishPendingMedia(v)
    else attemptPlay(v)
  } else {
    pendingPlay = true
  }
}
function toggleMute() {
  muted.value = !muted.value
  if (videoEl.value) videoEl.value.muted = muted.value
}
function scrubTarget(t) {
  const cs = clips.value
  if (!cs.length) return null
  const total = totalSec.value
  const clamped = Math.max(0, Math.min(Number(t) || 0, total))
  let i = cs.length - 1
  for (let k = 0; k < cs.length; k++) {
    if (clamped < segStart.value[k] + cs[k].sec) { i = k; break }
  }
  const local = Math.max(0, Math.min(clamped - segStart.value[i], Math.max(0, cs[i].sec - 0.05)))
  return { i, local, global: segStart.value[i] + local }
}
function applySeekTime(t, { play = false } = {}) {
  const target = scrubTarget(t)
  if (!target) return
  const { i, local } = target
  curIn.value = local
  if (i === idx.value) {
    const v = videoEl.value
    if (v) { try { v.currentTime = local } catch { /* ignore */ } }
    if (play) {
      playing.value = true
      if (v && v.readyState >= 1) {
        if (awaitingMedia) finishPendingMedia(v)
        else attemptPlay(v)
      } else pendingPlay = true
    }
    return
  }
  awaitingMedia = true
  pendingSeek = local
  pendingPlay = play
  playing.value = play
  mediaEpoch += 1
  idx.value = i
}
function previewScrub(t) {
  const target = scrubTarget(t)
  if (!target) return
  scrubTime.value = target.global
  curIn.value = target.local
  if (target.i !== idx.value) {
    awaitingMedia = true
    pendingSeek = target.local
    pendingPlay = false
    playing.value = false
    mediaEpoch += 1
    idx.value = target.i
    return
  }
  if (awaitingMedia) pendingSeek = target.local
  const v = videoEl.value
  if (v) { try { v.currentTime = target.local } catch { /* ignore */ } }
}
function eventScrubTime(e) {
  const el = scrubEl.value
  if (!el) return 0
  const r = el.getBoundingClientRect()
  const frac = Math.max(0, Math.min(1, (e.clientX - r.left) / (r.width || 1)))
  return frac * totalSec.value
}
function onScrubDown(e) {
  if (!clips.value.length) return
  if (e.pointerType === 'mouse' && e.button !== 0) return
  e.preventDefault()
  scrubPointerId = e.pointerId
  scrubStartX = e.clientX
  scrubMoved = false
  scrubWasPlaying = playing.value
  scrubbing.value = true
  // 拖动期间先暂停实际播放并保留“拖完是否续播”的意图
  mediaEpoch += 1
  pendingPlay = false
  if (videoEl.value && !videoEl.value.paused) videoEl.value.pause()
  playing.value = false
  try { e.currentTarget.setPointerCapture?.(e.pointerId) } catch { /* ignore */ }
  previewScrub(eventScrubTime(e))
}
function onScrubMove(e) {
  if (!scrubbing.value) return
  if (scrubPointerId != null && e.pointerId !== scrubPointerId) return
  if (Math.abs(e.clientX - scrubStartX) > 3) scrubMoved = true
  previewScrub(eventScrubTime(e))
}
function finishScrub(e) {
  if (!scrubbing.value) return
  if (e && scrubPointerId != null && e.pointerId !== scrubPointerId) return
  if (e) {
    try { e.currentTarget?.releasePointerCapture?.(e.pointerId) } catch { /* ignore */ }
  }
  // 点击进度条（未拖动）沿用“点哪播哪”；从暂停态拖动则保持暂停预览。
  const shouldPlay = scrubWasPlaying || !scrubMoved
  const target = scrubTarget(scrubTime.value)
  scrubbing.value = false
  scrubPointerId = null
  if (!target) { playing.value = false; return }
  scrubTime.value = target.global
  curIn.value = target.local
  if (target.i !== idx.value) {
    awaitingMedia = true
    pendingSeek = target.local
    pendingPlay = shouldPlay
    playing.value = shouldPlay
    mediaEpoch += 1
    idx.value = target.i
    return
  }
  const v = videoEl.value
  if (awaitingMedia) pendingSeek = target.local
  if (v) { try { v.currentTime = target.local } catch { /* ignore */ } }
  if (shouldPlay) {
    playing.value = true
    if (v && v.readyState >= 1) {
      if (awaitingMedia) { pendingPlay = true; finishPendingMedia(v) }
      else attemptPlay(v)
    } else pendingPlay = true
  } else {
    playing.value = false
    pendingPlay = false
  }
}
function onScrubKey(e) {
  if (!clips.value.length) return
  let delta = 0
  if (e.key === 'ArrowLeft') delta = -(e.shiftKey ? 5 : 1)
  else if (e.key === 'ArrowRight') delta = e.shiftKey ? 5 : 1
  else if (e.key === 'Home') { e.preventDefault(); applySeekTime(0, { play: playing.value }); return }
  else if (e.key === 'End') {
    e.preventDefault()
    applySeekTime(Math.max(0, totalSec.value - 0.05), { play: playing.value })
    return
  }
  if (!delta) return
  e.preventDefault()
  const base = scrubbing.value ? scrubTime.value : cur.value
  const next = Math.max(0, Math.min(totalSec.value, base + delta))
  scrubTime.value = next
  applySeekTime(next, { play: playing.value })
}
// 拖动中抑制 click：拖完 0px 内才算点击（selectCard 开头判 dragged）
const stripEl = ref(null)
let dragOrigin = null
const dragged = ref(false)
function onStripDown(e) {
  if (e.button !== 0 || !stripEl.value) return
  dragOrigin = { x: e.clientX, left: stripEl.value.scrollLeft }
  dragged.value = false
}
function onStripMove(e) {
  if (!dragOrigin || !stripEl.value) return
  const dx = e.clientX - dragOrigin.x
  if (Math.abs(dx) > 6) dragged.value = true
  if (dragged.value) stripEl.value.scrollLeft = dragOrigin.left - dx
}
function onStripUp() {
  dragOrigin = null
  // click 在 pointerup 之后触发，留一拍让 selectCard 读到 dragged 再复位
  setTimeout(() => { dragged.value = false }, 0)
}
function onStripWheel(e) {
  // 竖向滚轮/触控板纵滚映射为横滚（胶片条是横向溢出）
  if (Math.abs(e.deltaY) > Math.abs(e.deltaX) && stripEl.value) {
    e.preventDefault()
    stripEl.value.scrollLeft += e.deltaY
  }
}

/** 点卡片 / 胶片条：高亮该片段 + 把它滚进视野 + 连播跳到对应段首。
 *  不强制播放——用户可能只是想编辑这一段。 */
function selectCard(c) {
  if (dragged.value) return
  cardKey.value = c.key
  // getElementById 按字面值匹配（key 里的 : | 不用转义；CSS.escape 是给
  // querySelector 用的，用在这里反而永远匹配不上）
  const el = document.getElementById(`seg-${c.key}`)
  el?.scrollIntoView({ behavior: 'smooth', block: 'start' })
  const i = clipOfCard(c.key)
  if (i >= 0 && i !== idx.value) {
    idx.value = i
    curIn.value = 0
  }
}

function fmt(t) {
  const s = Math.max(0, Math.floor(t || 0))
  return `${String(Math.floor(s / 60)).padStart(2, '0')}:${String(s % 60).padStart(2, '0')}`
}

// ---------------------------------------------------------------------
// 分镜参数（时长 chip，即梦行内下拉）
// ---------------------------------------------------------------------
const DUR_OPTS = [3, 3.5, 4, 4.5, 5, 5.5, 6]
const durBusy = reactive({})
async function setDuration(shot, val) {
  const v = Number(val)
  if (!Number.isFinite(v) || v < 1 || v > 15) return
  if (durBusy[shot.id]) return
  durBusy[shot.id] = true
  await saveShotParams(shot, { duration_sec: v })
  durBusy[shot.id] = false
}

const hasAny = computed(() => cards.value.length > 0)
const hasChatModel = computed(() => store.modelInfo?.available === true)
</script>

<template>
  <div class="clips">
    <header class="cl-head">
      <div class="crumb">
        <button class="crumb-root" type="button" @click="store.wbView = 'episodes'">分集视频</button>
        <AppIcon name="chevron-right" />
        <span class="ep-tab on">第 {{ activeNo }} 集</span>
        <template v-if="ep">
          <span class="crumb-cur">共 {{ ep.cards.length }} 个片段</span>
        </template>
      </div>
      <button class="ghost small" type="button" :disabled="loading" @click="refreshAll">
        <AppIcon name="refresh" /> {{ loading ? '刷新中' : '刷新' }}
      </button>
    </header>

    <!-- 出片流程闸门（即梦式：完成每一步才放行下一步） -->
    <nav v-if="showGate" class="gate" aria-label="出片流程">
      <template v-for="(s, i) in gate.steps" :key="s.key">
        <span v-if="i" class="g-sep"><AppIcon name="chevron-right" /></span>
        <span class="g-step" :class="s.state" :title="s.note">
          <span class="g-num">{{ i + 1 }}</span>
          <span class="g-label">{{ s.label }}</span>
          <span class="g-note">{{ s.note }}</span>
          <AppIcon v-if="s.state === 'done' || s.state === 'ready'" name="check" class="g-ic" />
          <AppIcon v-else-if="s.state === 'locked'" name="lock" class="g-ic" />
        </span>
      </template>
      <span class="g-right">
        <label class="g-opt" title="成片声音：音画同生 = 视频模型原生音轨（默认）；TTS 配音 = 另配人声；静片 = 无声">
          <select :value="store.videoAudioMode" @change="onAudioMode">
            <option value="native">音画同生</option>
            <option value="dub">TTS 配音</option>
            <option value="silent">静片</option>
          </select>
        </label>
        <button
          class="g-opt" type="button" :class="{ on: store.videoSubtitle }"
          :title="store.videoSubtitle ? '合成时烧台词字幕（当前开）' : '合成时不烧字幕（默认关）'"
          @click="setVideoSubtitle(!store.videoSubtitle)"
        >字幕{{ store.videoSubtitle ? '开' : '关' }}</button>
        <button
          class="g-final" type="button"
          :class="{ ready: gate.boarded }"
          :disabled="!gate.boarded || finalizing"
          :title="gate.boarded ? '把已出片的片段拼成成片（声音/字幕按左侧设置）' : '先完成分镜再合成全片'"
          @click="composeAll"
        >
          <AppIcon name="film" /> {{ finalizing ? '合成中…' : '合成全片' }}
        </button>
        <a
          v-if="finalDownloadUrl" class="g-dl"
          :href="finalDownloadUrl" :download="finalDownloadName"
          :title="`下载合成好的整集成片（${finalDownloadName}）`"
        >
          <AppIcon name="download" /> 下载合集
        </a>
      </span>
    </nav>

    <!-- 出片队列：当前第几个、停在哪个阶段、等了多久、是否可能卡住 -->
    <section v-if="queue" class="queue" aria-label="出片队列">
      <div class="q-head">
        <div class="q-title-wrap">
          <span class="q-title">{{ queueTitle }}</span>
          <span class="q-stage" :class="{ warn: queue.stuck || queue.status === 'awaiting_approval' }">
            {{ queue.stage_label || '生成中' }}
          </span>
          <span class="q-sub">{{ queueSummary }}</span>
        </div>
        <span class="q-pct">{{ queuePercent }}%</span>
      </div>
      <div class="q-bar" role="progressbar" :aria-valuenow="queuePercent" aria-valuemin="0" aria-valuemax="100">
        <i :style="{ width: queuePercent + '%' }"></i>
      </div>
      <div v-if="queue.stuck" class="q-alert">
        <AppIcon name="warning" />
        <span>{{ queue.stuck_reason }}</span>
      </div>
      <p v-else-if="queue.current_job?.error_message" class="q-note">{{ queue.current_job.error_message }}</p>
      <div class="q-steps" role="list" aria-label="片段队列顺序">
        <button
          v-for="it in queueItems" :key="it.key"
          class="q-step" :class="[it.state, { clickable: !!it.card }]"
          type="button" role="listitem"
          :title="it.card ? `${queueShotLabel(it)} ${it.card.head.subject || ''} · ${it.label}` : `片段 · ${it.label}`"
          @click="jumpQueueItem(it)"
        >
          <span class="q-dot" aria-hidden="true"></span>
          <span class="q-step-name">{{ queueShotLabel(it) }}</span>
          <span class="q-step-state">{{ it.state === 'done' ? '✓' : it.label }}</span>
        </button>
      </div>
      <div class="q-actions">
        <span class="q-live">每 3 秒自动刷新</span>
        <template v-if="queue.status === 'awaiting_approval' && queue.id">
          <button class="q-btn" type="button" :disabled="queueBusy" @click="queueAction('reroll')">重出当前片段</button>
          <button class="q-btn primary" type="button" :disabled="queueBusy" @click="queueAction('approve')">继续下一片段</button>
        </template>
        <button
          v-if="queue.id"
          class="q-btn danger" :class="{ armed: armed['queue-abort'] }"
          type="button" :disabled="queueBusy"
          title="终止后不再自动提交后续片段，已生成的片段会保留"
          @click="abortQueue"
        >
          {{ armed['queue-abort'] ? '再点一次确认终止' : '终止批次' }}
        </button>
      </div>
    </section>

    <div v-if="loadError" class="cl-error">{{ loadError }}（点刷新重试）</div>

    <div v-else-if="!hasAny" class="cl-empty">
      <AppIcon name="film" />
      <p v-if="hasChatModel">还没有分镜——在对话里说「拆解镜头」。</p>
      <template v-else>
        <p>演示初稿已生成。配置模型后，可拆分镜并生成视频提示词。</p>
        <button class="ghost small" @click="store.showSettings = true">配置模型</button>
      </template>
    </div>

    <template v-else-if="ep">
      <div class="cl-body">
        <!-- 左：本集全部片段，一页摊开（提示词不用再逐个点开看） -->
        <section class="cards">
          <article
            v-for="c in ep.cards" :key="c.key"
            :id="`seg-${c.key}`"
            class="seg" :class="{ on: card && c.key === card.key }"
            @click="selectCard(c)"
          >
            <div class="sg-meta">
              <span class="sg-title">片段 {{ String(c.no).padStart(2, '0') }}</span>
              <span class="sg-sub">引用 {{ assetChipsOf(c).length }} 项资产 · 约 {{ groupTotal(c).toFixed(1) }} 秒 · {{ c.members.length }} 个分镜</span>
              <span class="badge" :class="videoBadge(c).cls" :title="jobHint(c)">{{ videoBadge(c).label }}</span>
            </div>

            <p v-if="latestJob(c.head.id)?.status === 'submission_unknown'" class="sg-sub">
              上次提交可能已被服务商接收并扣费，请先到服务商处核对。填写任务号前，请确认它属于本片段和当前账号；系统无法核实任务内容。
            </p>
            <div v-if="latestJob(c.head.id)?.status === 'submission_unknown'" @click.stop>
              <label>找到原任务后，填写服务商任务号：
                <input v-model="recoveryIds[latestJob(c.head.id).id]" maxlength="256" />
              </label>
              <button type="button" :disabled="recoveringJobs[latestJob(c.head.id).id]"
                @click="recoverVideoJob(latestJob(c.head.id))">查询原任务</button>
              <button type="button" :disabled="recoveringJobs[latestJob(c.head.id).id]"
                @click="releaseUnknownJob(latestJob(c.head.id))">已核对，解除占位</button>
            </div>

            <div class="chips">
              <button
                v-for="a in assetChipsOf(c)" :key="a.id"
                class="chip" type="button" :title="`${a.name}（${a.id}）`"
                @click.stop="store.assetPreview = a"
              >
                <img v-if="a.image" :src="a.image" :alt="a.name" />
                <span v-else class="chip-ph"><AppIcon :name="a.kind === 'location' ? 'folder' : 'user'" /></span>
                <span class="chip-name">{{ a.name }}</span>
              </button>
            </div>
            <div class="look-picks" @click.stop>
              <label v-for="cid in (sceneCharacters[c.head.scene_id] || []).filter(id => looksFor(id).length)" :key="cid">
                {{ characterName(cid) }} · 本场默认
                <select :value="lookSelections.scenes?.[c.head.scene_id]?.[cid] || `look_${cid}_base`"
                  @change="setSceneLook(c.head.scene_id, cid, $event.target.value)">
                  <option v-for="look in looksFor(cid)" :key="look.id" :value="look.id">{{ look.name }}</option>
                </select>
              </label>
            </div>

            <p v-if="sceneAnchorOf(c)" class="scene-line">
              本片段场景设定在：<AssetRefText :text="sceneAnchorOf(c)" />。
            </p>

            <div class="beats">
              <div v-for="(m, i) in c.members" :key="m.id" class="beat">
                <div class="beat-head" @click.stop>
                  <span class="beat-no" :title="m.id">分镜 {{ i + 1 }} · {{ m.id }}</span>
                  <select
                    class="dur-chip" :value="m.duration_sec"
                    :disabled="durBusy[m.id]"
                    title="时长（改动会建新版本）"
                    @change="setDuration(m, $event.target.value)"
                  >
                    <option v-for="d in DUR_OPTS" :key="d" :value="d">{{ d }}s</option>
                    <option v-if="!DUR_OPTS.includes(Number(m.duration_sec))" :value="m.duration_sec">
                      {{ m.duration_sec }}s
                    </option>
                  </select>
                </div>
                <div class="look-picks" @click.stop>
                  <label v-for="cid in (sceneCharacters[m.scene_id] || []).filter(id => looksFor(id).length)" :key="cid">
                    {{ characterName(cid) }}
                    <select :value="lookValue(m, cid)" @change="setLook(m, cid, $event.target.value)">
                      <option value="" disabled>选择造型</option>
                      <option v-for="look in looksFor(cid)" :key="look.id" :value="look.id">{{ look.name }}{{ look.image ? '' : '（无图）' }}</option>
                    </select>
                  </label>
                </div>
                <div
                  class="beat-prompt" title="点击编辑提示词"
                  @click.stop="openPromptEditor(c.head)"
                >
                  <AssetRefText :text="m.video_prompt || ''" />
                </div>
              </div>
            </div>

            <ul v-if="c.head.prompt_audit && c.head.prompt_audit.length" class="audits">
              <li v-for="(a, i) in c.head.prompt_audit" :key="i">
                <AppIcon name="warning" /> {{ a }}
              </li>
            </ul>

            <div class="acts" @click.stop>
              <button
                class="icon-btn" type="button"
                :class="{ danger: armed[`r:${c.key}`] }"
                :disabled="busy[`r:${c.key}`] || !shownPrompt(c.head)"
                :title="armed[`r:${c.key}`] ? '再点一次就真的重出（会提交新任务）' : '重出该片段'"
                @click="moneyAct(c, 'r', () => rerollShot(c.head.id))()"
              >
                <AppIcon name="refresh" />
              </button>
              <button
                class="small" type="button"
                :class="{ danger: armed[`s:${c.key}`] }"
                :disabled="busy[`s:${c.key}`] || !shownPrompt(c.head)"
                :title="armed[`s:${c.key}`] ? '再点一次确认提交' : '480P 快速验证'"
                @click="moneyAct(c, 's', () => submitSampleVideo(c.head))()"
              >
                <AppIcon name="sparkle" /> {{ busy[`s:${c.key}`] ? '提交中' : (armed[`s:${c.key}`] ? '确认出样片？' : '生成样片') }}
              </button>
              <button
                class="small primary" type="button"
                :class="{ danger: armed[`f:${c.key}`] }"
                :disabled="busy[`f:${c.key}`] || !shownPrompt(c.head)"
                :title="armed[`f:${c.key}`] ? '再点一次确认提交' : '提交正式出片'"
                @click="moneyAct(c, 'f', () => submitVideoJob(c.head))()"
              >
                <AppIcon name="send" /> {{ busy[`f:${c.key}`] ? '提交中' : (armed[`f:${c.key}`] ? '确认出成片？' : '生成成片') }}
              </button>
              <a
                v-if="clipDownloadUrl(c)"
                class="dl-action"
                :href="clipDownloadUrl(c)" :download="clipDownloadName(c)"
                :title="`下载片段 ${String(c.no).padStart(2, '0')}（${clipDownloadName(c)}）`"
              >
                <AppIcon name="download" /> 下载
              </a>
              <span class="acts-note">约 {{ groupTotal(c).toFixed(1) }} 秒 · 样片为 480P 快速验证</span>
            </div>
          </article>
          <p v-if="!ep.cards.length" class="cards-empty">这一集还没有片段。</p>
        </section>

        <!-- 右：整集连播播放器（即梦预览位） -->
        <aside class="viewer">
          <template v-if="clips.length">
            <video
              ref="videoEl"
              class="vp"
              :src="clips[idx].url"
              :muted="muted"
              playsinline
              preload="metadata"
              @loadedmetadata="onLoadedMetadata"
              @timeupdate="onTimeUpdate"
              @ended="onEnded"
            />
            <div class="vp-chapter">
              第 {{ ep ? ep.no : 1 }} 集 · 当前片段 {{ String(clips[idx].no).padStart(2, '0') }} · 连播 {{ clips.length }} 段
            </div>
            <div class="vp-bar">
              <button
                class="vp-play" type="button"
                :title="playing ? '暂停连播' : '播放连播'"
                :aria-label="playing ? '暂停连播' : '播放连播'"
                @click="togglePlay"
              >
                <AppIcon :name="playing ? 'pause' : 'play'" />
              </button>
              <div
                ref="scrubEl"
                class="vp-scrub" :class="{ dragging: scrubbing }"
                role="slider" tabindex="0"
                :aria-label="`播放进度 ${fmt(displayCur)} / ${fmt(totalSec)}`"
                :aria-valuemin="0" :aria-valuemax="Math.round(totalSec || 0)" :aria-valuenow="Math.round(displayCur)"
                title="点击或拖动调整播放进度"
                @pointerdown="onScrubDown"
                @pointermove="onScrubMove"
                @pointerup="finishScrub"
                @pointercancel="finishScrub"
                @keydown="onScrubKey"
              >
                <div class="vp-track">
                  <span class="fill" :style="{ width: displayPct + '%' }" />
                  <span
                    v-for="(c, i) in clips" :key="c.key"
                    class="tick"
                    :style="{ left: (segStart[i] / (totalSec || 1)) * 100 + '%' }"
                  />
                </div>
                <span class="vp-thumb" :style="{ left: displayPct + '%' }" />
              </div>
              <span class="vp-time mono">{{ fmt(displayCur) }} / {{ fmt(totalSec) }}</span>
              <a
                v-if="clips[idx].dl"
                class="vp-dl"
                :href="clips[idx].dl" :download="clips[idx].dlName"
                :title="`下载当前片段（${clips[idx].dlName}）`"
              >
                <AppIcon name="download" /> 下载
              </a>
              <button
                class="vp-mute" type="button"
                :title="muted ? '取消静音' : '静音'"
                :aria-label="muted ? '取消静音' : '静音'"
                @click="toggleMute"
              >
                <AppIcon :name="muted ? 'minus' : 'sound'" />
              </button>
            </div>
          </template>
          <div v-else class="vp-none">
            <AppIcon name="film" />
            <p>本集还没有已出片的片段。</p>
            <p class="dim">生成成片后，这里会把整集连着放出来。</p>
          </div>
        </aside>
      </div>

      <!-- 底部胶片条：点缩略图 = 滚到对应片段卡 + 连播跳位（可拖动横滚） -->
      <footer
        ref="stripEl" class="strip"
        @pointerdown="onStripDown" @pointermove="onStripMove"
        @pointerup="onStripUp" @pointerleave="onStripUp" @wheel="onStripWheel"
      >
        <button
          v-for="c in ep.cards" :key="c.key"
          class="strip-item" :class="{ on: card && c.key === card.key }"
          type="button" @click="selectCard(c)"
        >
          <span class="thumb">
            <video v-if="playableUrl(c)" :src="playableUrl(c) + '#t=0.1'" preload="metadata" muted playsinline />
            <AppIcon v-else name="film" />
          </span>
          <span class="strip-label">片段 {{ String(c.no).padStart(2, '0') }} · {{ groupTotal(c).toFixed(0) }}s</span>
        </button>
      </footer>
    </template>
  </div>
</template>

<style scoped>
.clips { display: flex; flex-direction: column; height: 100%; min-height: 0; }

.cl-head {
  display: flex; align-items: center; justify-content: space-between; gap: 10px;
  padding: 14px clamp(16px, 2vw, 24px); flex: none;
  border-bottom: 1px solid var(--line);
}
.crumb { display: flex; align-items: center; gap: 6px; min-width: 0; color: var(--muted); font-size: 13px; }
.crumb :deep(svg) { width: 11px; height: 11px; flex: none; }
.crumb-root { cursor: pointer; }
.crumb-root:hover { color: var(--ink); }
.ep-tabs { display: flex; gap: 2px; }
.ep-tab {
  border: none; background: transparent; color: var(--muted);
  font-size: 12.5px; padding: 3px 8px; border-radius: var(--radius-sm); cursor: pointer;
}
.ep-tab.on {
  color: var(--ink);
  background: var(--sel-bg);
  box-shadow: inset 0 -2px 0 var(--sel-bar);
}
.crumb-cur { color: var(--dim); }

/* ---- 分集总览 ---- */
.ep-overview { padding: 12px 16px; border-bottom: 1px solid var(--line); flex: none; }
.eo-head { display: flex; align-items: center; gap: 8px; }
.eo-title { font-size: 13px; font-weight: 600; }
.eo-sub { color: var(--muted); font-size: 12px; }
.eo-head button { margin-left: auto; }
.eo-grid {
  display: grid; grid-template-columns: repeat(auto-fill, minmax(230px, 1fr));
  gap: 10px; margin-top: 10px;
}
.eo-card {
  border: 1px solid var(--line); border-radius: var(--radius-md);
  background: var(--surface); padding: 10px 12px;
}
.eo-card.on { border-color: var(--sel-bar); box-shadow: inset 0 0 0 1px var(--sel-bar); }
.eo-card-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.eo-status {
  font-size: 11px; padding: 1px 7px; border-radius: 999px;
  border: 1px solid var(--line); color: var(--muted); white-space: nowrap;
}
.eo-status.ok { color: var(--ink); background: var(--surface-2); }
.eo-status.warn { color: var(--gold); border-color: currentColor; }
.eo-stats {
  display: flex; flex-wrap: wrap; gap: 4px 10px;
  color: var(--muted); font-size: 11.5px; margin-top: 6px;
}
.eo-bar {
  height: 3px; border-radius: 2px; background: var(--surface-2);
  margin: 8px 0; overflow: hidden;
}
.eo-bar i { display: block; height: 100%; background: var(--gold); transition: width .2s; }
.eo-actions { display: flex; flex-wrap: wrap; gap: 6px; }

.cl-error {
  margin: 12px 16px; padding: 8px 12px; border-radius: var(--radius-sm);
  border: 1px solid color-mix(in oklch, var(--bad) 45%, transparent);
  color: var(--bad); font-size: 12px; flex: none;
}
.cl-empty {
  flex: 1; display: flex; flex-direction: column; align-items: center; justify-content: center;
  gap: 10px; color: var(--muted);
}
.cl-empty :deep(svg) { width: 28px; height: 28px; }

/* ---- 出片流程闸门条 ---- */
.gate {
  display: flex; align-items: center; gap: 6px; flex-wrap: wrap;
  padding: 9px 16px; flex: none;
  border-bottom: 1px solid var(--line);
  background: color-mix(in oklch, var(--surface-2) 55%, transparent);
}
.g-step {
  display: inline-flex; align-items: center; gap: 7px;
  padding: 4px 10px; border-radius: var(--radius-full);
  border: none; background: rgba(255, 255, 255, .05);
  font-size: 12px; color: var(--muted);
}
.g-num {
  display: inline-grid; place-items: center;
  width: 16px; height: 16px; border-radius: 50%;
  border: 1px solid var(--line-strong);
  font-family: var(--mono); font-size: 10px; color: var(--dim);
}
.g-label { color: var(--ink); font-weight: 600; }
.g-note { font-size: 11px; color: var(--dim); }
.g-ic { font-size: 12px; flex: none; }
.g-step.done { background: rgba(255, 255, 255, .08); }
.g-step.done .g-ic { color: var(--ok); }
.g-step.done .g-note { color: var(--muted); }
.g-step.partial { background: color-mix(in oklch, var(--warn) 8%, transparent); }
.g-step.partial .g-note { color: var(--warn); }
.g-step.locked { opacity: .68; }
.g-step.locked .g-ic { color: var(--dim); }
.g-step.ready {
  background: rgba(255, 255, 255, .1);
}
.g-step.ready .g-ic { color: var(--ink); }
.g-step.ready .g-note { color: var(--ink); }
.g-sep { color: var(--dim); display: inline-flex; }
.g-sep :deep(svg) { width: 10px; height: 10px; }
.g-right { margin-left: auto; display: inline-flex; align-items: center; gap: 6px; flex: none; }
.g-opt {
  display: inline-flex; align-items: center;
  height: 26px; padding: 0 10px; border-radius: var(--radius-full);
  border: none; background: rgba(255, 255, 255, .06);
  color: var(--muted); font-size: 11.5px; cursor: pointer;
}
.g-opt select {
  appearance: none; border: none; background: transparent;
  color: inherit; font: inherit; padding: 0 14px 0 6px; cursor: pointer;
  background-image: linear-gradient(45deg, transparent 50%, var(--dim) 50%), linear-gradient(135deg, var(--dim) 50%, transparent 50%);
  background-position: calc(100% - 8px) 11px, calc(100% - 4px) 11px;
  background-size: 4px 4px; background-repeat: no-repeat;
}
.g-opt select option { background: var(--surface-2); color: var(--ink); }
.g-opt:has(select) { padding: 0 2px 0 4px; }
.g-opt:hover { color: var(--ink); background: rgba(255, 255, 255, .12); }
.g-opt.on { color: var(--ink); background: rgba(255, 255, 255, .12); }
.g-final {
  flex: none;
  display: inline-flex; align-items: center; gap: 6px;
  height: 26px; padding: 0 10px; border-radius: var(--radius-full);
  border: none; background: rgba(255, 255, 255, .06);
  color: var(--muted); font-size: 11.5px; cursor: pointer;
}
.g-final:hover:not(:disabled) { color: var(--ink); background: rgba(255, 255, 255, .12); }
.g-final:disabled { opacity: .45; cursor: not-allowed; }
.g-final.ready { color: var(--ink); background: rgba(255, 255, 255, .1); }
.g-final :deep(svg) { width: 12px; height: 12px; }
.g-dl {
  flex: none; display: inline-flex; align-items: center; gap: 6px;
  height: 26px; padding: 0 10px; border-radius: var(--radius-full);
  background: rgba(255, 255, 255, .1); color: var(--ink);
  text-decoration: none; font-size: 11.5px; white-space: nowrap;
}
.g-dl:hover { background: rgba(255, 255, 255, .16); color: var(--ink); }
.g-dl :deep(svg) { width: 12px; height: 12px; }

/* ---- 出片队列：位置 / 阶段 / 耗时 / 卡住提示 ---- */
.queue {
  flex: none;
  display: flex; flex-direction: column; gap: 8px;
  margin: 10px 16px 0; padding: 10px 12px 9px;
  border: 1px solid var(--line); border-radius: var(--radius-lg);
  background: var(--surface);
}
.q-head { display: flex; align-items: baseline; justify-content: space-between; gap: 10px; }
.q-title-wrap { display: flex; align-items: baseline; gap: 8px; flex-wrap: wrap; min-width: 0; }
.q-title { font-size: 13px; font-weight: 600; color: var(--ink); }
.q-stage {
  font-size: 11px; padding: 2px 7px; border-radius: var(--radius-full);
  background: color-mix(in oklch, var(--accent) 12%, transparent);
  color: var(--accent);
}
.q-stage.warn {
  background: color-mix(in oklch, var(--warn) 12%, transparent);
  color: var(--warn);
}
.q-sub { font-size: 11.5px; color: var(--muted); font-variant-numeric: tabular-nums; }
.q-pct { flex: none; font: 600 12px/1 var(--mono); color: var(--accent); }
.q-bar { height: 4px; border-radius: 999px; background: rgba(255, 255, 255, .07); overflow: hidden; }
.q-bar i {
  display: block; height: 100%; border-radius: inherit; background: var(--accent);
  transition: width 350ms var(--ease);
}
.q-alert {
  display: flex; align-items: flex-start; gap: 6px;
  padding: 6px 8px; border-radius: var(--radius-sm);
  background: color-mix(in oklch, var(--warn) 10%, transparent);
  color: var(--warn); font-size: 11.5px; line-height: 1.55;
}
.q-alert :deep(svg) { width: 12px; height: 12px; flex: none; margin-top: 2px; }
.q-note { margin: 0; font-size: 11.5px; line-height: 1.5; color: var(--muted); }
.q-steps { display: flex; flex-wrap: wrap; gap: 5px; }
.q-step {
  display: inline-flex; align-items: center; gap: 5px;
  padding: 3px 8px; border: none; border-radius: var(--radius-full);
  background: rgba(255, 255, 255, .05); color: var(--muted);
  font: inherit; font-size: 11px; cursor: default;
}
.q-step.clickable { cursor: pointer; }
.q-step.clickable:hover { background: rgba(255, 255, 255, .1); color: var(--ink); }
.q-dot { flex: none; width: 6px; height: 6px; border-radius: 50%; background: var(--dim); }
.q-step-name { font: 10.5px/1 var(--mono); color: var(--dim); }
.q-step-state { font-variant-numeric: tabular-nums; }
.q-step.done .q-dot { background: var(--ok); }
.q-step.done .q-step-state { color: var(--ok); }
.q-step.current, .q-step.active {
  background: color-mix(in oklch, var(--accent) 12%, transparent);
  color: var(--ink);
}
.q-step.current .q-dot, .q-step.active .q-dot {
  background: var(--accent); animation: queue-pulse 1.2s ease-in-out infinite;
}
.q-step.current .q-step-state, .q-step.active .q-step-state { color: var(--accent); }
.q-step.await {
  background: color-mix(in oklch, var(--warn) 10%, transparent);
  color: var(--ink);
}
.q-step.await .q-dot { background: var(--warn); }
.q-step.await .q-step-state { color: var(--warn); }
.q-step.waiting { opacity: .72; }
.q-actions { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.q-live { margin-right: auto; font-size: 10.5px; color: var(--dim); }
.q-btn {
  height: 24px; padding: 0 9px; border: none; border-radius: var(--radius-full);
  background: rgba(255, 255, 255, .06); color: var(--muted);
  font: inherit; font-size: 11.5px; cursor: pointer;
}
.q-btn:hover:not(:disabled) { background: rgba(255, 255, 255, .12); color: var(--ink); }
.q-btn:disabled { opacity: .5; cursor: not-allowed; }
.q-btn.primary { background: var(--accent); color: #fff; }
.q-btn.primary:hover:not(:disabled) { background: var(--accent); color: #fff; filter: brightness(1.08); }
.q-btn.danger { color: var(--warn); }
.q-btn.danger.armed {
  background: color-mix(in oklch, var(--bad, #e5484d) 18%, transparent);
  color: var(--bad, #e5484d);
}
@keyframes queue-pulse { 0%, 100% { opacity: 1; } 50% { opacity: .35; } }

.cl-body {
  flex: 1; min-height: 0;
  display: grid; grid-template-columns: minmax(0, 1fr) minmax(320px, 420px);
  gap: 14px; padding: 14px 16px; overflow: hidden;
}

/* ---- 左：本集全部片段（同页摊开） ---- */
.cards { overflow-y: auto; min-height: 0; display: flex; flex-direction: column; gap: 12px; }
.seg {
  background: var(--surface); border: 1px solid var(--line);
  border-radius: var(--radius-lg); padding: 16px 18px;
  scroll-margin-top: 8px;
  transition: border-color 160ms var(--ease), background-color 160ms var(--ease), box-shadow 160ms var(--ease);
}
.seg:not(.on):hover {
  border-color: var(--line-strong);
  background: color-mix(in oklch, var(--surface-2) 28%, var(--surface));
}
.seg.on {
  background: color-mix(in oklch, var(--accent) 4.5%, var(--surface));
  border-color: color-mix(in oklch, var(--accent) 46%, var(--line));
  box-shadow: 0 0 0 1px color-mix(in oklch, var(--accent) 14%, transparent),
              0 12px 30px -26px color-mix(in oklch, var(--accent) 70%, transparent);
}
.seg.on .sg-title::before {
  content: ''; display: inline-block; width: 6px; height: 6px; margin-right: 8px;
  border-radius: 50%; background: var(--accent); vertical-align: 2px;
  box-shadow: 0 0 0 3px color-mix(in oklch, var(--accent) 16%, transparent);
}
.sg-meta { display: flex; align-items: baseline; gap: 10px; flex-wrap: wrap; margin-bottom: 12px; }
.sg-title { font-size: 16px; font-weight: 700; color: var(--ink); }
.sg-sub { font-size: 11.5px; color: var(--muted); flex: 1; min-width: 160px; }
.badge {
  font-size: 11px; padding: 2px 8px; border-radius: var(--radius-full);
  border: 1px solid var(--line); color: var(--dim); flex: none;
}
.badge.ok { color: var(--ok); border-color: color-mix(in oklch, var(--ok) 40%, transparent); }
.badge.warn { color: var(--warn); border-color: color-mix(in oklch, var(--warn) 40%, transparent); }
.badge.bad { color: var(--bad); border-color: color-mix(in oklch, var(--bad) 40%, transparent); }

.chips { display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 12px; }
.chip {
  display: inline-flex; align-items: center; gap: 6px;
  padding: 3px 8px 3px 3px; border-radius: var(--radius-sm);
  border: none; background: rgba(255, 255, 255, .06);
  color: var(--ink); font-size: 11.5px; cursor: pointer;
}
.chip:hover { background: rgba(255, 255, 255, .12); }
.chip img { width: 22px; height: 22px; border-radius: 4px; object-fit: cover; }
.chip-ph {
  width: 22px; height: 22px; border-radius: 4px; display: grid; place-items: center;
  background: var(--panel); color: var(--muted);
}
.chip-ph :deep(svg) { width: 12px; height: 12px; }

.scene-line { margin: 0 0 12px; font-size: 12.5px; color: var(--muted); }

.beats { display: flex; flex-direction: column; gap: 12px; }
.beat { border-top: 1px dashed var(--line); padding-top: 10px; }
.beat-head { display: flex; align-items: center; gap: 8px; margin-bottom: 6px; }
.beat-no { font-size: 12.5px; font-weight: 600; color: var(--ink); }
.dur-chip {
  height: 22px; padding: 0 4px; border-radius: var(--radius-sm);
  border: 1px solid var(--line); background: var(--surface-2);
  color: var(--gold); font-size: 11.5px; font-family: var(--mono);
}
.beat-prompt {
  font-size: 12.5px; line-height: 1.7; color: var(--ink);
  cursor: text; border-radius: var(--radius-sm); padding: 4px 6px; margin: -4px -6px;
}
.beat-prompt:hover { background: color-mix(in oklch, var(--surface-2) 60%, transparent); }

.audits { list-style: none; margin: 12px 0 0; padding: 0; display: flex; flex-direction: column; gap: 4px; }
.audits li { display: flex; gap: 6px; align-items: baseline; font-size: 11.5px; color: var(--warn); }
.audits :deep(svg) { width: 11px; height: 11px; flex: none; transform: translateY(1px); }

.acts { display: flex; align-items: center; gap: 8px; margin-top: 16px; flex-wrap: wrap; }
.icon-btn {
  width: 30px; height: 28px; display: inline-grid; place-items: center;
  border: none; border-radius: var(--radius-sm);
  background: rgba(255, 255, 255, .06); color: var(--muted); cursor: pointer;
}
.icon-btn:hover { color: var(--ink); background: rgba(255, 255, 255, .12); }
.icon-btn:disabled, .acts button:disabled { opacity: .45; cursor: not-allowed; }
.acts button.danger { color: var(--bad); background: color-mix(in oklch, var(--bad) 14%, transparent); }
.dl-action {
  display: inline-flex; align-items: center; gap: 6px;
  padding: 4px 9px; border-radius: var(--radius-md);
  background: rgba(255, 255, 255, .06); color: var(--ink);
  font-size: 12px; text-decoration: none; white-space: nowrap;
}
.dl-action:hover { background: rgba(255, 255, 255, .12); color: var(--ink); }
.dl-action :deep(svg) { width: 12px; height: 12px; }
.acts-note { font-size: 11px; color: var(--dim); margin-left: auto; }
.cards-empty { padding: 24px; text-align: center; color: var(--dim); font-size: 12.5px; }

/* ---- 右：连播播放器 ---- */
.viewer {
  display: flex; flex-direction: column; gap: 8px; min-height: 0;
  background: var(--surface); border: 1px solid var(--line);
  border-radius: var(--radius-lg); padding: 12px;
  align-self: start; position: sticky; top: 0;
}
.vp { width: 100%; border-radius: var(--radius-md); background: #000; aspect-ratio: 16/9; object-fit: contain; }
.vp-chapter { font-size: 11.5px; color: var(--muted); }
.vp-bar { display: flex; align-items: center; gap: 8px; }
.vp-play, .vp-mute {
  width: 28px; height: 28px; flex: none; display: inline-grid; place-items: center;
  border: none; border-radius: var(--radius-sm);
  background: rgba(255, 255, 255, .06); color: var(--ink); cursor: pointer;
}
.vp-play:hover, .vp-mute:hover { background: rgba(255, 255, 255, .12); }
.vp-play :deep(svg), .vp-mute :deep(svg) { width: 12px; height: 12px; }
.vp-dl {
  flex: none; display: inline-flex; align-items: center; gap: 4px;
  height: 28px; padding: 0 8px; border-radius: var(--radius-sm);
  background: rgba(255, 255, 255, .06); color: var(--ink);
  font-size: 11px; text-decoration: none; white-space: nowrap;
}
.vp-dl:hover { background: rgba(255, 255, 255, .12); color: var(--ink); }
.vp-dl :deep(svg) { width: 12px; height: 12px; }
.vp-scrub {
  position: relative; flex: 1; height: 24px; display: flex; align-items: center;
  cursor: pointer; touch-action: none; user-select: none; border-radius: 6px;
}
.vp-scrub:focus-visible { outline: none; box-shadow: 0 0 0 2px var(--accent-soft); }
.vp-track {
  position: relative; width: 100%; height: 4px; border-radius: 999px;
  background: rgba(255, 255, 255, .12); overflow: hidden;
  transition: height 140ms var(--ease), background-color 140ms var(--ease);
}
.vp-scrub:hover .vp-track, .vp-scrub.dragging .vp-track {
  height: 6px; background: rgba(255, 255, 255, .16);
}
.vp-scrub .fill {
  position: absolute; inset: 0 auto 0 0; background: var(--accent); border-radius: inherit;
  transition: width 80ms linear;
}
.vp-scrub.dragging .fill { transition: none; }
.vp-scrub .tick { position: absolute; top: 0; bottom: 0; width: 1px; background: rgba(0, 0, 0, .42); }
.vp-thumb {
  position: absolute; top: 50%; width: 12px; height: 12px; margin-left: -6px;
  border-radius: 50%; background: #fff; pointer-events: none;
  box-shadow: 0 0 0 3px color-mix(in oklch, var(--accent) 28%, transparent), 0 2px 6px rgba(0, 0, 0, .4);
  transform: translateY(-50%) scale(.55); opacity: 0;
  transition: opacity 140ms var(--ease), transform 140ms var(--ease);
}
.vp-scrub:hover .vp-thumb, .vp-scrub.dragging .vp-thumb, .vp-scrub:focus-visible .vp-thumb {
  opacity: 1; transform: translateY(-50%) scale(1);
}
.vp-scrub.dragging { cursor: grabbing; }
.vp-time { font-size: 11px; color: var(--muted); flex: none; }
.vp-none {
  flex: 1; display: flex; flex-direction: column; align-items: center; justify-content: center;
  gap: 8px; color: var(--muted); text-align: center; padding: 20px;
}
.vp-none :deep(svg) { width: 26px; height: 26px; }
.vp-none .dim { color: var(--dim); font-size: 11.5px; }

/* ---- 底部胶片条（锚点导航，可拖动横滚） ---- */
.strip {
  flex: none; display: flex; gap: 10px; padding: 12px 16px;
  border-top: 1px solid var(--line);
  overflow-x: auto; scrollbar-width: thin;
  cursor: grab; user-select: none; touch-action: pan-y;
}
.strip:active { cursor: grabbing; }
.strip-item {
  position: relative; flex: none; display: flex; flex-direction: column; gap: 6px;
  padding: 6px; border-radius: 10px;
  border: none; background: transparent;
  color: var(--muted); font-size: 11.5px; cursor: pointer;
  transition: background-color 160ms var(--ease), color 160ms var(--ease);
}
.strip-item:hover { background: rgba(255, 255, 255, .045); }
.strip-item.on {
  background: transparent;
  color: var(--ink);
  box-shadow: none;
}
.strip-item.on .strip-label { color: var(--ink); font-weight: 600; }
.strip-item.on .thumb {
  box-shadow: 0 0 0 2px var(--accent), 0 0 0 4px color-mix(in oklch, var(--accent) 16%, transparent);
}
.strip-item:not(.on):hover .thumb { opacity: .9; }
.thumb {
  display: grid; place-items: center; width: 150px; height: 84px;
  border-radius: 6px; overflow: hidden; background: #000;
  transition: box-shadow 160ms var(--ease), opacity 160ms var(--ease);
}
.thumb video { width: 100%; height: 100%; object-fit: cover; pointer-events: none; }
.thumb :deep(svg) { width: 22px; height: 22px; color: var(--dim); }
.strip-label { white-space: nowrap; }
/* 双状态点：左=提示词批准态，右=出片态 */
/* 胶片条只保留缩略图与片段编号，不再叠状态小点 */

@media (max-width: 1100px) {
  .cl-body { grid-template-columns: minmax(0, 1fr); overflow-y: auto; }
  .viewer { min-height: 320px; }
}
</style>
