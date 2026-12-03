<script setup>
// =====================================================================
// ChatComposer.vue —— 工作区输入区
//
// 卡片本体与首页共用 ComposerCard.vue；这里只管工作区特有的：
// 粘贴/上传图片、上下文提示、生成阶段状态。
// 图片：选文件 / Ctrl+V 粘贴截图 → 立即上传（字节入库）→ 预览可删除，
//       发送时随消息带上图片 id，模型本轮识图、之后每轮仍在上下文里。
// 交互：Enter 发送 / Shift+Enter 换行（含输入法 composing 保护）。
// =====================================================================

import { ref, reactive, computed, watch, nextTick, onMounted, onUnmounted } from 'vue'
import {
  store, sendMessage, clearHint, loadModelStatus, loadProviders, loadSkills, notify, useSkill, watchChatQueue, stopActiveChatTurn,
} from '../stores/app'
import { api, uploadChatImage } from '../api'
import ComposerCard from './ComposerCard.vue'

const emit = defineEmits(['open-skills'])

const text = ref('')
const card = ref(null)
const sending = ref(false)
let draftSubmission = null

// ---- 图片上传（对话多模态） ----
const attachedImages = ref([])   // [{ id, url, name, uploading }]
const uploadingCount = ref(0)
const fileInput = ref(null)

const hasImages = computed(() => attachedImages.value.some((i) => i.id))
// 只挂了一个技能、正文没字也能发（技能本身就是这句消息的全部意思）。
const canSend = computed(
  () => (!!text.value.trim() || hasImages.value || !!store.pendingSkill)
    && uploadingCount.value === 0 && !sending.value)

onMounted(() => {
  loadModelStatus()
  loadProviders()
  // 技能清单：输入框的「/」候选与技能 chip 的中文名都要它
  // （此前只有打开技能页时才拉，别处拿不到）。
  loadSkills()
  watchChatQueue()
  document.addEventListener('paste', onPaste)
})
onUnmounted(() => document.removeEventListener('paste', onPaste))

async function addImageFiles(files) {
  const images = [...files].filter((f) => f.type.startsWith('image/'))
  if (!images.length) return
  for (const file of images) {
    const item = reactive({ id: null, url: '', name: file.name, uploading: true, preview: URL.createObjectURL(file) })
    attachedImages.value.push(item)
    if (attachedImages.value.length > 4) attachedImages.value.splice(0, attachedImages.value.length - 4)
    uploadingCount.value++
    try {
      const res = await uploadChatImage(file)
      item.id = res.id
      item.url = res.url
    } catch (e) {
      notify(`图片上传失败：${e.message}`)
      const idx = attachedImages.value.indexOf(item)
      if (idx >= 0) attachedImages.value.splice(idx, 1)
    } finally {
      item.uploading = false
      uploadingCount.value--
    }
  }
}

/** 「＋」里的「引用资产」：直接打开输入框的 @ 候选。 */
function openMention() {
  card.value?.openMention?.()
}

function pickImages() {
  fileInput.value?.click()
}

function onFileChosen(e) {
  addImageFiles(e.target.files || [])
  e.target.value = ''
}

function removeImage(item) {
  const idx = attachedImages.value.indexOf(item)
  if (idx >= 0) {
    URL.revokeObjectURL(item.preview)
    attachedImages.value.splice(idx, 1)
  }
}

function onPaste(e) {
  // 聚焦在输入框时的粘贴截图/复制图片才收；其他场景（如剧本编辑器）不抢。
  const ta = card.value?.$el?.querySelector('textarea')
  if (!ta || !(e.target === ta || ta.contains(e.target))) return
  const files = [...(e.clipboardData?.files || [])]
  if (files.length) {
    e.preventDefault()
    addImageFiles(files)
  }
}

// ---- @ 引用的资产：随本轮消息一起发给 Agent ----
const refs = ref([])
/** 「/」面板选中技能：把技能挂到这条消息上（与技能页同款行为，D-XX）。 */
function onSkillPicked(skill) {
  useSkill(skill)
}

function onAssetPicked(item) {
  if (!item?.id) return
  if (refs.value.some((r) => r.id === item.id)) return
  refs.value = [...refs.value, { kind: item.kind, id: item.id, name: item.name }]
}

async function send(guide = false) {
  if (sending.value) return
  const t = text.value.trim()
  // 只有技能引用、没写字也能发（技能就是这句话的全部意思）。
  if ((!t && !hasImages.value && !store.pendingSkill) || uploadingCount.value > 0) return
  const imageIds = attachedImages.value.filter((i) => i.id).map((i) => i.id)
  const used = refs.value
  const fingerprint = JSON.stringify([store.pid, store.convId, t, imageIds, used, store.pendingSkill?.name])
  if (draftSubmission?.fingerprint !== fingerprint) draftSubmission = { fingerprint, id: crypto.randomUUID() }
  const requestId = draftSubmission.id
  sending.value = true
  try {
    let result = await sendMessage(t, imageIds, used, guide, requestId)
    if (result === 'full' && !guide) {
      if (!window.confirm('等待消息已满。中断当前回复，将这条消息作为「引导」立即发送？')) return
      result = await sendMessage(t, imageIds, used, true, requestId)
    }
    if (result !== true) return
    draftSubmission = null
    attachedImages.value.forEach((i) => URL.revokeObjectURL(i.preview))
    text.value = ''
    attachedImages.value = []
    refs.value = []
  } finally { sending.value = false }
}

function cycleResolution() {
  const opts = ['768P', '1080P']
  const cur = store.videoResolution || '768P'
  const i = opts.indexOf(cur)
  store.setVideoResolution(opts[(i + 1) % opts.length])
}

