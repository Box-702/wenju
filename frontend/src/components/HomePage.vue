<script setup>
// =====================================================================
// HomePage.vue —— 首页（Toonflow 式创作入口）
//
// 外壳的左侧导航在 AppSidebar；这里只渲染主区：
//   标题 → 主输入卡片 → 最近作品（封面卡网格）。
// 点作品卡进入工作区；新建作品打开新建弹窗；「全部作品」进作品页。
// =====================================================================
import { computed, onMounted, ref } from 'vue'
import { store, selectProject, deleteProject, notify, loadTree } from '../stores/app.js'
import AppIcon from './AppIcon.vue'
import HomeComposer from './HomeComposer.vue'

/** 作品栏按最近使用排序（最近聊过 / 跑过 / 出版本的那部排最前）。 */
const works = computed(() =>
  [...(store.projects || [])].sort((a, b) => {
    const at = a.last_used_at || a.created_at || ''
    const bt = b.last_used_at || b.created_at || ''
    return bt.localeCompare(at)
  }),
)
const recentWorks = computed(() => works.value.slice(0, 8))

/** 无封面字段时的确定性封面：按标题哈希选一组低饱和渐变。 */
const COVERS = [
  ['#1c2b45', '#2a4a72'],
  ['#1b3534', '#245a55'],
  ['#312844', '#513f72'],
  ['#3b2c22', '#6a4a2e'],
  ['#26324a', '#3d5a80'],
  ['#3a2433', '#65394e'],
  ['#22303a', '#33566b'],
  ['#2d3321', '#4d5a32'],
]
function coverVars(p) {
  const s = String(p.title || p.id || '')
  let h = 0
  for (let i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) >>> 0
  const pair = COVERS[h % COVERS.length]
  return { '--cv-a': pair[0], '--cv-b': pair[1] }
}

function enter(pid) {
  selectProject(pid)
}

const composer = ref(null)
const loadingWorks = ref(false)

// 冷启动兜底：后端未就绪时首页会先落到「还没有作品」，这里补一次加载。
onMounted(async () => {
  if ((store.projects || []).length) return
  loadingWorks.value = true
  try { await loadTree() } finally { loadingWorks.value = false }
})

function chip(kind) {
  if (kind === 'novel') {
    composer.value?.setDraft('我想把一部小说改编成短剧，这是原文：')
  } else if (kind === 'prompt') {
    composer.value?.setDraft('按这段成品分镜提示词直接生成视频：\n')
  }
}

function onPickLibrary() {
  if (!store.pid) {
    store.showNewProject = true
    notify('先新建作品，再挂载素材', 'ok')
    return
  }
  selectProject(store.pid)
}

async function remove(p) {
  if (!window.confirm(`删除作品《${p.title}》？该操作不可撤销。`)) return
  try {
    await deleteProject(p.id)
  } catch (e) {
    notify(`删除失败：${e.message}`)
  }
}

function formatDate(iso) {
  if (!iso) return ''
  const d = new Date(iso)
  if (isNaN(d)) return ''
  const p = (x) => String(x).padStart(2, '0')
  return `${d.getFullYear()}/${p(d.getMonth() + 1)}/${p(d.getDate())}`
}
</script>

