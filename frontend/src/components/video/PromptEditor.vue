<template>
  <div class="prompt-editor-wrap" v-if="shot">
    <div class="prompt-editor-scrim" @click="$emit('close')"></div>
    <div class="prompt-editor" role="dialog" aria-modal="true" aria-label="编辑片段提示词">
      <div class="editor-header">
        <div>
          <h4>编辑片段提示词</h4>
          <p class="editor-sub">这是接下来生成视频使用的描述，保存后即可直接生成样片或成片。</p>
        </div>
        <button class="ghost small" type="button" aria-label="关闭" @click="$emit('close')">关闭</button>
      </div>

      <div class="editor-tabs" role="tablist" aria-label="提示词与修改历史">
        <button
          class="editor-tab" :class="{ on: tab === 'edit' }"
          type="button" role="tab" :aria-selected="tab === 'edit'"
          @click="tab = 'edit'"
        >编辑提示词</button>
        <button
          class="editor-tab" :class="{ on: tab === 'history' }"
          type="button" role="tab" :aria-selected="tab === 'history'"
          @click="tab = 'history'"
        >
          修改历史
          <span v-if="history.length" class="tab-count">{{ history.length }}</span>
        </button>
      </div>

      <template v-if="tab === 'edit'">
        <div class="shot-info">
          <span class="shot-badge">{{ shotTypeLabel }}</span>
          <span class="shot-title">{{ shot.subject || '未命名片段' }}</span>
        </div>

        <div class="editor-field">
          <label for="prompt-edit-text">片段提示词</label>
          <textarea
            id="prompt-edit-text"
            v-model="editedPrompt"
            class="prompt-textarea"
            rows="7"
            placeholder="描述这一段的画面：人物、场景、动作、运镜、光线与声音"
          />
          <div class="field-foot">
            <span>修改只在点击「保存修改」后生效。</span>
            <span class="char-count">{{ editedPrompt.length }} 字</span>
          </div>
        </div>

        <div v-if="auditItems.length" class="prompt-audit">
          <div class="audit-head">
            <span class="audit-mark"><AppIcon name="warning" /></span>
            <span>自动检查 · {{ auditItems.length }} 项提醒</span>
          </div>
          <p v-for="(item, i) in auditItems" :key="i" class="audit-item">{{ item }}</p>
          <p class="audit-foot">这些是自动检查的参考提示，不影响保存和生成。</p>
        </div>

        <div class="editor-field">
          <label>参考视频 <span>可选，最多 3 条</span></label>
          <div class="ref-video-list">
            <div v-for="(id, i) in refAssetIds" :key="id" class="ref-row">
              <span class="ref-idx">{{ i + 1 }}</span>
              <span class="ref-name">{{ assetName(id) }}</span>
              <button
                class="ref-del"
                type="button"
                title="移除这条参考视频"
                aria-label="移除参考视频"
                @click="refAssetIds.splice(i, 1)"
              ><AppIcon name="close" /></button>
            </div>
            <p v-if="!refAssetIds.length" class="ref-hint">
              可以把白模或参考片段挂在这里，帮助模型保持画面风格。
            </p>
            <button
              v-if="refAssetIds.length < 3"
              class="ref-add"
              type="button"
              @click="pickerOpen = !pickerOpen"
            >
              {{ pickerOpen ? '收起' : '＋ 从参考素材里选' }}
            </button>
          </div>
          <div v-if="pickerOpen" class="ref-picker">
            <button
              v-for="a in videoAssets"
              :key="a.id"
              class="ref-pick"
              type="button"
              :class="{ on: refAssetIds.includes(a.id) }"
              :disabled="!refAssetIds.includes(a.id) && refAssetIds.length >= 3"
              @click="toggleAsset(a.id)"
            >
              <span class="rp-name">{{ a.name }}</span>
              <span class="rp-meta">{{ assetMeta(a) }}</span>
            </button>
            <p v-if="!videoAssets.length" class="ref-empty">
              参考素材里还没有视频。到「资产库 → 参考素材」导入后再回来选。
            </p>
          </div>
          <div class="field-foot">
            <span>生成时会作为参考视频一起提交；自动接力的前一段成片不受影响。</span>
          </div>
        </div>

        <div class="editor-field">
          <label for="prompt-edit-note">修改备注 <span>可选</span></label>
          <textarea
            id="prompt-edit-note"
            v-model="note"
            class="note-textarea"
            rows="2"
            placeholder="记录这次改了什么，方便以后回看"
          />
        </div>

        <div class="editor-actions">
          <button class="ghost" type="button" @click="$emit('close')">取消</button>
          <button class="primary" type="button" :disabled="!editedPrompt.trim()" @click="review('save')">保存修改</button>
        </div>
      </template>

      <template v-else>
        <div class="history-browser">
          <aside class="history-side" aria-label="历史版本列表">
            <div class="history-side-head">
              <span>全部版本</span>
              <span>{{ history.length || 0 }} 个 · 新 → 旧</span>
            </div>
            <div v-if="historyLoading" class="history-empty">加载中…</div>
            <div v-else-if="!history.length" class="history-empty">还没有修改记录</div>
            <div v-else class="history-list">
              <button
                v-for="item in history"
                :key="item.version_id"
                class="history-item" :class="{ on: previewId === item.version_id }"
                type="button"
                @click="selectVersion(item)"
              >
                <span class="hi-main">
                  <span class="hi-title">{{ historyTitle(item) }}</span>
                  <span v-if="isCurrent(item)" class="hi-pill current">当前</span>
                  <span v-if="previewId === item.version_id" class="hi-pill viewing">查看中</span>
                </span>
                <span class="hi-time">{{ formatTime(item.created_at) }}</span>
              </button>
            </div>
          </aside>

          <section class="history-view" aria-label="历史版本预览">
            <template v-if="previewItem">
              <div class="preview-head">
                <div class="preview-meta">
                  <span class="preview-title">{{ historyTitle(previewItem) }}</span>
                  <span class="preview-time">{{ formatTime(previewItem.created_at) }}</span>
                  <span v-if="isCurrent(previewItem)" class="hi-pill current">当前</span>
                </div>
                <div class="preview-tools">
                  <div class="preview-tabs">
                    <button
                      class="preview-tab" :class="{ on: previewMode === 'prompt' }"
                      type="button" @click="previewMode = 'prompt'"
                    >提示词</button>
                    <button
                      class="preview-tab" :class="{ on: previewMode === 'diff' }"
                      type="button"
                      :disabled="!previewItem.prompt_changed || !previewItem.diff?.length"
                      @click="previewMode = 'diff'"
                    >改动对照</button>
                  </div>
                  <button class="preview-load" type="button" @click="loadPreview">载入编辑</button>
                </div>
              </div>
              <pre v-if="previewMode === 'diff'" class="preview-diff">{{ previewItem.diff.join('\n') }}</pre>
              <pre v-else class="preview-text">{{ previewItem.prompt }}</pre>
            </template>
            <div v-else class="history-empty">从左侧选择一个版本查看内容</div>
          </section>
        </div>

        <div class="editor-actions history-actions">
          <button class="ghost" type="button" @click="tab = 'edit'">返回编辑</button>
          <button class="primary" type="button" :disabled="!editedPrompt.trim()" @click="review('save')">保存修改</button>
        </div>
      </template>
    </div>
  </div>
