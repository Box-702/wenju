<script setup>
// =====================================================================
// ScriptView.vue —— 工作台·剧本页（对标即梦短剧工作室的剧本形态）
//
// 三个 tab（修改历史在左栏，见 ScriptHistoryPanel）：
//   01 设定   —— 结构化表单卡：集数/受众、核心梗、一句话故事、人物表、事件底线
//   02 分集大纲—— 每集一张卡 + 底部节拍条（该集事件画成等宽小段）
//   03 正文   —— 只读 screenplay 排版渲染 viewerScript（不再挂编辑器，改稿走对话）
//
// 数据来源全部走全局 store（storyPlan / viewerScript / versions / overview），
// 进视图时缺什么补什么；编剧笔记仍走 GET/PUT /projects/{pid}/notes，
// 停止输入 1.5s 后自动保存（基线文本比较逻辑原样保留）。
// =====================================================================

import { ref, computed, onMounted, onBeforeUnmount, watch } from 'vue'
import AppIcon from '../AppIcon.vue'
import { api } from '../../api'
import {
  store, notify, loadStoryPlan, loadViewer, toggleAgentPanel, exportVersion,
  selectScriptVersion, setCtxOpen,
} from '../../stores/app'

// 历史修改已迁去左栏（即梦「脚本修改历史」形态，随剧本页联动）——这里只剩三步。
const TABS = [
  { key: 'settings', num: '01', label: '设定' },
  { key: 'outline', num: '02', label: '分集大纲' },
  { key: 'text', num: '03', label: '正文' },
]
const tab = ref('settings')

// ---- 数据装载 ----
onMounted(async () => {
  if (!store.storyPlan) loadStoryPlan()
  if (!store.versions.length) loadViewer()
  loadNotes()
})
watch(() => store.pid, () => {
  notesLoaded.value = false  // 先关掉保存闸门：清空草稿不得触发自动保存
  notesDraft.value = ''
  loadNotes()
})

const sp = computed(() => store.storyPlan)
const vs = computed(() => store.viewerScript)
const vsMeta = computed(() => {
  const s = vs.value
  if (!s) return null
  return {
    logline: s.logline || '',
    genre: s.genre || '',
    audience: s.audience || '',
    synopsis: s.synopsis || '',
    characters: s.characters || [],
  }
})
const scriptChars = computed(() =>
  (vs.value?.characters || []).map((c) => ({
    ...c,
    roleLabel: roleLabel(c.role),
  })))
const episodeCount = computed(() => {
  const eps = new Set((vs.value?.scenes || []).map((s) => s.episode || 1))
  return eps.size
})
const hasChatModel = computed(() => store.modelInfo?.available === true)
const latestVersion = computed(() => store.versions?.[0] || null)
const viewedVersion = computed(() =>
  (store.versions || []).find((v) => v.id === store.viewerVersionId) || latestVersion.value)
const viewingHistory = computed(() =>
  !!store.viewerVersionId && !!latestVersion.value && store.viewerVersionId !== latestVersion.value.id)
