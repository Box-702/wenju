<script setup>
// =====================================================================
// OverviewView.vue —— 作品总览（进度 + 四个工作台入口）
//
// wbView=null 时主区渲染它：一眼看到「走到哪了」，点入口进四视图。
// 数字全部来自后端 overview（只聚合已落库的，D-53 不出现费用）。
// =====================================================================
import { computed, onMounted, watch } from 'vue'
import AppIcon from '../AppIcon.vue'
import { store, loadOverview } from '../../stores/app'

const ov = computed(() => store.overview)
const project = computed(() => store.projects.find(p => p.id === store.pid))
const stages = computed(() => ov.value?.progress_stages || [])
const pct = computed(() => ov.value?.progress_pct ?? 0)

const JUMPS = [
  { key: 'script', label: '剧本', icon: 'file', desc: '设定、分集大纲与正文' },
  { key: 'roles', label: '资产库', icon: 'image', desc: '定妆照、音色与场景图' },
  { key: 'episodes', label: '分集', icon: 'menu', desc: '每集进度与选集入口' },
  { key: 'clips', label: '分镜', icon: 'film', desc: '整集片段、连播与合成' },
]

const stats = computed(() => {
  const v = ov.value || {}
  return [
    { label: '场次', value: v.scenes ?? '—' },
    { label: '角色', value: v.characters ?? '—' },
    { label: '集数', value: v.episodes ?? '—' },
    { label: '分镜', value: v.shots ?? '—' },
  ]
})

onMounted(() => { if (!store.overview) loadOverview() })
watch(() => store.pid, () => { if (store.pid) loadOverview() })
</script>

<template>
  <div class="ov">
    <div class="ov-inner">
      <header class="ov-head">
        <p class="ov-eyebrow">作品总览</p>
        <h1>{{ project?.title || '未选择作品' }}</h1>
        <p class="ov-sub">
          <template v-if="!store.pid">在对话中创建作品后，这里会显示创作进度。</template>
          <template v-else-if="ov">
            {{ ov.shots }} 个镜头 · 已批准 {{ ov.shots_approved }} · 已成片 {{ ov.shots_done }}
          </template>
          <template v-else>加载中…</template>
        </p>
      </header>

      <template v-if="store.pid">
        <section v-if="ov" class="ov-stats" aria-label="作品数据">
          <div v-for="s in stats" :key="s.label" class="stat-card">
            <span class="stat-value">{{ s.value }}</span>
            <span class="stat-label">{{ s.label }}</span>
          </div>
        </section>

        <section v-if="stages.length" class="ov-progress card">
          <div class="op-head">
            <span class="op-title">创作进度</span>
            <span class="op-pct">{{ pct }}%</span>
          </div>
          <div class="bar"><div class="bar-fill" :style="{ width: pct + '%' }" /></div>
          <div class="stage-row">
            <span v-for="st in stages" :key="st.key" class="stage-chip" :class="{ done: st.done }">
              <AppIcon :name="st.done ? 'check' : 'minus'" /> {{ st.label }}
            </span>
          </div>
        </section>

        <section class="ov-section" aria-label="开始创作">
          <h2 class="ov-section-title">继续创作</h2>
          <div class="ov-grid">
            <button v-for="j in JUMPS" :key="j.key" class="ov-card" type="button" @click="store.wbView = j.key">
              <span class="ov-ic"><AppIcon :name="j.icon" /></span>
              <span class="ov-copy">
                <span class="ov-label">{{ j.label }}</span>
                <span class="ov-desc">{{ j.desc }}</span>
              </span>
              <AppIcon name="chevron-right" class="ov-arrow" />
            </button>
          </div>
        </section>

        <p v-if="ov && !ov.scenes" class="ov-hint">
          还没有剧本——在右侧对话里说「读原文做分集提案」，或直接「生成初稿」。
        </p>
        <p v-else-if="!store.agentOpen" class="ov-hint">
          对话面板已收起——点右下角「对话」随时回来。
        </p>
      </template>
    </div>
  </div>
