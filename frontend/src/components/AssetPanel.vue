<template>
  <div class="asset-panel">
    <input ref="refAudioInput" type="file" accept="audio/*" hidden @change="onRefAudioChosen" />
    <!-- 新建作品 -->
    <div v-if="section === 'all'" class="panel-section">
      <button class="new-task" @click="store.showNewProject = true">
        <AppIcon name="plus" />
        <span>新建作品</span>
      </button>
    </div>

    <!-- 技能：主 Agent 能加载的技能；点一下预填进输入框 -->
    <div v-if="section === 'all'" class="panel-section">
      <div class="section-head">
        <span class="section-title">技能</span>
      </div>
      <button
        v-for="s in store.skills" :key="s.name"
        class="skill-item"
        :title="s.description"
        @click="useSkill(s)"
      >
        <span class="skill-name">{{ s.name }}</span>
        <span class="skill-desc">{{ s.description }}</span>
      </button>
      <div v-if="!store.skills.length" class="proj-empty">
        <p>没有可用技能。</p>
      </div>
    </div>

    <!-- 作品列表（每个作品一个工作区） -->
    <div v-if="section === 'all' || section === 'tasks'" class="panel-section tasks-section">
      <div v-if="section === 'all'" class="section-head">
        <span class="section-title">我的作品</span>
      </div>
      <div v-if="section === 'tasks'" class="task-grid">
        <button class="task-new" type="button" @click="store.showNewProject = true">
          <span class="task-new-plus"><AppIcon name="plus" /></span>
          <strong>新建作品</strong>
          <span>导入小说原文开始</span>
        </button>
        <article v-for="p in projects" :key="p.id" class="task-card" :class="{ active: store.pid === p.id }">
          <button class="task-open" type="button" @click="enterWorkspace(p.id)">
            <span class="task-cover" :style="projectCoverVars(p)" aria-hidden="true">
              <span class="task-glyph">{{ (p.title || '问')[0] }}</span>
            </span>
            <span class="task-info">
              <strong>{{ p.title }}</strong>
              <span>{{ p.version_count || 0 }} 版剧本 · {{ p.run_count || 0 }} 次对话</span>
              <small>{{ fmtProjectDate(p.last_used_at || p.created_at) }}</small>
            </span>
          </button>
        </article>
      </div>
      <template v-else>
        <div
          v-for="p in projects" :key="p.id"
          :class="['proj-item', { active: store.pid === p.id }]"
          @click="enterWorkspace(p.id)"
        >
          <span class="proj-name">{{ p.title }}</span>
        </div>
      </template>
      <div v-if="!projects.length" class="proj-empty">
        <p>还没有作品。新建一部，导入小说原文就开始。</p>
      </div>
    </div>

    <!-- 演员库：跨作品复用的角色身份（D-64）-->
    <div v-if="store.pid && (section === 'all' || section === 'assets')" class="panel-section">
      <div class="section-head">
        <span class="section-title">演员库</span>
        <span class="head-tools">
          <button class="small ghost" @click="loadCastProfiles">刷新</button>
          <button class="small ok" @click="openProfileForm">{{ profileFormOpen ? '收起' : '＋ 存入' }}</button>
        </span>
      </div>
      <p class="cast-hint">
        同一个演员在几部剧里复用：外貌锚、音色、定妆照存在这里，套到哪个角色都行。
      </p>

      <div v-if="profileFormOpen" class="cast-form">
        <input v-model.trim="profileDraft.name" class="modal-input" placeholder="演员名" />
        <input v-model.trim="profileDraft.appearance" class="modal-input" placeholder="外貌锚，如：短发，灰色风衣，左腿微跛" />
        <input v-model.trim="profileDraft.voice_id" class="modal-input" placeholder="音色 id（可空）" />
        <button class="small ok" :disabled="!profileDraft.name" @click="submitProfile">保存</button>
      </div>

      <div v-if="!castProfiles.length" class="proj-empty">
        <p>演员库还是空的。选一个角色调好外形后点「＋ 存入」，下次直接套用。</p>
      </div>
      <div v-for="p in castProfiles" :key="p.id" class="cast-row">
        <div class="cast-main">
          <div class="cast-name">{{ p.name }}</div>
          <div class="cast-appear">{{ p.appearance || '（没写外貌锚）' }}</div>
        </div>
        <select v-model="castTargets[p.id]" class="modal-select cast-target">
          <option value="">选一个角色…</option>
          <option v-for="c in lib.characters" :key="c.char_id" :value="c.name">{{ c.name }}</option>
        </select>
        <button
          class="small ok"
          :disabled="!castTargets[p.id]"
          @click="applyProfile(p)"
        >套用</button>
        <button class="small ghost" @click="removeProfile(p)">删除</button>
      </div>
    </div>

    <!-- 资产库：两级导航 —— 范围（哪部作品 / 全部作品）+ 类型（角色 / 场景 / 成片 / 参考素材） -->
    <div v-if="store.pid && (section === 'all' || section === 'assets')" class="panel-section library-section">
      <div class="section-head">
        <span class="section-title">资产库</span>
        <span class="head-tools">
          <input
            ref="importInput"
            type="file"
            accept="image/*,video/*,audio/*"
            multiple
            hidden
            @change="onImportChosen"
          />
          <button class="small ghost" :disabled="importing" @click="importInput?.click()" title="导入图片/视频">
            <AppIcon name="upload" /> {{ importing ? '导入中…' : '导入' }}
          </button>
          <button
            class="small ghost"
            type="button"
            title="选择角色或场景，设置提示词和生图参数"
            @click="openImageCanvas"
          >
            <AppIcon name="image" /> 去生成图片
          </button>
          <button class="small ghost" type="button" title="查询并勾选可用音色" @click="voiceLibOpen = true">
            <AppIcon name="sound" /> 声音库
          </button>
          <button class="small ghost" @click="loadLibrary" title="刷新" aria-label="刷新">⟳</button>
        </span>
      </div>

      <!-- 第一级：范围 -->
      <div class="lib-scope">
        <button
          v-for="sc in SCOPES"
          :key="sc.key"
          :class="['scope-btn', { on: scope === sc.key }]"
          type="button"
          @click="scope = sc.key"
        >{{ sc.label }}</button>
      </div>

      <!-- 第二级：类型（带数量角标） -->
      <div class="seg-tabs lib-types">
        <button
          v-for="t in TYPE_TABS"
          :key="t.key"
          :class="['seg-tab', { active: typeTab === t.key }]"
          type="button"
          @click="typeTab = t.key"
        >{{ t.label }}<span class="tab-count">{{ counts[t.key] }}</span></button>
      </div>

      <div v-if="lib.loading" class="lib-empty">加载中…</div>
      <template v-else>
        <!-- 当前作品范围 -->
        <template v-if="scope === 'current'">
          <div class="lib-meta">
            <span class="lm-title">{{ lib.project_title || '当前作品' }}</span>
            <span v-if="visualStyleLabel" class="lm-sub">画风 · {{ visualStyleLabel }}</span>
            <span v-if="missingCount > 0" class="lm-sub warn">{{ missingCount }} 项缺图</span>
          </div>

          <!-- 风格指南：下游提示词逐字复用的视觉锚，此前只在库里，界面看不到 -->
          <div v-if="styleGuide" class="style-guide">
            <div class="sg-head">
              <span class="sg-title">风格指南</span>
              <span class="sg-hint">每个镜头的提示词都逐字复用这里的锚</span>
            </div>
            <div v-if="styleGuide.color_palette?.length" class="sg-palette">
              <span
                v-for="c in styleGuide.color_palette"
                :key="c"
                class="sg-color"
                :style="{ background: c }"
                :title="c"
              ></span>
            </div>
            <div v-if="styleGuide.lighting_style" class="sg-line">光线 · {{ styleGuide.lighting_style }}</div>
            <div v-if="styleGuide.camera_style" class="sg-line">运镜 · {{ styleGuide.camera_style }}</div>
            <div v-if="styleGuideEntries.length" class="sg-anchors">
              <div v-for="e in styleGuideEntries" :key="e.id" class="sg-anchor">
                <span class="sg-anchor-name">{{ e.name }}</span>
                <span class="sg-anchor-text">{{ e.text }}</span>
              </div>
            </div>
            <div v-else class="sg-empty">还没有生成风格指南（在对话里说「生成风格指南」）。</div>
          </div>

          <div v-if="typeTab === 'character'" class="asset-grid">
            <div v-for="c in lib.characters" :key="c.char_id" class="asset-card">
              <div class="asset-pic" :class="{ clickable: c.image }" @click="c.image && previewPortrait(c)">
                <img v-if="c.image" :src="c.image" :alt="c.name" loading="lazy" />
                <div v-else class="asset-placeholder">缺定妆照</div>
              </div>
              <div class="asset-meta">
                <div class="asset-line">
                  <span class="asset-name">{{ c.name }}</span>
                  <span class="asset-id">{{ c.char_id }}</span>
                </div>
                <div class="asset-line">
                  <span class="asset-badge" :class="{ miss: !c.image }">{{ c.image ? '定妆照' : '缺定妆照' }}</span>
                </div>
                <div class="asset-voice" :class="{ none: !c.voice_label }">
                  <AppIcon name="sound" />
                  <button
                    class="voice-btn"
                    type="button"
                    :title="'点击更换音色（' + (c.voice_label || '未指定') + '）'"
                    @click.stop="toggleVoice(c)"
                  >{{ c.voice_label || '未指定音色' }}</button>
                  <span v-if="c.gender" class="asset-gender">{{ genderZh(c.gender) }}</span>
                  <span v-if="c.confirmed" class="asset-ok" title="音色已人工确认">已确认</span>
                  <button
                    class="voice-act"
                    type="button"
                    title="试听这一句"
                    :disabled="previewing === c.char_id"
                    @click.stop="previewVoice(c)"
                  >{{ previewing === c.char_id ? '…' : '试听' }}</button>
                  <button
                    class="voice-act"
                    type="button"
                    title="上传一段音频作为这个角色的参考音色（出片时发给视频模型）"
                    :disabled="refAudioBusy === c.char_id"
                    @click.stop="pickRefAudio(c)"
                  >{{ refAudioBusy === c.char_id ? '…' : '参考音频' }}</button>
                  <button
                    class="voice-act"
                    type="button"
                    title="用一段样本音频克隆这个角色的专属音色"
                    :disabled="cloningVoice === c.char_id"
                    @click.stop="openVoiceClone(c)"
                  >{{ cloningVoice === c.char_id ? '…' : '生成音色' }}</button>

                  <!-- 音色选择浮层 -->
                  <Transition name="ccpop">
                    <div v-if="voiceFor?.char_id === c.char_id" class="voice-pop" role="menu">
                      <button
                        v-for="v in voiceChoices"
                        :key="v.voice_id"
                        :class="['voice-pop-item', { on: v.voice_id === c.voice_id }]"
                        type="button"
                        role="menuitem"
                        @click.stop="pickVoice(c, v)"
                      >{{ v.label }}<span class="vp-gender">{{ genderZh(v.gender) }}</span></button>
                    </div>
                  </Transition>
                </div>
                <div v-if="c.reference_audio" class="ref-audio-line">
                  <span>参考音频：{{ c.reference_audio.name || '已设置' }}</span>
                  <button type="button" :disabled="!c.reference_audio.url" @click.stop="playRefAudio(c)">试听</button>
                  <button type="button" @click.stop="clearRefAudio(c)">清除</button>
                </div>
                <p v-if="c.appearance" class="asset-desc" :title="c.appearance">{{ c.appearance }}</p>
                <!-- 用户写的画面要求：会拼进这个角色的定妆照 prompt -->
                <input
                  v-model="c.note"
                  class="asset-note"
                  placeholder="画面要求（如：深灰长衫，眼神疲惫）"
                  @change="saveNote(c)"
                />
                <!-- 声音描述：克隆音色时作为参考文本 -->
                <input
                  v-model="c.voice_note"
                  class="asset-note"
                  placeholder="声音描述（如：低沉沙哑）"
                  @change="saveNote(c)"
                />
                <div class="asset-nums">台词 {{ c.speech_chars }} 字 · {{ c.scenes }} 场</div>
              </div>
            </div>
          </div>

          <div v-else-if="typeTab === 'location'" class="asset-grid">
            <div v-for="l in lib.locations" :key="l.loc_id" class="asset-card">
              <div class="asset-pic scene" :class="{ clickable: l.image }" @click="l.image && previewScene(l)">
                <img v-if="l.image" :src="l.image" :alt="l.name" loading="lazy" />
                <div v-else class="asset-placeholder">缺场景图</div>
              </div>
              <div class="asset-meta">
                <div class="asset-line">
                  <span class="asset-name">{{ l.name }}</span>
                  <span class="asset-id">{{ l.loc_id }}</span>
                </div>
                <div class="asset-line">
                  <span class="asset-badge" :class="{ miss: !l.image }">{{ l.image ? '场景图' : '缺场景图' }}</span>
                </div>
                <p v-if="l.description" class="asset-desc" :title="l.description">{{ l.description }}</p>
                <div class="asset-nums">{{ l.scenes }} 场</div>
              </div>
            </div>
          </div>

          <div v-else-if="typeTab === 'clip'" class="asset-grid">
            <div v-for="a in clipsOf(assets)" :key="a.id" class="asset-card clickable" @click="previewAsset(a)">
              <div class="asset-pic scene">
                <video v-if="a.url" :src="a.url" muted playsinline preload="metadata"></video>
                <div v-else class="asset-placeholder">成片</div>
              </div>
              <div class="asset-meta">
                <div class="asset-line"><span class="asset-name" :title="a.name">{{ a.name || '未命名' }}</span></div>
                <div class="asset-line">
                  <span class="asset-badge">{{ a.source === 'shot' ? '单镜' : '整片' }}</span>
                  <span class="asset-badge">{{ sourceZh(a.source) }}</span>
                </div>
                <a class="asset-dl" :href="downloadHref(a)" :download="a.name || true">
                  <AppIcon name="download" /> 下载
                </a>
              </div>
            </div>
          </div>

          <div v-else-if="typeTab === 'blockout'" class="asset-grid">
            <div v-for="a in blockoutOf(assets)" :key="a.id" class="asset-card clickable" @click="previewAsset(a)">
              <div class="asset-pic scene">
                <video v-if="a.url" :src="a.url" muted playsinline preload="metadata"></video>
                <div v-else class="asset-placeholder">白模</div>
              </div>
              <div class="asset-meta">
                <div class="asset-line"><span class="asset-name" :title="a.name">{{ a.name || '白模' }}</span></div>
                <div class="asset-line">
                  <span class="asset-badge">白模</span>
                  <span v-if="a.duration_sec" class="asset-badge">{{ a.duration_sec.toFixed(1) }}s</span>
                </div>
                <a class="asset-dl" :href="downloadHref(a)" :download="a.name || true">
                  <AppIcon name="download" /> 下载
                </a>
              </div>
            </div>
          </div>

          <div v-else class="asset-grid">
            <div v-for="a in materialOf(assets)" :key="a.id" class="asset-card clickable" @click="previewAsset(a)">
              <div class="asset-pic scene">
                <img v-if="a.kind === 'image' && a.url" :src="a.url" :alt="a.name" loading="lazy" />
                <div v-else class="asset-placeholder">{{ a.kind === 'audio' ? '音频' : '素材' }}</div>
              </div>
              <div class="asset-meta">
                <div class="asset-line"><span class="asset-name" :title="a.name">{{ a.name || '未命名' }}</span></div>
                <div class="asset-line">
                  <span class="asset-badge">{{ kindZh(a.kind) }}</span>
                  <span class="asset-badge">{{ sourceZh(a.source) }}</span>
                </div>
                <a class="asset-dl" :href="downloadHref(a)" :download="a.name || true">
                  <AppIcon name="download" /> 下载
                </a>
              </div>
            </div>
          </div>
        </template>

        <!-- 全部作品范围：按作品分组 -->
        <template v-else>
          <div v-for="grp in allGroups" :key="grp.project_id" class="lib-group">
            <div class="lib-meta">
              <span class="lm-title">{{ grp.title }}</span>
              <span v-if="grp.visual_style" class="lm-sub">{{ visualStyleZh(grp.visual_style) }}</span>
              <span class="lm-sub">{{ grp.counts.character }} 角色 · {{ grp.counts.location }} 场景 · {{ grp.counts.clip }} 成片</span>
            </div>

            <div v-if="typeTab === 'character'" class="asset-grid">
              <div v-for="c in grp.characters" :key="c.char_id" class="asset-card">
                <div class="asset-pic">
                  <img v-if="c.image" :src="c.image" :alt="c.name" loading="lazy" />
                  <div v-else class="asset-placeholder">缺定妆照</div>
                </div>
                <div class="asset-meta">
                  <div class="asset-line">
                    <span class="asset-name">{{ c.name }}</span>
                    <span class="asset-id">{{ c.char_id }}</span>
                  </div>
                  <div class="asset-voice" :class="{ none: !c.voice_label }">
                    <AppIcon name="sound" />
                    <span>{{ c.voice_label || '未指定音色' }}</span>
                  </div>
                </div>
              </div>
            </div>
            <div v-else-if="typeTab === 'location'" class="asset-grid">
              <div v-for="l in grp.locations" :key="l.loc_id" class="asset-card">
                <div class="asset-pic scene">
                  <img v-if="l.image" :src="l.image" :alt="l.name" loading="lazy" />
                  <div v-else class="asset-placeholder">缺场景图</div>
                </div>
                <div class="asset-meta">
                  <div class="asset-line">
                    <span class="asset-name">{{ l.name }}</span>
                    <span class="asset-id">{{ l.loc_id }}</span>
                  </div>
                </div>
              </div>
            </div>
            <div v-else class="asset-grid">
              <div
                v-for="a in (typeTab === 'clip' ? grp.clips : grp.materials)"
                :key="a.id"
                class="asset-card"
              >
                <div class="asset-pic scene">
                  <video v-if="a.kind === 'video' && a.url" :src="a.url" muted playsinline preload="metadata"></video>
                  <img v-else-if="a.kind === 'image' && a.url" :src="a.url" :alt="a.name" loading="lazy" />
                  <div v-else class="asset-placeholder">素材</div>
                </div>
                <div class="asset-meta">
                  <div class="asset-line"><span class="asset-name" :title="a.name">{{ a.name || '未命名' }}</span></div>
                  <a class="asset-dl" :href="downloadHref(a)" :download="a.name || true">
                    <AppIcon name="download" /> 下载
                  </a>
                </div>
              </div>
            </div>
          </div>
          <div v-if="!allGroups.length" class="lib-empty">还没有作品的资产。先在对话里生成初稿。</div>
        </template>

        <div v-if="!lib.characters.length && !lib.locations.length && scope === 'current'" class="lib-empty">
          还没有资产。在对话里说一声「生成初稿」，流水线会产出人物定妆照与场景图。
        </div>
      </template>
    </div>

    <!-- 声音库管理：拿 key 问厂商有什么音色 → 试听 → 勾选启用 -->
    <VoiceLibraryModal v-if="voiceLibOpen" @close="voiceLibOpen = false" />

    <!-- 生成音色：用样本音频克隆这个角色的专属声音 -->
    <div v-if="voiceClone.open" class="modal-backdrop" @click.self="voiceClone.open = false">
      <div class="modal-card" role="dialog" aria-label="生成音色">
        <div class="modal-head">
          <div>
            <h3 class="modal-title">生成音色</h3>
            <p class="modal-sub">给「{{ voiceClone.character }}」克隆一个只属于他的声音</p>
          </div>
        </div>
        <label class="modal-label">音色名字</label>
        <input v-model.trim="voiceClone.name" class="modal-input" placeholder="例如 孔乙己的嗓音" />
        <label class="modal-label">样本音频（mp3 / wav / m4a，10 秒左右清晰人声）</label>
        <input ref="voiceFileInput" type="file" accept="audio/*" class="modal-input" @change="onVoiceFile" />
        <p v-if="voiceClone.error" class="err">{{ voiceClone.error }}</p>
        <div class="modal-foot">
          <button class="ghost" type="button" @click="voiceClone.open = false">取消</button>
          <button class="primary" type="button" :disabled="cloningVoice" @click="submitVoiceClone">
            {{ cloningVoice ? '克隆中…' : '开始生成' }}
          </button>
        </div>
      </div>
    </div>

    <!-- 未选中作品：提示进入 -->
    <div v-else class="lib-empty" style="padding: 18px 14px;">
      左侧选择一部作品进入工作区；资产库会显示这部作品的人物与场景。
    </div>
  </div>