// 开始页主按钮 / 编辑态空态的「输入我的想法」：聚焦输入框
watch(() => store.focusSeq, () => nextTick(() => card.value?.focus()))
watch(() => store.convId, () => nextTick(() => card.value?.focus()))

// 示例模板把文本填进输入框（不自动发送，由用户确认后发出）。
watch(() => store.draftSeq, () => {
  if (!store.draft) return
  text.value = store.draft
  nextTick(() => card.value?.focus())
})
</script>

<template>
  <div class="composer">
    <button v-if="store.chatQueue?.active" type="button" :disabled="store.chatQueue.active.stopping"
      @click="stopActiveChatTurn">{{ store.chatQueue.active.stopping ? '正在停止' : '停止当前回复' }}</button>
    <input
      ref="fileInput"
      type="file"
      accept="image/png,image/jpeg,image/webp,image/gif"
      multiple
      hidden
      @change="onFileChosen"
    />
    <ComposerCard
      ref="card"
      v-model:text="text"
      placeholder="描述想法、贴剧本或上传参考 —— / 用技能 · @ 引素材 · ＋ 传图，和问剧 Agent 一起创作"
      :can-send="canSend"
      :busy="false"
      :hint-text="store.hint"
      @send="send(false)"
      @open-settings="store.showSettings = true"
      @open-skills="emit('open-skills')"
      @focus-input="clearHint"
      :assets="store.assetIndex"
      :skills="store.skills"
      @asset-picked="onAssetPicked"
      @skill-picked="onSkillPicked"
      @new-project="store.showNewProject = true"
    >
      <!-- 「＋」= 往这条消息里加什么：图片 / 资产引用。
           「打开资产库」「生成资产图」是应用的动作，在顶栏与右栏，不在这里。 -->
      <template #menu="{ close }">
        <button class="menu-item" type="button" role="menuitem" @click.stop="close(); pickImages()">
          上传图片
        </button>
        <button class="menu-item" type="button" role="menuitem" @click.stop="close(); openMention()">
          引用资产
        </button>
        <button class="menu-item" type="button" role="menuitem" @click.stop="close(); emit('open-skills')">
          技能
        </button>
        <button
          class="menu-item"
          type="button"
          role="menuitem"
          @click.stop="close(); store.showNewProject = true"
        >新建作品</button>
      </template>

      <template #attachments>
        <div v-if="attachedImages.length" class="image-strip" aria-label="待发送图片">
          <div v-for="item in attachedImages" :key="item.preview" class="image-thumb" :class="{ uploading: item.uploading }">
            <img :src="item.preview" alt="待发送图片" />
            <button class="thumb-remove" aria-label="移除图片" @click.stop="removeImage(item)">
              ✕
            </button>
            <span v-if="item.uploading" class="thumb-mask">上传中</span>
          </div>
        </div>
      </template>
    </ComposerCard>
    <button v-if="store.chatQueue.active" class="guide-button" type="button"
      :disabled="!canSend" @click="send(true)">引导当前回复</button>
  </div>
</template>

<style scoped>
/* 输入区：横向内边距与对话流一致，内容列同宽（--thread-w），左右对齐 */
.composer {
  padding: var(--space-3) clamp(var(--space-4), 4vw, 42px) var(--space-4);
  background: transparent;
}
.composer > :deep(.cc) {
  max-width: var(--thread-w);
  margin: 0 auto;
}
.guide-button { display: block; margin: 8px auto 0; padding: 5px 12px; color: var(--ink);
  background: var(--surface); border: 1px solid var(--line-strong); border-radius: var(--radius-sm); cursor: pointer; }
.guide-button:disabled { opacity: .45; cursor: default; }

/* 待发送图片 */
.image-strip { display: flex; gap: 6px; flex-wrap: wrap; margin-top: 10px; }
.image-thumb {
  position: relative; width: 56px; height: 56px; border-radius: var(--radius-md);
  overflow: hidden; border: 1px solid var(--line);
}
.image-thumb img { width: 100%; height: 100%; object-fit: cover; }
.thumb-remove {
  position: absolute; top: 2px; right: 2px; width: 18px; height: 18px;
  border: 0; border-radius: 50%; display: grid; place-items: center;
  background: rgba(0, 0, 0, .66); color: #fff; cursor: pointer; font-size: 10px; line-height: 1;
}
.thumb-mask {
  position: absolute; inset: 0; display: grid; place-items: center;
  background: rgba(0, 0, 0, .55); font-size: 11px; color: rgba(255, 255, 255, .85);
}

/* 胶囊下拉 */
.cc-pop {
  position: absolute;
  bottom: calc(100% + 8px);
  left: 0;
  min-width: 220px;
  max-height: 280px;
  overflow-y: auto;
  padding: 6px;
  border-radius: var(--radius-lg);
  background: rgba(22, 22, 28, .97);
  border: 1px solid rgba(255, 255, 255, .1);
  box-shadow: var(--shadow-3);
  z-index: 30;
}

.cc-pop-item {
  display: flex; flex-direction: column; align-items: flex-start; gap: 1px;
  width: 100%; text-align: left;
  padding: 7px 10px; border-radius: var(--radius-sm);
  background: transparent; border: 0;
  color: var(--muted); font-family: inherit; cursor: pointer;
}
.cc-pop-item:hover { background: rgba(255, 255, 255, .09); color: #fff; }
.pop-label { font-size: 12.5px; color: var(--ink); }
.pop-desc { font-size: 11px; color: var(--dim); }
.pop-empty { padding: 12px; font-size: 11.5px; color: var(--dim); }

/* 菜单条目（挂在 ComposerCard 的插槽里） */

</style>
