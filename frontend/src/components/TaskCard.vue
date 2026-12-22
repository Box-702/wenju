<template>
  <div class="tc" :class="{ done: terminal }">
    <button class="tc-head" type="button" :aria-expanded="open" @click="open = !open">
      <span class="tc-icon" :class="stateClass" aria-hidden="true">
        <span v-if="state === 'running'" class="tc-spin"></span>
        <template v-else-if="state === 'done'">✓</template>
        <template v-else-if="state === 'failed'">!</template>
        <template v-else>·</template>
      </span>
      <span class="tc-name">{{ title }}</span>
      <span class="tc-state">{{ stateLabel }}</span>
      <span class="tc-toggle">{{ open ? '收起' : '详情' }}</span>
    </button>

    <div v-if="open" class="tc-body">
      <ol v-if="steps.length" class="tc-steps">
        <li v-for="(s, i) in steps" :key="i" class="tc-step" :data-st="s.status">
          <span class="ts-dot" aria-hidden="true"></span>
          <span class="ts-label">{{ s.label }}</span>
          <span v-if="s.detail" class="ts-detail">{{ s.detail }}</span>
        </li>
      </ol>
      <p v-else-if="!resultText" class="tc-step-empty">
        {{ state === 'running' || state === 'pending' ? '正在排队启动…' : '这一步没有留下过程记录。' }}
      </p>
      <p v-if="resultText" class="tc-result">{{ resultText }}</p>
      <template v-if="outputKind && state === 'done'">
        <button class="tc-link" type="button" @click="toggleOutput">
          {{ outputOpen ? '收起产出' : (outputKind === 'breakdown' ? '查看镜头方案' : '查看风格指南') }}
        </button>
        <div v-if="outputOpen" class="tc-output">
          <p v-if="outputLoading" class="tc-output-state">读取产出中…</p>
          <p v-else-if="outputError" class="tc-output-state">{{ outputError }}</p>
          <template v-else-if="outputKind === 'breakdown' && directorOutput">
            <div class="out-summary">
              共 {{ directorOutput.sceneCount }} 个场景 · {{ directorOutput.shotCount }} 个镜头 ·
              约 {{ directorOutput.totalSec.toFixed(1) }} 秒
            </div>
            <div v-for="sc in directorOutput.scenes" :key="sc.sceneId" class="out-scene">
              <div class="out-scene-head">{{ sc.label }} · {{ sc.shots.length }} 镜 · {{ sc.totalSec.toFixed(1) }} 秒</div>
              <ul class="out-shots">
                <li v-for="s in sc.shots" :key="s.id" :title="s.action || s.title || ''">
                  <span class="out-shot-meta">{{ s.shotTypeLabel }} · {{ s.duration }}s</span>
                  <span class="out-shot-text">{{ s.title }}</span>
                </li>
              </ul>
            </div>
            <button class="tc-link" type="button" @click="goClips">去分镜页查看</button>
          </template>
          <template v-else-if="outputKind === 'style' && styleOutput">
            <div v-if="styleOutput.palette.length || styleOutput.lighting || styleOutput.camera" class="out-style-top">
              <div v-if="styleOutput.palette.length" class="out-palette">
                <span v-for="c in styleOutput.palette" :key="c" :title="c" :style="{ background: c }"></span>
              </div>
              <p v-if="styleOutput.lighting" class="out-line"><b>光线</b>{{ styleOutput.lighting }}</p>
              <p v-if="styleOutput.camera" class="out-line"><b>运镜</b>{{ styleOutput.camera }}</p>
            </div>
            <div v-for="c in styleOutput.chars" :key="`c:${c.name}`" class="out-anchor">
              <span class="out-anchor-name">{{ c.name }}</span>
              <span class="out-anchor-text">{{ c.text }}</span>
            </div>
            <div v-for="l in styleOutput.envs" :key="`l:${l.name}`" class="out-anchor">
              <span class="out-anchor-name">{{ l.name }}</span>
              <span class="out-anchor-text">{{ l.text }}</span>
            </div>
            <button class="tc-link" type="button" @click="goAssets">去完整素材库查看</button>
          </template>
        </div>
      </template>
      <div v-if="referenceImages.length" class="tc-images">
        <button v-for="a in referenceImages" :key="a.id" type="button" class="tc-image"
          :title="`查看${a.name}大图`" @click="store.assetPreview = a">
          <img :src="a.image" :alt="a.name" />
          <span>{{ a.name }} · 查看大图</span>
        </button>
      </div>
      <button v-else-if="isReference && state === 'done'" class="tc-link" type="button"
        @click="store.wbView = 'roles'">去资产库查看图片</button>
    </div>
  </div>