</template>

<script setup>
// =====================================================================
// AssetPanel.vue —— 左栏：作品入口 + 资产库
//
// 改版说明（工作区化）：原来这里是「对话列表」（全局会话 + 每项目多会话），
// 现在对话收敛为每作品一个（进入作品自动用默认会话），左栏让给资产库——
// 对话里引用的每个人物白模 / 场景图都能在这里按编号找到原图。
// =====================================================================
import { computed, onMounted, reactive, ref, watch } from 'vue'
import {
  store, selectProject, notify, loadShots,
  castProfiles, loadCastProfiles, saveCastProfile, deleteCastProfile, applyCastProfile,
} from '../stores/app.js'

/** 资产库下载地址：单镜走任务附件代理（厂商直链跨域会忽略 download），
 *  成片走素材附件接口；其余沿用原地址。 */
function downloadHref(a) {
  if (!a) return ''
  if (a.source === 'shot') {
    const pid = a.project_id || store.pid
    if (!pid) return a.url || ''
    const rawName = String(a.name || '片段').replace(/[\\/:*?"<>|\r\n]+/g, ' ').trim() || '片段'
    const name = rawName.toLowerCase().endsWith('.mp4') ? rawName : `${rawName}.mp4`
    return `/api/projects/${encodeURIComponent(pid)}/video/jobs/${encodeURIComponent(a.id)}/download?name=${encodeURIComponent(name)}`
  }
  if (a.source === 'finalize') return `/api/assets/${encodeURIComponent(a.id)}/download`
  return a.url || ''
}

/** 打开预览浮层：卡片点一下就播/看大图，不用先下载再本地打开。 */
function previewAsset(a) {
  const item = {
    id: a.id, name: a.name || '未命名', kind: a.kind, image: a.url,
    source: a.source, project_id: a.project_id || store.pid,
  }
  // 只有真能播/能看的才给媒体键；字幕（srt）点了没意义
  if (a.kind === 'video') { item.video = a.url; delete item.image }
  else if (a.kind === 'audio') { item.audio = a.url; delete item.image }
  else if (a.kind !== 'image') delete item.image
  store.assetPreview = item
}

function previewPortrait(c) {
  store.assetPreview = { id: c.char_id, name: c.name, kind: 'character', image: c.image }
}

function previewScene(l) {
  store.assetPreview = { id: l.loc_id, name: l.name, kind: 'location', image: l.image }
}
import { loadSkills, useSkill } from '../stores/app'
import { api, uploadAsset } from '../api.js'
import AppIcon from './AppIcon.vue'
import VoiceLibraryModal from './VoiceLibraryModal.vue'

const voiceLibOpen = ref(false)

const projects = computed(() => store.projects)
const props = defineProps({
  /** 显示哪一段：tasks = 我的作品（作品列表）；assets = 资产库 */
  section: { type: String, default: 'all' },
})

const COVER_GRADS = [
  ['#1c2b45', '#2a4a72'], ['#1b3534', '#245a55'], ['#312844', '#513f72'],
  ['#3b2c22', '#6a4a2e'], ['#26324a', '#3d5a80'], ['#3a2433', '#65394e'],
  ['#22303a', '#33566b'], ['#2d3321', '#4d5a32'],
]
function projectCoverVars(p) {
  const s = String(p.title || p.id || '')
  let h = 0
  for (let i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) >>> 0
  const pair = COVER_GRADS[h % COVER_GRADS.length]
  return { '--cv-a': pair[0], '--cv-b': pair[1] }
}
function fmtProjectDate(iso) {
  if (!iso) return ''
  const d = new Date(iso)
  if (isNaN(d)) return ''
  const p = (x) => String(x).padStart(2, '0')
  return `${d.getFullYear()}/${p(d.getMonth() + 1)}/${p(d.getDate())}`
}

const lib = reactive({
  loading: false, characters: [], locations: [], warnings: [],
  visual_style: '', project_title: '', voiceOptions: [], clips: [],
})

/** 成片与导入的素材（视频/图片/音频）—— 资产库的另一半。 */
const assets = ref([])

/** 全部作品范围的数据。 */
const all = reactive({ projects: [], assets: [] })

// ---- 两级导航：范围 + 类型 ----
const SCOPES = [
  { key: 'current', label: '当前作品' },
  { key: 'all', label: '全部作品' },
]
const TYPE_TABS = [
  { key: 'character', label: '角色' },
  { key: 'location', label: '场景' },
  { key: 'clip', label: '成片' },
  { key: 'blockout', label: '白模' },
  { key: 'material', label: '参考素材' },
]
const scope = ref('current')
const typeTab = ref('character')

/* 演员库（跨项目复用的角色身份，D-64）*/
const profileFormOpen = ref(false)
const profileDraft = reactive({ name: '', appearance: '', voice_id: '' })
const castTargets = reactive({})

function openProfileForm() {
  profileFormOpen.value = !profileFormOpen.value
  if (profileFormOpen.value) {
    profileDraft.name = ''
    profileDraft.appearance = ''
    profileDraft.voice_id = ''
  }
}

async function submitProfile() {
  const ok = await saveCastProfile({ ...profileDraft })
  if (ok) {
    profileFormOpen.value = false
    profileDraft.name = ''
    profileDraft.appearance = ''
    profileDraft.voice_id = ''
  }
}

async function applyProfile(p) {
  const target = castTargets[p.id]
  if (!target) return
  await applyCastProfile(store.pid, p.id, target)
}

async function removeProfile(p) {
  await deleteCastProfile(p.id)
}

const ASSET_KIND_ZH = { video: '视频', image: '图片', audio: '音频' }
const kindZh = (k) => ASSET_KIND_ZH[k] || '素材'
const SOURCE_ZH = {
  upload: '手动导入', finalize: '流水线产出', url: '外部链接',
  shot: '逐镜生成', blockout: '白模渲染', generation: '生成图片',
}
const sourceZh = (s) => SOURCE_ZH[s] || ''

const visualStyleZh = (v) => VISUAL_STYLE_ZH[v] || v || ''

/* 资产按**在流水线里的角色**分，不按文件后缀分：
   - 成片 = source=finalize（整片 + 字幕）与 source=shot（单镜视频）：都是产出
   - 素材 = source=upload/url：用户导入 / 登记的参考素材（是输入，给生成当参考）
   之前按 kind 分会把「用户上传的参考视频」也算成成片，混淆了产出与输入。 */
const clipsOf = (list) => (list || []).filter((a) => a.source === 'finalize' || a.source === 'shot')
// 白模（D-54）有自己的位置：它是「空间关系的草图」，不是给模型当参考的素材，
// 混进「参考素材」里用户根本认不出那是自己做的白模。
const blockoutOf = (list) => (list || []).filter((a) => a.source === 'blockout')
const materialOf = (list) => (list || []).filter(
  (a) => a.source !== 'finalize' && a.source !== 'shot' && a.source !== 'blockout',
)

/** 页签角标：当前范围下各类型的数量。 */
const counts = computed(() => {
  if (scope.value === 'current') {
    return {
      character: lib.characters.length,
      location: lib.locations.length,
      clip: clipsOf(assets.value).length,
      blockout: blockoutOf(assets.value).length,
      material: materialOf(assets.value).length,
    }
  }
  const allClips = [
    ...(all.assets || []).filter((a) => a.source === 'finalize' || a.source === 'shot'),
    ...(all.projects || []).flatMap((p) => p.clips || []),
  ]
  const allMaterials = (all.assets || []).filter(
    (a) => a.source !== 'finalize' && a.source !== 'shot' && a.source !== 'blockout',
  )
  return {
    character: all.projects.reduce((n, p) => n + (p.characters || []).length, 0),
    location: all.projects.reduce((n, p) => n + (p.locations || []).length, 0),
    clip: allClips.length,
    blockout: (all.assets || []).filter((a) => a.source === 'blockout').length,
    material: allMaterials.length,
  }
})

/** 全部作品范围：按作品分组，每组带上自己的资产与计数。 */
const allGroups = computed(() =>
  (all.projects || []).map((p) => {
    const own = [...(all.assets || []).filter((a) => a.project_id === p.project_id), ...(p.clips || [])]
    return {
      project_id: p.project_id,
      title: p.title,
      visual_style: p.visual_style,
      characters: p.characters || [],
      locations: p.locations || [],
      assets: own,
      clips: own.filter((a) => a.source === 'finalize' || a.source === 'shot'),
      materials: own.filter((a) => a.source !== 'finalize' && a.source !== 'shot'),
      counts: {
        character: (p.characters || []).length,
        location: (p.locations || []).length,
        clip: own.filter((a) => a.source === 'finalize' || a.source === 'shot').length,
      },
    }
  }),
)

/** 保存角色上的用户要求（画面要求 / 声音描述）。 */
async function saveNote(c) {
  try {
    await api(`/projects/${store.pid}/library`, 'PATCH', {
      characters: {
        [c.name]: { note: c.note || '', voice_note: c.voice_note || '' },
      },
    })
    notify(`已保存「${c.name}」的要求`, 'ok')
  } catch (e) {
    notify('保存失败：' + (e.detail || e.message))
  }
}

// ---- 生成音色：上传样本 → MiniMax 克隆 → 绑到角色 ----
const voiceFileInput = ref(null)
const cloningVoice = ref('')
const voiceClone = reactive({ open: false, character: '', charId: '', name: '', file: null, error: '' })

function openVoiceClone(c) {
  voiceClone.open = true
  voiceClone.character = c.name
  voiceClone.charId = c.char_id
  voiceClone.name = `${c.name} 的专属音色`
  voiceClone.file = null
  voiceClone.error = ''
  if (voiceFileInput.value) voiceFileInput.value.value = ''
}

function onVoiceFile(e) {
  const f = (e.target.files || [])[0]
  voiceClone.file = f || null
  voiceClone.error = ''
}

async function submitVoiceClone() {
  if (!voiceClone.file) { voiceClone.error = '先选一段样本音频'; return }
  cloningVoice.value = voiceClone.charId
  voiceClone.error = ''
  try {
    const fd = new FormData()
    fd.append('file', voiceClone.file)
    fd.append('character', voiceClone.charId)
    fd.append('voice_name', voiceClone.name)
    // FormData 要**直接**当第三个参数传：api() 只认 body instanceof FormData，
    // 包成 { body: fd } 会被 JSON.stringify 成 {"body":{}}，服务端收到的是
    // 空表单——音色克隆此前一直报 422。
    const r = await api(`/projects/${store.pid}/voices/clone`, 'POST', fd)
    notify(`已生成音色「${r.name || voiceClone.name}」`, 'ok')
    voiceClone.open = false
    await loadLibrary()
  } catch (e) {
    voiceClone.error = e.message || '生成失败'
  } finally {
    cloningVoice.value = ''
  }
}

/** 缺图数量：角色缺定妆照 + 场景缺场景图。这是出片能不能锁住一致性的前提。 */
const missingCount = computed(
  () => lib.characters.filter((c) => !c.image).length + lib.locations.filter((l) => !l.image).length,
)

// ---- 音色：可人工指定 + 试听 ----
const voiceFor = ref(null)        // 正在展开音色选择器的角色
const previewing = ref('')        // 正在试听的角色 id

/** 该角色可选的音色：按性别分池；性别未知时给全部。 */
const voiceChoices = computed(() => {
  const c = voiceFor.value
  const all = lib.voiceOptions || []
  if (!c) return []
  const g = String(c.gender || '').toLowerCase()
  const same = all.filter((v) => v.gender === g)
  return same.length ? same : all
})

async function toggleVoice(c) {
  voiceFor.value = voiceFor.value?.char_id === c.char_id ? null : c
}

async function pickVoice(c, v) {
  voiceFor.value = null
  try {
    await api(`/projects/${store.pid}/library`, 'PATCH', {
      characters: { [c.name]: { voice_id: v.voice_id, gender: v.gender } },
    })
    await loadLibrary()
    notify(`${c.name} 的音色已设为「${v.label}」`, 'ok')
  } catch (e) {
    notify('设置音色失败：' + (e.detail || e.message))
  }
}

/** 试听：拿这个角色的一句台词（没有就用占位句）读一遍。 */
async function previewVoice(c) {
  previewing.value = c.char_id
  try {
    const res = await fetch(`/api/projects/${store.pid}/library/preview`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ voice_id: c.voice_id, gender: c.gender, text: '' }),
    })
    if (!res.ok) {
      const j = await res.json().catch(() => ({}))
      throw new Error(j.detail || res.statusText)
    }
    const blob = await res.blob()
    const url = URL.createObjectURL(blob)
    const audio = new Audio(url)
    audio.play()
    audio.onended = () => URL.revokeObjectURL(url)
  } catch (e) {
    notify('试听失败：' + (e.detail || e.message))
  } finally {
    previewing.value = ''
  }
}