</template>

<script setup>
import { computed, ref, watch } from 'vue'
import AppIcon from '../AppIcon.vue'
import { store, loadAssets } from '../../stores/app.js'

const props = defineProps({
  shot: { type: Object, default: null },
  history: { type: Array, default: () => [] },
  historyLoading: { type: Boolean, default: false },
})

const emit = defineEmits(['close', 'review'])

const SHOT_TYPE_ZH = {
  extreme_wide: '大远景',
  wide: '远景',
  medium: '中景',
  close_up: '近景',
  extreme_close_up: '特写',
  over_shoulder: '过肩',
  pov: '主观视角',
}
const shotTypeLabel = computed(() => SHOT_TYPE_ZH[props.shot?.shot_type] || '分镜')

const tab = ref('edit')
const editedPrompt = ref('')
const note = ref('')
// 参考视频：选参考素材（资产库里的本地文件），存的是素材 id。
const refAssetIds = ref([])
const pickerOpen = ref(false)
// 历史版本只读预览：不覆盖正在编辑的正文，点「载入编辑」才写回编辑框。
const previewId = ref('')
const previewMode = ref('prompt')
const previewTouched = ref(false)
const previewItem = computed(
  () => props.history.find((item) => item.version_id === previewId.value) || null,
)

watch(() => props.shot, (s) => {
  // 组头的可提交提示词是折叠后的组提示词——那才是最终发出去的那条，
  // 编辑器要编辑的就是它（与后端 unit_prompt / 前端 shownPrompt 同口径）。
  editedPrompt.value = s?.group_prompt || s?.video_prompt || ''
  note.value = cleanNote(s?.prompt_review_note)
  refAssetIds.value = [...(s?.reference_asset_ids || [])]
  tab.value = 'edit'
  previewId.value = ''
  previewMode.value = 'prompt'
  previewTouched.value = false
}, { immediate: true })