</template>

<script setup>
// =====================================================================
// TaskCard.vue —— 对话里的后台任务卡（美术指导 / 定妆图 / 拆解 / 出片…）
//
// 为什么要有它：剧组任务与流水线都在后台跑，此前对话里只有一句
// 「正在生成…」，用户看不到调用过程，也不知道跑到哪了——
// 「调用的过程要展示给用户，任务中与完成后都能展开详情」。
//
// 数据：crew/production 工具在轮次里发 sub_agent_started 载荷（task_id），
// 卡片拿它轮询 GET /api/tasks/{id}（内存优先、落库兜底，重启后历史仍可展开）。
// 终态（done/failed）自动停止轮询；历史消息回放同样适用——一次拉取即定稿。
// =====================================================================
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { api } from '../api'
import { store, loadAssetIndex } from '../stores/app'

const props = defineProps({
  payload: { type: Object, required: true },
})

const open = ref(false)
const task = ref(null)
const referenceImages = ref([])
let timer = null
let completed = false

const title = computed(() => props.payload.name || '后台任务')
const state = computed(() => {
  const st = task.value?.status
  if (!st || st === 'pending') return 'pending'
  if (st === 'running') return 'running'
  if (st === 'done') return 'done'
  return 'failed'
})
const terminal = computed(() => state.value === 'done' || state.value === 'failed')
const stateClass = computed(() => `st-${state.value}`)
const stateLabel = computed(() => ({
  pending: '排队中', running: '进行中', done: '已完成', failed: '未完成',
}[state.value]))
const steps = computed(() => task.value?.steps || [])
const resultText = computed(() => {
  if (state.value === 'done') {
    const raw = task.value?.result || ''
    if (isReference.value) {
      const count = raw.match(/已生成并注册 (\d+) 张参考资产/)
      if (count) return `已生成 ${count[1]} 张图片，可在下方查看。`
    }
    return raw
  }
  if (state.value === 'failed') return task.value?.result || task.value?.error || ''
  return ''
})
const isReference = computed(() => props.payload.name === '参考资产')

// ---- 产出查看：导演拆解（镜头方案）/ 美术指导（风格指南）----
// 这两步的产物不落在资产库里；任务卡此前只有一行摘要、步骤经常是空的，
// 点开只能看到「没有留下过程记录」。现在按任务 artifacts 读取并就地展开。
const SHOT_TYPE_LABELS = {
  extreme_wide: '大远景', wide: '远景', medium: '中景', close_up: '近景',
  extreme_close_up: '大特写', over_shoulder: '过肩', pov: '主观',
}
const isDirector = computed(() => String(props.payload.name || '').startsWith('导演拆解'))
const isStyle = computed(() => props.payload.name === '美术指导')
const artifacts = computed(() => task.value?.artifacts || {})
const outputKind = computed(() => {
  const kind = artifacts.value.kind
  if (kind === 'breakdown' || isDirector.value) return 'breakdown'
  if (kind === 'style_guide' || isStyle.value) return 'style'
  return ''
})
const outputOpen = ref(false)
const outputLoading = ref(false)
const outputError = ref('')
const directorOutput = ref(null)
const styleOutput = ref(null)