const currentVersionId = computed(() => store.viewerVersionId || latestVersion.value?.id || '')
watch(() => store.viewerVersionId, (id) => {
  // 点历史版本直接切到正文看内容；回到最新版本时不强行跳 tab。
  if (id && latestVersion.value && id !== latestVersion.value.id) tab.value = 'text'
})
function fmtMinute(iso) {
  if (!iso) return ''
  const d = new Date(iso)
  if (isNaN(d)) return ''
  const p = (x) => String(x).padStart(2, '0')
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`
}
const exporting = ref('')
async function downloadScript(fmt) {
  const id = currentVersionId.value
  if (!id) {
    notify('还没有可下载的剧本版本', 'info')
    return
  }
  exporting.value = fmt
  try {
    await exportVersion(id, fmt)
    notify(`剧本已导出 ${String(fmt).toUpperCase()}`, 'success')
  } catch (e) {
    notify('导出失败：' + e.message, 'error')
  } finally {
    exporting.value = ''
  }
}

const subtitle = computed(() => {
  if (sp.value?.status === 'proposed') return '提案待确认'
  const n = store.overview?.scenes ?? store.viewerScript?.scenes?.length
  if (!n) return '剧本'
  return episodeCount.value > 1 ? `共 ${episodeCount.value} 集 · ${n} 场` : `共 ${n} 场`
})

// =====================================================================
// 01 设定
// =====================================================================

// ---- 目标受众：只存本地 state，改动不假装能落库 ----
const audience = ref('')
watch(sp, (v) => {
  const themes = v?.understanding?.themes || []
  audience.value = themes.length ? themes.join(' · ') : '大众（偏男频）'
}, { immediate: true })
function audienceChanged() {
  notify('设定编辑暂未接入后端', 'info')
}

// ---- 角色定位显示 ----
const ROLE_LABELS = {
  protagonist: '主角', lead: '主角', hero: '主角',
  antagonist: '反派', villain: '反派',
  supporting: '配角', minor: '配角',
}
function roleLabel(role) {
  if (!role) return '配角'
  return ROLE_LABELS[String(role).toLowerCase()] || role
}

// ---- 全部节拍文本拼接（事件底线判据 + 人物台词量共用底料） ----
const allBeats = computed(() =>
  (store.viewerScript?.scenes || []).flatMap((s) => s.beats || []))
const allBeatText = computed(() =>
  allBeats.value.map((b) => `${b.text || ''}${b.line || ''}`).join('\n'))

// ---- 人物表：storyPlan 角色 ∪ viewerScript 身份（头像 / 台词量） ----
const charRows = computed(() => {
  const list = sp.value?.understanding?.characters || []
  const vsChars = store.viewerScript?.characters || []
  return list.map((c) => {
    const vc = vsChars.find((x) => x.name === c.name || x.id === c.name) || null
    const id = vc?.id || ''
    const ref_ = id ? store.assetRefs[id] : null
    const lines = allBeats.value.filter(
      (b) => (id && b.speaker === id) || (c.name && b.speaker === c.name)).length
    return {
      name: c.name || vc?.name || '未命名',
      role: c.role || vc?.role || '',
      bio: c.bio || vc?.description || '',
      image: ref_?.image || '',
      lines,
    }
  })
})

// ---- 关键事件按集分组 ----
const eventGroups = computed(() => {
  const events = sp.value?.understanding?.events || []
  const map = new Map()
  for (const ev of events) {
    const ep = ev.episode == null ? '未分集' : `第 ${ev.episode} 集`
    if (!map.has(ep)) map.set(ep, [])
    map.get(ep).push(ev)
  }
  return [...map.entries()].map(([ep, list]) => ({ ep, list }))
})

// 「拍到了」判据：事件文本里最长的 2+ 字片段是否出现在正文节拍文本里（纯前端字符串包含）。
function longestFragment(text) {
  const parts = String(text || '').split(/[^0-9A-Za-z\u4e00-\u9fff]+/)
  let best = ''
  for (const p of parts) if (p.length >= 2 && p.length > best.length) best = p
  return best
}
function eventCovered(ev) {
  const frag = longestFragment(ev?.text)
  if (!frag) return false
  return allBeatText.value.includes(frag)
}

// =====================================================================
// 02 分集大纲
// =====================================================================
function eventsFor(epIndex) {
  return (sp.value?.understanding?.events || []).filter((e) => e.episode === epIndex)
}
function sceneCountFor(ep) {
  const byEp = (store.viewerScript?.scenes || []).filter((s) => s.episode === ep.index).length
  return byEp || ep.scenes_hint || 0
}

// =====================================================================
// 03 正文（只读 screenplay 排版）
// =====================================================================
const screenplay = computed(() => {
  const vs = store.viewerScript
  if (!vs) return []
  const idToName = {}
  for (const c of vs.characters || []) idToName[c.id] = c.name
  const locName = {}
  for (const l of vs.locations || []) locName[l.id] = l.name
  const localCounter = {}
  return (vs.scenes || []).map((s, i) => {
    const ep = s.episode ?? 1
    localCounter[ep] = (localCounter[ep] || 0) + 1
    const nameOf = (x) => idToName[x] || x || ''
    return {
      key: s.id || i,
      ep,
      localNo: localCounter[ep],
      slug: [s.interior_exterior, locName[s.location_id] || s.location_id, s.time]
        .filter(Boolean).join(' · '),
      cast: (s.characters || []).map(nameOf).join('、'),
      beats: (s.beats || []).map((b) => ({
        id: b.id,
        type: b.type,
        text: b.text || '',
        speaker: nameOf(b.speaker),
        emotion: b.emotion || '',
        line: b.line || '',
      })),
    }
  })
})
const totalChars = computed(() =>
  allBeats.value.reduce((n, b) => n + (b.text || '').length + (b.line || '').length, 0))

function goChat() {
  // 打开右侧 Agent 面板（若收起）并聚焦输入框——改稿在对话里说，不在这里编辑。
  if (!store.agentOpen) toggleAgentPanel()
  store.focusSeq += 1
  notify('在右侧对话里直接说改动需求即可', 'info')
}

function askPlanStory() {
  if (!store.agentOpen) toggleAgentPanel()
  store.draft = '读原文，做分集提案：先给我理解卡（内核/人物/关键事件），再给每集标题、钩子、目标时长。'
  store.draftSeq += 1
  notify('需求已放进对话输入框，发送后生成分集大纲', 'info')
}

function askConfirmPlan() {
  if (!store.agentOpen) toggleAgentPanel()
  store.draft = '我确认这套分集提案，请确认后按提案生成剧本。'
  store.draftSeq += 1
  notify('已把确认需求放进对话输入框', 'info')
}

function prepareAssets() {
  // 剧本确认后的下一步：只把需求放进对话输入框，让 Agent 先列清单和费用，
  // 用户确认后才真正生成（D-43：模型只发起，用户确认才花钱）。
  if (!store.agentOpen) toggleAgentPanel()
  store.draft = '剧本已确认。请根据当前剧本，先列出要生成的角色定妆照、场景图和音色清单，以及会生成多少张图/多少秒；我确认后再生成。'
  store.draftSeq += 1
  notify('需求已放进对话输入框，确认清单后再发送', 'info')
}

// =====================================================================
// 编剧笔记（设定 tab 底部，自动保存）
// 与「基线文本」比较：回填/切项目带来的赋值不等于用户改动，只有
// 真正偏离基线的编辑才调度保存——比首帧标记更稳（不怕 watch flush 时序）。
// =====================================================================
const notesDraft = ref('')
const notesBaseline = ref('')
const notesLoaded = ref(false)
const notesStatus = ref('')   // '' | 'saving' | 'saved' | 'error'
let notesTimer = null

async function loadNotes() {
  notesLoaded.value = false
  if (!store.pid) return
  try {
    const r = await api(`/projects/${store.pid}/notes`)
    notesBaseline.value = r.notes || ''
    notesDraft.value = notesBaseline.value
    notesLoaded.value = true
  } catch {
    notesLoaded.value = false  // 接口不可用时整块隐藏，不影响页面其余部分
  }
}

watch(notesDraft, (v) => {
  clearTimeout(notesTimer)
  if (v === notesBaseline.value) return
  if (!store.pid || !notesLoaded.value) return
  notesTimer = setTimeout(saveNotes, 1500)
})

async function saveNotes() {
  notesStatus.value = 'saving'
  const target = notesDraft.value
  try {
    await api(`/projects/${store.pid}/notes`, 'PUT', { notes: target })
    notesBaseline.value = target
    notesStatus.value = 'saved'
    setTimeout(() => { notesStatus.value = '' }, 2000)
  } catch (e) {
    notesStatus.value = 'error'
    notify(`笔记保存失败：${e.message}`)
  }
}

onBeforeUnmount(() => {
  clearTimeout(notesTimer)
})

</script>

<template>
  <div class="script-view">
    <!-- 标题行 -->
    <div class="sv-head">
      <div class="sv-title-row">
        <h2 class="sv-title">剧本</h2>
        <span class="sv-sub">{{ subtitle }}</span>
        <button
          class="sv-hist-btn ghost small" type="button"
          :class="{ on: store.ctxOpen }"
          :title="store.ctxOpen ? '收起脚本修改历史' : '展开脚本修改历史'"
          @click="setCtxOpen(!store.ctxOpen)"
        >
          <AppIcon name="panel" /> {{ store.ctxOpen ? '收起历史' : '修改历史' }}
        </button>
      </div>
      <div class="sv-tabs seg-tabs">
        <button
          v-for="t in TABS" :key="t.key"
          :class="['seg-tab', { active: tab === t.key }]"
          @click="tab = t.key"
        >
          <span class="seg-num">{{ t.num }}</span>{{ t.label }}
        </button>
      </div>
    </div>

    <div class="sv-body">
      <!-- 正在查看历史版本：内容切到所选版本，明确标出与当前生效版本的区别 -->
      <div v-if="viewingHistory && viewedVersion" class="history-banner" role="status">
        <div class="hb-info">
          <strong>正在查看历史版本 {{ String(viewedVersion.id).slice(-6) }}</strong>
          <span>{{ viewedVersion.label || '未命名版本' }} · {{ fmtMinute(viewedVersion.created_at) }}</span>
          <span class="hb-note">只读预览；设定/分集大纲仍是当前作品内容，正文显示这一版。</span>
        </div>
        <button class="ghost small" type="button" @click="selectScriptVersion(latestVersion.id)">
          回到最新版本
        </button>
      </div>
      <!-- ============ 01 设定 ============ -->
      <template v-if="tab === 'settings'">
        <div v-if="!sp && !vsMeta" class="sv-empty">
          <AppIcon name="edit" class="empty-ic" />
          <p v-if="hasChatModel">还没有故事提案——在对话里说「读原文做分集提案」</p>
          <template v-else>
            <p>这是演示初稿。配置模型后，可继续生成分集提案并拆分镜。</p>
            <button class="ghost small" @click="store.showSettings = true">配置模型</button>
          </template>
        </div>

        <!-- 没有故事提案、但已有剧本：用剧本本身撑起「故事设定」 -->
        <template v-else-if="!sp">
          <div class="sv-grid2">
            <div class="field-card">
              <span class="field-label">集数</span>
              <div class="field-num">{{ episodeCount }}</div>
              <span class="field-note">按场号统计</span>
            </div>
            <div class="field-card">
              <span class="field-label">目标受众</span>
              <div class="field-num">{{ vsMeta.audience || '大众' }}</div>
              <span class="field-note">剧本生成时的设定</span>
            </div>
          </div>
          <section class="card">
            <h3 class="card-title">一句话故事</h3>
            <p class="oneliner">{{ vsMeta.logline || '（剧本没有写一句话故事）' }}</p>
          </section>
          <section v-if="vsMeta.genre" class="card">
            <h3 class="card-title">故事类型</h3>
            <p class="big-text">{{ vsMeta.genre }}</p>
          </section>
          <section v-if="vsMeta.synopsis" class="card">
            <h3 class="card-title">故事梗概</h3>
            <p class="big-text">{{ vsMeta.synopsis }}</p>
          </section>
          <section class="card">
            <h3 class="card-title">人物小传</h3>
            <div v-if="scriptChars.length" class="char-bios">
              <div v-for="c in scriptChars" :key="c.id" class="char-bio">
                <div class="cb-head">
                  <strong>{{ c.name }}</strong>
                  <span>{{ c.roleLabel }}</span>
                  <span v-if="c.tags" class="cb-tag">{{ c.tags }}</span>
                </div>
                <p v-if="c.visual"><b>视觉形象</b>{{ c.visual }}</p>
                <p v-if="c.background"><b>身份背景</b>{{ c.background }}</p>
                <p v-if="c.history"><b>成长经历</b>{{ c.history }}</p>
                <p v-if="c.personality"><b>性格</b>{{ c.personality }}</p>
                <p v-if="c.relationships"><b>关系</b>{{ c.relationships }}</p>
                <p v-if="c.arc"><b>弧线</b>{{ c.arc }}</p>
                <p v-if="!c.visual && !c.background && !c.personality && c.description">
                  <b>设定</b>{{ c.description }}
                </p>
              </div>
            </div>
            <p v-else class="muted-line">剧本里还没有人物</p>
          </section>
        </template>

        <template v-else>
          <div v-if="sp.status === 'proposed'" class="tip-bar">
            <AppIcon name="warning" />
            <span>提案待确认——在右侧对话回复确认</span>
          </div>

          <!-- 顶部两列：集数 / 目标受众 -->
          <div class="sv-grid2">
            <div class="field-card">
              <span class="field-label">集数</span>
              <div class="field-num">{{ (sp.episodes || []).length }}</div>
              <span class="field-note">由分集提案确定</span>
            </div>
            <div class="field-card">
              <span class="field-label">目标受众</span>
              <input
                v-model="audience"
                class="field-input"
                @change="audienceChanged"
              />
              <span class="field-note">本地草稿，暂未接入后端</span>
            </div>
          </div>

          <!-- 核心梗 -->
          <section class="card">
            <h3 class="card-title">核心梗</h3>
            <p v-if="sp.understanding?.core_conflict" class="big-text">{{ sp.understanding.core_conflict }}</p>
            <p v-if="sp.understanding?.logline" class="big-text alt">{{ sp.understanding.logline }}</p>
            <p v-if="!sp.understanding?.core_conflict && !sp.understanding?.logline"
               class="muted-line">提案里还没有核心梗信息</p>
          </section>

          <!-- 一句话故事 -->
          <section class="card">
            <h3 class="card-title">一句话故事</h3>
            <p v-if="sp.understanding?.logline" class="oneliner">{{ sp.understanding.logline }}</p>
            <p v-else class="muted-line">提案里还没有 logline</p>
          </section>

          <!-- 人物表 -->
          <section class="card">
            <h3 class="card-title">人物</h3>
            <div v-if="charRows.length" class="char-table">
              <div v-for="(c, i) in charRows" :key="c.name + i" class="char-row">
                <span class="avatar">
                  <img v-if="c.image" :src="c.image" :alt="c.name" />
                  <AppIcon v-else name="user" />
                </span>
                <span class="c-name">{{ c.name }}</span>
                <span class="c-role">{{ roleLabel(c.role) }}</span>
                <span class="c-bio">{{ c.bio }}</span>
                <span class="c-lines" :title="'正文里该角色的台词节页数'">{{ c.lines }} 句台词</span>
              </div>
            </div>
            <p v-else class="muted-line">提案里暂无人物</p>
          </section>

          <!-- 事件底线 -->
          <section class="card">
            <h3 class="card-title">事件底线</h3>
            <div v-if="eventGroups.length" class="events">
              <div v-for="g in eventGroups" :key="g.ep" class="event-group">
                <div class="eg-title">{{ g.ep }}</div>
                <div v-for="ev in g.list" :key="ev.id" class="event-row">
                  <span class="ev-id">{{ ev.id }}</span>
                  <span class="ev-text">{{ ev.text }}</span>
                  <span :class="['ev-cover', { hit: eventCovered(ev) }]">
                    <AppIcon v-if="eventCovered(ev)" name="check" />
                    {{ eventCovered(ev) ? '拍到了' : '未落剧本' }}
                  </span>
                </div>
              </div>
            </div>
            <p v-else class="muted-line">提案里暂无关键事件</p>
          </section>

          <!-- 编剧笔记 -->
          <section v-if="notesLoaded" class="card">
            <h3 class="card-title">
              编剧笔记
              <span v-if="notesStatus" class="notes-status">
                {{ notesStatus === 'saving' ? '保存中…' : notesStatus === 'saved' ? '已保存' : '保存失败' }}
              </span>
            </h3>
            <textarea
              v-model="notesDraft"
              class="notes-area"
              rows="6"
              placeholder="记一些贯穿全片的设定、口头禅、伏笔约定——停止输入后自动保存"
            ></textarea>
          </section>
        </template>
      </template>

      <!-- ============ 02 分集大纲 ============ -->
      <template v-else-if="tab === 'outline'">
        <div v-if="!sp" class="sv-empty">
          <AppIcon name="edit" class="empty-ic" />
          <p>还没有分集提案——先让 Agent 读原文做提案，再写剧本</p>
          <button class="primary small" @click="askPlanStory">生成分集提案</button>
        </div>
        <div v-else-if="!(sp.episodes || []).length" class="sv-empty">
          <p>提案里还没有分集条目</p>
        </div>
        <template v-else>
          <div v-if="sp.status !== 'confirmed'" class="plan-banner">
            <span>提案待确认：确认后生成剧本会按集扩写，关键事件清单不会丢。</span>
            <button class="ghost small" @click="askConfirmPlan">确认这套分集</button>
          </div>
          <div class="eps">
            <section v-for="ep in sp.episodes" :key="ep.index" class="card ep-card">
              <div class="ep-head">
                <span class="ep-num">{{ String(ep.index).padStart(2, '0') }}</span>
                <h3 class="ep-title">第 {{ ep.index }} 集《{{ ep.title }}》</h3>
              </div>
              <p v-if="ep.hook" class="ep-hook">{{ ep.hook }}</p>
              <div class="ep-meta">
                <span v-if="ep.target_sec">约 {{ ep.target_sec }} 秒</span>
                <span>{{ eventsFor(ep.index).length }} 个关键事件</span>
                <span v-if="sceneCountFor(ep)">约 {{ sceneCountFor(ep) }} 场</span>
              </div>
              <!-- 节拍条：该集事件画成等宽小段 -->
              <div v-if="eventsFor(ep.index).length" class="beat-bar">
                <span
                  v-for="ev in eventsFor(ep.index)" :key="ev.id"
                  class="beat-seg" :title="ev.text"
                ></span>
              </div>
            </section>
          </div>
        </template>
      </template>

      <!-- ============ 03 正文 ============ -->
      <template v-else-if="tab === 'text'">
        <div v-if="!screenplay.length" class="sv-empty">
          <p v-if="hasChatModel">还没有剧本正文——在对话里说「按提案写第 1 集剧本」</p>
          <template v-else>
            <p>配置模型后，可根据分集提案生成正式剧本。</p>
            <button class="ghost small" @click="store.showSettings = true">配置模型</button>
          </template>
        </div>
        <template v-else>
          <div class="sp-toolbar">
            <span class="sp-count">共 {{ screenplay.length }} 场 · {{ totalChars }} 字</span>
            <div class="sp-actions">
              <button class="ghost small" :disabled="!currentVersionId || !!exporting"
                      @click="downloadScript('txt')">
                {{ exporting === 'txt' ? '导出中…' : '下载 TXT' }}
              </button>
              <button class="ghost small" :disabled="!currentVersionId || !!exporting"
                      @click="downloadScript('docx')">
                {{ exporting === 'docx' ? '导出中…' : '下载 DOCX' }}
              </button>
              <button v-if="!viewingHistory" class="primary small" @click="prepareAssets">下一步：生成资产</button>
              <button v-if="!viewingHistory" class="ghost small" @click="goChat">去对话里改</button>
            </div>
          </div>
          <div class="sp-page">
            <section v-for="sc in screenplay" :key="sc.key" class="sp-scene">
              <div class="sp-head">场 {{ sc.ep }}-{{ sc.localNo }}</div>
              <div v-if="sc.slug" class="sp-slug">{{ sc.slug }}</div>
              <div v-if="sc.cast" class="sp-cast">出场人物：{{ sc.cast }}</div>
              <div v-for="b in sc.beats" :key="b.id" class="sp-line">
                <template v-if="b.type === 'dialogue'">
                  <strong class="sp-speaker">{{ b.speaker }}</strong>
                  <span v-if="b.emotion" class="sp-emo">（{{ b.emotion }}）</span>
                  <span class="sp-dialogue">：{{ b.line }}</span>
                </template>
                <template v-else-if="b.type === 'os'">
                  <strong class="sp-speaker">{{ b.speaker }}</strong>
                  <span class="sp-emo">（内心OS）</span>
                  <span class="sp-dialogue">：{{ b.line }}</span>
                </template>
                <template v-else-if="b.type === 'flashback'">
                  <span class="sp-tag">【闪回】</span><span>{{ b.text }}</span>
                </template>
                <template v-else-if="b.type === 'sound'">
                  <span class="sp-tag">【音效】</span><span>{{ b.text }}</span>
                </template>
                <template v-else-if="b.type === 'subtitle'">
                  <span class="sp-tag">【字幕】</span><span>{{ b.text }}</span>
                </template>
                <template v-else-if="b.type === 'card'">
                  <span class="sp-tag">【卡点】</span><span>{{ b.text }}</span>
                </template>
                <template v-else>
                  <span class="sp-tri">△</span><span>{{ b.text }}</span>
                </template>
              </div>
            </section>
          </div>
        </template>
      </template>

    </div>
  </div>
</template>

<style scoped>
.script-view {
  display: flex; flex-direction: column;
  min-height: 0; height: 100%; overflow: hidden;
  background: transparent;
}

/* ---- 标题行 ---- */
.sv-head {
  flex: none;
  padding: 28px clamp(22px, 3vw, 36px) 0;
}
.sv-title-row { display: flex; align-items: center; gap: 0; min-width: 0; }
.sv-title {
  margin: 0; font-size: 26px; font-weight: 600; letter-spacing: -.01em; color: var(--ink);
  display: inline;
}
.sv-sub {
  margin-left: 12px; font-size: 13px; color: var(--muted);
}
.sv-hist-btn { margin-left: auto; }
.sv-hist-btn :deep(svg) { width: 13px; height: 13px; }
.sv-hist-btn.on { color: var(--ink); background: var(--sel-bg); }
.sv-tabs { margin-top: 16px; }

/* ---- 历史版本预览条 ---- */
.history-banner {
  display: flex; align-items: center; gap: 12px;
  margin-bottom: var(--space-4); padding: 10px 12px;
  border: 1px solid var(--line); border-radius: var(--radius-md);
  background: var(--surface-2);
}
.hb-info { display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 10px; min-width: 0; flex: 1; }
.hb-info strong { font-size: var(--fs-sm); color: var(--ink); font-weight: 600; }
.hb-info span { font-size: var(--fs-xs); color: var(--muted); }
.hb-note { color: var(--dim) !important; }

/* ---- 内容滚动区 ---- */
.sv-body {
  flex: 1; min-height: 0; overflow-y: auto;
  padding: 16px clamp(22px, 3vw, 36px) 48px;
}

/* ---- 提示条 ---- */
.tip-bar {
  display: flex; align-items: center; gap: var(--space-2);
  background: rgba(224, 168, 79, .08); color: var(--ink);
  border: 1px solid rgba(224, 168, 79, .28); border-radius: var(--radius-md);
  padding: 9px 12px;
  font-size: var(--fs-sm); margin-bottom: var(--space-4);
}
.tip-bar svg { width: 1em; height: 1em; color: var(--warn); flex: none; }

/* ---- 通用卡片 ---- */
.card {
  background: var(--surface); border: 1px solid var(--line);
  border-radius: var(--radius-lg);
  padding: var(--space-4) var(--space-5);
  margin-bottom: var(--space-4);
}
.card-title {
  margin: 0 0 var(--space-3);
  font-size: var(--fs-sm); font-weight: 600; color: var(--ink);
  display: flex; align-items: center; gap: var(--space-2);
}

/* ---- 设定：顶部两列字段卡 ---- */
.sv-grid2 {
  display: grid; grid-template-columns: 1fr 1fr; gap: var(--space-4);
  margin-bottom: var(--space-4);
}
.field-card {
  background: var(--surface); border: 1px solid var(--line);
  border-radius: var(--radius-lg);
  padding: var(--space-3) var(--space-4);
  display: flex; flex-direction: column; gap: var(--space-2);
}
.field-label { font-size: var(--fs-xs); color: var(--muted); }
.field-num {
  font: 600 var(--fs-xl)/1 var(--mono); color: var(--ink);
  background: var(--surface-2); border: 1px solid var(--line);
  border-radius: var(--radius-md); padding: var(--space-2) var(--space-3);
}
.field-input {
  background: var(--surface-2); color: var(--ink);
  border: 1px solid var(--line); border-radius: var(--radius-md);
  padding: var(--space-2) var(--space-3); font-size: var(--fs-sm); font-family: inherit;
}
.field-input:focus { outline: none; border-color: var(--line-strong); }
.field-note { font-size: var(--fs-xs); color: var(--dim); }

/* ---- 设定：大字卡 ---- */
.big-text {
  margin: 0 0 var(--space-3);
  font-size: var(--fs-lg); line-height: 1.7; color: var(--ink);
}
.big-text.alt { font-size: var(--fs-md); color: var(--muted); margin-bottom: 0; }
.oneliner {
  margin: 0;
  font-size: var(--fs-lg); line-height: 1.7; color: var(--ink);
}

/* ---- 设定：人物表 ---- */
.char-table { display: flex; flex-direction: column; }
.char-row {
  display: grid;
  grid-template-columns: 32px 78px 92px 1fr auto;
  align-items: center; gap: var(--space-3);
  padding: var(--space-2) 0;
  border-bottom: 1px dashed var(--line);
}
.char-row:last-child { border-bottom: none; }
.avatar {
  width: 32px; height: 32px; border-radius: var(--radius-md);
  background: var(--surface-2); border: 1px solid var(--line);
  display: grid; place-items: center; overflow: hidden;
  color: var(--dim); font-size: var(--fs-sm);
}
.avatar svg { width: 1em; height: 1em; }
.avatar img { width: 100%; height: 100%; object-fit: cover; }
.c-name { font-size: var(--fs-sm); font-weight: 600; color: var(--ink); }
.c-role {
  font-size: var(--fs-xs); color: var(--accent); text-align: center;
  background: var(--accent-soft); border: none; border-radius: 5px;
  padding: 2px 6px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
}
.c-bio {
  font-size: var(--fs-sm); color: var(--muted); line-height: 1.5;
  overflow: hidden; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical;
}
.c-lines { font: 400 var(--fs-xs)/1 var(--mono); color: var(--dim); flex: none; }

/* ---- 设定：事件底线 ---- */
.events { display: flex; flex-direction: column; gap: var(--space-3); }
.eg-title { font-size: var(--fs-xs); color: var(--muted); margin-bottom: var(--space-1); }
.event-row {
  display: flex; align-items: baseline; gap: var(--space-2);
  padding: 3px 0; font-size: var(--fs-sm);
}
.ev-id {
  flex: none; font: 500 var(--fs-xs)/1.8 var(--mono); color: var(--dim);
  background: var(--surface-2); border-radius: var(--radius-sm); padding: 0 6px;
}
.ev-text { color: var(--ink); line-height: 1.6; }
.ev-cover {
  flex: none; margin-left: auto; display: inline-flex; align-items: center; gap: 4px;
  font-size: var(--fs-xs); border-radius: 999px; padding: 1px 8px;
  border: 1px solid var(--line); color: var(--dim); background: var(--surface-2);
}
.ev-cover.hit { color: var(--gold); border-color: var(--gold); background: var(--gold-soft); }
.ev-cover svg { width: .9em; height: .9em; }

/* ---- 编剧笔记 ---- */
.notes-status { font-size: var(--fs-xs); font-weight: 400; color: var(--muted); }
.notes-area {
  width: 100%; box-sizing: border-box; resize: vertical;
  background: var(--surface-2); color: var(--ink);
  border: 1px solid var(--line); border-radius: var(--radius-md);
  padding: var(--space-3); font-size: var(--fs-sm); line-height: 1.6;
  font-family: inherit;
}
.notes-area:focus { outline: none; border-color: var(--line-strong); }

/* ---- 分集大纲 ---- */
.plan-banner {
  display: flex; align-items: center; gap: 10px;
  margin-bottom: var(--space-3); padding: 9px 12px;
  border: 1px solid color-mix(in oklch, var(--warn) 38%, var(--line));
  border-radius: var(--radius-md);
  background: color-mix(in oklch, var(--warn) 6%, transparent);
  color: var(--muted); font-size: 12px;
}
.plan-banner span { flex: 1; }
.eps { display: flex; flex-direction: column; }
.ep-card { position: relative; }
.ep-head { display: flex; align-items: baseline; gap: var(--space-3); margin-bottom: var(--space-2); }
.ep-num { font: 700 var(--fs-xs) var(--mono); color: var(--gold); letter-spacing: .08em; }
.ep-title { margin: 0; font-size: var(--fs-md); font-weight: 600; color: var(--ink); }
.ep-hook { margin: 0 0 var(--space-3); font-size: var(--fs-sm); color: var(--muted); line-height: 1.6; }
.ep-meta { display: flex; flex-wrap: wrap; gap: var(--space-2) var(--space-4); font-size: var(--fs-xs); color: var(--dim); }
.beat-bar {
  display: flex; gap: 2px; height: 12px; margin-top: var(--space-3);
  border-radius: var(--radius-sm); overflow: hidden;
}
.beat-seg {
  flex: 1; background: var(--surface-2); border: 1px solid var(--line);
  border-radius: 3px; cursor: default; transition: background .12s, border-color .12s;
}
.beat-seg:hover { background: var(--gold-soft); border-color: var(--gold); }

/* ---- 正文（screenplay 排版） ---- */
.sp-toolbar {
  display: flex; align-items: center; justify-content: space-between; gap: var(--space-3);
  margin-bottom: var(--space-3);
}
.sp-count { font-size: var(--fs-xs); color: var(--muted); font-family: var(--mono); }
.sp-actions { display: flex; align-items: center; gap: var(--space-2); }
.sp-page {
  background: var(--surface); border: 1px solid var(--line);
  border-radius: var(--radius-lg);
  padding: var(--space-5) var(--space-6);
  font-family: var(--mono);
  font-size: var(--fs-md); line-height: 1.7; color: var(--ink);
}
.sp-scene { padding-bottom: var(--space-4); }
.sp-scene + .sp-scene {
  border-top: 1px dashed var(--line);
  padding-top: var(--space-4); margin-top: var(--space-2);
}
.sp-head { font-weight: 700; color: var(--ink); margin-bottom: 2px; }
.sp-slug { color: var(--muted); }
.sp-cast { color: var(--dim); margin-bottom: var(--space-2); }
.sp-line { margin: 2px 0; white-space: pre-wrap; }
.sp-tri { color: var(--gold); margin-right: 6px; }
.sp-speaker { font-weight: 700; color: var(--ink); }
.sp-emo { color: var(--muted); font-style: italic; }
.sp-dialogue { color: var(--ink); }
.sp-tag { color: var(--gold); font-weight: 700; margin-right: 6px; }

/* ---- 人物小传（剧本自带、无故事提案时） ---- */
.char-bios { display: flex; flex-direction: column; gap: var(--space-3); }
.char-bio { border-top: 1px dashed var(--line); padding-top: var(--space-2); }
.char-bio:first-child { border-top: none; padding-top: 0; }
.cb-head { display: flex; align-items: center; gap: var(--space-2); margin-bottom: 2px; }
.cb-head strong { color: var(--ink); }
.cb-head span { font-size: var(--fs-xs); color: var(--muted); }
.cb-tag {
  background: var(--surface-2); border: 1px solid var(--line);
  border-radius: 999px; padding: 1px 8px;
}
.char-bio p {
  margin: 2px 0; font-size: var(--fs-sm); color: var(--muted);
  line-height: 1.7; white-space: pre-wrap;
}
.char-bio p b { color: var(--ink); font-weight: 600; margin-right: 6px; }

/* ---- 历史修改 ---- */
.hist { display: flex; flex-direction: column; gap: var(--space-2); }
.hist-row {
  background: var(--surface); border: 1px solid var(--line);
  border-radius: var(--radius-md); overflow: hidden;
}
.hist-sum {
  display: flex; align-items: center; justify-content: space-between; gap: var(--space-3);
  padding: var(--space-3) var(--space-4);
  cursor: pointer; list-style: none;
}
.hist-sum::-webkit-details-marker { display: none; }
.hist-sum:hover { background: var(--surface-2); }
.hist-main { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
.hist-label { font-size: var(--fs-sm); color: var(--ink); }
.hist-sub { font-size: var(--fs-xs); color: var(--dim); font-family: var(--mono); }
.hist-notes {
  margin: 0; padding: var(--space-3) var(--space-4) var(--space-4);
  font-size: var(--fs-sm); color: var(--muted); line-height: 1.7;
  white-space: pre-wrap; border-top: 1px dashed var(--line);
}
.badge {
  flex: none; font-size: var(--fs-xs); color: var(--muted);
  background: var(--surface-2); border: 1px solid var(--line);
  border-radius: 999px; padding: 2px 8px;
}

/* ---- 空态 ---- */
.sv-empty {
  display: grid; place-items: center; justify-items: center;
  min-height: 220px; color: var(--muted); font-size: var(--fs-sm);
  text-align: center; gap: var(--space-2);
}
.empty-ic { font-size: var(--fs-display); color: var(--dim); }
.empty-ic svg { width: 1em; height: 1em; }
.muted-line { margin: 0; font-size: var(--fs-sm); color: var(--dim); }
</style>