// ---- 参考音频（D-121）：用户上传一段自己的录音作为角色参考音色 ----
const refAudioInput = ref(null)
const refAudioTarget = ref(null)
const refAudioBusy = ref('')
function pickRefAudio(c) {
  refAudioTarget.value = c
  if (refAudioInput.value) refAudioInput.value.value = ''
  refAudioInput.value?.click()
}
function playRefAudio(c) {
  const url = c.reference_audio?.url
  if (!url) return
  store.assetPreview = {
    id: c.reference_audio?.asset_id || '', name: c.reference_audio?.name || '参考音频',
    kind: 'audio', audio: url, image: '', video: '',
  }
}
async function onRefAudioChosen(e) {
  const file = e.target.files?.[0]
  e.target.value = ''
  const c = refAudioTarget.value
  if (!file || !c || !store.pid) return
  refAudioBusy.value = c.char_id
  try {
    const uploaded = await uploadAsset(store.pid, file)
    await api(`/projects/${store.pid}/library`, 'PATCH', {
      characters: { [c.name]: { reference_audio: uploaded.id } },
    })
    notify(`已把「${c.name}」的参考音频设为「${uploaded.name || file.name}」`, 'ok')
    await loadLibrary()
  } catch (err) {
    notify('设置参考音频失败：' + (err.detail || err.message), 'error')
  } finally {
    refAudioBusy.value = ''
    refAudioTarget.value = null
  }
}
async function clearRefAudio(c) {
  try {
    await api(`/projects/${store.pid}/library`, 'PATCH', {
      characters: { [c.name]: { reference_audio: '' } },
    })
    notify(`已清除「${c.name}」的参考音频`, 'ok')
    await loadLibrary()
  } catch (e) {
    notify('清除参考音频失败：' + (e.detail || e.message), 'error')
  }
}