function parseTs(value) {
  if (!value) return NaN
  const raw = String(value)
  return Date.parse(/[zZ]|[+-]\d{2}:?\d{2}$/.test(raw) ? raw : `${raw}Z`)
}

async function loadDirectorOutput() {
  const pid = props.payload.project_id || store.pid
  if (!pid) { outputError.value = '缺少作品信息。'; return }
  let detail = null
  const vid = artifacts.value.video_version_id
  if (vid) {
    try { detail = await api(`/video-versions/${vid}`) } catch { detail = null }
  }
  if (!detail) {
    // 历史任务没有 artifacts：按任务名找对应的镜头方案版本；找不到名称匹配就取
    // 任务结束前最近生成的那一版（任务刚完成时写入的版本时间紧贴 finished_at）。
    const versions = await api(`/projects/${pid}/video-versions`)
    const wanted = props.payload.name || ''
    let list = (versions || []).filter(v => v.label === wanted)
    if (!list.length) list = (versions || []).filter(v => String(v.label || '').startsWith('导演拆解'))
    if (!list.length) list = versions || []
    const finished = parseTs(task.value?.finished_at)
    const before = Number.isFinite(finished)
      ? list.filter(v => parseTs(v.created_at) <= finished + 1500)
      : []
    const pick = (before.length ? before : list)[0]
    if (!pick) { outputError.value = '还没有找到镜头方案。'; return }
    detail = await api(`/video-versions/${pick.id}`)
  }
  const shots = [...(detail.shots || [])].sort(
    (a, b) => (a.order ?? 0) - (b.order ?? 0),
  )
  const grouped = new Map()
  for (const shot of shots) {
    const sid = shot.scene_id || ''
    if (!grouped.has(sid)) grouped.set(sid, [])
    grouped.get(sid).push({
      id: shot.id || `${sid}-${shot.order}`,
      shotTypeLabel: SHOT_TYPE_LABELS[shot.shot_type] || shot.shot_type || '镜头',
      duration: Number(shot.duration_sec || 0).toFixed(1).replace(/\.0$/, ''),
      title: shot.subject || shot.action || '',
      action: shot.action || '',
    })
  }
  const scenes = [...grouped.entries()].map(([sceneId, rows]) => {
    const num = String(sceneId).replace(/^scene_/, '')
    return {
      sceneId,
      label: num ? `场景 ${num}` : '场景',
      shots: rows,
      totalSec: rows.reduce((sum, r) => sum + Number(r.duration || 0), 0),
    }
  })
  const totalSec = shots.reduce((sum, s) => sum + Number(s.duration_sec || 0), 0)
  directorOutput.value = {
    scenes,
    sceneCount: scenes.length,
    shotCount: shots.length,
    totalSec,
  }
}

async function loadStyleOutput() {
  const pid = props.payload.project_id || store.pid
  if (!pid) { outputError.value = '缺少作品信息。'; return }
  const lib = await api(`/projects/${pid}/library`)
  const sg = lib.style_guide || {}
  const charNames = Object.fromEntries((lib.characters || []).map(c => [c.char_id, c.name]))
  const locNames = Object.fromEntries((lib.locations || []).map(l => [l.loc_id, l.name]))
  const chars = Object.entries(sg.character_appearances || {})
    .map(([id, text]) => ({ name: charNames[id] || id, text: String(text || '') }))
    .filter(x => x.text)
  const envs = Object.entries(sg.environment_descriptions || {})
    .map(([id, text]) => ({ name: locNames[id] || id, text: String(text || '') }))
    .filter(x => x.text)
  styleOutput.value = {
    palette: sg.color_palette || [],
    lighting: sg.lighting_style || '',
    camera: sg.camera_style || '',
    chars,
    envs,
  }
  if (!styleOutput.value.palette.length && !styleOutput.value.lighting
      && !styleOutput.value.camera && !chars.length && !envs.length) {
    outputError.value = '还没有找到风格指南内容。'
  }
}

