<script setup>
// =====================================================================
// ScriptHistoryPanel.vue —— 剧本页左侧「脚本修改历史」
//
// 每条 = 人话描述 + 版本号 + 时间，点开看说明；当前版本用细标记强调。
// 标题栏右侧面板图标可收起（2026-11-26 用户要求），收起后由 App.vue 在
// 主区左缘显示竖排「修改历史」标签恢复；开合状态记在 localStorage。
// =====================================================================
import { computed, ref } from 'vue'
import AppIcon from '../AppIcon.vue'
import { store, selectScriptVersion } from '../../stores/app'

const emit = defineEmits(['collapse'])
const loadingId = ref('')

async function pick(versionId) {
  if (!versionId || versionId === store.viewerVersionId || loadingId.value) return
  loadingId.value = versionId
  try { await selectScriptVersion(versionId) } finally { loadingId.value = '' }
}

// 实际后端取值：generation | agent_adaptation | import | manual_edit
const SOURCE_LABELS = {
  generation: '生成',
  manual: '手改', manual_edit: '手改',
  agent: '改编', agent_adaptation: '改编',
  import: '导入',
}
function sourceLabel(t) {
  if (!t) return '生成'
  return SOURCE_LABELS[t] || t
}

function fmtMinute(iso) {
  if (!iso) return ''
  const d = new Date(iso)
  if (isNaN(d)) return String(iso)
  const p = (x) => String(x).padStart(2, '0')
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`
}

const versions = computed(() => store.versions || [])
</script>

<template>
  <div class="hist-panel">
    <div class="hp-head">
      <span class="hp-title">脚本修改历史</span>
      <span class="hp-cnt">{{ versions.length }}</span>
      <button class="hp-collapse" type="button" title="收起修改历史" @click="emit('collapse')">
        <AppIcon name="panel" />
      </button>
    </div>
    <div class="hp-scroll">
      <p v-if="!versions.length" class="hp-empty">
        还没有版本记录——生成或改编一次剧本后，这里会留下每一次修改。
      </p>
      <button
        v-for="(v, i) in versions" :key="v.id"
        type="button"
        class="hp-row" :class="{ on: v.id === store.viewerVersionId }"
        title="点击查看这一版正文"
        @click="pick(v.id)"
      >
        <span class="hp-desc">{{ v.label || '（未命名版本）' }}</span>
        <span class="hp-meta">
          <span class="hp-badge">{{ sourceLabel(v.source_type) }}</span>
          版本 {{ String(v.id).slice(-6) }} · {{ fmtMinute(v.created_at) }}
          <span v-if="i === 0" class="hp-tag">当前</span>
          <span v-else-if="v.id === store.viewerVersionId" class="hp-tag viewing">查看中</span>
          <span v-else-if="loadingId === v.id" class="hp-tag">加载…</span>
        </span>
      </button>
    </div>
    <div class="hp-foot">
      <AppIcon name="info" />
      <span>点一条版本可切换查看；最新一版是当前生效剧本</span>
    </div>
  </div>
</template>

<style scoped>
.hist-panel { display: flex; flex-direction: column; height: 100%; min-height: 0; }
.hp-head {
  display: flex; align-items: center; gap: 8px;
  padding: 12px 12px 8px; flex: none;
}
.hp-title { font-size: 14px; font-weight: 600; color: var(--ink); }
.hp-cnt {
  font-family: var(--mono); font-size: 10px; color: var(--accent);
  padding: 1px 6px; border-radius: 4px;
  background: var(--accent-soft);
}
.hp-collapse {
  margin-left: auto; width: 24px; height: 24px;
  display: grid; place-items: center; flex: none;
  border: none; border-radius: 5px; background: transparent;
  color: var(--dim); cursor: pointer;
}
.hp-collapse:hover { color: var(--ink); background: var(--surface-2); }
.hp-collapse :deep(svg) { width: 13px; height: 13px; }
.hp-scroll { flex: 1; min-height: 0; overflow-y: auto; padding: 0 8px 8px; }
.hp-empty { padding: 16px 8px; font-size: 12px; color: var(--dim); text-align: center; line-height: 1.7; }
.hp-row {
  position: relative;
  display: flex; flex-direction: column; align-items: stretch; gap: 3px;
  width: 100%; padding: 8px 10px; text-align: left; font: inherit; cursor: pointer;
  border: 0; border-bottom: 1px solid var(--line); border-radius: 0;
  background: transparent; margin: 0; overflow: hidden;
}
.hp-row.on {
  background: var(--sel-bg);
  border-radius: 8px;
}
.hp-row.on::before {
  content: ''; position: absolute; top: 8px; bottom: 8px; left: 2px;
  width: 2px; border-radius: 2px; background: var(--sel-bar);
}
.hp-row:hover { background: rgba(255, 255, 255, .045); }
.hp-desc { font-size: 12.5px; color: var(--ink); line-height: 1.5; }
.hp-meta {
  font-size: 10.5px; color: var(--dim);
  display: block; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
}
.hp-badge {
  font-style: normal; color: var(--muted);
  padding: 0 5px; border-radius: 4px; margin-right: 5px;
  background: rgba(255, 255, 255, .06);
}
.hp-tag { font-size: 10px; color: var(--accent); margin-left: 6px; }
.hp-tag.viewing { color: var(--muted); }
.hp-foot {
  display: flex; align-items: center; gap: 6px; flex: none;
  padding: 8px 12px; border-top: 1px solid var(--line);
  font-size: 10.5px; color: var(--dim);
}
.hp-foot :deep(svg) { width: 11px; height: 11px; flex: none; }
</style>