const VISUAL_STYLE_ZH = {
  realistic: '实拍写实',
  anime: '二次元（漫剧）',
  '3d': '三维动画',
  ink: '水墨国风',
}
const visualStyleLabel = computed(() => VISUAL_STYLE_ZH[lib.visual_style] || lib.visual_style || '')

/* 风格指南正文（后端 /library 已返回）：色板、光线、运镜风格，以及每个角色
   的外貌锚与每个场景的环境锚——这些正是下游提示词逐字复用的东西。 */
const styleGuide = computed(() => lib.style_guide || null)
const styleGuideEntries = computed(() => {
  const sg = styleGuide.value
  if (!sg) return []
  const out = []
  for (const [cid, text] of Object.entries(sg.character_appearances || {})) {
    const c = (lib.characters || []).find((x) => x.char_id === cid)
    out.push({ id: cid, name: c ? c.name : cid, text })
  }
  for (const [lid, text] of Object.entries(sg.environment_descriptions || {})) {
    const l = (lib.locations || []).find((x) => x.loc_id === lid)
    out.push({ id: lid, name: l ? l.name : lid, text })
  }
  return out
})

function openImageCanvas() {
  store.overlay = null
  store.mode = 'workspace'
  store.wbView = 'roles'
}

const GENDER_ZH = { male: '男', female: '女' }
function genderZh(g) {
  return GENDER_ZH[String(g || '').toLowerCase()] || ''
}