watch(() => props.history, (list) => {
  const arr = list || []
  if (!arr.length) {
    previewId.value = ''
    return
  }
  if (previewTouched.value && arr.some((item) => item.version_id === previewId.value)) {
    return
  }
  // 打开历史时默认看“上一版”，与当前可编辑的正文不重复；只有一版时再看当前版
  const fallback = arr.find((item) => !isCurrent(item)) || arr[0]
  previewId.value = fallback?.version_id || ''
  previewMode.value = 'prompt'
}, { immediate: true })

// 参考素材随作品变：打开编辑器时拉一次最新的。
watch(() => store.pid, (pid) => { if (pid) loadAssets(pid) }, { immediate: true })

/** 参考素材里可当参考视频的条目：本地导入的视频。 */
const videoAssets = computed(() =>
  (store.assets || []).filter(a => a.kind === 'video' && a.source === 'upload'),
)

function assetName(id) {
  const hit = (store.assets || []).find(a => a.id === id)
  return hit ? hit.name : '（素材已删除）'
}

function assetMeta(a) {
  if (a.duration_sec) return `${a.duration_sec.toFixed(1)}s`
  return ''
}

function toggleAsset(id) {
  const i = refAssetIds.value.indexOf(id)
  if (i >= 0) refAssetIds.value.splice(i, 1)
  else if (refAssetIds.value.length < 3) refAssetIds.value.push(id)
}

/** 旧版本里系统写过的内部状态备注不当作“修改备注”展示给用户。 */
function cleanNote(raw) {
  const text = String(raw || '').trim()
  if (!text) return ''
  if (/^对话中(?:批准|编辑)/.test(text) || /^批量(?:审阅|批准)/.test(text)) return ''
  return text
}

const auditItems = computed(() => {
  // 展示服务端落库的确定性审计结论（DP 生成时与人工保存时都会刷新）。
  return Array.isArray(props.shot?.prompt_audit) ? props.shot.prompt_audit : []
})

function isCurrent(item) {
  return item?.version_id === store.videoVersionId
}

/** 历史条目标题只用用户能懂的动作词，不暴露内部版本标签/审阅状态。 */
function historyTitle(item) {
  const label = String(item?.label || '')
  if (/重生成|重新生成|生产工作流/.test(label)) return '重新生成提示词'
  if (/替换/.test(label)) return '替换提示词文字'
  if (/参数/.test(label)) return '调整片段参数'
  if (item?.source_type === 'agent') return '重新生成提示词'
  if (item?.source_type === 'manual') return '修改提示词'
  return '历史版本'
}

function selectVersion(item) {
  previewId.value = item.version_id
  previewTouched.value = true
  previewMode.value = 'prompt'
}

function loadPreview() {
  if (!previewItem.value) return
  editedPrompt.value = previewItem.value.prompt || ''
  tab.value = 'edit'
}

function review(decision) {
  emit('review', {
    ...props.shot,
    // 单独用一个 key 传编辑后的原文：组头的 group_prompt 与单镜的 video_prompt
    // 是两个字段，不能用 video_prompt 覆盖（会写错字段，提交时 409）。
    prompt: editedPrompt.value.trim(),
    prompt_review_note: note.value.trim(),
    reference_asset_ids: [...refAssetIds.value],
    decision,
  })
}

