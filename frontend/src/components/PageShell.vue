<script setup>
// =====================================================================
// PageShell.vue —— 全屏页面外壳
//
// 资产库 / 技能 / 产出 都是「从对话点进去的一个页面」，不是一个常驻面板。
// 这个壳负责：顶栏（返回 + 标题 + 右侧动作区）+ 内容区。
// =====================================================================

import AppIcon from './AppIcon.vue'

defineProps({
  title: { type: String, required: true },
  subtitle: { type: String, default: '' },
  backText: { type: String, default: '返回对话' },
})

const emit = defineEmits(['close'])
</script>

<template>
  <div class="ps">
    <!-- 极光背景：和首页同一套（HomePage 的 .aurora），整页浮层才不像另一个软件 -->
    <div class="ps-aurora" aria-hidden="true">
      <span class="blob blob-blue"></span>
      <span class="blob blob-violet"></span>
      <span class="blob blob-red"></span>
      <span class="blob blob-teal"></span>
      <span class="grain"></span>
    </div>
    <header class="ps-head">
      <button class="ps-back" type="button" @click="emit('close')">
        <AppIcon name="arrow-left" /> {{ backText }}
      </button>
      <div class="ps-title-wrap">
        <h2 class="ps-title">{{ title }}</h2>
        <span v-if="subtitle" class="ps-sub">{{ subtitle }}</span>
      </div>
      <div class="ps-actions">
        <slot name="actions" />
      </div>
    </header>
    <div class="ps-body">
      <slot />
    </div>
  </div>
</template>

<style scoped>
/* 整页浮层：底色要和首页一致——同一套极光背景 + 深色底，
   否则从首页点进资产库/技能/产出，像换了一个软件。 */
.ps {
  position: fixed;
  top: 0; right: 0; bottom: 0; left: var(--sidebar-w, 232px);
  z-index: 40;
  display: flex;
  flex-direction: column;
  background:
    radial-gradient(900px 520px at 84% -8%, rgba(64, 158, 255, .08), transparent 70%),
    var(--bg);
}
.ps-aurora {
  position: absolute; inset: 0; z-index: 0; pointer-events: none;
  overflow: hidden;
}
.ps-aurora .blob { display: none; }
.ps-head, .ps-body { position: relative; z-index: 1; }

.ps-head {
  display: flex;
  align-items: center;
  gap: 14px;
  padding: 18px clamp(20px, 3vw, 32px);
  border-bottom: 1px solid var(--line);
}

.ps-back {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 32px;
  padding: 0 10px;
  border-radius: var(--radius-md);
  background: transparent;
  border: none;
  color: var(--muted);
  font-size: 12.5px;
  font-family: inherit;
  cursor: pointer;
  transition: color 140ms var(--ease), background 140ms var(--ease);
}

.ps-back:hover { color: var(--ink); background: rgba(255, 255, 255, .07); }
.ps-back .app-ic { width: 14px; height: 14px; }

.ps-title-wrap { flex: 1; min-width: 0; display: flex; align-items: baseline; gap: 10px; }

.ps-title {
  margin: 0;
  font-size: 20px;
  font-weight: 600;
  color: var(--ink);
}

.ps-sub { font-size: 12.5px; color: var(--muted); }

.ps-actions { display: flex; align-items: center; gap: 8px; }

.ps-body {
  flex: 1;
  overflow-y: auto;
  padding: 24px clamp(20px, 3vw, 32px) 56px;
}
</style>
