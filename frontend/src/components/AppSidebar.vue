<script setup>
// =====================================================================
// AppSidebar.vue —— 全局左侧导航栏（首页与工作区共用）
//
// 对齐 Toonflow 的外壳逻辑：左侧一条常驻导航（品牌 + 视图 + 设置），
// 首页和工作区不再各写一套顶栏/图标栏；窄屏收成 64px 图标栏。
// =====================================================================
import { computed } from 'vue'
import AppIcon from './AppIcon.vue'
import {
  store, exitWorkspace,
} from '../stores/app'

defineProps({ collapsed: { type: Boolean, default: false } })
const emit = defineEmits(['toggle'])

const inWorkspace = computed(() => store.mode === 'workspace')
const project = computed(() => (store.projects || []).find(p => p.id === store.pid) || null)

const batchBadge = computed(() => {
  const b = store.videoBatch
  if (!b) return null
  const stuckTitle = b.stuck_reason || '打开分镜页查看出片队列'
  const pos = `${Math.min(b.current_index + 1, b.total)}/${b.total}`
  if (b.status === 'running') {
    if (b.mode === 'active') return { status: 'running', text: b.stage_label || '生成中', title: stuckTitle }
    const stage = b.stuck ? '等待较久' : (b.stage_label || '生成中')
    return { status: 'running', text: `${stage} ${pos}`, title: stuckTitle }
  }
  if (b.status === 'awaiting_approval') return { status: 'awaiting', text: `待审批 ${pos}`, title: '打开分镜页查看出片队列' }
  return null
})

const VIEWS = [
  { key: null, label: '总览', icon: 'home' },
  { key: 'script', label: '剧本', icon: 'file' },
  { key: 'roles', label: '资产库', icon: 'image' },
  { key: 'episodes', label: '分集', icon: 'menu' },
  { key: 'clips', label: '分镜', icon: 'film' },
]

function goHome() {
  store.overlay = null
  exitWorkspace()
}

function goOverlay(name) {
  store.overlay = name
}

function goView(key) {
  store.overlay = null
  if (store.mode !== 'workspace') return
  store.wbView = key
}

function openProject() {
  store.overlay = 'tasks'
}

function openBatch() {
  store.overlay = null
  store.wbView = 'clips'
}
</script>