function formatTime(value) {
  if (!value) return ''
  return new Intl.DateTimeFormat('zh-CN', {
    month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit',
  }).format(new Date(value))
}
</script>

<style scoped>
/* 浮层：编辑器在 App 层，从侧栏或工作台打开都是这一块 */
.prompt-editor-wrap { position: fixed; inset: 0; z-index: 120; display: grid; place-items: center; }
.prompt-editor-scrim {
  position: absolute; inset: 0; background: oklch(0 0 0 / .55);
  backdrop-filter: blur(4px);
}
.prompt-editor {
  position: relative; z-index: 1;
  width: min(840px, 94vw); max-height: 88vh; overflow-y: auto;
  background: var(--panel-solid); border: 1px solid var(--line-strong);
  border-radius: 14px; padding: 20px 22px 18px;
  box-shadow: var(--shadow-3);
  animation: modal-pop 180ms var(--ease);
}
@keyframes modal-pop { from { opacity: 0; transform: scale(.97) translateY(8px); } }
.editor-header { display: flex; justify-content: space-between; align-items: flex-start; gap: 16px; margin-bottom: 12px; }
.editor-header h4 { margin: 0; font-size: 16px; font-weight: 600; color: var(--ink); letter-spacing: -.01em; }
.editor-sub { margin: 5px 0 0; font-size: 12px; line-height: 1.5; color: var(--muted); }

/* 编辑 / 修改历史 切换 */
.editor-tabs {
  display: inline-flex; gap: 2px; padding: 2px; margin-bottom: 14px;
  background: rgba(255, 255, 255, .045); border-radius: var(--radius-md);
}
.editor-tab {
  height: 30px; padding: 0 12px; border: none; border-radius: var(--radius-sm);
  background: transparent; color: var(--muted); cursor: pointer;
  font-size: 12.5px; display: inline-flex; align-items: center; gap: 6px;
  transition: background-color 140ms var(--ease), color 140ms var(--ease);
}
.editor-tab:hover { color: var(--ink); }
.editor-tab.on { background: rgba(255, 255, 255, .1); color: var(--ink); font-weight: 500; }
.tab-count { font: 10.5px/1 var(--mono); color: var(--dim); }
.editor-tab.on .tab-count { color: var(--muted); }

.shot-info { display: flex; align-items: center; gap: 8px; margin-bottom: 14px; font-size: 13px; min-width: 0; }
.shot-title { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--ink); }
.shot-badge {
  flex: none; font-size: 11px; padding: 2px 8px; border-radius: 6px;
  background: var(--accent-soft); color: var(--accent);
}

.editor-field { margin-bottom: 14px; }
.editor-field label { display: block; font-size: 12px; color: var(--muted); margin-bottom: 6px; }
.editor-field label span { color: var(--dim); font-size: 11px; }

