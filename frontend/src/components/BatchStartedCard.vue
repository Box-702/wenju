<script setup>
// =====================================================================
// BatchStartedCard.vue —— 对话里的「出片已开始」卡
//
// 后端在批次启动成功后会发一条 batch_started 载荷（app/chat/tools/video.py）。
// 卡片就地显示当前阶段/队列位置/已等待时间/卡住提示，数据源与分镜页的
// 出片队列共用全局轮询（store.videoBatch / ensureBatchPolling）。
// =====================================================================

import { computed, onMounted } from 'vue'
import { store, pollVideoBatch, ensureBatchPolling } from '../stores/app'

const props = defineProps({
  payload: { type: Object, required: true }, // { type, batch_id, project_id }
})

/** 「看进度」直达分镜页（旧产出页已删，2026-11-21）。 */
function goClips() {
  store.overlay = null
  store.wbView = 'clips'
}

const batch = computed(() => store.videoBatch)

// 只有当前作品、且是同一批次时才把进度接到这张卡上；
// 换了作品或重开批次，卡片就停在「已开始」不装作还在跑。
// 服务重启后内存批次消失，允许用恢复出来的在途任务继续显示。
const sameBatch = computed(
  () => !!batch.value && (
    (batch.value.id && batch.value.id === props.payload.batch_id)
    || (batch.value.recovered && (!props.payload.project_id || props.payload.project_id === store.pid))
  ),
)
const done = computed(() => batch.value?.completed ?? Object.keys(batch.value?.results || {}).length)
const total = computed(() => batch.value?.total ?? 0)
const pos = computed(() => Math.min((batch.value?.current_index ?? 0) + 1, total.value || 0))
const stage = computed(
  () => batch.value?.stage_label || batch.value?.current_job?.stage_label || '生成中',
)
const elapsed = computed(() => {
  const sec = batch.value?.current_job?.elapsed_sec ?? batch.value?.elapsed_sec
  return sec == null ? '' : fmtDuration(sec)
})
const percent = computed(() => Math.max(0, Math.min(100, Math.round(Number(batch.value?.progress || 0) * 100))))
const running = computed(
  () => sameBatch.value && batch.value.status === 'running',
)
const failed = computed(
  () => sameBatch.value && (batch.value.status === 'failed' || batch.value.status === 'aborted'),
)
const statusText = computed(() => {
  if (!sameBatch.value) return '已提交，正在接入进度…'
  const st = batch.value.status
  if (st === 'done') return `✓ 全部出片（${done.value}/${total.value}）`
  if (st === 'failed') return `中断：${batch.value.error || '未知原因'}`
  if (st === 'aborted') return '已终止'
  if (st === 'awaiting_approval') return `等待确认（${done.value}/${total.value}）`
  if (batch.value.mode === 'active') {
    return `${stage.value}${elapsed.value ? ` · 已等待 ${elapsed.value}` : ''}`
  }
  return `${stage.value} ${pos.value}/${total.value}`
})
const queueLine = computed(() => {
  if (!sameBatch.value || !running.value) return ''
  const bits = []
  if (batch.value.mode !== 'active') bits.push(`当前第 ${pos.value}/${total.value} 个片段`)
  bits.push(stage.value)
  if (elapsed.value) bits.push(`已等待 ${elapsed.value}`)
  return bits.join(' · ')
})
function fmtDuration(value) {
  const s = Math.max(0, Math.floor(Number(value) || 0))
  if (s >= 3600) {
    return `${Math.floor(s / 3600)}:${String(Math.floor((s % 3600) / 60)).padStart(2, '0')}:${String(s % 60).padStart(2, '0')}`
  }
  return `${String(Math.floor(s / 60)).padStart(2, '0')}:${String(s % 60).padStart(2, '0')}`
}

// 从对话工具启动的批次也要立刻接入轮询——不然这张卡停在「已提交」不动。
onMounted(async () => {
  await pollVideoBatch()
  ensureBatchPolling()
})
</script>

<template>
  <div class="card batch" :class="{ failed }">
    <div class="top">
      <h3>🎬 出片已开始</h3>
      <span class="flex1"></span>
      <span class="mono" :class="failed ? 'err' : 'muted'">{{ statusText }}</span>
    </div>
    <p class="desc">
      已按顺序开始出片：前一段成片会自动作为后一段的参考，让人物与光线更连贯。
    </p>
    <p v-if="queueLine" class="queue-line">
      {{ queueLine }}<template v-if="sameBatch && percent > 0"> · 进度 {{ percent }}%</template>
    </p>
    <div v-if="sameBatch && running" class="bar" aria-hidden="true">
      <i :style="{ width: Math.max(4, percent) + '%' }"></i>
    </div>
    <p v-if="sameBatch && batch.stuck" class="warn-line">{{ batch.stuck_reason }}</p>
    <p v-else-if="sameBatch && running && batch.current_job?.error_message" class="warn-line">
      {{ batch.current_job.error_message }}
    </p>
    <p v-if="sameBatch && running" class="live-note">每 3 秒自动刷新队列位置</p>
    <div class="actions">
      <button class="btn ghost small" @click="goClips">看进度</button>
    </div>
  </div>
</template>

<style scoped>
.batch { padding: 12px 14px; }
.top { display: flex; align-items: center; gap: 10px; }
h3 { margin: 0; font-size: 13px; font-weight: 600; color: var(--ink); }
.flex1 { flex: 1; }
.muted { font-size: 11.5px; color: var(--muted); }
.err { font-size: 11.5px; color: var(--ink); }
.desc { margin: 8px 0 8px; font-size: 12.5px; line-height: 1.7; color: var(--muted); }
.queue-line {
  margin: 0 0 6px; font-size: 11.5px; line-height: 1.55;
  color: var(--ink); font-variant-numeric: tabular-nums;
}
.bar {
  height: 4px; margin: 0 0 7px; border-radius: 999px;
  background: rgba(255, 255, 255, .07); overflow: hidden;
}
.bar i {
  display: block; height: 100%; border-radius: inherit; background: var(--accent);
  transition: width 350ms var(--ease);
}
.warn-line {
  margin: 0 0 6px; padding: 6px 8px; border-radius: var(--radius-sm);
  background: color-mix(in oklch, var(--warn) 10%, transparent);
  color: var(--warn); font-size: 11.5px; line-height: 1.55;
}
.live-note { margin: 0 0 8px; font-size: 10.5px; color: var(--dim); }
.actions { display: flex; align-items: center; gap: 8px; }
.btn {
  padding: 7px 14px; border-radius: var(--radius-md); font-size: 12.5px;
  border: none; cursor: pointer; background: rgba(255, 255, 255, .06); color: var(--ink);
}
.btn.ghost { background: transparent; color: var(--muted); }
.btn.ghost.small { padding: 5px 10px; font-size: 12px; }
</style>