<template>
  <aside class="app-sidebar" :class="{ collapsed }" aria-label="主导航">
    <div class="sb-head">
      <button class="sb-brand" type="button" title="回到首页" @click="goHome">
        <!-- 品牌图形：幕布 × 播放键（问剧自己的剧场符号，不再沿用 Toonflow 的蓝底字块） -->
        <span class="sb-mark" aria-hidden="true">
          <svg viewBox="0 0 24 24" fill="none">
            <path d="M5.1 3.8c-1.8 5.1-1.8 11.3 0 16.4 2.5-1.7 3.8-4.9 3.8-8.2S7.6 5.5 5.1 3.8Z" fill="currentColor" />
            <path d="M18.9 3.8c1.8 5.1 1.8 11.3 0 16.4-2.5-1.7-3.8-4.9-3.8-8.2s1.3-6.5 3.8-8.2Z" fill="currentColor" />
            <path d="M10.2 8.4 15.2 12l-5 3.6V8.4Z" fill="currentColor" />
          </svg>
        </span>
        <span v-if="!collapsed" class="sb-brand-copy">
          <span class="sb-brand-text">问剧</span>
          <span class="sb-brand-sub">WENJU · 短剧工作台</span>
        </span>
      </button>
      <button class="sb-toggle" type="button" :title="collapsed ? '展开侧栏' : '收起侧栏'"
        :aria-label="collapsed ? '展开侧栏' : '收起侧栏'" :aria-expanded="!collapsed" @click="emit('toggle')">
        <AppIcon name="panel" />
      </button>
    </div>

    <!-- 当前作品块：工作区里承担「作品切换」入口 -->
    <div v-if="inWorkspace && project" class="sb-project-wrap">
      <button class="sb-project" type="button" title="切换作品" @click="openProject">
        <span class="sb-project-cover" aria-hidden="true">{{ (project.title || '问')[0] }}</span>
        <span v-if="!collapsed" class="sb-project-copy">
          <span class="sb-project-label">当前作品</span>
          <span class="sb-project-name">{{ project.title }}</span>
        </span>
        <AppIcon v-if="!collapsed" name="chevron-down" class="sb-project-chev" />
      </button>
      <button v-if="batchBadge" class="sb-batch" :class="batchBadge.status"
        type="button" :title="batchBadge.title || batchBadge.text" @click="openBatch">
        <span class="sb-batch-dot" aria-hidden="true" />
        <span v-if="!collapsed">{{ batchBadge.text }}</span>
      </button>
    </div>

    <nav class="sb-nav" aria-label="工作台视图">
      <template v-if="inWorkspace">
        <button
          v-for="v in VIEWS" :key="String(v.key)"
          class="sb-item" :class="{ active: !store.overlay && store.wbView === v.key }"
          type="button" :title="v.label" @click="goView(v.key)"
        >
          <AppIcon :name="v.icon" />
          <span v-if="!collapsed" class="sb-text">{{ v.label }}</span>
        </button>
        <div class="sb-sep" />
        <button class="sb-item" :class="{ active: store.overlay === 'tasks' }"
          type="button" title="我的作品" @click="goOverlay('tasks')">
          <AppIcon name="folder" />
          <span v-if="!collapsed" class="sb-text">我的作品</span>
        </button>
        <button class="sb-item" :class="{ active: store.overlay === 'assets' }"
          type="button" title="完整素材库" @click="goOverlay('assets')">
          <AppIcon name="folder-open" />
          <span v-if="!collapsed" class="sb-text">素材库</span>
        </button>
        <button class="sb-item" :class="{ active: store.overlay === 'skills' }"
          type="button" title="技能" @click="goOverlay('skills')">
          <AppIcon name="sparkle" />
          <span v-if="!collapsed" class="sb-text">技能</span>
        </button>
      </template>
      <template v-else>
        <button class="sb-item" :class="{ active: !store.overlay }" type="button" title="首页" @click="goHome">
          <AppIcon name="home" />
          <span v-if="!collapsed" class="sb-text">首页</span>
        </button>
        <button class="sb-item" :class="{ active: store.overlay === 'tasks' }"
          type="button" title="作品" @click="goOverlay('tasks')">
          <AppIcon name="folder" />
          <span v-if="!collapsed" class="sb-text">作品</span>
        </button>
        <button class="sb-item" :class="{ active: store.overlay === 'assets' }"
          type="button" title="素材库" @click="goOverlay('assets')">
          <AppIcon name="image" />
          <span v-if="!collapsed" class="sb-text">素材库</span>
        </button>
        <button class="sb-item" :class="{ active: store.overlay === 'skills' }"
          type="button" title="技能" @click="goOverlay('skills')">
          <AppIcon name="sparkle" />
          <span v-if="!collapsed" class="sb-text">技能</span>
        </button>
      </template>
    </nav>

    <div class="sb-foot">
      <button class="sb-item" :class="{ active: store.showSettings }"
        type="button" title="设置" @click="store.showSettings = true">
        <AppIcon name="gear" />
        <span v-if="!collapsed" class="sb-text">设置</span>
      </button>
    </div>
  </aside>
</template>

<style scoped>
.app-sidebar {
  position: relative;
  z-index: 30;
  display: flex; flex-direction: column;
  width: var(--sidebar-w, 232px);
  height: 100dvh; min-height: 0;
  padding: 16px 12px 14px;
  background: #121417;
  border-right: 1px solid var(--line);
  overflow: hidden;
  transition: width 180ms var(--ease);
}
.app-sidebar.collapsed { width: 64px; padding-inline: 9px; }