</template>

<style scoped>
.ov { flex: 1; min-height: 0; overflow-y: auto; }
.ov-inner {
  width: 100%; max-width: 1120px; margin: 0 auto;
  padding: 28px clamp(22px, 3vw, 36px) 56px;
}
.ov-head { margin-bottom: 22px; }
.ov-eyebrow { margin: 0 0 6px; font-size: 12px; color: var(--muted); letter-spacing: .04em; }
.ov-head h1 {
  margin: 0; font-size: 26px; font-weight: 600; letter-spacing: -.01em; color: var(--ink);
  line-height: 1.3;
}
.ov-sub { margin: 8px 0 0; color: var(--muted); font-size: 13px; font-variant-numeric: tabular-nums; }

.ov-stats {
  display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px;
  margin-bottom: 16px;
}
.stat-card {
  display: flex; flex-direction: column; gap: 4px;
  padding: 14px 16px;
  border: 1px solid var(--line); border-radius: 12px;
  background: var(--surface);
}
.stat-value { font-size: 22px; font-weight: 600; color: var(--ink); line-height: 1.3; font-variant-numeric: tabular-nums; }
.stat-label { font-size: 12px; color: var(--muted); }

.ov-progress {
  margin: 0 0 26px; padding: 16px 18px;
  border-radius: 12px;
}
.op-head { display: flex; align-items: baseline; justify-content: space-between; margin-bottom: 10px; }
.op-title { font-size: 13px; font-weight: 600; color: var(--ink); }
.op-pct { font-size: 12px; color: var(--accent); font-variant-numeric: tabular-nums; }
.bar { height: 6px; border-radius: 999px; background: rgba(255, 255, 255, .07); overflow: hidden; }
.bar-fill { height: 100%; border-radius: inherit; background: var(--accent); transition: width 300ms var(--ease); }
.stage-row { display: flex; gap: 8px; flex-wrap: wrap; margin-top: 12px; }
.stage-chip {
  display: inline-flex; align-items: center; gap: 5px;
  font-size: 11.5px; color: var(--dim);
  padding: 3px 9px; border-radius: 6px;
  background: rgba(255, 255, 255, .04);
}
.stage-chip.done { color: var(--ink); background: var(--accent-soft); }
.stage-chip.done :deep(svg) { color: var(--accent); }
.stage-chip :deep(svg) { width: 11px; height: 11px; }

.ov-section-title { margin: 0 0 12px; font-size: 15px; font-weight: 600; color: var(--ink); }
.ov-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 12px; }
.ov-card {
  display: flex; align-items: center; gap: 12px;
  padding: 16px; height: auto; text-align: left;
  border: 1px solid var(--line); border-radius: 12px;
  background: var(--surface); color: var(--ink); cursor: pointer;
  transition: border-color 150ms var(--ease), background 150ms var(--ease), transform 150ms var(--ease);
}
.ov-card:hover:not(:disabled) {
  border-color: var(--sel-line);
  background: rgba(255, 255, 255, .04);
  transform: translateY(-1px);
}
.ov-ic {
  display: grid; place-items: center; width: 36px; height: 36px; flex: none;
  border-radius: 9px; background: var(--accent-soft); color: var(--accent);
}
.ov-ic :deep(svg) { width: 17px; height: 17px; }
.ov-copy { display: flex; flex-direction: column; gap: 3px; min-width: 0; flex: 1; }
.ov-label { font-size: 14px; font-weight: 500; color: var(--ink); }
.ov-desc { font-size: 12px; color: var(--muted); line-height: 1.5; }
.ov-arrow { width: 14px; height: 14px; color: var(--dim); flex: none; }
.ov-hint { margin-top: 22px; color: var(--muted); font-size: 12.5px; }

@media (max-width: 720px) {
  .ov-stats { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .ov-head h1 { font-size: 22px; }
}
</style>