// ---- 导入素材 ----
const importInput = ref(null)
const importing = ref(false)

async function onImportChosen(e) {
  const files = [...(e.target.files || [])]
  e.target.value = ''
  if (!files.length || !store.pid) return
  importing.value = true
  try {
    for (const file of files) {
      await uploadAsset(store.pid, file)
    }
    notify(`已导入 ${files.length} 个素材`, 'ok')
    await loadLibrary()
    store.assetRefreshSeq += 1  // 让侧栏「资产」视图也看到新导入的
  } catch (err) {
    notify(`导入失败：${err.message}`)
  } finally {
    importing.value = false
  }
}

function enterWorkspace(pid) {
  if (store.pid === pid) return
  selectProject(pid)
}

/** 全部作品范围的数据：每部作品一份 + 素材带归属。 */
async function loadAllLibrary() {
  try {
    const data = await api('/library/all')
    all.projects = data.projects || []
    all.assets = data.assets || []
  } catch {
    all.projects = []
    all.assets = []
  }
}

async function loadLibrary() {
  if (!store.pid) return
  lib.loading = true
  try {
    // 素材与成片一起拉；失败不阻断资产库主体（人物/场景）
    try {
      assets.value = await api(`/projects/${store.pid}/assets`)
    } catch {
      assets.value = []
    }
    // 「全部作品」范围的数据按需拉
    if (scope.value === 'all') await loadAllLibrary()
    const data = await api(`/projects/${store.pid}/library`)
    lib.characters = data.characters || []
    lib.locations = data.locations || []
    lib.warnings = data.warnings || []
    lib.visual_style = data.visual_style || ''
    lib.project_title = data.project_title || ''
    lib.voiceOptions = data.voice_options || []
    lib.clips = data.clips || []
  } catch (e) {
    notify('资产库加载失败：' + e.message)
  } finally {
    lib.loading = false
  }
}