.sb-head {
  display: flex; align-items: center; justify-content: space-between;
  gap: 8px; min-height: 34px; margin-bottom: 18px; padding: 0 4px;
}
.sb-brand {
  display: inline-flex; align-items: center; gap: 9px;
  min-width: 0; padding: 0; background: transparent; height: auto;
  color: var(--ink); border: 0; cursor: pointer;
}
.sb-brand:hover, .sb-brand:active { background: transparent; }
.sb-logo { display: none; }
.sb-mark {
  width: 30px; height: 30px; flex: none;
  display: grid; place-items: center;
  color: #e2c276;
  transition: color 140ms var(--ease);
}
.sb-mark svg { width: 25px; height: 25px; display: block; }
.sb-brand:hover .sb-mark { color: #f0d493; }
.sb-brand-copy { display: flex; flex-direction: column; align-items: flex-start; gap: 1px; min-width: 0; }
.sb-brand-text {
  font-size: 18px; font-weight: 600; letter-spacing: .16em; line-height: 1.15;
  color: var(--ink); white-space: nowrap;
}
.sb-brand-sub {
  font-family: var(--mono); font-size: 8px; letter-spacing: .08em;
  color: var(--dim); white-space: nowrap; line-height: 1.2;
}
.sb-toggle {
  width: 28px; height: 28px; padding: 0; flex: none;
  display: grid; place-items: center;
  background: transparent; color: var(--dim); border-radius: var(--radius-md);
  cursor: pointer;
}
.sb-toggle:hover { background: rgba(255, 255, 255, .07); color: var(--ink); }
.sb-toggle .app-ic { width: 16px; height: 16px; }
.app-sidebar.collapsed .sb-head { flex-direction: column; justify-content: center; gap: 8px; padding: 0; }
.app-sidebar.collapsed .sb-toggle { display: grid; }

.sb-project-wrap { margin: 0 0 12px; }
.sb-project {
  width: 100%; height: auto; padding: 8px; gap: 9px;
  justify-content: flex-start; text-align: left;
  background: rgba(255, 255, 255, .04); border-radius: 10px;
  color: var(--ink);
}
.sb-project:hover:not(:disabled) { background: rgba(255, 255, 255, .07); }
.sb-project-cover {
  width: 32px; height: 32px; flex: none; border-radius: 8px;
  display: grid; place-items: center;
  background: linear-gradient(145deg, #2a3b55, #1b2433);
  color: #a9c9f2; font-size: 14px; font-weight: 600;
  overflow: hidden;
}
.sb-project-copy { display: flex; flex-direction: column; gap: 1px; min-width: 0; flex: 1; }
.sb-project-label { font-size: 10px; color: var(--dim); }
.sb-project-name { font-size: 12.5px; font-weight: 500; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.sb-project-chev { width: 12px; height: 12px; color: var(--dim); flex: none; }
.app-sidebar.collapsed .sb-project { padding: 6px; justify-content: center; }
.sb-batch {
  width: 100%; height: 30px; margin-top: 6px; padding: 0 9px; justify-content: flex-start;
  background: rgba(64, 158, 255, .1); color: var(--accent);
  border-radius: var(--radius-md); font-size: 11.5px; font-weight: 500;
}
.sb-batch:hover:not(:disabled) { background: rgba(64, 158, 255, .18); color: #fff; }
.sb-batch.awaiting { color: var(--warn); background: rgba(224, 168, 79, .1); }
.sb-batch-dot { width: 6px; height: 6px; border-radius: 50%; background: currentColor; flex: none; }
.sb-batch.running .sb-batch-dot { animation: sb-pulse 1.2s ease-in-out infinite; }
.app-sidebar.collapsed .sb-batch { padding: 0; justify-content: center; }
@keyframes sb-pulse { 0%, 100% { opacity: 1; } 50% { opacity: .35; } }

.sb-nav { display: flex; flex-direction: column; gap: 2px; min-height: 0; }
.sb-sep { height: 1px; margin: 8px 6px; background: var(--line); }
.sb-foot { margin-top: auto; padding-top: 12px; display: flex; flex-direction: column; gap: 2px; }

.sb-item {
  position: relative;
  width: 100%; height: 40px; padding: 0 10px; gap: 10px;
  justify-content: flex-start; text-align: left;
  background: transparent; color: var(--muted);
  border-radius: 9px; font-size: 13.5px; font-weight: 400;
  transition: background 140ms var(--ease), color 140ms var(--ease);
}
.sb-item:hover:not(:disabled) { background: rgba(255, 255, 255, .055); color: var(--ink); }
.sb-item.active { background: rgba(255, 255, 255, .095); color: var(--ink); font-weight: 500; }
.sb-item :deep(svg) { width: 17px; height: 17px; flex: none; opacity: .9; }
.sb-item.active :deep(svg) { opacity: 1; color: #fff; }
.sb-text { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }

.app-sidebar.collapsed .sb-item { padding: 0; justify-content: center; }
.app-sidebar.collapsed .sb-sep { margin: 8px 4px; }

@media (max-width: 900px) {
  .app-sidebar { padding-inline: 9px; }
}
</style>