.prompt-audit {
  margin: -4px 0 14px; padding: 10px 12px;
  background: color-mix(in oklch, var(--warn, #eab308) 7%, transparent);
  border: 1px solid color-mix(in oklch, var(--warn, #eab308) 24%, var(--line));
  border-radius: var(--radius-md);
}
.audit-head { display: flex; align-items: center; gap: 6px; font-size: 11.5px; color: var(--warn, #eab308); margin-bottom: 5px; }
.audit-mark { font-size: 12px; display: inline-flex; }
.audit-item { margin: 4px 0; font-size: 12px; line-height: 1.55; color: var(--ink); }
.audit-foot { margin: 7px 0 0; font-size: 10.5px; color: var(--dim); line-height: 1.4; }

.prompt-textarea {
  width: 100%; padding: 11px 12px; background: var(--code-bg); border: 1px solid var(--line);
  border-radius: var(--radius-md); color: var(--ink); font-size: 13px; font-family: inherit;
  resize: vertical; box-sizing: border-box; line-height: 1.65;
  transition: border-color 140ms var(--ease), box-shadow 140ms var(--ease);
}
.prompt-textarea:focus {
  outline: none; border-color: color-mix(in oklch, var(--accent) 55%, var(--line));
  box-shadow: 0 0 0 3px var(--accent-soft);
}
.note-textarea {
  width: 100%; padding: 8px 10px; background: var(--code-bg); border: 1px solid var(--line);
  border-radius: var(--radius-md); color: var(--ink); font-size: 12px; font-family: inherit;
  resize: vertical; box-sizing: border-box; line-height: 1.5;
  transition: border-color 140ms var(--ease), box-shadow 140ms var(--ease);
}
.note-textarea:focus {
  outline: none; border-color: color-mix(in oklch, var(--accent) 55%, var(--line));
  box-shadow: 0 0 0 3px var(--accent-soft);
}

.ref-video-list { display: flex; flex-direction: column; gap: 6px; }
.ref-row { display: flex; align-items: center; gap: 6px; }
.ref-idx {
  flex: none; width: 18px; height: 18px; display: grid; place-items: center;
  border-radius: 4px; border: 1px solid var(--line);
  color: var(--accent); font: 600 10px/1 var(--mono);
}
.ref-name {
  flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis;
  white-space: nowrap; font-size: 12px; color: var(--ink);
}
.ref-empty { font-size: 11.5px; line-height: 1.6; color: var(--dim); }
.ref-hint { margin: 0; font-size: 11.5px; line-height: 1.6; color: var(--dim); }
.ref-del {
  flex: none; width: 22px; height: 22px; border: none;
  border-radius: var(--radius-sm); background: rgba(255, 255, 255, .06); color: var(--muted);
  cursor: pointer; font-size: 12px; line-height: 1;
}
.ref-del:hover { color: var(--bad); background: color-mix(in oklch, var(--bad) 14%, transparent); }
.ref-add {
  align-self: flex-start; padding: 4px 10px; border: 1px dashed var(--line);
  border-radius: var(--radius-sm); background: transparent; color: var(--muted);
  cursor: pointer; font-size: 11px;
}
.ref-add:hover { color: var(--ink); border-color: var(--line-strong); background: rgba(255, 255, 255, .04); }

/* 参考素材选择面板 */
.ref-picker {
  display: flex; flex-direction: column; gap: 4px;
  margin: 6px 0 2px; padding: 6px;
  background: var(--code-bg); border: 1px solid var(--line);
  border-radius: var(--radius-md);
  max-height: 168px; overflow-y: auto;
}
.ref-pick {
  display: flex; align-items: baseline; gap: 8px; width: 100%;
  padding: 5px 7px; border: 1px solid transparent; border-radius: var(--radius-sm);
  background: transparent; color: var(--muted);
  cursor: pointer; font-size: 12px; text-align: left;
}
.ref-pick:hover:not(:disabled) { background: rgba(255, 255, 255, .05); color: var(--ink); }
.ref-pick.on { border-color: var(--sel-line); background: var(--sel-bg); color: var(--ink); }
.ref-pick:disabled { opacity: .45; cursor: default; }
.rp-name { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.rp-meta { flex: none; font: 10px/1 var(--mono); color: var(--dim); }

/* 修改历史：左侧可滚动版本列表 + 右侧大预览，不再整列堆叠 */
.history-browser {
  display: grid; grid-template-columns: 220px minmax(0, 1fr);
  gap: 12px; height: 400px; min-height: 0;
}
.history-side {
  display: flex; flex-direction: column; min-height: 0; overflow: hidden;
  border: 1px solid var(--line); border-radius: 10px; background: var(--surface);
}
.history-side-head {
  flex: none; display: flex; align-items: baseline; justify-content: space-between; gap: 8px;
  padding: 9px 10px; border-bottom: 1px solid var(--line);
  font-size: 11.5px; font-weight: 500; color: var(--muted);
}
.history-side-head span:last-child { font-size: 10.5px; color: var(--dim); font-weight: 400; }
.history-list {
  flex: 1; min-height: 0; overflow-y: auto;
  padding: 6px; display: flex; flex-direction: column; gap: 3px;
}
.history-item {
  flex: none; display: flex; flex-direction: column; align-items: flex-start; gap: 4px;
  width: 100%; padding: 7px 8px; text-align: left;
  border: 1px solid transparent; border-radius: var(--radius-sm);
  background: transparent; color: var(--muted); cursor: pointer;
  transition: background-color 130ms var(--ease), border-color 130ms var(--ease), color 130ms var(--ease);
}
.history-item:hover { background: rgba(255, 255, 255, .05); color: var(--ink); }
.history-item.on { border-color: var(--sel-line); background: var(--sel-bg); color: var(--ink); }
.hi-main { display: flex; align-items: center; gap: 5px; min-width: 0; flex-wrap: wrap; }
.hi-title { font-size: 12px; line-height: 1.4; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.hi-pill {
  flex: none; font-size: 9.5px; line-height: 1; padding: 2px 5px; border-radius: 4px;
  background: rgba(255, 255, 255, .07); color: var(--muted);
}
.hi-pill.current { background: var(--accent-soft); color: var(--accent); }
.hi-pill.viewing { background: rgba(255, 255, 255, .1); color: var(--ink); }
.hi-time { font: 10px/1 var(--mono); color: var(--dim); font-variant-numeric: tabular-nums; }

.history-view {
  display: flex; flex-direction: column; min-width: 0; min-height: 0; overflow: hidden;
  border: 1px solid var(--line); border-radius: 10px; background: var(--code-bg);
}
.preview-head {
  flex: none; display: flex; align-items: center; justify-content: space-between; gap: 10px;
  flex-wrap: wrap; padding: 9px 11px; border-bottom: 1px solid var(--line);
  background: color-mix(in oklch, var(--surface-2) 55%, transparent);
}
.preview-meta { display: flex; align-items: center; gap: 6px; min-width: 0; flex-wrap: wrap; }
.preview-title { font-size: 12px; font-weight: 600; color: var(--ink); }
.preview-time { font: 10px/1 var(--mono); color: var(--dim); }
.preview-tools { display: flex; align-items: center; gap: 8px; flex: none; }
.preview-tabs {
  display: inline-flex; gap: 2px; padding: 2px;
  border-radius: var(--radius-sm); background: rgba(255, 255, 255, .06);
}
.preview-tab {
  height: 22px; padding: 0 8px; border: none; border-radius: 4px;
  background: transparent; color: var(--muted); cursor: pointer; font-size: 11px;
}
.preview-tab:hover:not(:disabled) { color: var(--ink); }
.preview-tab.on { background: rgba(255, 255, 255, .12); color: var(--ink); }
.preview-tab:disabled { opacity: .35; cursor: not-allowed; }
.preview-load {
  height: 26px; padding: 0 10px; border: none; border-radius: var(--radius-sm);
  background: var(--accent-soft); color: var(--accent); font-size: 11px; cursor: pointer;
}
.preview-load:hover { background: color-mix(in oklch, var(--accent) 22%, transparent); }
.preview-text, .preview-diff {
  flex: 1; min-height: 0; margin: 0; padding: 12px 14px; overflow-y: auto;
  white-space: pre-wrap; word-break: break-word;
}
.preview-text { font-size: 12.5px; line-height: 1.75; color: var(--ink); font-family: inherit; }
.preview-diff { font: 11px/1.6 var(--mono); color: var(--muted); }
.history-empty {
  flex: 1; display: grid; place-items: center; padding: 24px;
  font-size: 12px; color: var(--dim); text-align: center;
}
.history-actions { margin-top: 12px; }

.field-foot { display: flex; justify-content: space-between; gap: 12px; margin-top: 6px; color: var(--dim); font-size: 10.5px; line-height: 1.4; }
.char-count { flex: none; font-variant-numeric: tabular-nums; }
.editor-actions { display: flex; gap: 8px; flex-wrap: wrap; justify-content: flex-end; padding-top: 2px; }

@media (max-width: 720px) {
  .prompt-editor { padding: 16px 14px; }
  .history-browser { grid-template-columns: minmax(0, 1fr); height: auto; }
  .history-side { max-height: 160px; }
  .history-view { height: 300px; }
  .field-foot { display: block; }
  .char-count { display: block; margin-top: 3px; }
  .editor-actions { justify-content: stretch; }
  .editor-actions > * { flex: 1; }
}
</style>