<template>
  <div class="home">
    <div class="home-scroll">
      <div class="home-inner">
        <!-- 创作入口 -->
        <section class="home-hero" aria-label="开始创作">
          <p class="hero-eyebrow"><span class="eyebrow-dot" aria-hidden="true" />问剧 · 小说转短剧工作台</p>
          <h1 class="hero-title">今天想做点什么？</h1>
          <p class="hero-sub">小说进，短剧出 —— 导入原著，和 Agent 一起把它变成剧本、分镜和成片。</p>

          <HomeComposer
            ref="composer"
            @pick-library="onPickLibrary"
            @open-skills="store.overlay = 'skills'"
          />

          <p class="hero-hints">
            <button class="hint" type="button" @click="chip('novel')">导入小说做剧</button>
            <span class="hint-sep" aria-hidden="true">/</span>
            <button class="hint" type="button" @click="chip('prompt')">按提示词直接生成</button>
          </p>
        </section>

        <!-- 最近作品 -->
        <section class="home-works" aria-label="最近作品">
          <div class="works-head">
            <h2 class="works-title">最近作品</h2>
            <span v-if="works.length" class="works-count">{{ works.length }} 部</span>
            <button class="works-more" type="button" title="查看全部作品" @click="store.overlay = 'tasks'">
              全部作品 <AppIcon name="chevron-right" />
            </button>
          </div>

          <div class="works-grid">
            <button class="work-card new-card" type="button" @click="store.showNewProject = true">
              <span class="new-plus" aria-hidden="true"><AppIcon name="plus" /></span>
              <span class="new-text">新建作品</span>
              <span class="new-sub">导入小说原文开始</span>
            </button>

            <article v-for="p in recentWorks" :key="p.id" class="work-card">
              <button class="work-open" type="button" :aria-label="`打开作品《${p.title}》`" @click="enter(p.id)">
                <span class="work-cover" :style="coverVars(p)" aria-hidden="true">
                  <span class="work-glyph">{{ (p.title || '问')[0] }}</span>
                  <span class="work-cover-line" />
                </span>
                <span class="work-body">
                  <span class="work-title">{{ p.title }}</span>
                  <span class="work-meta">{{ p.version_count || 0 }} 版剧本 · {{ p.run_count || 0 }} 次对话</span>
                  <span class="work-date">{{ formatDate(p.last_used_at || p.created_at) }}</span>
                </span>
              </button>
              <button
                class="work-del" type="button" title="删除作品" aria-label="删除作品"
                @click.stop="remove(p)"
              ><AppIcon name="trash" /></button>
            </article>
          </div>

          <p v-if="loadingWorks && !works.length" class="works-empty">正在加载作品…</p>
          <p v-else-if="!works.length" class="works-empty">
            还没有作品。新建一部，导入小说原文，一分钟内看到第一版剧本。
          </p>
        </section>
      </div>
    </div>
  </div>
</template>

<style scoped>
.home {
  position: relative;
  z-index: 1;
  flex: 1;
  min-height: 0;
  overflow-y: auto;
}
.home-scroll { min-height: 100%; }
.home-inner {
  width: 100%;
  max-width: 1160px;
  margin: 0 auto;
  padding: clamp(34px, 6vh, 64px) clamp(24px, 4vw, 52px) 64px;
}

/* ---------- 创作入口 ---------- */
.home-hero { max-width: 880px; margin: 0 auto; text-align: center; }
.hero-eyebrow {
  display: inline-flex; align-items: center; gap: 8px;
  margin: 0 0 14px; color: var(--muted); font-size: 12.5px; letter-spacing: .03em;
}
.eyebrow-dot { width: 7px; height: 7px; border-radius: 50%; background: var(--accent); }
.hero-title {
  margin: 0;
  font-size: clamp(28px, 3.4vw, 38px);
  font-weight: 600;
  line-height: 1.25;
  letter-spacing: -.01em;
  color: var(--ink);
}
.hero-sub {
  margin: 12px 0 26px;
  color: var(--muted);
  font-size: 14px;
  line-height: 1.7;
}
.home-hero :deep(.cc) { max-width: 820px; margin: 0 auto; text-align: left; }
.home-hero :deep(.cc-card) { min-height: 136px; }
.home-hero :deep(.cc-text) { min-height: 66px; font-size: 15px; line-height: 1.75; }

.hero-hints {
  display: flex; gap: 8px; align-items: center; justify-content: center;
  margin: 14px 0 0; font-size: 12.5px; color: var(--dim);
}
.hero-hints .hint {
  height: auto; padding: 2px 4px; background: transparent; border: none;
  color: var(--muted); font-size: inherit; font-weight: 400; cursor: pointer;
}
.hero-hints .hint:hover:not(:disabled) { background: transparent; color: var(--accent-hover); }
.hero-hints .hint-sep { color: var(--line-strong); user-select: none; }