// 进入新作品 / 资产可能被流水线更新 → 重新拉资产库
onMounted(() => { loadSkills() })

watch(() => store.pid, (pid) => {
  if (pid) { loadLibrary(); loadCastProfiles() }
}, { immediate: true })
// 切到「全部作品」时按需拉一次
watch(scope, (sc) => { if (sc === 'all') loadAllLibrary() })
</script>

<style scoped>
.asset-panel { display: flex; flex-direction: column; height: 100%; overflow-y: auto; }
.panel-section { padding: 4px 0 10px; }
.library-section { border-top: 1px solid color-mix(in oklch, var(--line) 55%, transparent); }
.section-head {
  display: flex; justify-content: space-between; align-items: center;
  padding: 12px 14px 6px;
}
.section-title {
  font-size: 9.5px; font-weight: 650; color: var(--dim);
  text-transform: uppercase; letter-spacing: .14em;
}
.btn-new {
  width: 28px; height: 28px; border-radius: var(--radius-sm);
  border: none; background: rgba(255, 255, 255, .06);
  color: var(--muted); cursor: pointer; font-size: 12px; line-height: 1;
  display: flex; align-items: center; justify-content: center; padding: 0;
  transition: color 150ms var(--ease), background 150ms var(--ease);
}
.btn-new:hover {
  color: var(--ink); background: rgba(255, 255, 255, .12);
}

/* 新任务入口 */
.new-task {
  display: flex; align-items: center; gap: 9px;
  width: 100%; padding: 9px 11px; border-radius: var(--radius-md);
  background: rgba(255, 255, 255, .05); border: none;
  color: var(--ink); font-size: 13px; font-family: inherit; cursor: pointer;
  transition: background 130ms var(--ease);
}
.new-task:hover {
  background: rgba(255, 255, 255, .1);
}
.new-task .app-ic { opacity: .8; }

/* 技能条目 */
.skill-item {
  display: flex; flex-direction: column; align-items: flex-start; gap: 2px;
  width: 100%; padding: 7px 10px; border-radius: var(--radius-md);
  background: transparent; border: 1px solid transparent;
  color: var(--muted); font-family: inherit; text-align: left; cursor: pointer;
  transition: background 130ms var(--ease), color 130ms var(--ease);
}
.skill-item:hover {
  background: rgba(255, 255, 255, .07); color: var(--ink);
}
.skill-name {
  font-size: 12.5px; font-weight: 500; color: var(--ink);
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 100%;
}
.skill-desc {
  font-size: 11px; line-height: 1.45; color: var(--dim);
  display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical;
  overflow: hidden;
}

.head-tools { display: inline-flex; align-items: center; gap: 6px; }
.head-tools .btn-tiny { display: inline-flex; align-items: center; gap: 4px; }
.head-tools .app-ic { width: 12px; height: 12px; }