async function toggleOutput() {
  if (!outputKind.value) return
  if (outputOpen.value) { outputOpen.value = false; return }
  outputOpen.value = true
  if (outputError.value) { outputError.value = ''; directorOutput.value = null; styleOutput.value = null }
  if (outputKind.value === 'breakdown' && !directorOutput.value) {
    outputLoading.value = true
    try { await loadDirectorOutput() } catch (e) {
      outputError.value = `读取产出失败：${e.message || e}`
    } finally { outputLoading.value = false }
  } else if (outputKind.value === 'style' && !styleOutput.value) {
    outputLoading.value = true
    try { await loadStyleOutput() } catch (e) {
      outputError.value = `读取产出失败：${e.message || e}`
    } finally { outputLoading.value = false }
  }
}
function goClips() { store.wbView = 'clips' }
function goAssets() { store.overlay = 'assets' }

async function showReferenceImages(result) {
  const pid = props.payload.project_id
  const ids = String(result || '').match(/已生成并注册 \d+ 张参考资产：(.+)/)?.[1]
    ?.split('、').map(s => s.trim()).filter(Boolean) || []
  if (!pid || !ids.length) return
  try {
    const lib = await api(`/projects/${pid}/library`)
    const all = [
      ...(lib.characters || []).flatMap(c => [
        { id: c.char_id, name: c.name, kind: 'character', image: c.image },
        ...(c.looks || []).map(l => ({ id: l.id, name: `${c.name} · ${l.name}`, kind: 'character', image: l.image })),
      ]),
      ...(lib.locations || []).flatMap(l => [
        { id: l.loc_id, name: l.name, kind: 'location', image: l.image },
        ...(l.states || []).map(s => ({ id: s.id, name: `${l.name} · ${s.name}`, kind: 'location', image: s.image })),
      ]),
    ]
    referenceImages.value = all.filter(a => ids.includes(a.id) && a.image)
  } catch { /* 状态文字仍会显示，用户可去资产库查看 */ }
}

async function poll() {
  const id = props.payload.task_id
  if (!id || id === 'local') { task.value = null; return }
  try {
    const t = await api(`/tasks/${id}`)
    task.value = t
    if (t.status === 'done' || t.status === 'failed') {
      if (timer) { clearInterval(timer); timer = null }
      if (!completed) {
        completed = true
        if (t.status === 'done' && isReference.value) {
          store.assetRefreshSeq += 1
          await Promise.all([loadAssetIndex(), showReferenceImages(t.result)])
        }
      }
    }
  } catch {
    // 任务查不到（进程重启且无快照）：停在当前显示，不打扰对话
    if (timer) { clearInterval(timer); timer = null }
  }
}

onMounted(() => {
  timer = setInterval(poll, 2500)
  poll()
})
onBeforeUnmount(() => { if (timer) clearInterval(timer) })
</script>