/* ---------- 最近作品 ---------- */
.home-works { margin-top: clamp(34px, 6vh, 56px); }
.works-head {
  display: flex; align-items: center; gap: 10px;
  margin-bottom: 16px;
}
.works-title { margin: 0; font-size: 18px; font-weight: 600; color: var(--ink); }
.works-count { font-size: 12px; color: var(--dim); }
.works-more {
  margin-left: auto; height: 30px; padding: 0 10px 0 12px;
  border-radius: var(--radius-md); gap: 2px;
  background: var(--accent-soft); color: var(--accent);
  font-size: 12.5px; font-weight: 500;
}
.works-more:hover:not(:disabled) { background: rgba(64, 158, 255, .22); color: #fff; }
.works-more :deep(svg) { width: 13px; height: 13px; }

.works-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(210px, 1fr));
  gap: 16px;
}
.work-card {
  position: relative;
  display: flex; flex-direction: column; align-items: stretch;
  padding: 0; height: auto; min-height: 0;
  border: 1px solid var(--line);
  border-radius: 14px;
  background: rgba(255, 255, 255, .028);
  color: inherit; text-align: left; overflow: hidden;
  transition: border-color 160ms var(--ease), background 160ms var(--ease), transform 160ms var(--ease);
}
.work-card:hover:not(.new-card) {
  border-color: var(--line-strong);
  background: rgba(255, 255, 255, .045);
  transform: translateY(-2px);
}
.work-open {
  display: flex; flex-direction: column; align-items: stretch;
  width: 100%; padding: 0; height: auto;
  background: transparent; border: 0; border-radius: inherit;
  color: inherit; text-align: left; font: inherit; cursor: pointer;
}
.work-open:hover:not(:disabled), .work-open:active:not(:disabled) { background: transparent; }

.work-cover {
  position: relative;
  display: block;
  width: 100%; aspect-ratio: 16 / 9;
  overflow: hidden;
  background: linear-gradient(135deg, var(--cv-a, #1c2b45), var(--cv-b, #2a4a72));
}
.work-cover::after {
  content: '';
  position: absolute; inset: 0;
  background-image: radial-gradient(rgba(255, 255, 255, .22) 1px, transparent 1px);
  background-size: 8px 8px;
  -webkit-mask-image: linear-gradient(115deg, transparent 20%, #000 100%);
  mask-image: linear-gradient(115deg, transparent 20%, #000 100%);
  opacity: .5;
}
.work-glyph {
  position: absolute; right: 12px; bottom: -10px;
  font-size: 78px; line-height: 1; font-weight: 700;
  color: rgba(255, 255, 255, .16);
  letter-spacing: -.04em;
  user-select: none;
}
.work-cover-line {
  position: absolute; left: 14px; top: 14px;
  width: 26px; height: 3px; border-radius: 2px;
  background: rgba(255, 255, 255, .55);
}

.work-body {
  display: flex; flex-direction: column; gap: 4px;
  padding: 12px 14px 13px;
  border-top: 1px solid var(--line);
  min-width: 0;
}
.work-title {
  margin: 0;
  font-size: 14px; font-weight: 600; color: var(--ink);
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.work-meta {
  font-size: 12px; color: var(--muted);
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.work-date { font-size: 11.5px; color: var(--dim); }

.work-del {
  position: absolute; top: 10px; right: 10px; z-index: 2;
  width: 28px; height: 28px; padding: 0;
  display: grid; place-items: center;
  border-radius: var(--radius-md);
  background: rgba(12, 13, 16, .68); color: rgba(255, 255, 255, .78);
  opacity: 0; pointer-events: none;
  transition: opacity 140ms var(--ease), background 140ms var(--ease), color 140ms var(--ease);
  backdrop-filter: blur(6px);
}
.work-card:hover .work-del, .work-card:focus-within .work-del { opacity: 1; pointer-events: auto; }
.work-del:hover:not(:disabled) { background: rgba(224, 108, 108, .8); color: #fff; }
.work-del :deep(svg) { width: 13px; height: 13px; }

.new-card {
  align-items: center; justify-content: center; gap: 8px;
  min-height: 188px; padding: 20px;
  background: rgba(255, 255, 255, .02);
  cursor: pointer;
}
.new-card:hover:not(:disabled) { border-color: var(--sel-line); background: rgba(64, 158, 255, .04); }
.new-plus {
  width: 40px; height: 40px; border-radius: 50%;
  display: grid; place-items: center; margin-bottom: 4px;
  background: var(--accent); color: #fff;
  box-shadow: 0 6px 18px rgba(64, 158, 255, .28);
  transition: background 140ms var(--ease);
}
.new-card:hover .new-plus { background: var(--accent-hover); }
.new-plus :deep(svg) { width: 18px; height: 18px; }
.new-text { font-size: 14px; font-weight: 500; color: var(--ink); }
.new-sub { font-size: 12px; color: var(--dim); }

.works-empty { margin: 16px 0 0; font-size: 13px; color: var(--muted); }

@media (max-width: 720px) {
  .home-inner { padding-top: 26px; }
  .works-grid { grid-template-columns: repeat(auto-fill, minmax(158px, 1fr)); gap: 12px; }
  .new-card { min-height: 168px; }
}
</style>