.proj-item {
  position: relative;
  display: flex; align-items: center; padding: 10px 12px 10px 14px;
  margin: 1px 6px; border-radius: var(--radius-sm);
  cursor: pointer; font-size: 12.5px; color: var(--muted);
  transition: background .14s var(--ease), color .14s var(--ease);
}
.proj-item:hover { background: color-mix(in oklch, var(--ink) 5%, transparent); color: var(--ink); }
.proj-item.active {
  background: var(--sel-bg); color: var(--ink);
}
.proj-item.active::before {
  content: ''; position: absolute; left: 0; top: 7px; bottom: 7px; width: 2px;
  border-radius: 2px; background: var(--sel-bar);
}
.proj-name { flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.proj-empty { padding: 10px 14px; font-size: 12px; color: var(--dim); line-height: 1.7; }

/* 「我的作品」整页：封面卡网格（与首页最近作品同一套语言） */
.tasks-section { padding: 0; }
.task-grid {
  display: grid; grid-template-columns: repeat(auto-fill, minmax(210px, 1fr)); gap: 16px;
}
.task-card, .task-new {
  border: 1px solid var(--line); border-radius: 14px;
  background: rgba(255, 255, 255, .028); overflow: hidden;
  transition: border-color 150ms var(--ease), background 150ms var(--ease), transform 150ms var(--ease);
}
.task-card:hover, .task-new:hover:not(:disabled) {
  border-color: var(--line-strong); background: rgba(255, 255, 255, .045); transform: translateY(-2px);
}
.task-card.active { border-color: var(--sel-line); }
.task-open {
  display: flex; flex-direction: column; align-items: stretch;
  width: 100%; height: auto; padding: 0; background: transparent; border: 0;
  border-radius: inherit; color: inherit; text-align: left; font: inherit; cursor: pointer;
}
.task-open:hover:not(:disabled), .task-open:active:not(:disabled) { background: transparent; }
.task-cover {
  position: relative; display: block; width: 100%; aspect-ratio: 16 / 9; overflow: hidden;
  background: linear-gradient(135deg, var(--cv-a, #1c2b45), var(--cv-b, #2a4a72));
}
.task-cover::after {
  content: ''; position: absolute; inset: 0;
  background-image: radial-gradient(rgba(255, 255, 255, .22) 1px, transparent 1px);
  background-size: 8px 8px;
  -webkit-mask-image: linear-gradient(115deg, transparent 20%, #000 100%);
  mask-image: linear-gradient(115deg, transparent 20%, #000 100%);
  opacity: .5;
}
.task-glyph {
  position: absolute; right: 12px; bottom: -10px;
  font-size: 78px; line-height: 1; font-weight: 700;
  color: rgba(255, 255, 255, .16); user-select: none;
}
.task-info {
  display: flex; flex-direction: column; gap: 4px;
  padding: 12px 14px 13px; border-top: 1px solid var(--line); min-width: 0;
}
.task-info strong { font-size: 14px; font-weight: 600; color: var(--ink); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.task-info span { font-size: 12px; color: var(--muted); }
.task-info small { font-size: 11.5px; color: var(--dim); }
.task-new {
  display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 8px;
  min-height: 188px; padding: 20px; cursor: pointer; color: var(--muted);
}
.task-new-plus {
  width: 40px; height: 40px; border-radius: 50%; display: grid; place-items: center;
  background: var(--accent); color: #fff; margin-bottom: 4px;
  box-shadow: 0 6px 18px rgba(64, 158, 255, .28);
}
.task-new strong { font-size: 14px; font-weight: 500; color: var(--ink); }
.task-new span:last-child { font-size: 12px; color: var(--dim); }

.lib-label {
  padding: 10px 14px 4px;
  font-size: 11px; font-weight: 650; color: var(--muted);
}
.asset-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(240px, 1fr));
  gap: 12px;
  margin-bottom: 4px;
}
/* 第一级：范围切换（当前作品 / 全部作品） */
.lib-scope { display: flex; align-items: center; gap: 2px; margin: 2px 0 8px; }
.scope-btn {
  padding: 4px 11px; border-radius: var(--radius-md);
  background: transparent; border: 1px solid transparent;
  color: var(--muted); font-size: var(--fs-sm); cursor: pointer;
  transition: color 130ms var(--ease), background 130ms var(--ease), border-color 130ms var(--ease);
}
.scope-btn:hover { color: var(--ink); background: rgba(255, 255, 255, .06); }
.scope-btn.on {
  color: var(--ink); background: rgba(255, 255, 255, .09);
  border-color: var(--line);
}

/* 第二级：类型页签（角色 / 场景 / 成片 / 素材），带数量角标 */
.lib-types { margin-bottom: 12px; }
.lib-types .seg-tab { display: inline-flex; align-items: baseline; gap: 5px; }
.tab-count {
  font-size: 10px; color: var(--dim);
  font-variant-numeric: tabular-nums;
}
.lib-types .seg-tab.active .tab-count { color: var(--muted); }

/* 作品信息行：作品名 / 画风 / 缺图 */
.lib-meta {
  display: flex; align-items: baseline; gap: 10px; flex-wrap: wrap;
  margin: 2px 0 10px;
}
.lm-title { font-size: var(--fs-md); color: var(--ink); font-weight: 600; }
.lm-sub { font-size: var(--fs-xs); color: var(--dim); }
.lm-sub.warn { color: var(--warn); }

/* 全部作品范围：按作品分组 */
.lib-group { margin-bottom: 22px; }

/* 缺图告警：后端算好的事实，直接摊开 */
.lib-warn {
  display: flex; flex-direction: column; gap: 4px;
  margin-bottom: 12px; padding: 8px 10px;
  border: 1px solid color-mix(in oklch, var(--warn) 32%, var(--line));
  border-radius: var(--radius-lg);
  background: color-mix(in oklch, var(--warn) 8%, transparent);
}
.warn-row {
  display: flex; align-items: flex-start; gap: 6px;
  font-size: var(--fs-xs); color: var(--muted); line-height: 1.5;
}
.warn-row .app-ic { width: 13px; height: 13px; flex: none; margin-top: 1px; color: var(--warn); }

/* 资产卡：图 + 档案信息 */
.asset-card {
  border: 1px solid var(--line); border-radius: var(--radius-lg);
  background: var(--panel); overflow: hidden;
  transition: border-color 130ms var(--ease), transform 130ms var(--ease);
}
.asset-card:hover { border-color: var(--line-strong); transform: translateY(-1px); }
.asset-card.clickable, .asset-pic.clickable { cursor: pointer; }
.asset-pic { position: relative; aspect-ratio: 3 / 4; background: rgba(0, 0, 0, .28); }
.asset-pic.scene { aspect-ratio: 16 / 10; }
.asset-pic img { display: block; width: 100%; height: 100%; object-fit: cover; }
.asset-placeholder {
  display: grid; place-items: center; height: 100%;
  color: var(--dim); font-size: var(--fs-xs);
  background: repeating-linear-gradient(
    45deg, rgba(255, 255, 255, .025) 0 8px, transparent 8px 16px
  );
}
/* 徽标从「压在图上的胶囊」改成「图下方的一行字」——压图需要底色，
   底色正是胶囊感的来源。 */
.asset-badge {
  color: var(--dim); font-size: 10px; letter-spacing: .02em;
}
.asset-badge.miss { color: var(--warn); }

.asset-meta { padding: 10px 12px 12px; display: flex; flex-direction: column; gap: 6px; }
.asset-line { display: flex; align-items: baseline; gap: 6px; min-width: 0; }
.asset-name {
  font-size: var(--fs-md); color: var(--ink); font-weight: 600;
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.asset-id { font-family: var(--mono); font-size: 10px; color: var(--dim); flex: none; }
.asset-voice {
  position: relative;
  display: flex; align-items: center; gap: 6px;
  flex-wrap: nowrap;
  font-size: var(--fs-xs); color: var(--muted);
  min-width: 0;
}
.asset-voice .app-ic { width: 12px; height: 12px; flex: none; opacity: .8; }
.asset-voice span:first-of-type { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.asset-voice.none { color: var(--dim); }
/* 音色行上的两个小动作：试听 / 生成音色 */
.voice-act {
  flex: none; padding: 2px 9px; font-size: 11px; border-radius: var(--radius-sm);
  background: transparent; border: 1px solid var(--line); color: var(--dim);
  cursor: pointer; white-space: nowrap;
}
.voice-act:hover { color: var(--ink); border-color: var(--line-strong); }
.voice-act:disabled { opacity: .5; cursor: default; }

.voice-btn {
  /* 音色名吃掉整行剩余宽度；空间再紧也只省略号，不许竖排换行 */
  flex: 1; min-width: 0;
  padding: 0; background: none; border: none;
  color: inherit; font: inherit; font-size: 12px;
  cursor: pointer; text-align: left;
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  border-bottom: 1px dashed var(--line-strong);
}
.voice-btn:hover { color: var(--ink); border-bottom-color: var(--accent); }

/* 音色选择浮层 */
.voice-pop {
  position: absolute; left: 0; bottom: calc(100% + 6px); z-index: 40;
  min-width: 230px; max-height: 260px; overflow-y: auto;
  background: var(--panel-solid); border: 1px solid var(--line);
  border-radius: var(--radius-lg); box-shadow: var(--shadow-2); padding: 4px;
}
.voice-pop-item {
  display: flex; align-items: baseline; gap: 8px; width: 100%;
  padding: 6px 9px; border-radius: var(--radius-md);
  background: transparent; border: none; color: var(--muted);
  font-size: var(--fs-sm); font-family: inherit; text-align: left; cursor: pointer;
}
.voice-pop-item:hover { background: rgba(255, 255, 255, .08); color: var(--ink); }
.voice-pop-item.on { color: var(--accent); }
.vp-gender { margin-left: auto; font-size: 10px; color: var(--dim); }
.asset-gender { flex: none; color: var(--dim); font-size: 10.5px; }
.asset-ok { flex: none; color: var(--accent); font-size: 10.5px; white-space: nowrap; }
.asset-desc {
  margin: 0; font-size: 12px; color: var(--dim); line-height: 1.55;
  display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical;
  overflow: hidden;
}
.asset-nums { font-size: 11px; color: var(--dim); font-variant-numeric: tabular-nums; }
/* 用户写的画面要求 / 声音描述：像备注一样轻，但真的进生成 */
.asset-note {
  width: 100%; box-sizing: border-box;
  padding: 5px 8px; font-size: 11.5px; font-family: inherit;
  color: var(--muted); background: rgba(0, 0, 0, .22);
  border: 1px solid var(--line); border-radius: var(--radius-sm);
  outline: none;
}
.asset-note::placeholder { color: var(--dim); }
.asset-note:focus { color: var(--ink); border-color: var(--line-strong); background: rgba(0, 0, 0, .3); }
.asset-pic video { display: block; width: 100%; height: 100%; object-fit: cover; }
.asset-dl {
  display: inline-flex; align-items: center; gap: 4px; align-self: flex-start;
  margin-top: 2px; padding: 2px 8px; border-radius: var(--radius-md);
  border: 1px solid var(--line); color: var(--muted);
  font-size: 11px; text-decoration: none;
  transition: color 130ms var(--ease), border-color 130ms var(--ease), background 130ms var(--ease);
}
.asset-dl:hover { color: var(--ink); border-color: var(--line-strong); background: rgba(255, 255, 255, .06); }
.asset-dl .app-ic { width: 12px; height: 12px; }

.lib-empty { padding: 8px 14px; font-size: var(--fs-xs); color: var(--dim); line-height: 1.7; }
/* 风格指南卡：色板 / 光线 / 运镜 / 逐字锚 */
.style-guide {
  margin: 8px 0 12px; padding: 10px 12px;
  border: 1px solid var(--line); border-radius: var(--radius-md);
  background: var(--panel);
}
.sg-head { display: flex; align-items: baseline; gap: 8px; margin-bottom: 6px; }
.sg-title { font-size: var(--fs-sm); font-weight: 600; color: var(--ink); }
.sg-hint { font-size: 11px; color: var(--dim); }
.sg-palette { display: flex; gap: 4px; margin-bottom: 6px; }
.sg-color {
  width: 16px; height: 16px; border-radius: 3px;
  border: 1px solid var(--line); display: inline-block;
}
.sg-line { font-size: 11.5px; color: var(--muted); line-height: 1.7; }
.sg-anchors { margin-top: 6px; display: flex; flex-direction: column; gap: 4px; }
.sg-anchor { display: flex; gap: 8px; font-size: 11.5px; line-height: 1.6; }
.sg-anchor-name { flex: none; min-width: 64px; color: var(--ink); font-weight: 600; }
.sg-anchor-text { color: var(--muted); word-break: break-word; }
.sg-empty { font-size: 11.5px; color: var(--dim); }
/* 演员库（D-64） */
.cast-hint { margin: 2px 0 8px; font-size: 11.5px; color: var(--muted); line-height: 1.7; }
.cast-form { display: flex; flex-direction: column; gap: 6px; margin-bottom: 10px; }
.cast-row {
  display: flex; align-items: center; gap: 8px;
  padding: 8px 0; border-bottom: 1px solid var(--line);
}
.cast-main { flex: 1; min-width: 0; }
.cast-name { font-size: 12.5px; font-weight: 600; color: var(--ink); }
.cast-appear {
  font-size: 11px; color: var(--muted); line-height: 1.6;
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.cast-target { width: 110px; flex: none; font-size: 11.5px; }
.ref-audio-line {
  display: flex; align-items: center; gap: 6px; flex-wrap: wrap;
  margin-top: 5px; font-size: 11px; color: var(--muted);
}
.ref-audio-line span { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.ref-audio-line button {
  border: none; background: transparent; color: var(--accent);
  font-size: 11px; cursor: pointer; padding: 0 3px;
}
.ref-audio-line button:disabled { opacity: .45; cursor: default; }
</style>