<style scoped>
.tc {
  margin: 6px 0; border: 1px solid var(--line); border-radius: var(--radius-md);
  background: rgba(255, 255, 255, .03); overflow: hidden;
}
.tc-head {
  display: flex; align-items: center; gap: 8px; width: 100%;
  padding: 8px 11px; background: transparent; border: 0;
  color: var(--muted); font: inherit; font-size: 12.5px; text-align: left; cursor: pointer;
}
.tc-head:hover { background: rgba(255, 255, 255, .05); color: var(--ink); }
.tc-icon {
  flex: none; width: 16px; height: 16px; display: grid; place-items: center;
  border-radius: 50%; font-size: 10px; line-height: 1;
  border: 1px solid var(--line-strong); color: var(--dim);
}
.tc-icon.st-done { border-color: var(--ok); color: var(--ok); }
.tc-icon.st-failed { border-color: var(--bad); color: var(--bad); }
.tc-icon.st-running { border-color: var(--accent); }
.tc-spin {
  width: 8px; height: 8px; border-radius: 50%;
  background: var(--accent); animation: tc-pulse 1.1s ease-in-out infinite;
}
@keyframes tc-pulse { 0%, 100% { opacity: .35; transform: scale(.8); } 50% { opacity: 1; transform: scale(1); } }
.tc-name { flex: 1; min-width: 0; color: var(--ink); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.tc-state { flex: none; color: var(--dim); font-size: 11px; }
.tc-toggle { flex: none; color: var(--dim); font-size: 11px; }

.tc-body { padding: 2px 11px 9px; border-top: 1px dashed var(--line); }
.tc-steps { list-style: none; margin: 6px 0 0; padding: 0; }
.tc-step {
  position: relative; display: flex; align-items: baseline; gap: 8px;
  padding: 3px 0 3px 14px; font-size: 11.5px; color: var(--muted);
}
.tc-step::before {
  content: ''; position: absolute; left: 3.5px; top: 0; bottom: 0;
  width: 1px; background: var(--line);
}
.tc-step:last-child::before { bottom: auto; height: 50%; }
.ts-dot {
  position: absolute; left: 0; top: 8px;
  width: 8px; height: 8px; border-radius: 50%;
  border: 1px solid var(--line-strong); background: var(--panel-solid);
}
.tc-step[data-st='done'] .ts-dot { border-color: var(--ok); background: var(--ok); }
.tc-step[data-st='running'] .ts-dot { border-color: var(--accent); background: var(--accent); }
.ts-label { flex: none; max-width: 62%; }
.ts-detail {
  min-width: 0; color: var(--dim);
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.tc-step-empty { margin: 7px 0 0; font-size: 11.5px; color: var(--dim); }
.tc-result {
  margin: 7px 0 0; padding: 6px 8px; border-radius: var(--radius-sm);
  background: rgba(255, 255, 255, .04); font-size: 11.5px; line-height: 1.55;
  color: var(--muted); white-space: pre-wrap;
}
.tc-output {
  margin-top: 8px; padding: 9px 10px; border-radius: var(--radius-sm);
  border: 1px solid var(--line); background: rgba(0, 0, 0, .14);
  max-height: 280px; overflow-y: auto;
}
.tc-output-state { margin: 0; font-size: 11.5px; color: var(--dim); }
.out-summary { font-size: 11px; color: var(--dim); margin-bottom: 6px; }
.out-scene { margin-top: 8px; }
.out-scene:first-of-type { margin-top: 0; }
.out-scene-head { font-size: 11.5px; color: var(--ink); font-weight: 500; margin-bottom: 4px; }
.out-shots { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 4px; }
.out-shots li { display: flex; align-items: baseline; gap: 7px; font-size: 11.5px; color: var(--muted); }
.out-shot-meta { flex: none; color: var(--dim); font-family: var(--mono); font-size: 10.5px; }
.out-shot-text { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.out-style-top { display: flex; flex-direction: column; gap: 5px; margin-bottom: 7px; }
.out-palette { display: flex; gap: 4px; flex-wrap: wrap; }
.out-palette span { width: 18px; height: 18px; border-radius: 4px; border: 1px solid rgba(255,255,255,.18); }
.out-line { margin: 0; font-size: 11.5px; color: var(--muted); line-height: 1.55; }
.out-line b { color: var(--dim); font-weight: 400; margin-right: 7px; }
.out-anchor { display: flex; align-items: baseline; gap: 8px; padding: 4px 0; border-top: 1px dashed var(--line); font-size: 11.5px; }
.out-anchor-name { flex: none; width: 68px; color: var(--ink); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.out-anchor-text { flex: 1; min-width: 0; color: var(--muted); line-height: 1.55; }
.tc-images { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 8px; }
.tc-image { width: 150px; padding: 0; overflow: hidden; border: 1px solid var(--line);
  border-radius: var(--radius-sm); background: var(--surface-2); color: var(--ink); text-align: left; cursor: pointer; }
.tc-image img { display: block; width: 100%; height: 96px; object-fit: cover; }
.tc-image span { display: block; padding: 5px 7px; font-size: 11px; }
.tc-link { margin-top: 8px; border: 0; padding: 0; background: none; color: var(--accent); cursor: pointer; }
</style>
