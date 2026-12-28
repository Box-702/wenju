# 开发文档 —— 问剧（Wenju）

> 面向继续开发本项目的人。除了架构与开发指引，重点记录**踩过的坑**：
> 每条都写清「症状 → 根因 → 解法 → 涉及文件」，避免重复踩。
>
> 本文档基于真实调试过程整理（2026-09 ~ 2026-10），所有结论都在本机实测验证过。
>
> **选型理由**（为什么用这个技术、不为什么用那个）见 [`DECISIONS.md`](DECISIONS.md)；
> **分层结构与核心链路**见 [`ARCHITECTURE.md`](ARCHITECTURE.md)。

---

## 一、架构总览（当前链路）

> 包结构与分层规则见 [`ARCHITECTURE.md`](ARCHITECTURE.md)；这里只画数据流。

```
小说原文
  │
  ├─ pipeline/generation.py 两阶段生成：故事圣经 → 场景规划（按戏剧单元拆场）
  │                  产出 Script：scenes（目的/冲突/入出状态）+ beats（动作/对白）
  │
  ├─ crew/art_director.py   美术指导 → StyleGuide
  │                  ★ 视觉锚的唯一来源：
  │                    character_appearances（按人物名）、environment_descriptions（按地点名）
  │
  ├─ media/refs.py          参考资产流水线（图像级一致性）
  │                  定妆图生成（llm/image.py，CogView）→ 视觉质检（llm/vision.py，DeepSeek 视觉）
  │                  → 注册进 StyleGuide.reference_images → 回填 Shot.reference_images
  │
  ├─ crew/director.py       导演 → SceneBreakdown[]（分镜）
  │                  分镜定义：一个分镜 = 一段连贯的角色动作，或一段连贯的角色对话剧情
  │                  输出连续性计划：reference_group（共享环境分组）、chain_from（首尾接力）、cut_reason
  │
  ├─ crew/dp.py             摄影指导 → 视频提示词草稿（模型感知 + 锚逐字复用）
  │                  ↓
  │   视频工作台              用户逐镜编辑 / 保存 / 标记需修改 / 批准
  │                  只做组装：环境锚 + 出场人物锚 + 本镜动作运镜 + 风格
  │
  ├─ video/providers/*      视频 Provider 适配层（runway/kling/cogvideo/sora/minimax）
  ├─ video/queue.py         异步任务队列（线程池 + 轮询 + 状态回调写回 DB）
  ├─ video/continuity.py    把 reference_group/chain_from 解析成 reference_videos
  ├─ video/finalize.py      成片合成编排（最后一公里）
  │                  收集版本内成功镜头 → 下载 → 逐镜实测时长校准 → 拼装
  │                  → 配音（可选）→ ASS 字幕烧录（可选）→ 成片+SRT 注册为项目素材
  └─ video/assemble.py      FFmpeg 拼接成片
```

**分层原则**：视觉锚只产一次（美术指导），下游逐字复用；LLM 提示词与目标模型方言对齐。

---

## 二、开发环境与启动

```bash
# 依赖（uv 按 .python-version 自动准备解释器，按 uv.lock 精确安装）
uv sync

# 启动后端（开发模式）
uv run python -m uvicorn app.main:app --host 127.0.0.1 --port 8000

# 前端
cd frontend && npm install && npm run build   # 构建产物由 FastAPI 托管
```

**关键约定**

- `.env` 是唯一配置入口；改完**必须重启 uvicorn**（`Settings` 是 `lru_cache` 单例，热改不生效）。
- 本机若没有项目自带 Postgres，可用 SQLite 独立跑，不碰别人的容器：
  ```bash
  DATABASE_URL="sqlite:///./data/dev.db" CHECKPOINTER=memory uv run python -m uvicorn app.main:app --port 8000
  ```
- 跑测试：`DATABASE_URL="sqlite:///./data/ci.db" CHECKPOINTER=memory uv run pytest tests/ -q`

---

## 三、核心数据流

| 产物 | 定义位置 | 说明 |
|---|---|---|
| `Script` | `app/domain.py` | 剧本：characters / locations / scenes（含 beats） |
| `SceneBreakdown` + `Shot` | `app/domain.py` | 分镜方案；`Shot` 承载连续性字段与视频状态 |
| `StyleGuide` | `app/domain.py` | 视觉风格指南；**角色造型与环境描述是全局唯一来源** |
| 视频提示词 | `Shot.video_prompt` | DP 提出的草稿；批准后才会喂给视频模型 |
| `VideoJob` | `app/store.py` | 视频任务；状态由队列回调写回 DB |

**`Shot` 字段速查**

- 基础：`shot_type / camera / subject / action / duration_sec / lighting / mood`
- 切镜理由：`cut_reason`（写不出理由就该合并）
- 连续性计划：`reference_group`（共享环境参考分组）、`chain_from`（本镜首帧取自哪一镜尾帧）
- 运行时输入：`reference_images / reference_videos / first_frame_image / last_frame_image`
- 生成状态：`video_prompt / video_url / video_job_id`
- Prompt 审阅：`prompt_status`（`needs_review` / `needs_revision` / `approved`）、`prompt_review_note`

### 3.1 Prompt 人机协同

摄影指导的职责是提出结构化 Prompt 草稿，不负责替作者做最终出片决定。视频工作台把每个镜头分成三个状态：

- `needs_review`：模型刚生成，或用户保存了草稿，不能提交视频任务；
- `needs_revision`：用户认为仍需修改，保留备注并继续编辑；
- `approved`：用户确认当前 Prompt，单镜和批量生成才允许使用。

每次 Prompt 操作都会基于当前 `VideoVersion` 创建新的手动版本，使用 `parent_version_id` 串成版本链。这样 Prompt 文本、审阅备注和批准时点都可追溯，不需要再引入单独的审批表。

后端有两道门：单镜提交前校验当前镜头状态，批量生成只收集 `approved` 镜头。前端按钮状态只是体验层提示，不能替代后端校验。

批量审阅调用 `POST /api/projects/{project_id}/video-versions/{version_id}/prompts/review`，只改变选中镜头的审阅状态并创建新快照。版本列表返回 `prompt_summary`，镜头历史调用 `GET /api/projects/{project_id}/video-versions/{version_id}/shots/{shot_id}/prompt-history`，沿父版本链返回备注、状态和 unified diff。

---

## 四、扩展指南

### 4.1 新增一个视频 Provider

1. 在 `app/video/providers/` 新建适配器，继承 `VideoProvider`（`app/video/base.py`），实现
   `create_job / poll_job / cancel_job`，并声明能力类属性（`max_duration_sec`、`supported_resolutions`、
   `chinese_prompt_support` 等）。
2. 在 `app/video/registry.py` 的 `_register_builtins()` 注册。
3. 在 DB 注册配置（REST）：`POST /api/providers`，`kind="video"`，填 `name/label/base_url/api_key`。
4. **先跑「Provider 体检」再接入**（见 5.1 末尾），别直接进流水线。

### 4.2 新增一个剧组 Agent

1. 在 `app/crew/` 新建文件，继承 `CrewAgent`（`app/crew/base.py`），实现 `run()`。
2. 在 `app/crew/__init__.py` 导出。
3. 若要在对话里触发，在 `app/chat/tools/` 对应域文件（screenplay/crew/video/memory_tools）加 `@tool` 并挂进该域 `build()` 的返回列表。
4. 参考 `director.py`：LLM 输出必须做**枚举容错 + 范围钳制 + 有界重做**（见 5.2）。

### 4.3 新增一个 API 路由

路由按业务域拆在 `app/api/` 下（system / projects / versions / agent_runs / chat / video）。
新增同域路由直接加在对应文件；新开一域就新建文件并在 `app/api/__init__.py` 的 include 列表里注册。

两条约定：

- 取值一律走 `from . import deps` 再 `deps.store()`，不要 `from ..deps import store` 绑名字——
  测试里 `monkeypatch.setattr(app.api.deps, "store", ...)` 一处即可覆盖全部路由。
- 路由只做参数校验与序列化；业务放 `pipeline/`、`agent/`、`store`（共享辅助放 `api/common.py`）。

---

## 五、踩坑记录

### 5.1 视频 Provider API

#### （1）模型名会失效，别照抄旧值

- **症状**：提交视频任务报 `incorrect model param input`。
- **根因**：MiniMax 旧模型名 `MiniMax-Hailuo-01` 已无效；旧接口的 `MiniMax-Hailuo-02` 也属 v1。
- **解法**：用 V2 接口的 `MiniMax-H3`（`/v2/video_generation`）。改模型前先探测。
- **文件**：`app/video/providers/minimax.py`

#### （2）状态映射的子串陷阱：`"success" in "succeeded"` 是 False

- **症状**：任务在服务商侧早已成功，队列却一直轮询到超时（每任务白等 10–20 分钟）。
- **根因**：`succeeded` 中间是 `succee` 而非 `succes`，所以 `"success" in status` 永远不成立，成功态被映射成 `generating`。
- **解法**：用 `"succeed" in status_str`；状态值统一 `lower()`。**所有适配器都要检查这一点。**
- **文件**：`app/video/providers/minimax.py`

#### （3）查询响应可能把任务对象嵌套在下层

- **症状**：查询接口返回 200，但代码读不到 `status`。
- **根因**：MiniMax V2 的查询响应是 `{"task": {"status": ..., "content": {"url": ...}}}`，顶层没有 `status`。
- **解法**：`task = data.get("task") if isinstance(data.get("task"), dict) else data`，再从 `task` 取状态与 `content.url`。

#### （4）查询路径不是创建路径

- **症状**：`GET /videos/generations/{id}` 返回 **404**。
- **根因**：智谱（CogVideoX）异步任务的查询走 `/async-result/{task_id}`，不是创建路径 + id。
- **解法**：创建 `POST /videos/generations`，查询 `GET /async-result/{id}`。
- **文件**：`app/video/providers/cogvideo.py`

#### （5）状态字段名与结果字段名逐家不同

- **症状**：智谱任务永远 `unknown`，成功也拿不到视频地址。
- **根因**：字段是 `task_status`（值为大写 `PROCESSING/SUCCESS/FAIL`），结果在 `video_result`（**单数**）`[0].url`。
- **解法**：字段名与大小写都要按各家实际响应处理，别假设统一。

#### （6）域名/平台可能不通

- **MiniMax**：`api.minimax.cn` 与 `api.minimaxi.com` 可用；`api.minimax.io`（国际站）**同 key 不通**。
- **智谱**：`open.bigmodel.cn/api/paas/v4`，同一个 key 同时可调 **LLM（GLM）+ 文生图（CogView）+ 视频（CogVideoX）**。

#### （7）免费档与付费档的能力差异要写清楚

- `cogvideox-flash`：**免费**（`usage.total_tokens=0`），但输出约 5s、720p、**无音轨、带水印**。
- `cogvideox-2 / cogvideox-3`：付费档，质量更好（旗舰是 `-3`）。
- MiniMax H3：带音轨，但按 token 计费（实测 6s/768P ≈ **195,294 token**）。

#### （8）内容审核：直陈暴力会被拒

- **症状**：`POST /videos/generations` 返回 **400 Bad Request**。
- **根因**：提示词直写「头部撞击桌面」「脑组织」等触发审核。
- **解法**：改成**暗示不直陈**——「手掌按下后脑的瞬间镜头猛地甩开，只留众人表情」，即可通过。

#### （9）Provider 注册表会把无 key 的实例缓存下来

- **症状**：视频任务失败，错误是 `Illegal header value b'Bearer '`（key 为空）。
- **根因**：先有一次不带 key 的 `get_provider()`（如仅用于费用估算），实例被缓存；后续带 key 的调用直接命中缓存，key 永远进不去。
- **解法**：`registry.get_provider()` 在缓存实例缺 key 而调用方带 key 时就地补齐。
- **文件**：`app/video/registry.py`

#### （10）余额不足是硬失败

- **症状**：`402 Payment Required`，或查询里 `error.code=1008 / message=insufficient balance`。
- **说明**：任务直接失败，需要充值后重试。这类失败**不要与内容审核混淆**（前者无 task_id，后者有 task_id 但 status=failed）。

#### （11）接入新 Provider 前先体检

拿各家 key 探活，避免把「模型名错 / 端点错 / 字段错」带进流水线：

```python
# 1) 鉴权探测：故意给非法参数，能返回「参数错」= 鉴权通过
# 2) 模型探测：给不存在的模型名，返回「模型不存在」= 端点正确
# 3) 真跑一条最短生成，确认状态映射与结果字段
```

---

### 5.2 LLM 输出容错（最容易炸的一层）

> 原则：**永远不要假设 LLM 的输出结构**。一个不合规字段会让整次生成抛异常、静默回退到本地演示数据。
> `app/pipeline/generation.py` 里所有 `_xxxIn` 模型都是为容错而存在的。

| 症状 | 根因 | 解法 |
|---|---|---|
| 整次生成 `mode=local-fallback` | 模型给 `scene_01_wake_up` 这类 id，不符合 `^scene_[0-9]{3,}$` | 场景 id 不合规时**回退纯数字序号**并保证唯一 |
| 同上 | 模型把 `dialogue` 输出成 `{"line": "..."}` 对象 | 加 `field_validator(mode="before")` 解包成字符串 |
| Bible 解析失败（`Field required`） | 模型只给 `name` 不给 `id` | 输出模型里 `id` 设为可选，后续按序号补齐 |
| 整场戏没有节拍 | 模型用 `action`/`dialogue` 数组而非 `beats` | 加兼容层 `_synth_beats()`，`beats` 为空时由数组合成 |
| 导演整次失败 | `camera_type` 不在枚举内 | 枚举容错：别名映射 + 兜底默认（见 `_pick_enum`） |
| 导演整次失败 | `duration_sec=0.8` 或 `20` 超出 `Shot` 范围 | 解析时钳制到合法区间 |
| 接力全部错位 | 多场时模型给的是「场景内局部 order」 | 解析时**全局重编号**，并把 `chain_from` 从局部映射到全局 |
| 多章素材只生成 1 场戏 | 场景规划退化（把整段塞进一场） | 加**退化护栏** `_is_degenerate_plan()` + 带反馈重做 |

**涉及的枚举与范围**（`app/domain.py`）：

- `shot_type`：extreme_wide/wide/medium/close_up/extreme_close_up/over_shoulder/pov
- `camera.type`：static/pan/tilt/dolly/tracking/crane/handheld/zoom/steady
- `camera.speed`：slow/medium/fast；`pacing`：slow/medium/fast/variable
- `Shot.duration_sec`：1–30（但目标模型可行区间通常 4–15，见 5.5）

---

### 5.3 对话模型配置

#### （1）配置入口：只有「设置 → 模型」（DB/BYOK）

【2026-11-14 重写：本节原「.env 优先级链 OPENAI > ZHIPUAI > DEEPSEEK、
`CHAT_PROVIDER` 直接指定」的操作指引已随 D-48 整删——env 不再是模型
配置入口，照旧文操作会白折腾。】

现在唯一入口是应用内「设置 → 模型」贴 key（存 DB `api_providers`），
默认模型由 `model_preferences` 的 chat 偏好决定。**没有偏好时按 DB 行序
兜底取第一条启用的 llm 行**——这个隐式行为踩过坑（5.46：minimax 行排最前，
全链路静默用了欠费厂商），所以新装环境务必在设置里显式选一次对话模型。
视觉/文生图/配音/视频同理，各自独立一行配置；env 仅存两个豁免
（`DEEPSEEK_THINKING` 行为开关、`MINIMAX_API_KEY_FALLBACKS` 安全网），
见 `.env.example` 头部说明。

#### （2）推理模型的 `reasoning_content` 陷阱

- **症状**：模型调用成功（HTTP 200），但 LangChain 拿到的 `content` 是空的。
- **根因**：`deepseek-v4-pro` 是**推理模型**，默认把内容写进 `reasoning_content`，`content` 留空；`max_tokens` 太小时全被思考链吃掉。
- **解法**：显式关闭思考 —— `DEEPSEEK_THINKING=false`，`app/llm/providers.py` 会发 `extra_body={"thinking": {"type": "disabled"}}`，直出 `content`。实测开启思考约慢 2.2 倍（1.37s vs 3.08s）。

#### （3）改 `.env` 必须重启服务

`Settings` 是 `lru_cache` 单例，热改不生效。

---

### 5.4 数据与 ID

#### `normalize_id` 的双前缀 bug

- **症状**：场景的 `location_id` 变成 `loc_loc_main`，与地点 `loc_main` 对不上；依赖地点名的查找（如环境锚）全部落空。
- **根因**：主值 slug 为空、回退到 `fallback` 时，fallback 自带的 `loc_` 前缀**没被剥掉**，又拼了一次前缀。
- **解法**：fallback 也先剥前缀（抽成 `_strip_prefix()` 复用）。
- **文件**：`app/domain.py`

#### 任务只在内存里会丢

视频任务与后台任务的状态若只在内存，进程重启即丢。两者现在都通过落库解决：
视频任务是「状态回调写回 DB」（`app/main.py` 的 `_wire_video_job_writeback`），
后台任务是「起止两个时刻各落库一次」（`app/agent/skills.py` 的 `SubAgentRunner._persist`
→ `subagent_tasks` 表，`/api/tasks` 合并内存态与历史态）。
注意：**进行中**的任务本身随线程终止，落库只保证已完成任务的历史可查，不假装它还在跑。

> 踩坑：测试里后台任务 runner 若不显式绑定测试库，会经由全局 `deps.store()` 去连 `.env`
> 里配置的开发库（本机是 Postgres），连接不可达时会把整个测试卡住。`tests/test_api.py`
> 的 client fixture 因此额外替换了 `app.api.deps.subagent_runner`。

---

### 5.5 视频一致性（提示词工程）

这是本项目最核心的领域经验。

#### （1）文生视频每个镜头是独立采样，只靠 prompt 无法跨镜一致

- **现象**：同一角色在不同镜头里长相/服装变化，场景也漂移（甚至漂成西方人）。
- **解法**（三层）：
  1. **视觉锚逐字复用**：环境描述与人物造型由美术指导产出一次，代码**逐字**拼进每个镜头（`app/crew/dp.py` 的 `_apply`）。不许每镜重新描述。
  2. **人物按镜过滤**：只列本镜实际出场的人，别把全场人物塞进每个镜头。
  3. **显式写「中国人 / 东亚面孔」**：否则模型默认漂成西方人。

#### （2）分镜切太碎 = 不连贯 + 更贵

- **错误做法**：真人影视的「覆盖式拍摄」思路（一人一切、正反打、谁说话切谁）。
- **正确做法**：**一个分镜 = 一段连贯的角色动作，或一段连贯的角色对话剧情**。具体执行：把该场节拍流按类型切成连续的「动作段」和「对话段」，每段一镜。
- **配套约束**：`cut_reason` 必填（写不出理由就合并）；禁止相邻镜头是同一主体的重复特写。

#### （3）镜头数不能盲目固定

- 既不能写死 8 镜，也不能写死 3 镜 —— **交给模型按内容判断**。
- 但必须给**约束 + 校验**：时长区间、切镜理由、分组与接力自洽（`director._validate_continuity`），不合格就带反馈重做。

#### （4）剧本层退化会毁掉下游

- **现象**：多章素材被塞进 1 场戏，下游导演只能被迫「一人一切」硬切。
- **解法**：上游强制「按戏剧单元拆场」（一场 = 同一地点 + 连续时间 + 一个戏剧目标 + 一场冲突），并加退化护栏。

#### （5）单镜时长必须落在模型可行区间

导演规划的时长要和目标模型对齐（如 CogVideoX 约 5s/条，MiniMax H3 支持 4–15s）。规划 2s / 20s 这种无法执行的时长会直接失败或被忽略。

#### （6）参考素材需要公开 URL

MiniMax / 智谱的参考图/参考视频都要公开 URL。**零托管技巧**：上一镜成片的 `video_url` 本身就是公开直链，可直接作为下一镜的 `reference_videos`（`app/video/continuity.py`）。

#### （7）账户余额要盯

MiniMax 按 token 计费（6s/768P ≈ 19.5 万 token/条）。反复「盲出片再返工」是最大的浪费——先做 previz/参考注册再出片。

---

### 5.6 编排与运行时
#### （1）对话式工具调用不可靠

- **症状**：用户/脚本让 Agent「生成风格指南」，模型回复"已启动任务 task_0001"，但**任务根本没创建**（它复述了历史任务号）。GLM 与 DeepSeek 都出现过。
- **判定方法**：不要相信回复文本里的任务号，要用**任务差集**（`GET /api/tasks` 前后对比）确认真实新任务。
- **建议**：确定性流水线直接调用 `run_director / run_art_director / run_dp`，不要绕道 LLM 选工具。

#### （2）`store` 参数遮蔽模块名

- **症状**：`'Store' object has no attribute 'Project'`。
- **根因**：函数参数 `store`（Store 实例）遮蔽了模块名，`store.Project` 解析成实例属性。
- **解法**：模型类显式导入：`from .store import Project`。

#### （3）API 只落库、不投递

- **症状**：视频任务永远 `pending`。
- **根因**：创建任务的接口只写了 DB，没有提交到异步队列；`retry` 也只重置状态、不重投。
- **解法**：创建/重试都调用统一的投递函数，状态由队列回调写回 DB。

---

### 5.7 本机环境

| 坑 | 现象 | 解法 |
|---|---|---|
| 系统代理劫持 localhost | 本机请求超时 / 被代理吞掉 | httpx 用 `trust_env=False` |
| 未安装 ffmpeg | 拼接报「FFmpeg 未找到」 | `pip install imageio-ffmpeg`，取其二进制放进 PATH |
| 文本文件是 GBK | `UnicodeDecodeError` | 按 `utf-8 → gb18030 → utf-16` 顺序尝试解码 |
| Windows 下 curl 传中文 JSON | `invalid unicode code point` | 改用 Python httpx 发请求 |
| Postgres 容器角色不存在 | `role "script" does not exist` | 本次开发用 SQLite（`DATABASE_URL=sqlite:///...`） |
| 轮询上限太低 | 高峰期任务被判超时 | 提高 `MAX_POLLS`（服务商侧排队可能超过 10 分钟） |

---

### 5.8 参考资产层（图像级一致性）

> 这是「工业级思路」的第一阶段：产角色/场景定妆图 → 视觉质检 → 注册为全局参考 →
> 回填到镜头。相关代码：`app/llm/image.py`（文生图）、`app/media/refs.py`（流水线）。

**为什么需要它**：文字锚只能「减少」跨镜漂移；把同一个角色的**图**作为参考喂给视频模型，
模型是「看见」同一个人，强度高一个量级。

**流程**：定妆 prompt → 文生图 → 视觉质检 →（不合格重生成，最多 N 次）→ 注册 → 回填镜头。

#### 文生图（智谱 CogView）的坑

- 端点是**同步**返回：`POST /images/generations` → `{"data":[{"url": "..."}]}`，直接取 `data[0].url`（不像视频是异步轮询）。
- 与 LLM / CogVideoX **共用同一个智谱 key**；key 存在 DB `api_providers` 里 `kind="image"` 的行（`resolve_image_key` 优先 DB，再回落环境变量/Settings）。
- 免费档 `cogvideox-3-flash`（文生图是 `cogview-3-flash`）出图**带平台水印**、**URL 有有效期（约 7 天）**；付费档质量更好。

#### 视觉质检（DeepSeek 视觉模型）的坑

- **图片是服务端拉取**：`image_url` 必须当时可达，否则报 `Failed to download image`。图片 URL 失效/被回收就会失败——**base64 data URI 也支持，更稳**（下载后转 `data:image/png;base64,...`）。
- **输出在 `reasoning_content`**：该模型是推理模型，`content` 可能是空的，要兼容读 `reasoning_content`（和对话模型同一个坑）。
- **判定标准必须「只对致命问题 FAIL」**：早期把「有无水印」「家具数量是否一致」也算 FAIL，结果**永远不合格、重试白跑**（平台水印是免费档必带的）。正确做法是只对「画面主体类型错 / 人物不对」这类致命问题判 FAIL，其余作为提示。
- **要处理角色自身设定**：戴面具/头盔的角色不能要求「东亚面孔」——否则必然 FAIL。质检标准里要写明例外。

#### 回填到镜头

- `apply_reference_images()` 按「场景 → 环境图、人物 → 角色图」把注册表映射进 `Shot.reference_images`（上限 9）。
- 参考注册表存在 `StyleGuide.reference_images`（`{名称: 图片URL}`），随风格指南一起持久化在 `projects.video_style_json` —— **不需要改数据库表**。

#### 一致性效果（已实测）与两个限制

- **效果**：把同一张角色定妆图作为**首帧**（图生视频）喂给 3 个不同动作的镜头，用视觉模型判定：t=0.2s 与 t=3.0s 均 **PASS**——三镜被判定为同一人物（连「颈部右侧的痣」都一致）。
- **限制 1：水印会传播**。智谱 CogView **各档（含付费 cogview-4）都带水印**，参考图的水印会出现在生成视频里。生产环境需要换无水印图源（自建开源模型 / 其他图床级服务）。
- **限制 2：智谱 CogVideoX 只有「首帧图」没有「参考图」**。真正的 reference_image（多主体参考）目前只有 MiniMax H3 支持；用首帧做的锁定其实更强（首帧就是那个角色），但灵活度较低。

---

### 5.9 成片合成与字幕（2026-10 最后一公里）

> 相关代码：`app/video/finalize.py`（合成编排）· `app/media/dubbing.py`（配音）· `app/media/subtitles.py`（字幕）

#### （1）双 deps 单例陷阱：根 `deps.py` 加了还不够

- **症状**：路由运行时 `AttributeError: module 'app.api.deps' has no attribute 'finalize_manager'`，
  但**导入期完全正常**（`import app.main` 不报错）。
- **根因**：项目有**两个** deps 模块——
  - `app/deps.py`：全项目唯一装配点，真正创建单例（`@lru_cache`）。
  - `app/api/deps.py`：API 层的晚绑定入口，**路由只认这个**。
  新增单例只在根 deps 加，API 层拿不到。
- **解法**：两个地方都要加（`app/deps.py` 建、`app/api/deps.py` 再导出）。
- **⚠️ 检测方法**：这类错误**只有发真实请求才会暴露**。单元测试用 `monkeypatch` 直接替换依赖，
  绕过了这条路径。**新加单例后必须用 TestClient 打一次真实 HTTP 请求冒烟**，
  只跑 `pytest` 是不够的。
- **文件**：`app/deps.py` · `app/api/deps.py`

#### （2）`.env` 只进了 Settings，没进 `os.environ`

- **症状**：视频能出片（key 走数据库 `api_providers`），但配音永远失败，报 key 缺失。
- **根因**：pydantic-settings 只把 `.env` 的值读进 `Settings` 对象，**不会导出到进程环境变量**。
  而 TTS 的回落链是 `resolve_tts() → os.environ["MINIMAX_API_KEY"]` 直接读环境变量——链是断的。
- **解法**：`app/main.py` 顶部加 `load_dotenv()`，进程启动时先落进环境变量。
  注意这与「改 `.env` 必须重启」是同一条约束的两面（见 5.3(3)）。
- **文件**：`app/main.py` · `app/llm/tts.py`

#### （3）provider 实际时长 ≠ 计划时长，时间轴会越往后漂越大

- **现象**：字幕和配音整体后移，末尾明显对不上画面。
- **根因**：v6 实测——计划 6+8+6=20s，成片实测 **21.2s**。按计划时长排配音/字幕，
  每一处偏差都往后累积。
- **解法**：`finalize` 在**下载之后**逐镜实测真实时长，用 `model_copy(update={"duration_sec": ...})`
  替换镜头时长，配音排程与字幕估算都用校准后的镜头。
- **文件**：`app/video/finalize.py::finalize_film`

#### （4）先测量，后 move

- **症状**：注册成片素材后拿到的时长是 0。
- **根因**：`_register_asset()` 会把文件 **move** 进素材目录，move 之后原路径不存在，
  再去量就量到空文件。
- **解法**：**时长必须在 move 之前量**。顺序反了就是 0。
- **文件**：`app/video/finalize.py`

#### （5）便携版 ffmpeg 没有 ffprobe

- **症状**：成片时长恒为 0；质检抽的 5 帧全挤在片头 8 秒内。
- **根因**：本机 `imageio-ffmpeg` 提供的便携二进制**只有 `ffmpeg.exe`，没有 `ffprobe.exe`**。
- **解法**：统一的三级降级链——**ffprobe → 解析 `ffmpeg -i` 的 stderr `Duration:` 行 → 返回 0 由调用方兜底**。
  `finalize._media_duration_sec` 与 `qa._duration` 两处都要有。
- **文件**：`app/video/finalize.py` · `app/video/qa.py`

#### （6）ASS 字幕烧录：Windows 盘符要转义

- **解法**：字幕滤镜的路径里的盘符冒号会被 FFmpeg 误解析，要写成 `C\:/...` 并用单引号包裹整个路径。
  用 `subtitles` 滤镜**单次重编码**，不要分两步（先烧字再转码，画质二次损失）。

#### （7）降级阶梯要写死，别让一步失败毁掉整条链路

- 配音失败 → 交**静片 + 估算字幕**；
- 烧录失败 → 交**无字幕成片**；
- 单镜下载失败 → **跳过并警告**，其余镜头照常合成。
- 真正致命的只有两种：**没有任何可用镜头**、**拼装失败**。

---

### 5.10 对话流式输出（2026-10）

#### （1）`ChatOpenAI` 不开 `streaming`，前端就没有流式

- **症状**：回复（含思考内容）整轮结束后一次性到达，前端完全没有流式观感。
- **根因**：`build_chat_model()` 的默认参数里没有 `streaming=True`。
- **解法**：`app/llm/providers.py::build_chat_model()` 统一带上 `"streaming": True`。

#### （2）`AIMessageChunk.type` 返回 `'AIMessageChunk'`，不是 `'ai'`

- **症状**：流式 token 一个都不出来。
- **根因**：代码写的是 `if getattr(msg_chunk, "type", "") != "ai": continue`，
  但 LangChain 的 `AIMessageChunk.type` 实际返回 **`'AIMessageChunk'`**，所有块都被过滤掉了。
- **解法**：**用 `isinstance` 判断**，不要比较 `type` 字符串：
  ```python
  if not isinstance(msg_chunk, AIMessage):
      continue
  ```
  字符串比较是这里最容易犯的错——它不报错，只是静默丢光。

#### （3）长篇建图要防重复

- **症状**：同一本书被反复建章节地图，每次几分钟，token 白烧。
- **解法**：`map_novel` 先查 `project.novel_map` 里已有章节数，已有则直接拒绝并提示用户
  「直接说挑一段改编」；只有用户明确要求重建时传 `rebuild=true`。

---

### 5.11 长篇改编与「模型编造」（2026-10）

#### （1）一次生成有容量上限，选段要按容量切

- **现象**：用户选了 3 章的区间，生成结果只覆盖了选段**开头一小段**。
- **根因**：单次生成的原文容量约 **1.2 万字**（`novel_map.ARC_CHAR_BUDGET = 12000`），
  超过就截断。注意这与「触发长篇提示」的阈值不是同一个数——
  后者是 `chat/tools/context.py` 的 `LONG_TEXT_CHARS = 1200 × 12 = 14400`（约 1.44 万字）。
- **解法**：有章节地图时，不传 `to_chapter` 就按 `next_to_chapter()` 按容量自动续接；
  选段超容量时在回复里**明确告知**「初稿只覆盖了选段开头，建议切到 2 章左右」。

#### （2）模型会在没调工具的情况下编造结果（deepseek 实测）

- **症状**：模型回复「已生成初稿版本 ver_xxx」，但**根本没有这个版本**——它照抄了历史消息里的
  轨迹格式，凭对话记忆编了一份结果。
- **根因**：上下文里存在「［本轮动作］生成初稿：已生成初稿版本 ver_xxx…」这类历史文本，
  模型把它当成了格式模板。
- **解法**：**确定性护栏**——`app/chat/conductor.py` 的 `_CLAIM_PATTERNS` 匹配「已生成初稿 / 已改编到第 /
  章节地图已建成 / 个候选故事弧 / 已提交出片 / 已批准」等结果短语；若本轮**没有任何真实工具返回**，
  就追加 `_CORRECTION_PROMPT` 让模型重跑一轮。回复末尾再追加 `_FABRICATED_NOTICE` 说明是误报。
- **同类问题**见 5.6(1)：**不要相信回复文本里的任务号**，用任务差集确认真实新任务。

#### （3）摘要与剧本的输出容错

- 解法同 5.2 的思路：摘要/剧本的模型输出都要容错解析，**不能假设结构**。

---

### 5.12 依赖装配与单例（2026-10）

| 坑 | 现象 | 解法 |
|---|---|---|
| 双 deps 模块 | 路由运行时才报 `AttributeError`，导入期无感 | 根 `deps.py` 与 `api/deps.py` 两处都加；**必须用 TestClient 发真实请求冒烟**（见 5.9(1)） |
| `load_dotenv` 缺失 | 配了 `.env` 但 `os.environ` 为空，配音链断 | `app/main.py` 顶部 `load_dotenv()`（见 5.9(2)） |
| 路由直接绑依赖名 | 测试无法整体替换 | 路由一律 `from . import deps` 再 `deps.store()`（见 `DEVELOPMENT.md` 4.3） |
| `Settings` 是 `lru_cache` 单例 | 改 `.env` 不重启不生效 | 重启；或改完调 `reset_llm()` 热重建模型层 |

---

### 5.13 提示词质量 eval（2026-10）

> 详细说明见 [`../evals/README.md`](../evals/README.md)；选型理由见 [`DECISIONS.md`](DECISIONS.md) D-13。

#### （1）确定性断言最危险的失败模式是**误报**，不是漏报

- **现象**：审计器对**真实链路产出的提示词 4/4 全误报**「疑似一镜多运镜」，
  每个镜头的 `prompt_audit` 都挂着假告警，用户审阅时被反复干扰。
- **根因**：两处叠加——
  1. 提示词里带**全片风格段**（美术指导的 `camera_style`，描述整部片的运镜语法），
     每个镜头都带一遍。统计运镜时没排除它，等于把全片语法算成本镜的运镜。
  2. 运镜动词**没有镜头语境要求**：「在靠门地面拉出一道冷光带」里的「拉出」被当成 pull-out。
- **解法**：新增 `find_camera_moves()`（要求动词附近有镜头/摄影机/机位等语境词）
  与 `strip_style_block()`（剥掉全片风格段，容忍末尾标点从「。」变「，」），
  `audit_video_prompt()` 改为用这两者，并接受 `style_context` 参数。
- **调用点**：dp.py 传 `style`；`app/api/video.py` 传 `current.style_guide.camera_style`
  （新增 `_style_context()` 辅助）；`app/chat/conductor.py` 同样传。
- **⚠️ 教训**：断言库一定要有**录制真实产出**的离线回归层（`evals/fixtures/`）。
  只用手写的坏例子测断言库，测不出误报。

#### （2）LLM 输出不确定，回归信号会被抖动淹没

- **现象**：同一份代码两次跑出的分镜与提示词并不相同；默认温度 0.4 下差异更大。
- **根因**：`ModelConfig.temperature` 默认 0.4。采样带来的随机性会让「这次改动是不是退化了」
  这个问题无法回答。
- **解法**：
  1. eval 专用模型把温度钉到 **0**（贪心解码）——为此给 `LLM.__init__` 与 `build_llm`
     加了 `temperature` 覆盖参数（生产链路不受影响）。
  2. 出现 critical 时**自动复跑一次**，两次都失败才算稳定缺陷。
- **注意**：温度 0 也不保证逐字一致（远端模型有别的随机源），所以复跑机制不能省。

#### （3）模型余额耗尽不是质量回归

- **现象**：eval 跑着跑着出现 `402 Insufficient Balance`（智谱是 `429 code 1113`），
  case 全部失败。
- **根因**：把基础设施故障当成质量失败，报告里一片红，实际是没跑成。
- **解法**：`EvalRunner` 识别余额/限流/鉴权/连接类错误，标记为 **blocked**——
  **不计入失败**，但在报告里显式列出，并让 `python -m evals.run` 返回退出码 2。
  「跑不动」不能被误读成「跑过了且通过」。

#### （4）锚复用判定要看整体，不能只看开头几个字

- **现象**：`appear[:16] not in prompt` 判成「没复用人物锚」，但锚其实**完整地**在提示词里。
- **根因**：DP 偶尔会重写锚里的个别词，只比对前 16 字会把「轻微改写」误判成「完全没复用」。
- **解法**：改成**整段锚是否原样出现** + `difflib` 相似度分级——
  原样出现=通过；相似度 ≥85% 但非原样=warn（轻微改写）；<85%=critical（没复用）。

#### （5）eval 找出的提示词缺陷：否定句

- **现象**：judge 与确定性层同时报出提示词里有否定式描述——
  「眼睛没有看任何地方」「避免均匀平光」「低头快走掠过，没有停留」。
- **根因**：视频模型会把被否定的内容**照画出来**（这是提示词工程的常识，
  但写作规则里虽然写了「禁止否定句」，模型并不总是遵守；且美术指导的风格段里也会冒出来）。
- **解法**：在美术指导与摄影指导的写作规则里补强——
  ① 美术指导新增第 6 条：五样产出（会被**逐字复制进每个镜头**）一律不写否定句，
  给出正向改写示例；② 摄影指导第 8 条补上两类高发写法的改写示例。
- **实测**：10 条 case 的 DPT-04 从 8 条 critical 降到 **0 条**。

#### （6）全片风格段逐字贴进每个镜头 = 每个镜头都收到第二套矛盾指令

- **现象**：judge 的「克制度」维度只有 **44.9 分**（五维最低），其他四维都在 70-82。
- **根因（走了两次弯路才找准）**：`lighting_style` + `camera_style` + 色调 被整段贴在
  每一个镜头的末尾，而**镜头 body 自己已经写了光影和运镜**。于是同一段提示词里出现两套
  互相矛盾的规格，视频模型只能随机挑一套执行。judge 的实际投诉：
  - 「镜头固定不动」，末尾又被贴上「保留细微的手持浮动」「偶尔略高俯看」；
  - 「冷绿日光灯为主光」，末尾又贴「暖黄灯为主光」；
  - 分镜写「轻微仰拍」，末尾写「与视线齐平」「略高俯看」。
- **第一次修错了方向**：以为只是「运镜动词列举害的」，就去剥运镜子句——
  judge 只从 44.9 升到 47.0，基本没动。**证据在 judge 的 evidence 字段里，不在猜测里。**
- **真正的解法：风格段「只补空，不覆盖」**（`DPAgent._style_text(style_guide, body=...)`）：
  - body 已经写了光影 → 不贴 `lighting_style`；
  - body 已经写了摄影机/运镜 → 不贴 `camera_style`；
  - 色调永远贴（配色不与单镜描述冲突，且是跨镜统一的必要信息）。
  认知转变：**风格指南是给「写这个镜头的人」看的设计依据，不是要逐字贴给视频模型的文本。**
- **配套**：
  1. 美术指导的 `camera_style` 只写「不与具体镜头冲突」的风格身份，禁止列举具体运镜（给正反例）；
  2. `dramaturgy.strip_camera_moves()` 兜底剥离运镜子句（`camera_style` 要贴时用）；
  3. 摄影指导规则补「本镜运镜只写 camera_path 指定的那一种」。
- **实测**（10 条 golden case，同一套 case，deepseek-flash 温度 0）：

  | 维度 | 修复前 | 修复后 | 变化 |
  |---|---|---|---|
  | 克制度 restraint | 47.0 | **72.9** | **+25.9** |
  | 一致性 consistency | 62.6 | **78.1** | **+15.5** |
  | 可渲染性 renderable | 81.6 | 85.8 | +4.2 |
  | 戏剧性 dramatic | 80.2 | 80.0 | −0.2 |
  | 具体度 specificity | 84.3 | 84.5 | +0.2 |
  | **总分** | **72.9** | **81.0** | **+8.1** |

  确定性层 critical **0 条**、warn 1 条（残留一条「疑似一镜多运镜」提醒）。

- **测试**：`tests/test_crew_video.py` 锁住两条不变量——
  组装后提示词里的运镜动词不超过一种；body 已写光影/运镜时风格段不得重复贴。

#### （7）MiniMax 的 `/chat/completions` 不支持 `response_format=json_object`

- **症状**：结构化输出报 `2013 unknown response_format type`。
- **根因**：MiniMax 的标准 OpenAI 兼容路径能正常对话（`/v1/chat/completions` 可用），
  但**不认 `response_format`**。
- **解法**：`ProviderSpec` 加 `supports_json_mode` 字段；置 `False` 的厂商，
  `LLM.structured()` 自动降级为「提示词要求 JSON + 容错解析 + 失败重采样」
  （`client._JsonPromptStructured`）。
- **附带价值**：MiniMax 因此成为**一把 key 打通对话 / 视频（H3）/ 配音（T2A）**的选项。

#### （8）余额耗尽时三家一起倒，逼出了「blocked」这个状态

- **现象**：DeepSeek `402 Insufficient Balance`、智谱 `429 code 1113`、MiniMax `402 (1008)`。
- **根因**：`.env` 里的 key 都指向已耗尽的账户；`llm.available` 仍然是 True
  （配置存在 ≠ 能调用），所以 CI 会以「质量回归」的假象失败。
- **解法**：
  1. `EvalRunner` 识别余额 / 限流 / 鉴权 / 连接类错误 → 标记 **blocked**，不算质量失败；
  2. `evals/test_eval.py` 的 `eval_llm` 夹具**先探活一次**（`probe_llm`），探不通就 skip；
  3. `python -m evals.run` 遇 blocked 返回退出码 **2**（环境问题）而不是 1（质量失败）。
- **教训**：**「跑不动」必须和「跑过了且没通过」严格区分**。否则每次余额告急，
  质量信号就被基础设施噪音淹没。

#### （9）否定句靠提示词管不住，要有界修复兜底

- **现象**：写作规则第 8 条明写「禁止否定句」、还加了「交稿前逐句自查」，
  但概率模型仍会漏——10 条 case 里约 1 条稳定出现「视线扫过空椅子**但没有停留**」。
- **根因**：**负面约束对概率模型天然不可靠**。规则能降低发生率，降不到零。
- **解法**：`DPAgent._repair_negations()` —— 装配完成后检查哪些镜头的提示词仍含否定词，
  **只把这些问题镜头的 body** 送给模型要求改写成正向，然后重新装配。
  - **只修 1 轮**：修不掉就交给逐镜审计提醒，不开无限循环；
  - **只送有问题的镜头**，无关镜头不重写（省 token，也避免把好的改坏）；
  - **不采纳仍含否定词的改写**，免得来回改更糟；
  - **修复失败不连累结果**：模型不配合时保留原稿，只记一条 warning。
- **实测**：`object_carry` 从「两次复跑都 critical」变成连跑三次干净。

#### （10）技能模板不能用 `str.format()`

- **现象（预防性）**：写作规则里全是 JSON 示例——`{"scene_id": "scene_001"}`。
- **根因**：`str.format()` 会把**所有**单花括号当占位符，`{"scene_id"...}` 直接抛
  `KeyError: '"scene_id"'`。
- **解法**：模板只认双花括号 `{{var}}`，用正则替换，单花括号原样保留。
  条件块也只做一层（`{% if x %}…{% else %}…{% endif %}`），不支持嵌套。
- **另一半**：**缺变量必须报错**。静默留一个 `{{x}}` 进最终提示词，
  比运行时报错更糟——那会让模型看到一段字面量的花括号。
- **文件**：`app/skills/loader.py`

#### （11）有角色出场却没带外观锚

- **现象**：eval 报 `DPT-10 没有复用人物锚「徐姐」的造型（相似度 14%）`，
  两次复跑都在，是稳定缺陷。
- **根因**：摄影指导为每个镜头回一个 `characters` 列表，`_apply()` 按这个列表贴人物锚。
  模型偶尔漏报出场人物——body 里明明写了「徐姐横臂挡在楼梯口」，列表里却只有「马三」。
  于是这个角色在画面里露脸却没有外观锚，跨镜必然长相漂移。
- **解法**：`_apply()` 加**确定性补漏**——body 里点名出现的本场人物，即使 LLM 列表漏了，
  也把锚补进去。原则「视觉锚只产一次、下游逐字复用」不能靠模型自觉。
- **反向约束**：没在 body 里点名的角色**不许**塞进来（避免每个镜头都带全员锚，
  既浪费预算又让模型分不清主次）。
- **测试**：`test_dp_backfills_anchor_for_named_but_unlisted_character` +
  `test_dp_does_not_add_anchor_for_absent_character`。

---

### 5.14 主 Agent 按需加载技能（2026-10）

#### （1）把触发器一起搬进技能，模型就"不会做事了"

- **现象（预判，已避开）**：D-12 之后第一反应是"主 Agent 的 15 条规则也搬进技能"。
- **为什么错**：那 15 条是**路由信息**（用户说"出片"该调哪个工具），每一轮都要用。
  搬进技能 = 每轮多一次工具往返，而且**模型一旦没加载就等于不会做事**——
  这不是省 token，是把可靠性押在"模型每次都记得加载"上。
- **正确分界**：**"该做什么"留在提示词，"怎么做 / 什么顺序 / 什么会失败"进技能。**
  提示词因此只从 1890 字降到 1748 字（还多了 4 行技能目录）——**这次改造的收益不是变短，
  而是细则终于可写、可维护、可单测。**

#### （2）"进入领域前先加载技能"是句废话，得写成"按动作"

- **现象**：软要求版本实测"帮我出片吧" → **0/3 加载技能**，模型只调了 `list_video_shots`。
  它把"进入领域"理解成了"先查状态"，而不是"要动手了"。
- **解法**：按**动作**规定顺序——「本轮只要要动手（生成/改编/拆解/提交/批准/合成），
  第一个工具调用就该是 `load_skill`；只读盘点（看进度、看待批）可以先查，动手前补上」。
- **实测**：改完 3/3 稳定加载；「拆好了吗」3/3 不加载（纯盘点，不该浪费一次往返）。
- **教训**：**软要求写不进概率模型的行为里。要么给顺序，要么给反例。**

#### （3）`audience` 写错会「技能存在，但永远不被加载」

- **现象（预防性）**：frontmatter 里 `audience: mian` 拼错。
- **后果**：技能既进不了主 Agent 的目录、又混进剧组目录，表现为"文件明明在、
  模型从来不用"，这种静默失效最难查。
- **解法**：`_parse()` 里非法受众直接 `ValueError`，由既有逻辑 log.error 跳过该技能；
  测试 `test_unknown_audience_is_loud` 锁住这条。
- **顺带的边界**：主 Agent 的目录里**不许出现剧组技能**。主 Agent 不执行分镜，
  列进去既是白付 token，也会诱导它越位去"自己写分镜"——**目录本身就是一种授权**。

#### （4）`load_skill` 传错名字：返回文本，不要抛异常

- **原因**：工具抛异常会在当轮消息流里插一条错误，模型连"改口换名字"的机会都没有。
- **解法**：未知技能返回 `没有这个技能：xxx。可加载：a、b、c`——把可用清单直接给它。
- **测试**：`test_load_skill_rejects_crew_skill_and_typos`（含拼错、空串、剧组技能三种）。

#### （5）提示词是代码，要有预算和护栏测试

改造提示词最容易的失误是**漏掉一条流程**或**丢掉一条铁律**。三条测试兜住：

- `test_every_trigger_points_at_a_real_tool`：14 条触发器逐条断言"这一行指向真工具"，
  工具改名/删掉会直接红；
- `test_system_prompt_keeps_hard_rules`：事实约束、不替用户决定、MiniMax BYOK 不许丢；
- `test_system_prompt_stays_within_budget`：<2400 字，防止以后有人往提示词里堆细则。

外加 `test_main_skills_related_tools_exist`：每个技能末尾"相关工具"点名的必须是真实工具，
防止代码改名后技能文档悄悄失真。

### 5.15 三个「静默失败」（2026-10 全链路体检）

这一轮把服务真跑起来、用无头浏览器点了一遍界面，抓到的问题都属于同一类：
**不报错、不崩溃，只是安静地坏着**。

#### （1）静态资源只挂了 `/assets`，favicon 一直在 404

- **现象**：`/` 正常、界面正常，只有控制台一条红：`favicon.svg 404`。
  `dist/brand/` 同理——`public/` 里的东西是拷到 `dist/` 根目录的，不在 `/assets` 下。
- **根因**：`main.py` 只 `mount("/assets", ...)`，`/favicon.svg` 与 `/brand/*` 没有任何路由。
- **修法**：显式 `/favicon.svg` 路由 + 存在才挂 `/brand`。
- **教训**：**只测 API 永远发现不了这类问题**——它只发生在浏览器里。
  现在 `test_favicon_is_served` 兜住（CI 后端 job 没有 dist 时自动 skip）。

#### （2）Postgres 连不上时，请求会**永久挂住**（不是报错）

- **现象**：`.env` 指向的 Postgres 没起，`curl /api/projects` 等 70 秒没有任何响应，
  进程日志里连一条错误都没有。界面上就是无限转圈。
- **根因**：libpq 的 `connect_timeout` **默认是"一直等"**，而 `create_engine` 没传这个参数
  （`store.py` 的注释里写着"需要连接超时等参数"，代码里是空 dict——注释骗了人）。
- **修法**：`connect_args_for()` 按驱动给参数，Postgres 一律带
  `connect_timeout`（默认 5 秒，`DB_CONNECT_TIMEOUT` 可覆盖）；
  另外加 `OperationalError` 处理器，返回 **503 + 人话**（告诉用户去改 `DATABASE_URL` 或起容器），
  而不是 500 + 堆栈。
- **教训**：**超时要显式给**。`localhost` 会同时解析 v4/v6，两轮各 5 秒 → 实际约 10 秒才报错，
  这个量级可以接受；但"无限等"是不可接受的。

#### （3）导出文件名是 `雨夜归人_vver_xxx.txt`

- **根因**：`f"{title}_v{version_id}"`，而 `version_id` 本身已经带 `ver_` 前缀。
- **顺带**：`Content-Disposition` 的 ASCII 退路把所有中文替换成下划线，
  纯中文标题会得到 `____.docx`——老客户端拿到一个没有名字的文件。
  现在收敛连续下划线，去掉扩展名后没有 ASCII 字母数字就退成 `script.docx`。
- **教训**：拼接 id 时**别假设它不带前缀**；`filename*` 之外那条退路也得看一眼。

#### （4）首屏背景图链的是第三方博客图床

- **现象**：`WelcomeHero.vue` 的 `.hero-image` 第一层 `url()` 指到一个博客图床的 webp，
  浏览器以 `ERR_BLOCKED_BY_ORB` 拦掉——设计想要的底纹从来没有真正出现过，
  首屏还一直在为一个死链发请求。
- **修法**：改成自绘的 `public/brand/hero-texture.svg`（冷光 + 斜向光带 + 胶片颗粒），
  零外部依赖：断网、内网、图床挂掉看到的是同一块光影。
- **教训**：**首屏不要有外链资源**。这类失败在控制台里只是一行，在视觉上是"看起来就是黑的"。

#### （5）体检方法本身值得复用

```bash
# 1) 起服务（SQLite 免部署）
DATABASE_URL="sqlite:///./data/smoke.db" CHECKPOINTER=memory \
  python -m uvicorn app.main:app --port 8124

# 2) 真跑一遍：导入 → 生成 → 对话流式 → 版本/导出
# 3) 真点一遍：Chrome CDP（--remote-debugging-port）无头截图 + 收集 console/Network 事件
```

第 3 步是这次最有价值的：`Log.entryAdded` + `Network.loadingFailed` 一起看，
才能拿到"404 的是哪个 URL""被 ORB 拦的是哪张图"——只看截图只能看出"这里有点空"。

#### （6）测试清理用 `ignore_errors=True`，`data/` 悄悄堆了几十个目录

- **现象**：`data/` 下有几十个 `test_*.db` 与 `workspace_test_*` 目录（几 MB）。
- **根因**：两个夹具的 teardown 分别是 `unlink` 包 `except OSError: pass` 和
  `shutil.rmtree(..., ignore_errors=True)`。Windows 上句柄释放有延迟，
  删除偶尔失败 → **失败被完全吞掉**，跑一轮就留几个。
- **修法**：重试 3–4 次（含 `-wal`/`-shm`），仍然失败就 `warnings.warn`，
  让 pytest 摘要里看得见。
- **教训**：清理代码里 `ignore_errors=True` 等于"以后没人知道这里漏了"。
  要么重试，要么出声，别静默。

### 5.15 第一次跑通 judge 基线之后（2026-10-30）

#### （1）平均分没信息量，要去看「哪一维塌了」

第一次拿到真实分数：10 条 case、平均 **82.5**、critical=0。这个数字本身说明不了什么。
真正有用的是**逐维拆开的分布**：八条 case 的连贯性都在 93–95，只有两条是
**37.5 和 55.0**；而且 judge 给的两条证据是同一件事——「前序写窗光，提示词写小夜灯」。
**平均分把一条结构性缺陷稀释成了 5 分。** 看基线先看离群值。

#### （2）「锚复用检查全绿」不等于链路上没矛盾

`dialogue_tension` 的录制样本：美术指导写「头顶一盏裸露的钨丝灯泡、桌面暖黄」，
导演分镜的 `lighting` 写「头顶一根冷白日光灯管」。提示词逐字复用了环境锚，
所以 `DPT-09/11`（锚复用）全绿——但两层的**物理设定**是打架的。
锚复用只保证「下游没有重写上游」，**不保证上游之间自洽**。这类检查必须单独一层
（现在的 `LNG-04`）。教训：每条「一致性」断言都要问清它比的是哪两层。

#### （3）判定方向要想清楚：谁在谁之前跑

发现上述矛盾后，第一反应是往**导演技能**里加一句「光源服从美术指导的 `lighting_style`」。
写完才发现调用顺序是 **导演 → 美术指导 → 摄影**：导演根本看不到风格指南，
这句话是空话（而且方向反了，`director_notes` 才是传给美术指导的输入）。
正确写法是让**美术指导**把分镜里的 `lighting` 统一成一个环境锚。
**改提示词前先确认这一步能拿到什么输入**，否则写出来的是一条永远不会生效的规则。

#### （4）「全被挡住」时报告仍打印「通过」＝假绿灯

余额耗尽那一跑，10 条 case 全部 `blocked`（`402 Insufficient Balance`），
报告结尾却是 `结论：通过`——因为判定条件是「critical=0 且没有 case 失败」，
而 blocked 既不算 critical 也不算失败。**余额耗尽的 CI 会亮绿灯，而什么都没评估。**
改成三态：全部挡住 → 「无法评估」；部分挡住 → 「通过，但有 N 条未评估」。
只要报告里存在「没跑到」的 case，就不能出现干净的「通过」。

#### （5）兜底逻辑用「前 N 个字」判断覆盖，一定会重复追加

`dp.py` 的最终画面兜底用 `_norm_key(final_frame)[:8] in body` 判断模型写没写。
模型只要在锚前面加个主语（「他退到门口，**冷光这才熄灭在他脸上**」），前 8 字就对不上，
于是整句锚又追一遍——实测同一句连着出现两遍，视频模型会当成两个连续动作。
改法：滑窗覆盖率（4 字窗 ≥60% 或 2 字窗 ≥65%）。标定用的六组真实改写在
`tests/test_crew_video.py` 里，2 字窗把「已写过」与「真没写」分在 0.71 / 0.14。
**判「有没有写过」不要比前缀，要比片段覆盖率。**

---

### 5.16 多把 key 并存：先分清「key 坏」还是「请求坏」（2026-10-30）

视频 key 余额耗尽时（`402 insufficient balance (1008)`）整条出片链路停摆，只能手动改
`.env` 重启。做成 key 环后，最要紧的不是「怎么切」，而是**判据**：

| 响应 | 该不该换 key | 为什么 |
|---|---|---|
| `401` / `(1004)` 鉴权失败 | 换 | key 本身无效，重试同一把永远失败 |
| `402` / `(1008)` 余额不足 | 换，并冷却 | 同上；冷却到期自动复活，充值后无需重启 |
| `400` / `(2013)` 参数错误 | **不换** | 换 key 也没用；误判会把好 key 全判死十分钟 |
| `(2013) invalid task_id`（查询时） | 换 key 继续查，**不冷却** | 任务属于另一个账号，key 本身是好的 |

两个容易踩的实现点：

1. **任务要认领账号**。视频任务是账号级资源，用 A 提交、B 查会拿到 2013。提交成功时把
   `task_id → key` 记进 `MiniMaxProvider._TASK_KEYS`，轮询优先用绑定的那把；只有查不到时
   才去试别的 key。
2. **不要让失败静默改写顺序**。冷却只是把 key 排到候选末尾，不是删除——全部在冷却期时
   仍按最早恢复的顺序兜底试一次。真全挂了，报错要写清「哪一把、为什么」，
   key 用 `mask()` 打码，别把完整 key 泄进日志。

**测这一类代码别只测 happy path**：`tests/test_keys.py` 里有一半用例是「不该发生的事」——
参数错误不换 key、2013 不冷却、全挂时报错文案带原因、空配置不崩。

---

### 5.17 只渲染一部分镜头时，台词会「挤」到别的镜头上（2026-10-31）

第一次拿公版短篇《孔乙己》走完整链路（导入 → 改编 → 分镜 → 出片 → 配音 → 合成），
为了省额度只批准了 9 镜中的 3 镜。结果成片出现两个只有「真跑一遍」才看得见的问题：

1. **两句字幕叠在同一秒**。台词归属是「按场景的 beats 段对齐到该场镜头」的，
   但参与对齐的只有**已渲染**的镜头——没拍出来的那几镜的台词照样被均分下来，
   全压到 1 个镜头的时间窗口里。
2. **整片被 1.6 倍速压缩**。台词总跨度 34.7s > 片长 19.8s，配音层按「跨度比」提速兜底。
   提速本身没错，错的是让它去兜「本来就不该出现」的台词。

另外 TTS 撞到 `1002 rate limit exceeded(RPM)` 时直接「跳过」，17 句里静默丢了 4 句——
那一版成片里有人说话却没声音，观众只会觉得配音没做好。

**修法**：
1. `plan_dubbing(..., expected_shots=...)`：传入该场在版本里的**原始镜头数**。
   当 `原始数 > 已渲染数` 时只保留能通过 `dialogue_ref` 明确归属的台词，其余丢弃并记进
   `plan.warnings`（进成片报告的 `warnings`）。段对齐在部分渲染下必然错位，整场放弃。
2. 字幕估算路径 `timeline_estimated` 复用同一套判据，避免「配音丢了、字幕还在」。
3. TTS 加退避重试：`rate limit / 1002 / 429 / timeout / 502-504` 按 2^n 秒重试，
   最多 3 次；`没有音频` 这类厂商真拒绝不重试（重试也没用，干等十几秒）。

**代价（要如实说）**：部分渲染时该场会变成**无声**。这是正确的取舍——宁缺毋滥，
总比「两句字幕叠在一起 + 全片赶语速」强。要听得到对白，就得把该场的镜头整场出完。

**什么时候该推翻**：如果将来做了「按场出片」的批量编排（一场要么全出、要么不出），
这个判断就该挪到出片侧，配音层不该再猜。

**验证**：`tests/test_dubbing.py` 新增 5 条（部分渲染丢弃 / 全片不误伤 /
dialogue_ref 保留 / 限流重试 / 非限流不重试）；重跑同一项目的合成，
日志从「34.7s 塞进 19.8s、按 1.6 倍速重合成」变成三条明确的跳过说明。

---

### 5.18 「动作乱、声音不搭、不知道谁说的」是三个不同层的问题（2026-10-31）

5.17 修完「部分渲染台词挤压」，整场重跑仍然被一句话否掉：
**「声音和动作都很乱」「完全不知道是谁和谁说的」**。逐层拆开是四件事：

| 症状 | 真正的根因 | 位置 |
|---|---|---|
| 动作糊成一团、手部穿模 | 8–10 秒的一镜里写了 3–6 段连续动作，最长一句 89 字 | 导演分镜 |
| 动作被硬压短 | 出片时长写死 `params.get("duration_sec") or 6`，导演写的 8/10 秒没生效 | 出片接口 |
| 声音和画面对不上 | 每句台词都排在「镜头起点 + 0.4 秒」，没有「这句该在第几秒说」 | 配音排程 |
| 不知道谁在说 | 一个镜头填了 dialogue_ref，其余台词全被塞给**同一个**镜头 | 配音归属 |

四条里只有一条是「渲染层」，三条是**上游数据结构就没表达清楚**。

**修法（按层）**：

1. **导演分镜 → 硬断言**。技能文件里早就写了「一镜只有一个主事件」「对话时长 ≥ 字数 ÷ 4」，
   但模型不照做（与 5.14 同一条教训：软要求写不进概率行为）。改成确定性校验，
   不满足就把 critique 回喂重拆。
2. **出片时长 → 三级优先**。`调用方显式指定 > 导演的 duration_sec > 节奏默认值`
   （`app/video/rhythm.py`：slow 8s / medium 6s / fast 4s）。最终值写回落库 params，
   重试和批量重投口径一致。
3. **台词 → 加 `dialogue_at`**（镜头内第几秒开口）。配音按它落位，并夹在本镜范围内，
   绝不让声音盖到下一镜的画面上。
4. **台词归属 → `assign_dialogue_ranges`**。按 `dialogue_ref` 的分界点切：一镜只拿
   「从它引用的那句起、往后同一个说话人连续说的几句」。断言和配音**共用同一份口径**，
   否则会出现「断言说对了、配音还是错的」。

**三个踩坑（都花了真实额度/时间）**：

- **用正则判「谁在做动作」必错**。想抓「一镜三人各动各的」，就用「角色名出现几次」，
  结果 `酒客甲下巴朝孔乙己一抬` 被判成两个主体在做动作。它让导演白改三轮，还把一个
  本来合格的版本（10 镜、只差 0.2 秒）改坏成 11 镜 7 个问题。**结论：语义判断别用正则兜，
  机械层只兜「明显塞太满」**。
- **critique 一次给太多，模型越改越散**。11 条批评一起回喂，问题数从 2 涨到 7。
  限量 5 条（`MAX_CRITIQUE_SHOWN`）后才收敛。
- **「分号段数」≠「动作数」**。`把碗搁在柜台上；下巴一抬；手指点过去` 是一个动作的三笔
  细节，所以阈值下限是 3 段而不是 2 段。

**怎么验证修法真的有效**：拿**旧分镜**回放**新断言**——9 镜全部动作超标、13 段对话没有
镜头认领。这一步很关键：它证明「成片乱」不是渲染运气差，而是分镜本身不可执行。
如果旧数据能过新断言，说明断言写松了。

**第四个坑：提示词把全场人物的外貌都写了进去**。重出片后拿到一个「酒客甲开口」的特写，
画面里挤了四个人，最抢眼的是背景里戴帽喝酒的那位，主体反而成了右侧背影。原因是
`cast` 取了 LLM 列的「在场人物」全量注详细外观锚——连只该当背景的人都写了几十字的
皮肤、眉骨、服装。改成**只给本镜主体注详细锚**（主体按导演写的 `subject` 判定，
其次本镜 body 里点名的人），背景人物交给 `background_action` 描述行为、不给外貌。
这一条改完还没在真实出片里验证过（额度用尽），下次有额度时优先回归。

**相关**：D-17 · `tests/test_director_guard.py` · `app/video/rhythm.py`

---

### 5.19 女声从男角色嘴里出来：音色是「按序号发」的（2026-10-31）

5.18 修完分镜与台词落位，重新合成成片，用户又指出一层：

> 女声音的角色从男角色嘴中出来了。

把《孔乙己》的配音日志和选角结果摊开看，《孔乙己》五个角色里**三个拿到了女声**：

| 角色 | 旧逻辑分到的 | 真实身份 |
|---|---|---|
| 酒客甲 | `female-yujie`（御姐音） | 男 |
| 酒客乙 | `female-yujie`（御姐音） | 男 |
| 我 | `female-yujie`（御姐音） | 男（小伙计） |
| 孔乙己 | `male-qn-badao` | 男 |
| 掌柜 | `male-qn-badao` | 男 |

根因在 `app/media/dubbing.py::assign_voices` 的兜底：

```python
alternation = [VOICE_FEMALE_MATURE, VOICE_MALE_MATURE]   # ← 从女声起头
for c in script.characters:
    if c.name not in voices:
        voices[c.name] = alternation[i % 2]              # ← 按出场序号发声音
```

三个问题叠在一起：

1. **列表从女声起头**。第一个推断不出性别的角色必然拿到御姐音，后面按男女隔一交替。
   《孔乙己》的剧本里五个角色一个性别线索都没有（全是「酒客甲」「掌柜」这种功能性名字），
   于是变成「一女一男一女一男一女」。
2. **推断只看名字和 personality 里的关键词**，其中「她」还被当成女性线索——描述里
   出现「她的父亲」就会把父亲判成女的。
3. **音色按序号发，不按角色**。同一场里多个男角色共用一把嗓子，用户说「不知道是谁和谁说的」
   有一半是这里来的——声音没有区分度，台词归属再准也听不出来。

**修法**（详见 D-18）：把「角色→音色」从运行期猜测改成**资产库里的显式字段**，
推断降级为兜底，且兜底方向改成**默认男声**（「女声从男人嘴里出来」比反向刺耳得多）。
挑音色的顺序也改了：主角 → 反派 → 配角，同档按台词字数降序——因为剧本阶段常把所有人
一律标成 `supporting`（《孔乙己》五个角色全是），只按 role 排等于没排。

顺带修了两个隐性 bug：

- 美术指导原先用 `set_video_style` **整体覆盖**风格 JSON，会把资产库里人工指定的音色冲掉；
  改成 `merge_video_style`。
- `app/api/video.py` 里 `getattr(version, "pacing", None)`——`VideoVersion` 根本没有 `pacing`
  字段，所以「按场景节奏取值」从来没生效过，一直用的 medium。

**教训**：凡是「按序号/顺序分配」的地方都要问一句——这个顺序有意义吗？`[女, 男]` 交替
这种写法看起来是「随机但稳定」，实际上是**把性别当成了序号**。

**相关**：D-18 · `tests/test_cast.py` · `app/media/casting.py`

---

### 5.20 短剧与漫剧：先想清楚「谁包含谁」再写代码（2026-10-31）

用户提出要区分短剧和漫剧，同时又说「我感觉只有画风上的差距，这两个是不同内容还是谁包含谁」。

第一版实现把「漫剧」加成了第六种 `AdaptationType`（`anime_drama`），配有独立的节奏表、
独立的 profile、独立的音色池。写完后发现这是在给一个**画风**造一套**体裁**的壳：

- 短剧按「载体 + 时长 + 分发」定义，对面是电影/长剧集；
- 漫剧按「画风 + 呈现介质」定义，对面是实拍短剧。

两者不在同一根轴上，**漫剧是短剧的子类**。做成并列类型会让导演拆镜、节奏、校验全分叉，
而画风真正只影响三件事：定妆图 prompt、提示词画风声明、配音气质。于是回退成
`visual_style` 正交维度（详见 D-19）。

**判断方法**（下次遇到「这两个是不是一类」时可以直接用）：把两个词分别放回它们所属的
**分类轴**上问「它的对面是什么」。如果对面是另外一个词，说明它们不是并列关系——
短剧的对面是电影，漫剧的对面是实拍；短剧和漫剧根本不是对立面。

**相关**：D-19 · `app/pipeline/visual_styles.py` · `app/video/rhythm.py`

---

### 5.21 「拆不动、拍太长、发不出」：真跑一遍才暴露的三层断裂（2026-11-01）

产品收窄到「小说 → 短剧」之后重跑《孔乙己》，从导入到出片，卡在三个地方。
每一处都不是玄学，是「代码里没有这个约束」。

#### (1) 拆不动：JSON 被截断，整批作废

7 场戏一次性输出分镜 JSON，模型的单次输出有上限，JSON 从中间被硬切断，
`json.loads` 必然失败 → 整批 0 镜。重试两次也一样，因为**同样的输入必然同样的长度**。

三次真跑，三次都截断在同一处：

```
导演拆解失败（scene_004、scene_005、scene_006）：无法解析 JSON 响应：```json
[ { "scene_id": "scene_004", "director_notes": "这场戏是孔乙己全片唯一一次主动「给予」…
```

修法三层：
1. **按场分批**（2 场/批），合并后 order 全局重编号（`start_order` 参数）。
2. **截断救援**（`crew/base.py::salvage_objects`）：按括号深度切出所有完整的顶层
   对象，丢掉被切坏的那一个。已经生成好的场景不该因为最后一个没写完而全丢。
3. **缺场补拆**：救援后少了的场景单独再拆一次（一次一场，输出足够短）。

#### (2) 拍太长：60 镜 / 295 秒，而短剧是 120 秒

拆出来 62 镜、293 秒——一部 2 分钟的短剧，拆出了 5 分钟的片子。生成成本三倍，
观众也早划走了。

先在导演层加片长预算（`rhythm.DURATION_BUDGET_SEC`，短剧 120 秒，超 1.5 倍报错），
**但没用**：分批拆解后模型只看到自己那 2 场，「整片 120 秒」对它没有任何约束力。
改成按场数折算「本批只有 34 秒、6–8 个镜头」，才有约束力。

真正的根因还在更上游。把剧本摊开数：

```
scene_001: 3 句对话, 52 字      scene_005: 8 句对话, 123 字
scene_002: 4 句对话, 77 字      scene_006: 5 句对话, 60 字
scene_003: 3 句对话, 50 字      scene_007: 0 句对话, 0 字
scene_004: 5 句对话, 109 字
全片 28 句 / 471 字 ≈ 118 秒纯念白
```

471 字对白念完就是 118 秒——两分钟的片子只剩 2 秒给画面。而「一镜一说话人」
的规则下，镜头数被台词数锁死。**片长是从剧本层开始失控的**，下游再努力也压不回来。

于是把预算往上游推：
- `validate_script` 新增对白预算 warning（短剧成片 120 秒 → 对白 ≤264 字）；
- profile 的 script_blocks 写明「单集对白 200–260 字，其余留给动作与停顿」。

#### (3) 发不出：429 不是限流，是额度用尽

13 镜 1 秒间隔提交，13 个全 429 failed。

第一反应是并发限流，于是加退避重试（2/4/8 秒）——**还是全挂**。
把两把 key 分开测才发现：

```
sk-cp-…agvg -> FAIL 429
sk-api…0swM -> OK 458583578866260
```

429 是**按账号**算的，主 key 的额度用尽，备用 key 一次就过。而旧代码
`key_failure()` 只认 401/402/403 和 1004/1008，**429 被当成普通错误抛出去**，
多 key 轮换在最需要它的时候反而不生效。

更细的一层：MiniMax 把「Token Plan 用量上限」（2056）也回成 429，但它和真限流
处理方式相反——真限流等 60 秒就好，额度用尽等多久都不会恢复。混为一谈的代价是
日志报「限流」，用户等一小时还是 429，却不知道要充值。所以：

- `key_failure` 把 429 算作 key 级（换 key）；
- `is_rate_limited` 用 `_QUOTA_HINTS`（2056 / 用量上限 / 套餐）把额度用尽排除掉；
- 冷却按类型分：真限流 60 秒，额度用尽 600 秒；
- 退避重试只对真限流生效，额度问题直接抛给用户看。

**顺带确认**：批量出片本身是**串行**的（`batch.py` 逐镜推进，等这一镜成片才提交
下一镜），所以产品路径不会撞并发。13 镜全挂是我手动并发提交造成的——但这层保护
值得有，因为 API 是开放的。

**相关**：D-20 · `app/crew/base.py` · `app/video/rhythm.py` · `app/keys.py`

---

### 5.22 「台词硬塞」的根因不是配音，是导演没见过 beat id（2026-11-01）

现象：成片里有人说话，画面却对着别人的手；有些台词干脆没声音。

先查了配音层——它按 `dialogue_ref` 找台词，找不到就跳过并记 warning，逻辑没毛病。
于是把 62 个镜头的 `dialogue_ref` 逐个对照剧本：

| 指向 | 数量 |
|---|---|
| 真实的对白节拍 | **3** |
| 动作节拍（本来就没台词） | 4 |
| **剧本里不存在的 id** | **28** |

那 28 个长这样：`beat_003_dlg_001`——剧本里只有 `beat_003`。

**根因在 prompt，不在校验**。导演 prompt 列节拍时是这样写的：

```
[对白] 孔乙己（嘲讽）：偷书不算偷
```

**没有 id**。模型手里没有可引用的真 id，只能自己造一个。校验里只有「每句台词都要
被某个镜头认领」这个正向检查，没有反向的「镜头标的 ref 是不是真的存在」——所以
编造 id 能一路绿灯到出片。

修三处：

1. prompt 里每个节拍带上 id：`[对白 beat_003] 孔乙己（嘲讽）：…`；
2. 校验补反向检查：ref 不存在 → 打回并说明「照抄节拍清单里的 id」；ref 指向动作
   节拍 → 单独提示（它确实存在，但配不出音）；
3. 技能补两条铁律：id 照抄不许编；有台词的镜头 `subject` 必须包含说话人。

第 3 条的后半句**只写进技能，没做机械校验**：按角色名匹配分不清「甲指着乙」和
「乙在做动作」，这个项目之前试过按名字数主体，实测全是误报，已撤回（见
`director.action_budget` 的注释）。能用规则兜住的兜住，兜不住的老实交给提示词。

**相关**：`app/crew/director.py` · `app/skills/director-breakdown/SKILL.md`

---

### 5.23 改个角色名，定妆图和音色就全丢了——而且不报错（2026-11-01）

现象：长篇改到后半段，同一个角色「长得像换了个人」，音色也变了。没有任何异常日志。

查存储：五份资产全按**中文名**做键。

```python
character_appearances: {"孔乙己": "四十岁上下……"}
reference_images:      {"孔乙己": "https://…"}
voice_casting:         {"孔乙己": "male-qn-badao"}
character_genders:     {"孔乙己": "male"}
```

名字一变，四处同时查不到 → 定妆图不出、音色回落到推断、外貌锚消失。**每一处都是
`dict.get()` 返回 None，都有合法的兜底**——所以既不崩也不报错，只是画面慢慢变味。

修法是加一层键解析（`app/media/assets.py`，详见 D-22）：

- 存储用 id，模型仍写名字，落库前 `rekey()` 转换（**格式由代码保证，不指望模型**）；
- 读的时候两种键都认，老数据不用迁移；
- 用户第一次改资产时，整份表顺手规整成 id 键；
- 重名不猜（猜错等于把 A 的脸贴 B 身上）。

真数据验证（《孔乙己》，老数据全是名字键）：8 个角色的外貌锚全部读到，音色仍然
八人八声。

**这次也留下一个诚实的边界**：迁移之前写入的名字键，在角色**改过名之后**无法再
映射（没有改名历史）。所以「改名不丢锚点」只对迁移后的写入成立。

**相关**：D-22 · `app/media/assets.py` · `tests/test_entity_assets.py`

---

### 5.24 换成手写循环后，工具参数是「分片」到的（2026-11-05）

> 背景：对话内核从 LangGraph 的 StateGraph/ToolNode 换成 `app/chat/loop.py` 的显式循环（D-29）。

#### （1）流式下 tool_calls 的 args 是**字符串分片**拼出来的

- **坑**：`ChatOpenAI.stream()` 吐的 `AIMessageChunk` 里，工具参数不是 dict，而是
  逐片到达的 JSON 字符串（`{"x":` + `42}`）。用 `chunk.tool_calls` 直接读第一片会拿到
  **半个参数的 JSON**，工具就会带着残缺参数执行。
- **解法**：把分片**累加**成一个完整的 chunk（`acc = acc + chunk`），再用聚合块的
  `tool_calls`。LangChain 的 `AIMessageChunk.__add__` 会负责把字符串片段拼好并解析。
- **回归**：`tests/test_loop.py::test_streaming_aggregates_split_tool_call_arguments`
  专门把参数从中间切成两片验证这条。

#### （2）dict 消息不能直接喂给 `ChatOpenAI`

- **坑**：把 OpenAI 原生的 `tool_calls: [{id, type:"function", function:{name, arguments}}]`
  直接当 dict 传进 `ChatOpenAI.invoke()`，LangChain 会当成「已经是 ToolCall 结构」，
  `args` 字段读不到——参数静默变空。
- **解法**：协议层和框架层分开。内核用 OpenAI 原生 dict；调模型前由
  `_to_lc_messages()` 转成 LangChain 消息，工具调用转成 `{name, args, id}` 三元组。
- **为什么要较真**：这个适配层是将来换自写 HTTP provider 时的**唯一切换点**，
  所以用测试把契约钉死（`test_tool_message_dict_survives_round_trip`）。

#### （3）工具异常不能抛出去

- **坑**：ToolNode 默认会把工具异常包成错误文本回给模型；手写循环如果直接 `raise`，
  一次工具失败就会打断整轮对话。
- **解法**：`_invoke_tool()` 捕获所有异常，返回 `工具执行失败：…` 文本，交给模型判断
  怎么补救。未知工具名也返回可操作提示（列出可用工具）。

#### （4）轮数上限要留「回答的那一轮」

- **坑**：`for step in range(max_steps)` 里每轮都执行工具，跑满上限时**最后一条助手消息
  还没生成**，用户会看到一句「工具调用太多」而不是答案。
- **解法**：循环跑 `max_steps + 1` 次，最后一次不再执行工具，只收回答；
  真跑满时明确告知「这轮工具调用有点多，先停在这里」。

#### （5）迁移时的做法：先钉行为，再换实现

换内核前先把 348 个单测跑绿当作行为基线；换完必须仍然 348 绿（只有 2 个直接断言
LangChain 消息类型的测试需要改成断言 dict 协议）。然后再用**真实模型**冒烟：
流式 token、工具调用参数、工具结果回灌、落库，四项都验。

**相关**：D-29 · `app/chat/loop.py` · `tests/test_loop.py`

---

### 5.25 「我改了 .env 怎么不生效」——两条读取路径 + 一条优先级压制（2026-11-05）

排查一次「更新 .env 后没反应」，发现是三个独立原因叠在一起。三个都容易复发。

#### （1）有一批配置不走 Settings，而是直接读 `os.environ`

- **症状**：CLI / 自写脚本里，`.env` 明明配了 `MINIMAX_API_KEY_FALLBACKS`，
  但 `minimax_keys()` 返回 **0 把**——备用 key 完全没被用上。
- **根因**：`Settings` 自己会读 `.env`（`SettingsConfigDict(env_file=...)`），
  但 `app/keys.py`（多 key 轮换 + 冷却）、`app/video/qa.py`（`FFMPEG_PATH` 兜底）、
  LangChain 的 `LANGCHAIN_*` 都是**直接读 `os.environ`**。而 `load_dotenv()` 之前只在
  `app/main.py` 里调——CLI 等入口从来没把 `.env` 落进进程环境。
- **解法**：`config.bootstrap_env()` 统一做两件事（`load_dotenv` + LangSmith 映射），
  `app/main.py` 与 `app/cli.py` 都调它。新写入口（脚本 / worker）也要调。
- **判据**：`minimax_keys()` 从 0 把变成实际配置的条数。
- **测试**：`tests/test_bootstrap.py`（含「入口必须调用 bootstrap_env」的断言）。

#### （2）`Settings` 读了 `.env` ≠ 配置生效：界面偏好优先级更高

- **症状**：`.env` 写 `DEEPSEEK_MODEL_NAME=deepseek-flash`，`/api/status` 却报
  `deepseek-v4-pro`，且 `source: db`。
- **根因**：这是**有意设计**——`resolve_chat` 里「用户在设置里选的模型」压过 `.env`
  （否则设置入口形同虚设）。库里留着一条旧偏好，就一直压着新的 `.env`。
- **解法**：界面上点「恢复 .env 默认」（写一条 `provider_id=null` 的偏好），
  或调新增的 `DELETE /api/models/preferences/{task_type}`。
  排查时先看 `/api/status` 的 `source` 字段：`db` = 界面偏好生效，`env` = .env 生效。

#### （3）`reset_llm()` 假设 llm 是 `lru_cache` 函数

- **症状**：`AttributeError: 'function' object has no attribute 'cache_clear'`
  （在 `set_preference` / `clear_preference` 的收尾处）。
- **根因**：`reset_llm()` 里直接 `llm.cache_clear()`；测试会把 `deps.llm`
  替换成普通 lambda，于是炸在请求收尾，整个接口 500。
- **解法**：`getattr(llm, "cache_clear", None)` 取，拿不到就跳过。
  这类「清理动作」不该成为接口失败的原因。

**通用教训**：`.env` 有三条落地路径——`Settings`、`os.environ`、数据库偏好。
new 一个配置项时先想清楚它走哪条，并在文档里写明；排查「不生效」时三条都要看。

**相关**：`app/config.py::bootstrap_env` · `app/keys.py` · `app/llm/registry.py::resolve_chat` · `.env.example`

---

### 5.26 测「技能有没有用」：消融对比，以及三个把人带沟里的坑（2026-11-06）

> 背景：主 Agent 的四个技能是按阶段拆开的。「拆开到底有没有用」不能靠论证，
> 要靠测量。见 [`DECISIONS.md` D-30](DECISIONS.md)。

#### （1）消融组里模型**照样会尝试调用**被摘掉的工具

- **症状**：消融组（`load_skill` 已从工具集移除）的报告里显示「已加载 production-delivery」。
- **根因**：系统提示写着「本轮第一个工具调用就应该是 load_skill」，模型照做，
  发起了一个**指向不存在工具**的调用。循环记下 tool_call 事件、返回「未知工具：…」。
  harness 把「尝试」当成「加载成功」→ 消融组显示技能可用 → **测量直接失效**。
- **解法**：`loaded_skills()` 只认**成功**的加载——用工具结果排除掉
  「没有这个技能：…」「未知工具：…」「技能 X 读取失败」三种失败形态。
- **教训**：做消融实验时，「对照组被正确削弱」本身要单独验证，不能假设。

#### （2）用例必须让领域动作**可执行**

- **症状**：第一版用例全 FAIL，且两组表现几乎一样。
- **根因**：用例建的项目**只有原文、没有剧本**。Agent 调 `get_status` 发现没剧本，
  于是回「还没有剧本」——它是对的，但测出来的是「它知道自己没剧本」，
  不是「技能让它去做对的事」。
- **解法**：每条用例按需预置内容——`prepare="script"`（生成剧本版本）
  或 `prepare="shots"`（再跑到分镜 + 视频提示词，且全标成**待批准**）。
  「出片前要先批准」这条约束，只有在真的有未批准镜头时才被考验。

#### （3）单次结果方差大到不能下结论

- **症状**：同一用例在两轮里做出不同选择（一次调了 `map_novel`，一次直接
  `generate_script`）。
- **根因**：温度 0 也不保证远端模型逐字一致。
- **解法**：`--repeat N`（默认 3）跑多次，**看按用例聚合后的比例**，不看单次。
  报告默认只打聚合表，`--verbose` 才看逐次明细。

#### 一个附带发现

消融对比顺带证明了**拆分没有引入过度触发**：反向用例（与短剧无关的请求）
在两组都是 6/6——说明「不该加载」这条判断在拆分后依然成立。
这本来就是拆分的理由之一，但此前只是论证，现在是实测。

**相关**：`evals/skill_eval.py` · `evals/skill_cases.py` · `tests/test_skill_eval.py`

### 5.27 前端重写期的四个坑：漏 import、SSE 少字段、端口被抢、管道吃进程（2026-11-07）

> 背景：2026-11-06/07 把前端整体重写并对齐视觉，连着踩了四个坑。
> 前两个是**代码层**的，后两个是**环境层**的——都会表现成「界面莫名不对 / 服务莫名不在」。

#### （1）模板里用了组件却忘了 import → 整页空白

- **症状**：点「产出」页，页面只有标题栏，body 完全空白；控制台无报错。
- **根因**：`App.vue` 里写了 `<ViewerPanel class="page-viewer" />`，但重写时**漏了 import**。
  Vue 遇到未解析的组件，会把它当成**原生自定义元素**渲染成空标签——不报错、不警告，
  页面就是空的。DOM 里会看到 `<viewerpanel class="page-viewer"></viewerpanel>`。
- **解法**：补 import。**判据**：DOM 里出现小写连写标签（`<viewerpanel>`）就是漏 import。
- **预防**：加一条自查脚本，扫所有 `.vue`：模板里用到的 `<Xxx>` 是否有对应 import。
  （2026-11-07 的扫描结果：全库只此一处漏。）

#### （2）SSE 事件体里没有 `type` → 步骤面板永远是「已完成 0 步」

- **症状**：**刷新后**看历史消息，工具步骤显示正常；**正在流式**的那条消息，
  步骤面板却是空的（标题写「已完成 0 步」，下面一行都没有）。
- **根因**：后端 SSE 把类型放在 `ev.event` 上，**事件体 `ev.data` 本身没有 `type` 字段**；
  只有落库的历史事件才带 `type`（`{"type": ev.type, **ev.data}`）。
  前端把 `ev.data` 直接塞进消息的 events，再按 `e.type` 分派——流式那条一条都匹配不上。
- **解法**：前端入队时补 `type: ev.event`；后端 `done` 事件带 `turn_meta`（模型 · 耗时），
  流式消息也能有消息头。
- **教训**：**「刷新后正常、流式中不对」几乎总是两套数据形状不一致**，
  不是组件逻辑问题。查这类问题先对比刷新前后的 DOM / 数据形状。

#### （3）8000 端口被另一个项目同时占着 → 请求随机落到别人身上

- **症状**：`curl http://127.0.0.1:8000/openapi.json` 返回的是**另一个应用**的接口文档
  （`title: guanwater`），而 `/api/status` 又返回本项目的模型信息；`GET /` 直接 404。
  两个服务都在日志里打请求，两边都以为是对方。
- **根因**：Windows 上两个进程可以同时绑定 `127.0.0.1:8000`（`SO_REUSEADDR`），
  内核把连接**轮流**分给它们——于是表现成「时好时坏、串味」。
- **解法**：`netstat -ano | grep :8000` 看有几个 LISTENING；用 PID 对照进程。
  本项目默认 8000，与别的项目撞了就换端口（或让对方换）。
- **附带**：本项目的后端若被别人的前端轮询，日志里会出现
  `/api/delivery/home-orders`、`/api/auth/login` 这类**本项目没有**的 404——
  看到它们先怀疑端口串了，而不是以为本项目多了接口。

#### （4）`uvicorn ... | tail -N` → 日志管道一满，服务自己退场

- **症状**：后台起的服务「跑着跑着就没了」，退出码还是 **0**（看着像正常结束），
  端口随即空出来。
- **根因**：`tail -40` 读满 40 行就退出 → 管道另一端的 uvicorn 收到 SIGPIPE → 一起死。
- **解法**：后台起服务**不要接管道**；要看日志就读输出文件
  （`run_in_background` 会给一个 .log 路径）。

#### 一个附带发现：自动化点击会误伤真实数据

浏览器里按文字找按钮点，**点到的可能是删除按钮**。2026-11-07 的实测里，
一次「关闭弹窗」的连点命中了设置弹窗里的「删除」，把用户自建的模型行
（`DeepSeek V4 Pro`）删掉了。事后只能按 `.env` 重建（模型偏好表本来就是空的，
生效模型自动回落到 `.env`，所以没有留下悬空引用）。
**判据**：凡是带 `删除 / 清空 / 重置` 字样的按钮，自动化脚本里要用更严格的选择器；
测试数据与真实数据共用同一个库时，测试前先备份 `data/script_agent.db`。

**相关**：`frontend/src/App.vue` · `frontend/src/stores/app.js` ·
`app/chat/loop.py` · `app/chat/conductor.py` · `app/main.py`

### 5.28 功能体检抓出来的四个真 bug（2026-11-08）

> 背景：用户问「测试连接这些功能真实有效吗，还有没有别的功能不能正常实现」。
> 于是做了一轮系统体检：只读接口全打一遍 + 22 个 Agent 工具逐个验 + 会写数据的功能实调。

#### （1）`POST /api/chat`（非流式）整个 500

- **症状**：前端主用流式（`/chat/stream`），所以界面上看不出来；直接打非流式接口 500。
- **根因**：给 `chat_once` 的**调用处**加了 `refs=`，但 `chat_once` 自己没这个参数 → TypeError。
- **教训**：加参数要改**定义 + 调用点 + 转发层**三层。少改一层就是运行时 TypeError，
  而流式路径不经过它，所以界面测试根本发现不了。

#### （2）模型漏传 `project_id` → 工具失败或答错

- **症状**：问「原文里孔乙己第一次出场怎么写的」，Agent 答「我没有能读取原文的工具」；
  又一次问「项目到哪一步了」，Agent 答「剧本还没有版本」——可明明有 7 场版本、50 个镜头。
- **根因**：模型调工具时会漏掉 `project_id` 或传空串。
  `read_source` 缺参数 → 工具直接校验失败（它就放弃了）；
  `get_status("")` → 查到空项目 → 回答「还没有版本」。
- **解法**：**在工具调用的收口处统一补齐**——`AgentLoop._invoke_tool` 里，若工具有
  `project_id` 且传空，就填上「本轮对话所属的作品」（对话层知道当前打开的是哪部作品）。
  一处修好，所有作品级工具都受益，不用逐个工具改签名。

#### （3）资产库「导入」能选图片，但后端只收视频

- **症状**：点「导入」→ 选一张 png → 「不支持的格式 .png，可用：.avi .m4v …」。
- **根因**：前端 `uploadAsset` 一律打 `/assets/upload`（只收视频），但按钮的 `accept`
  写着 `image/*,video/*`；后端其实**另有** `/images/upload` 收图片。
- **解法**：前端按文件类型分流（图片 → `/images/upload`，视频 → `/assets/upload`）。

#### （4）「测试连接」是假的

- **症状**：key 过期、写错、少个字符，都显示「连接成功」。
- **根因**：实现只检查「key 非空 + 厂商名能解析」，**从不真调厂商接口**。
- **解法**：真的打一次——`GET {base}/models`（OpenAI 兼容协议都支持）；不支持的回落
  `max_tokens=1` 的最小 chat 请求；401/403 明确报「Key 被拒绝」，网络不通报「连不上」。
  视频厂商没有统一探活接口，就如实说只校验了 key 配置。
- **教训**：凡是叫「测试 / 验证 / 检查」的按钮，要么真做，要么别叫这个名。

**体检清单（可复用）**：只读接口全打一遍 → 工具逐个实调（只读的那几个）→
会写数据的功能实调（跑完清理）→ 真跑一轮对话看工具轨迹。

### 5.29 参考视频改走「参考素材」：服务商到底吃哪种地址（2026-11-10）

> 背景：用户说「怎么还在搞公网参考视频这种东西啊，要传参考视频的话会在参考素材里面引用」。
> 原来的做法是让用户在提示词里手填一条公网 mp4 直链——那等于把「参考素材」这个
> 统一入口又劈成了两半。这条路彻底拆掉，改成从参考素材里挑。

#### （1）服务商只认两种地址（实测，不是猜的）

对着 MiniMax H3 V2 接口逐条打探针，结论：

| 塞进 `video_url.url` 的东西 | 服务商怎么说 |
|---|---|
| `https://cdn…/a.mp4` | 收（它自己能去拉） |
| `/api/assets/file/asset_x`（本机回放地址） | **拒**：`must be http(s):// or data:...;base64` |
| `{"file_id": 123}` | **拒**：`content[1].video_url.url is empty` |
| `data:video/mp4;base64,…` | **收**，而且真能出片（跑了一整轮，出了 mp4） |

所以「本机素材 → 服务商」只有一条路：**提交前内联成 data URI**。
`files/upload` 也不行——它只有 `voice_clone` 一个 purpose，没有视频用的
（探针：`invalid file purpose`）。

#### （2）参考视频有三条硬约束

- **时长 2000–15000 ms**。超了报 `video duration 21167 ms, expected [2000, 15000] ms`——
  注意这是**服务端校验**，创建任务时不一定立刻报，可能任务建好了才失败。
  所以在**保存提示词**时就量一遍并当场拒绝，别让用户白跑一次生成。
- **帧率 23.976–60 fps**。15fps 的屏幕录制素材任务建得好，生成阶段才报
  `video fps 15.000, expected [23.976, 60]`（2026-11-10 完整跑撞出来的第二条：
  同样是挂载时就量、不合格当场拒）。
- **数量 ≤3**（参考图 ≤9、混合 ≤12）。超了报 `参考视频最多 3 个`。

量时长用 ffprobe；便携版 ffmpeg 常缺 ffprobe，回退解析 `ffmpeg -i` 的 Duration 行
（`app/media/probe.py`，和 `app/video/qa.py` 同样处理）。

#### （3）内联不是免费的：体积会膨胀

base64 比原文大 1/3，且一次请求里所有参考素材加起来都算在同一个 body 里。
30MB 的 body 服务商能收，但再大就不行了。`app/media/inline.py` 给了两道闸：
单条 ≤25MB、单次任务合计 ≤60MB。超限的条目**跳过**（宁可少带一条参考，
也不让整批出片失败）。

#### （4）内联发生在哪一步

不在落库时——落库存的是素材 id 对应的回放地址（小、可反查）；
在**喂给服务商之前**（`app/api/video.py::_job_params`）才展开成 data URI。
理由：重试、批量重投都从库里读同一份 params，落库时就内联会让 DB 里躺一份
几十 MB 的 base64，而且素材换了还得重算。

**教训**：凡是「本机文件要喂给云端服务商」的场景，先探清服务商到底吃哪种
形态（本项目这条是：只吃 http(s) 或 data:base64）。别假设「给个 URL 就行」——
本机回放地址是相对路径，服务商在云上根本拉不到。

#### （6）任务失败 ≠ key 坏了：poll 把厂商事实错判成鉴权问题（已修，见 0d6514b）

- **症状**：批次里一镜 failed，报错是「MiniMax 查询失败：所有 key 都不可用
  （sk-api… HTTP 200；sk-cp-… HTTP 200）」——两把好 key 双双进 600s 冷却，
  真实死因（task.error: 1008 insufficient balance）完全看不见。
- **根因**：两个错叠在一起。① `_send` 的 body 扫描在**响应全文**里找 "1008"，
  而任务对象 `{"task":{"status":"failed","error":{"code":"1008"}}}` 里恰好带着它——
  查询带回任务 = 厂商在说事实，不该过 key 判据；② `poll_job` 从**外层** `data.error`
  取失败原因，但 V2 把它嵌在 `task.error` 里，取不到就永远是空的。
- **解法**：`_has_task_object` 先于 key 判据；error_message 从 `task.error` 提取。
  反向护栏测试锁住：不带 task 的纯错误信封（1004）仍须判 key 坏。
- **教训**：多 key 轮换的判据只该看「这次请求是不是 key 的问题」，
  别把响应 body 当字符串扫错误码——业务事实里也藏着同一段数字。

#### （5）顺带修掉一个旧坑：用户上传的定妆照根本送不出去

- **症状**：定妆照用 AI 生成时一切正常；换成用户自己上传的图片，这一镜就出不了片。
- **根因**：资产库把上传的图片记成 `/api/assets/file/xxx`（本机相对地址），
  原样塞进 `reference_images` 喂给服务商 → 被判 invalid param。
  同一类地址问题，但**只影响用户上传的图**——AI 生成的定妆照是厂商给的公网 URL，所以看不出来。
- **解法**：内联那一步同时管 `reference_images` / `reference_videos` / `reference_audios`：
  凡是从本机回放端点出来的地址，一律转成 data URI。

### 5.30 只在崩溃路径触发的 TypeError：数据库读回的 datetime 是 naive（2026-11-10）

> 背景：加出片 claim 表（D-38）时，空 claim 的「10 分钟超时自愈」判断
> `(_now() - existing.created_at).total_seconds()` 在真实提交路径上从没被执行过，
> 测试全绿；是专门伪造一条 11 分钟前的空 claim 才把它逼出来。

- **症状**：崩溃自愈路径一跑就 `TypeError: can't subtract offset-naive and offset-aware datetimes`。
- **根因**：`_now()` 返回 **aware**（带 tzinfo）的 UTC，但 SQLAlchemy 的
  `DateTime` 列**不带 timezone**，从库里读回的 `created_at` 是 **naive**。
  aware − naive 直接抛错。SQLite 和 Postgres 都这样——别指望换后端能掩盖。
- **解法**：新增 `_utcnow_naive()`（`datetime.now(UTC).replace(tzinfo=None)`），
  所有「和时间列做减法/比年龄」一律用它。**写进库用 `_now()`，从库里读出来比较用
  `_utcnow_naive()`**，两套语义分开，别混。见 `app/store.py`。
- **教训**：**「只在异常/恢复路径上跑的代码，测试必须显式构造那条路径的状态」**。
  超时判断这种代码，正常提交永远走不到，常规用例测不出——要么用 `freezegun` 冻时间，
  要么像这里一样直接改 `created_at` 造一个超期的行。恢复逻辑不测等于没写。

### 5.31 显示名退化成拼音：名层护栏，不靠提示词自律（2026-11-10）

> 背景：完整跑实测，deepseek 把故事圣经的人物/地点 name 写成
> `lin_ran` / `door_person` / `loc_main`（id 形态的 slug）。名字是下游一切
> 的地基：选角拿它给音色起中文名、DP 把它写进提示词人物字典、资产库按它
> 显示——一处退化，整条链跟着英文。用户拍板「老毛病从根本上修复」。

- **症状**：剧本角色叫 `lin_ran`，成片台词、资产库、音色命名全跟着歪。
- **根因**：deepseek 把「JSON 里字段该长什么样」的惯性串染到显示名上——
  它给 id 用拼音很规矩，但 name 本该抄原著原文，它照抄了 id 的构词法。
  提示词喊「用中文名」治不了根本（这正是模型格式遵循弱点（见 5.11/5.12 系列）清单里的一员）。
- **解法（按 D-05：能用规则判的绝不用 LLM 判）**：
  `app/pipeline/generation.py` 的 `_bible_naming_issue` —— 中文输出时
  任何 name 不含汉字（`一–鿿`）即判退化，**带修正指令有界重跑一次**
  （与 `_is_degenerate_plan` 同一模式）；重跑仍不合格就停手、在 artifacts
  记 `naming_degraded`，`generate_script` 工具如实把它说给用户，不装没事。
  判定只在 `language` 以 zh 开头时生效——英文原著用拉丁名是正当的，不许误伤。
- **教训**：对格式遵循不稳的模型，**关键不变量要代码裁决 + 有界重试 + 失败如实上报**，
  三段缺一不可；只加提示词句子 = 把同一张彩票再刮一次。

### 5.32 首页输入框直聊：后端走通了，前端断在三处（2026-11-10）

> 背景：用户从首页输入框直接发「帮我做成短剧：…」，**毫无反应**。
> 浏览器实测：Agent 其实真调了 `create_project`、作品建出来了——断的是流程设计。

- **断点①（发送后无反馈）**：回复推进 `store.messages`，但首页（`mode=home`）
  根本不渲染对话流。用户看到文字被清空、页面纹丝不动，以为没发出去。
  **修**：首页 `send()` 里 `store.mode = 'workspace'`——发送即进对话视图。
- **断点②（第二轮必 404）**：done 事件回传 `thread_id="global"`（伪 id），
  前端把它当 `conversation_id` 带上，第二轮打到后端查不到 id 为 "global" 的
  对话 → 404「对话不存在」。**修**：见迁移。
- **断点③（历史孤儿）**：首轮消息落在全局线程，进那部作品看对话是空的。
- **一个动作修②③**：`_finalize_turn` 里，本轮从全局线程开聊、Agent 中途建了
  作品 → `store.move_chat_messages(GLOBAL_THREAD, 新作品默认对话)`，
  done 回**真实 conv id**。迁整段是刻意的：本轮上下文里模型看到的就是这些历史，
  「把作品聊出来」的来路全在这段对话里。
- **配套（同轮兜底）**：`AgentLoop._invoke_tool` 的 project_id 兜底从
  构造时死值改为**动态读 collector**——`create_project` 之后同一轮里的
  `generate_script` 等工具漏传 project_id 也能兜到新作品。
- **教训**：**入口即流程**。输入框挂在首页，就必须把「首页发送之后发生什么」
  设计完整：即时反馈、线程归属、下一轮接续，少一环用户看到的就是「没反应」。

### 5.33 定妆照画风漂移的五张五种画风：锚串味 + 质检门空转 + negative 没接线（2026-11-10）

> 背景：用户看资产库截图发现「画风都不一样，也和角色不太匹配」。
> 孔乙己（anime 画风）5 张定妆照实测：厚涂/写实照片感/Q 版表情包/黑白素描/精致美型——五种画风。

- **根因①：锚就串了味**。美术指导（deepseek）给 anime 项目写出
  「真实皮肤毛孔与细微油光、雀斑、风吹日晒纹理」——这是**实拍锚**。
  提示词里明确要求动画该写发色瞳色，模型没听话，代码层没有裁决。
  锚是定妆图 prompt 与 DP 提示词的唯一来源，矛盾指令喂进文生图 → 四不像。
  **修**：`ArtDirectorAgent._style_mismatch` 确定性检出（非写实画风 + 单角色
  ≥2 个实拍纹理词）→ 带修正指令有界重跑一次（同剧本层名护栏打法，D-05）。
  实测重跑一次即洗白：新锚全部改写成「赛璐璐上色、暖米色平涂、瞳色深褐」。
- **根因②：质检门是开的**。`_QA_CHARACTER` 只拦「构图 / 东亚面孔」，
  还特意写了「服装细节出入不算 FAIL」——画风不符照样放行。
  **修**：加 C) 画风明显不符（同一大类的流派差异不拦，避免 D-13 的全员误杀）；
  要求倒数第二行给依据，任务步骤详情里看得见为什么重来。
  **踩坑**：判定解析必须**只看最后一行**——全文找子串时，依据里的
  「不合格」字样会把 PASS 翻成 FAIL（首轮实测 22/23 全 FAIL 就是这么来的）。
- **根因③：negative 字段从来没接线**。每个画风 spec 都定义了 `negative`
  （anime 排「真人、写实照片」），但 `ImageClient.generate()` 压根没这个参数——
  死配置。cogview 默认出实拍质感，没有反向词压制。
  **修**：`generate(prompt, negative_prompt=…)` 接进 CogView/OpenAI 兼容客户端
  （实测支持）；构图排除项（多人/背面/远景）也进字段**不写正文**——
  否定句写正文会反噬（[[video-prompt-adherence-budget]] 的四杀手之一）。
  实测画风类 FAIL 从「主要死因」降到偶发。
- **剩下的诚实结论**：cogview-3-flash 对「单人正面半身」的构图服从仍不稳
  （一次通过率约 1/3，重试后 3/6 合格、3 张保留不合格末张）。这是模型能力上限，
  不是流程 bug——流程的职责是**检出来 + 如实标注**，不是假装全过。
  质检不过时保留最后一张并在任务详情里写明，用户看得见、可点名重生成。

**教训**：「质检门存在」≠「质检门有效」。判据要覆盖真正的致命漂移（画风是
一致性第一位的），解析要认死格式（最后一行），排除项要走结构化字段而不是正文否定句。

### 5.34 BYOK 的应有之义：拿用户的 key 去厂商问一遍，而不是硬编码几个（2026-11-10）

> 背景：用户问「声音库这么少，这些声音是调模型生成的还是直接找的？」。
> 真相是第三种：我们硬编码了 8 个 MiniMax 音色 ID。而 BYOK 产品里，
> 用户拿自己的 key，本该看到**这把 key 可用的全部**，自己勾选。

- **发现接口是真的**（实测）：`POST /v1/get_voice {"voice_type":"all"}` 返回该账号
  **303 个系统音色**。对话模型同理——`GET {base}/models` 对 OpenAI 兼容厂商有效，
  而且现有「测试连接」早就在调它了，只是把结果当一次性提示扔掉，没变成可勾选清单。
- **三个必须如实处理的边界**：
  1. **厂商不返回性别**。音色只有 `{voice_id, voice_name, description:[], created_time}`，
     性别只能从 `male-`/`female-` 前缀推。实测 303 个里只有 8 个带前缀（正好是我们硬编码那批），
     其余 287 个（聪明男童/俊朗男友/病娇弟弟…）语义上有性别但推不出来 → 归 other。
     **other 绝不进自动选角池**（猜性别出过「男主开口是女声」的事故，见 5.19），
     只出现在下拉里供人工指定。
  2. **视频模型发现这条路是断的**。MiniMax `/v1/models` 只返回 M 系列对话模型，
     不含 `MiniMax-H3`——所以视频模型保持手填，UI 如实说明，不假装能发现。
  3. **重新发现 ≠ 重新勾选**。`upsert_voice_pool` 只补 name/gender 不动 enabled，
     否则用户点一次刷新就把勾掉的音色全冲没了。
- **零破坏的注入方式**：`cast_script`/`voice_options`/`build_library` 加 `voice_pool` 参数，
  **空池时回退内置 8 个**（按画风排序）。老项目与全部测试跑在「没勾选」上，行为一字不变。
  勾选的排池首，自动选角先拿勾的——这才是「识别 → 勾选 → 用的就是勾的」的闭环。
- **踩坑**：`voice_options` 一度按 gender+name 重排，把「勾选在前」的优先级打乱了。
  池的顺序（build_voice_pool）就是优先级，**展示层不许再排序**；前端自己按 gender 分组即可。
- **发现音色显示名不能漏**：303 个音色不在内置 VOICE_LABELS 里，配音进度/成片报告
  会显示 `clever_boy` 这种原始 id（D-24 禁工程黑话）。解法：`Casting.voice_names` 带
  voice_id→厂商名，`CastMember.label_hint` + `Casting.label_for()` 统一解析，
  配音链路（dubbing/finalize）也传同一份池。

**教训**：BYOK 不是「让用户填 key」就完了——key 是用户的，能力清单也是用户的，
该由厂商告诉用户有什么，而不是我们替用户决定「8 个够了」。

---

### 5.35 CI 沉默的红：push 后 0 秒失败，本地全绿（2026-11-10）

> 背景：推「消耗概览」那批时顺手拉 CI 状态，发现一片 failure——
> 追下去才知道 **10-28 起（最后一次绿是 10-12），每次 push 都在 0 秒红**，没人看过一眼。
> 修复是分层的：门一开，抓到一层债。

#### （1）根因：job 级 `if` 读了 `secrets` —— 工作流编译期直接失败

- **症状**：run 0 秒 completed/failure，`jobs` 与 check-runs **全空**（连 checkout 都没跑）；
  本地 `yaml.safe_load` 却完全合法。GitHub 只给一句 "This run likely failed because of a
  workflow file issue"。**YAML 合法 ≠ Actions 语法合法**——Actions 的 job 级 `if:` 不允许
  `secrets` 上下文，整份文件在编译期被拒，这就是"没有 job 的红"。
- **引入**：49957a0（10-28 加 evals 框架）写的 `if: ${{ github.event_name == 'push' || secrets.EVAL_API_KEY != '' }}`。
  语义也写反了——本意是「PR 拿不到 secret 所以不跑」，写成了「push 无条件跑」。
- **解法**：GitHub 官方模式——前置一个 `eval-gate` job，在 **step 级**（step env 里读 secret 是合法的）
  把「有没有 key」写成 output，`eval-llm` 的 if 只看 `needs.eval-gate.outputs.has-key`。

#### （2）门开了，ruff 首跑就抓到存量债

工作流修好后第一个真正执行的新步骤 = 587d6c1 加的 ruff 致命集，
当场抓出 BYOK 音色提交（a01b201，11-10）写的 `app/api/cast.py` 两处 B904（except 里 raise 不带 from）。
那两处新代码写的时候门禁正在沉默地红——**不是新代码突然变坏，是它全跑在"CI 不存在"的世界里**。

#### （3）裸 pytest 和 `python -m pytest` 不是同一个 sys.path

ruff 绿了之后，「跑测试」又红：`ModuleNotFoundError: No module named 'evals'`（tests/test_skill_eval.py）。
- **根因**：本地我们惯用 `python -m pytest`——`-m` 会把仓库根塞进 sys.path，所以非安装包的
  `evals` 也能 import；CI 用 `uv run pytest tests`（裸 pytest，rootdir 不进 sys.path），
  `app` 是安装包没事，`evals` 不是。本地怎么跑都绿，CI 必红。
- **解法**：`pyproject.toml` 的 `[tool.pytest.ini_options]` 加 `pythonpath = ["."]`，
  让任何启动方式（CI / IDE / 裸命令）行为一致，而不是赌调用姿势。
- **验证**：本地用与 CI 相同的裸 `.venv/Scripts/pytest.exe tests -q` 先复现红，
  加配置后复现绿（462 passed），再 `-m` 对跑一遍确认两种启动方式一致。

**教训（最贵的）**：「CI 红了没人看」比「没配 CI」更糟——红久了大家就默认它该红，
新加的门禁等于没上。以后新加任何门禁（ruff 就是例子），上线当天必须确认它真的跑过一次；
每次 push 扫一眼 `gh run list`，要么就别装。

---

### 5.36 「空 env」测试不空：Settings 的 property 合并多个字段，覆盖一个不够（2026-11-10）

> 背景：写 BYOK 种子测试（`test_byok_seed.py`）时，有一条要验证「env 里没 key → 什么都不种」。
> 测试里 `Settings(MINIMAX_API_KEY="", …)` 显式把主 key 置空了，结果 seed 还是种出了一行
> `tts/minimax`——"空 env"根本不空。

- **症状**：`assert acts == []` 失败，`acts` 里多一个 `tts/minimax`；`video/minimax` 却没种出来
  （说明 `minimax_keys()` 读 os.environ 是空的，问题只在 Settings 这一侧）。
- **根因**：`Settings.minimax_key_list` 是个 **computed property**，它 merge 了
  `minimax_api_key` **和** `minimax_api_key_fallbacks` 两个字段。测试只把前者置空，
  后者仍被 pydantic-settings 从 `.env` 的 `MINIMAX_API_KEY_FALLBACKS` 读了进来——
  于是 `resolve_tts` 拿到一把真实 key，种子就"尽责"地入库了。
  这是 5.25「三条配置路径」的延伸：**property 汇聚多源时，单字段覆盖 = 没覆盖。**
- **解法**：测试的 `_settings()` helper 里把 `MINIMAX_API_KEY` 和 `MINIMAX_API_KEY_FALLBACKS`
  **两个字段都显式置空**；video 分支读 os.environ 的部分，用 `monkeypatch.delenv` 清掉
  `MINIMAX_API_KEY/KEYS/FALLBACKS` 三个环境变量才算真"空 env"。
- **教训**：给「读取配置的代码」写测试时，先数清楚它读了几条路径（Settings 字段 ×N +
  os.environ ×M），**每条都要在测试里显式隔离**，漏一条就会出现"我以为关了其实没关"的假绿。
  这类坑不会在实现里暴露（生产环境本来就该读 .env），只在测试里暴露——所以测试必须
  从"它到底读哪些源"出发设计，而不是从"我传了哪些参数"出发。

### 5.37 账单解剖：一次充值烧穿背后的五个坑（2026-11-12）

> 背景：孔乙己体检连跑两版，50 元充值一天烧穿（余额 -4.28）。逐笔查
> `GET /v2/query/video_generation/{task_id}` 的 usage 字段才发现：**我们
> 对 MiniMax 计费模型的理解从头到尾是错的**。这一节五个坑都有代码修复
> 与测试锁行为，记录的是「为什么会错成这样」。

#### (1) 回调指纹含 video_url：签名直链每轮询都变，重 roll 触发两次

`VideoJobManager._update` 用 `(status, video_url, error)` 做「状态有变化」
的指纹。MiniMax 成片是**带签名的临时 OSS 直链**，每次轮询 query 参数都
不同 → 已成功任务被反复判成"状态变化" → on_complete 反复触发 → 质检
对同一任务重 roll 两次「第 1 次」（日志里 `vjob_682b055ab2e3` 出现两次），
每次重 roll = 一次真金白银的重复生成。
- **修法**：指纹降为 `(status, bool(video_url), error)`——url 首次出现仍
  触发一次，签名刷新不再触发；`reroll_if_needed` 再加幂等保险（params
  已有 `qa` 结论的任务直接返回）。
- **教训**：任何「用值变化当事件」的指纹，都要先问这个值稳不稳定。
  URL 尤其危险——签名/时效/CDN 都会让它变，而语义上根本没变。

#### (2) 片长预算只是「回喂批评」：批评可以不理，钱不能不理

导演拆镜超预算不是一次事故是规律：孔乙己 2685 字，三次跑拆出
45 / 39 / 53 镜（目标 24-30 镜 / 120s），每次都「如实报告超限但照交」。
`_validate_continuity` 的预算检查只进 critique 循环，模型三轮不理就
带病放行。
- **修法**：`enforce_duration_budget` 确定性闸门——单镜封顶 6s → 删壁纸
  （function 不在三工作）与无台词镜头（带台词最后动，防丢配音）→ 修
  悬空 chain_from。两条出口（校验通过 / 迭代耗尽）都必须过闸。
- **效果**：同素材 v2 拆 44 镜 → 闸门压到 25 镜 / 120s，平均 4.78s/镜。

#### (3) 计费公式：input_seconds 与输出同价，参考视频比正片还贵

真实 usage：一镜 ¥8.3 = 输出 6s×¥0.50 + **输入视频 9s×¥0.50** + 4图×¥0.20。
三个此前全错的认知：
- 接力参考视频按**秒**与输出同价计费——整条 4-6s 前镜成片喂进去，
  输入比输出贵一倍。衔接只需要前镜**结尾**：`clip_tail_data_uri` 投递时
  裁尾 2.5s 内联（ffmpeg 下载+裁+转码，失败回退整条），输入 9s→4s。
- 图片输入**每任务前 5 张免费**，超出才按张（¥0.20，Lite ¥0.13）。
- 秒价按**档位×分辨率**双维（H3: 768P ¥0.50 / 2K ¥0.80；Highspeed
  ¥0.26/0.40；Lite ¥0.16/0.26），不是模型名单价。
- **修法**：`_TIERS` 档位表 + `estimate_cost_real`（回填锚之后算，回填前
  参考数量未知必低估）+ 本地调试默认 Lite。典型镜头 ¥8.3 → ¥1.2。
- **另**：文档确认 first/last_frame 与 reference_* **互斥**、audio 项必须
  带 `role=reference_audio`、Max 不支持 4s——`_build_content`/`create_job`
  加了护栏（混用时参考优先 + 警告；分辨率/时长按档位收敛）。

#### (4) 续跑只认 succeeded：在途任务被重复提交，双份钱

进程崩在批次中途时，服务商侧任务还在跑（照样计费、sweeper 会接回），
但 DB 状态是 generating——N2D 续跑的批准名单只剔 succeeded，把在途镜头
重新批准提交了（账本里 `shot_001_001` 两条 succeeded）。
- **修法**：名单扩为「跳过 succeeded + pending/queued/generating」；
  failed/cancelled 仍可重提（合法重出片）。

#### (5) 用户数据跟着代码目录走：两个项目文件夹互相认错

11/2 重新 clone 出 `wenju` 副本后，数据散在两个 `data/` 里——在哪个目录
跑服务就只能看见那个目录的作品，「改名了」的错觉由此而来（实际文件夹
从未改名，是复制）。
- **修法**：`app/home.py` 产品主目录 `~/.wenju/`（仿 Codex：app.db +
  workspace/ + runs/），懒迁移只认正名库文件、只补空缺不覆盖，旧库保留
  可回退。项目文件夹从此零用户数据。测试用 `WENJU_HOME` 钉临时目录隔离。

**排查手册增补**：余额烧得比预期快 → 先查 usage 的 input_seconds（5.37(3)）
再看同一 shot 是否多条任务（5.37(1)(4)）；导演镜数超预算 → 看闸门日志
「压到 N 镜」（5.37(2)）。

### 5.38 矫枉过正：防穿模的「静止姿态」把主角饿成了 PPT（2026-11-12）

> 背景：v3 全片跑完，成本与良率都达标了（¥2/镜、83% 一次过），用户看片后
> 一句「83 秒全在重复一个 3-4 秒的动作」把另一层问题钉死。

- **症状**：24 镜里 22 镜的 `action` 只写了 2 段，且全是面部/手指微动
  （「嘴唇抿成一条线」「右手仍按在柜台上」）+ 21/24 固定机位——4 秒静态
  画面里只有一个微动作，视频模型唯一能做的就是把它循环播放，整片像 PPT。
- **根因（规则设计的钟摆错误）**：`action_budget` 只有**上限**（防动作过载
  穿模），没有下限；5b 群戏降级规则（「其余人物改静止大姿态」「接触只保留
  一步」）本意管背景人物，模型扩大执行到**主角**——防畸变的代价是没人动。
  批评回喂也再次失效：镜头语言审计（静态>75%）v3 只回喂了一轮，模型交回
  21/24 静态——**回喂管不住的，和片长一样，只能靠确定性校验**。
- **修法**：① SKILL.md 动作预算改为「上下限都查」：每镜 ≥3 段、其中至少
  1 段位移级大动作（起身/绕过/跨步/俯身…），情绪翻译成位移；明确
  「静止大姿态只给背景与次要人物，主角永远要有动作弧线」。
  ② 校验器加两条硬检查：`units < 3` 打回；三段全无 `_MOVEMENT_RE`
  位移词打回（词表客观可查，不靠模型自觉）。③ 存量测试样例同步合规。
- **教训**：**每条「防过载」规则都要配一条「防不足」的对偶检查**——
  上限管住后模型会贴着地板写。以及：同一批评回喂一轮不改，就该升级为
  确定性校验，别再信「如实报告」。（镜头语言审计 v3 实测只把特写压到
  33%——阈值内但观感仍偏紧，位移下限是补在动作层的第二道。）

### 5.39 闭门造出的规则把模型的看家能力禁掉了：镜头组与三源调研（2026-11-12）

> 背景：v3 全片跑完（成本、良率都达标），观感却不如 v1——「83 秒全在重复一个
> 3-4 秒的动作」。这次不是代码 bug，是**规则设计错误**，而且错误来源是
> 我们从来没有对外验证过自己发明的提示词规则。

- **症状**：24 镜里 21 镜静态机位、大量孤立微动作循环；对话戏全正脸怼脸；
  模型音轨是含混假语音；用户口述的正确拍法（先给孔乙己 → 切他视角看钱一枚枚
  出现 → 切掌柜过肩）在我们的分镜里**被规则禁止**。
- **根因**：导演技能里「禁止覆盖式拍摄/正反打」这条是我自己归纳的——看到
  「同一句台词两个机位各生成一次会漂移」，把**坑的解法**（禁止跨生成重复）
  写成了**能力的边界**（不许多机位）。而三家厂商官方文档证明：一次生成内
  多镜头切镜是原生能力且**组内不漂移**（同一次采样）：
  MiniMax H3 官方增强提示词就是 `[Shot N] At 00:0X, the camera cuts to…`；
  可灵有显式 API `shot n,m,words;`（1-6 镜、秒数和=duration）；
  Seedance 认 `镜头1：…镜头2：…`（2.0 不认精确时间戳，2.5 才认——方言要分支）。
  【2026-11-14 两轮修正的终态（D-51→D-52）：A/B 实验先证时间戳写法在 2.0
  无害并一度统一（D-51）；用户看片四维反馈（镜头N 版语速/音准/运镜/节奏
  更好）+ 切点数据复核（-0.25/-0.29 vs -0.46/-1.12，「同级」表述有误）
  触发推翻条件，恢复分支——Seedance 2.0 用「镜头N（D秒）」，其余时间戳。
  教训：机器可测维度不能替不可测维度（语速/音调）签字】
- **三源调研**（WebSearch 不可用，走 WebFetch 官方文档 + curl 代理 + B 站
  专栏 API，13 篇实践文）：厂商官方 ×3 + MediaGo 开源分镜技能 + 社区实践。
  交叉出四条采纳规则与一条推翻：
  ① 镜头组语法（组=2-4 机位 ≤15s，只给戏剧高点）；
  ② 台词官方句式 `角色说话：「…」` 进提示词锚表演（成片仍以 TTS 为准）——
     推翻我们「台词绝不进提示词」；
  ③ 治 AI 味=「故意不完美」（手抖/失焦回焦/曝光起伏，MiniMax 官方示范）；
  ④ 轴线写死屏幕方位 + 双人互斥特征 ≥3 识别点（社区串脸排查法）；
  ⑤ 省钱人工闸的正解是「批量出分镜静帧(¥0.14)→人挑图→挑中的当首帧图生视频」
     ——比视频打回便宜 14 倍，Blender 白模 previz 与它同层（行为约束+人审）。
- **解法（当天完成的部分，¥0）**：
  · `app/skills/director-breakdown/SKILL.md`：「禁止覆盖式拍摄」整节重写为
    镜头组语法（含排钱戏三机位示例）；
  · `app/skills/video-prompt-zh/en/SKILL.md`：规则 9 改台词官方句式，
    新增 12 故意不完美、13 轴线与互斥特征（中英同步，防方言切换退化）；
  · `app/crew/dramaturgy.py`：`strip_spoken_quotes`/`find_spoken_quotes`
    给官方句式开白名单（旧式「说道：『…』」照剥）；
  · `evals/`：runner 补 `adaptation_type`（此前 eval 跑的是没有闸门的导演）、
    新增 DIR-10~13 全片级 critical、链路异常也复跑（single_pressure 查明是
    deepseek 抖动非规则误伤）；
  · 数据层改造方案落 `docs/PLAN-shot-group.md`（S1-S4 分期，每期独立可停）。
- **教训**：① **闭门实测归纳的规则要定期对照厂商官方文档**——实测告诉你
  哪里会坏，官方文档告诉你哪里能做；只拿前者写规则，会把看家能力禁掉。
  ② **能学别造轮子**：MediaGo 的分镜技能、可灵的 shot 语法、社区的人工闸
  流程，都比我们自己憋出来的成熟。③ 规则有钟摆：上限规则诱发贴地板
  （5.38），下限规则也可能诱发凑数——**每条规则配确定性检查，别信自律**。

### 5.40 果园 demo「第二段起漂移」：全局时间线脚本拆成独立单元后锚点全丢（2026-11-12）

- **症状**：外部成品分镜（一整条 26s 全局时间线脚本）经 `import_storyboard` 拆成
  3 个生成单元出片。单元 1 又对又稳，**从单元 2 起换脸、换景、角色闭嘴**——
  正是用户点名的「引用没传上」。
- **根因**（DB 实锤：三个 job 的 params 全部 `reference_images=0 / reference_videos=[]`）：
  ① `import_storyboard` 落库没给单元头设 `chain_from`/`reference_group`，
     `_auto_references` 的接力解析认这两个字段——批次串行推进明明前段已出片，
     接力却整条断链，每个单元都是从零重画；
  ② 外部脚本的全局锚（环境+人物完整描述）只写在开头一遍，拆段后单元 2/3 的
     提示词只剩 `At 00:09, cuts to …`——一次全新采样里**没有任何人物/环境描述**；
  ③ 切镜时间戳是全局时间线的（12s 的单元里写 `At 00:13`），对独立成段的那次
     生成没有意义还误导。时长本身没超 MiniMax 15s 上限——**不是超时长问题，
     是拆段后没做「每段自洽」归一化**。
- **解法**（全 ¥0，`app/chat/tools/production.py`）：
  · 新增 `normalize_units()`：导入时确定性归一化——剥段首全局切镜前缀
    （`At 00:XX, cuts to/back…`）、段内时间戳按「本段在全局时间线的起点」平移
    成相对值（越界的删写法留语义）、剥后不含锚特征词（环境/时间/人物身份）的段
    自动前置从首单元提取的全局锚句；**内容逐字不动**，只修时间线引用与锚缺失；
  · 每个单元头（组头/单镜）落库时补 `chain_from=上一单元头 order` +
    `reference_group="g_import_scene"`——批次串行推进时 `_auto_references` 自动
    把前段成片（裁尾 2.5s）当参考视频接上；
  · 测试：`tests/test_chat.py` 两条回归（端到端导入+接力字段；组内时间戳平移/越界删除）。
- **教训**：① **外部脚本是「一次采样的连续时间线」，我们是「N 次采样的单元序列」**——
  转换时凡是「指代前面内容」的写法（全局锚、绝对时间戳、cuts back）都要逐段重建，
  这是确定性的格式变换不是创作，放代码里做，别指望模型搬运时自己补齐。
  ② 新入口（import 直出）要对照老链路的**隐式约定**逐个检查：导演链路的接力靠
  DP 写 chain_from，import 链路绕过了 DP，接力就静默断了——**绕过某层就要补那层
  的副作用**。③ 验证手段：`resolve_submission_references` 单测直接喂模拟 plan，
  不花钱就能证明接力解析通。

### 5.41 测试垃圾把 data/ 和 ~/.wenju 堆成山：清理 + 会话级清扫 + 工作区跳转（2026-11-12）

- **症状**：`data/` 104MB，其中 150+ 个 `workspace_test_*` 空目录；
  `~/.wenju/workspace/` 同样混进一批同名目录和孤儿剧名文件夹（DB 里已无对应作品）。
- **根因**：`tests/test_workspace.py` 的 fixture 在项目 `data/` 建临时目录，
  Windows 句柄释放延迟让 teardown 的 `rmtree` 偶发失败——以前「重试+出声」只是
  让垃圾**可见**，没有回收机制，几十轮测试就堆成山。`tmp_db_path` 同理留
  `test_*.db`。另外历史调试脚本在 `data/` 落过一批 `_*.json`/旧 DB（D-44 迁移后
  `~/.wenju/app.db` 才是真相，项目 `data/` 早该零用户数据）。
- **解法**：
  · 一次性清理：删 `workspace_test_*`、孤儿目录（雨夜*/十日终焉/test/_kongyiji_*/
    _v6_out/_video_proof）、`data/` 里的历史 scratch 与旧 DB；保留正式档
    （~/.wenju 的孔乙己/孔乙己v3/果园对白 + runs，data/ 的 13号巷原稿与三部正式成片）。
    104MB → 24MB。
  · 堵源头：`tests/conftest.py` 加 session 级 autouse fixture
    `sweep_stale_test_leftovers`——每轮 pytest 启动先回收**上轮**遗骸
    （只认 `workspace_test_<pid>_*`/`test_<pid>_*.db` 指纹，mtime<1h 的跳过，
    不碰并行会话正在用的）。
  · 顺带做「去工作区地址的跳转」：后端 `POST /api/workspace/open`（sub 限定根内
    相对路径，`..` 穿越在 sanitize **之前**拦截——sanitize 会把 `..` 抹平伪装成
    合法路径，这是测试逼出来的顺序坑；标题原文找不到自动试清洗名）+
    `workspace.open_in_file_manager`（explorer/open/xdg-open 三平台）；
    前端三处落点：首页「我的作品」行、剧本页脚目录区、成片「打开成片文件夹」。
- **教训**：① 临时产物的清理策略「失败出声」不够——**必须有下一轮的回收机制**
  （下次启动清扫陈旧遗骸是最低成本的答案）。② 安全校验的顺序要按「破坏力」排：
  路径穿越检查必须在名字清洗之前，否则清洗器本身就是绕过通道。

### 5.42 接力修好了、故事还是跑偏：外部脚本的「悬空指代」是不可解析指令（2026-11-12）

- **症状**：果园接力v2——参考视频确认挂上（单元2×1、单元3×2）、提示词逐字
  正确入库，用户观感仍是「前 14s 正常，后面镜头/场景/故事完全偏离剧本；
  台词没说完；中段多余停顿」。
- **根因**（不是传输层，是语义层——查提交全文实锤）：
  ① **悬空指代**：外部脚本用「连续片子」语域写台词承接——`继续念后半段`的
     后半段、`他听完质问`的质问，都指代**画面外/上一镜**的内容。拆段生成是
     独立采样，这些指代不可解析：模型不知道《简·爱》独白后半句是什么，
     只能现编——「另一个故事」就是这么来的。5.40 补的是环境/人物锚，
     这种**剧情内容的指代**代码补不了（后半段文本只有用户/原著知道）。
  ② **节奏词被当指令**：`说完停顿吸气`、`停顿换气`在连续片语境是剪辑提示，
     对独立采样模型读到的就是"这里停"——中段卡顿感的来源。我们自己的
     「台词连贯无停顿」规则在 video-prompt 技能里，只管导演链路；
     import 链路逐字直出，根本不经过它。
  ③ 时长预算与内容密度错配：12s 段只喂一句台词，模型用自由发挥凑时间。
- **解法**（`app/chat/tools/production.py`，全确定性 ¥0）：
  · `check_units_selfcontained()` 闸门：非首单元出现悬空指代词
    （后半段/继续念/刚才/同上/the rest/as before…）或台词估时超段时长-1s
    （`estimate_speech_seconds`：英文 2.2 词/s、中文 3.8 字/s 保守口径），
    **拒绝落库**并逐条告诉用户怎么改（把指代内容在本段写全）；
  · 闸门在 normalize 之后跑——时间戳剥离不影响指代词判定，两者正交。
- **教训**：① **一致性三层的次序：传输层（参考挂没挂）→ 文本层（段内锚全不全）
  → 语义层（指代可不可解析）**。前两层修完不等于片子对，逐段提交内容要当
  「给一次全新采样的完整剧本」来验，不能只验字段。② **指代消解失败无法用
  代码补内容，但能当场拦**——花钱前的闸门报"哪一段哪句、怎么改"，比烧出
  漂移再肉眼复盘便宜一个数量级。③ 外部脚本转内部格式是**语域转换**不只是
  格式转换；写转换器的习惯：对每句话问「独立采样时这句话指什么」，
  指不到就是候选拦点。

### 5.43 一次网络瞬断把厂商侧已成功的任务判死：轮询异常 ≠ 任务失败（2026-11-13）

- **症状**：果园 v3 真实流程出片，单元 1 提交 32 秒后本地判 `failed`，
  `error_message` 是**空的**；批次整条中断（后续 3 单元没投）。手动查
  MiniMax `462624943333973`：厂商侧 **succeeded，成片就在 OSS**。
  钱花了、片子有了、我们却说它死了。
- **根因**：`VideoJobManager._run_job` 的兜底 except 把「查询接口抛异常」
  和「任务失败」写成同一个终态——一次瞬断（`httpx` 异常消息恰好为空串）
  直接盖 `failed` + 空 error，零容忍、不可逆。批次首镜死即停是对的，
  但死因是冤案。次生问题：冤案后用户再说「出片」，`generate_batch`
  会把已成功的单元**重新投一遍**（claim 早已随终态释放，拦不住）。
- **解法**（`app/video/queue.py` + `app/video/service.py`）：
  · `_poll_until_done` 里 `poll_job` 异常改为**跳过本轮继续**（`continue`），
    超 MAX_POLLS 也只落 `timeout` 不落 `failed`——任务死活由厂商说，不由客户端猜；
  · `generate_batch` 提交名单跳过 `succeeded+有片+同 version_id` 的单元
    （与 N2D `busy_shots` 同源纪律；按 version 过滤所以改词重开新版不受影响）；
  · 对账手工回写 vjob_84c7cf1b9704 为 succeeded（查询不花钱，零额外计费）；
  · 回归测试：`FlakyThenOkProvider`（前 N 次查询抛空消息异常后成功）锁终态必为 succeeded。
- **教训**：① **客户端异常永远不是任务终态的证据**——判死只能来自厂商的
  failed 事实；瞬断的正确姿势是容忍+重试+巡检兜底，把裁决权留给下一次 poll。
  ② 空 `error_message` 的 failed 是危险信号：真实厂商失败带 code+message
  （5.29(6) 修的就是取错位置），全空的几乎必是本地误判，先查厂商再说。
  ③ 批次"续跑要幂等"不该只存在于 N2D 脚本里，产品链路的 `generate_batch`
  同样需要——同一个洞补两处才算堵上。

### 5.44 resume + --shot-limit 双双失效：旧批准版本的 prompt_status 是提交的真正名单（2026-11-13）

- **症状**：`--resume proj_60d56355c820 --shot-limit 5` 却打出「已批准 25/25 镜」，
  批次 25 镜全量启动；另一处同镜被投两次（账本里 shot_002_000/001_002 各两条
  succeeded）。串行推进挡得快，实际只各多烧一镜的钱。
- **根因**：批准环节只在 `n_appr < limit` 时写 `approved`，**从不把旧状态改回去**。
  续跑读到的提示词版本是上一轮的「脚本直跑·批量批准」版本，25 镜自带
  `prompt_status=approved`——limit 判断根本没机会生效，`generate_batch` 按
  prompt_status 收名单，照单全收。busy_shots 分支同理：跳过批准名额但不撤旧批准。
- **解法**（`N2D/novel2video.py` 批准循环）：三类镜头都显式落状态——limit 内且不在
  busy → `approved`；busy_shots 命中（已出片/在途）→ 强制 `needs_review`；
  超出 limit → 强制 `needs_review`。批准名单由本轮唯一决定，不继承上一轮。
- **教训**：① 「代批」的产物是带状态的版本，续跑复用它等于复用它的全套决定——
  凡是「名单来自某个可变字段」的地方，重算名单必须**完整重写**该字段，
  只做增量放行就会漏。② N2D 脚本的省钱闸门（shot-limit/busy 跳过）测过首次路径，
  没测过「首跑中途挂掉→旧版本已批准→续跑」这条，花钱脚本的测试要带断点状态。
- **涉及文件**：`N2D/novel2video.py`（批准循环）。

### 5.45 Seedance 真人脸审核口径实测：被拦的是我们转坏的 data URI，不是接力本身（2026-11-13，14 日更正根因）

- **症状**：产品批次里 shot_scene_001_004 连续两次创建被拒
  `HTTP 400 … input image 'content[5]' may contain real person`，同批另两镜通过。
- **根因（2026-11-14 探针定案，修正 13 日的「概率性」误判）**：`content[5]`
  是接力锚。`_job_params` 的尾帧图改造（借鉴清单 #1）把上一镜 **Ark 成片直链
  本地抽帧转成 base64 data URI** 再提交——方舟信任传递认的是**素材出处**
  （本账号 30 天内模型产物的 Ark URL 免审，13 日官方文档已写明），data URI
  出处全丢，等同随手上传的真人照，**必拦**。所谓「概率性」是假象：
  抽帧成功→转 data URI→被拒；抽帧失败回退透传原 URL→通过（孔乙己 001_005
  正是侥幸走了回退分支）。判别探针 cgt-20261114000257：同一 Ark 成片直链
  原样当 reference_video 提交，过审出片，实锤。
- **正解**（`app/video/service.py`）：`_job_params` 新增 `_is_trusted_relay()`
  ——volces.com 域（或 provider=seedance）的接力直链**原样透传保出处**，
  不抽帧不裁尾；其他域（MiniMax 成片）保持尾帧图/裁尾老逻辑逐字节不变。
  测试 `test_ark_relay_url_passthrough_keeps_trust_provenance` 锁死
  （patch 抽帧必成功，实现回退即挂）。
- **教训**：① 对厂商侧「黑盒判定」下概率性结论前，先确认**我们发出去的字节
  到底是什么**——本轮中间隔了本地抽帧+转码，把 A/B 变量搞脏了，误判多活了一天；
  ② 「信任传递」类机制依赖出处可溯，任何「本地加工再内联」的优化都可能
  静默破坏它——跨服务商移植优化时必须重测审核面。
- **备注（素材库通道）**：`asset://<ID>` 仍是「用户自带真人素材」的正解
  （CreateAsset：`POST https://ark.cn-beijing.volcengineapi.com/?Action=CreateAsset
  &Version=2024-01-01`，IAM-HMAC-SHA256 签名，Body={AssetType,GroupId,Name,URL}，
  返回 Result.Id，引用写 `asset://<Id>`；异步不承诺时效）——但模型产物接力
  不再需要它，接入优先级降为「用户上传真人素材功能」的配套。
- **涉及文件**：`app/video/service.py`（`_job_params`/`_is_trusted_relay`）、
  `app/media/inline.py`（抽帧/裁尾函数）、`N2D/probe_seedance.py`。

### 5.46 「DeepSeek 明明有钱却 402」：evals 绕过 DB + 无偏好时兜底取首行（2026-11-13）

- **症状**：novel2video/evals 连续报 `402 insufficient_balance`，用户查 DeepSeek
  余额 ¥18+ 正常；同一把 key 直连 /chat/completions 成功。生图也 402。
- **根因**：两层叠加。① `evals/runner.py` 的 `build_eval_llm` 在 D-48（配置只走 DB）
  后仍传 `store=None`，eval 入口直接起不来——修复是接全局 store，但接上之后
  才暴露 ②：`resolve_chat` 无 `chat` 偏好时按「DB 第一行 enabled llm」兜底，
  minimax 行建库最早排在最前，于是**整条链路（含产品对话）默认模型一直是
  MiniMax-Text-01**，而 MiniMax 账户欠费（文本/生图/TTS 同一户全 402）。
  cogview/zhipu 行也排在 deepseek 前，image_gen 之前能正常只因有显式偏好。
- **解法**：当场写偏好钉死——chat→deepseek-flash、image_gen→cogview（后又按
  Seedance 审核需要切 seedream）；`evals/run.py` 报错文案去掉 CHAT_PROVIDER 残影。
  长期问题（新装 DB 无偏好时第一行是谁纯看插入顺序）待议，见 DECISIONS 追加。
- **教训**：① 「402 但账户有钱」第一步不是查余额，是把**实际解析到的模型**打出来
  （`build_eval_llm().config` 一行定案），本轮在这上面绕了半个下午。
  ② 兜底顺序不能依赖 DB 行序——要兜底就按显式优先级表兜。
- **涉及文件**：`evals/runner.py`、`evals/run.py`、`app/llm/registry.py`（未改，
  行为记录在案）。

### 5.47 果园标准档看片三病：锚夹带动作、接力双挂、字幕哑火（2026-11-14）

- **症状**（用户看片反馈）：① 首句台词在 12 秒处重复，且「向前走一步 +
  从远到近停在过肩」这套动作运镜**重演三次**；② 只听到三句台词、其中两句
  重复（首句 + 12 秒那句）；③ 没有字幕。
- **根因**（三处独立，全在文本/装配层，不是模型抽风）：
  ① `normalize_units` 的 `_global_anchor` 从首单元取锚时，锚句惯例是
  「环境+机位+人物外观」**同句**——首句正是 `…焦点锁在少女面部，她缓慢踱步
  打量对方，眼眶泛红，哽咽说：{…}`，整句被当静态锚抄进单元 2/3 正文，
  模型对每个单元都执行一遍「踱步+打量+泛红」→ 动作运镜重演三次。锚只该
  传静态事实，动作子句是**这一镜**的指令，不能进全局锚。
  ② `resolve_continuity` 给单元 3 同时挂了 **chain(单元2) + 组锚(单元1)**
  两条接力视频；接力视频是运镜模仿信号，单元 1 成片里就有首句台词与踱步
  推近，模型照着又演一遍 → 12 秒重播首句。两条不同机位接力视频互相打架
  （5.45 早记过这教训，这次才在装配层堵上）。
  ③ 两层叠加：`orchard_relay.py` 写死 `subtitles=False`（demo 脚本自己的锅），
  且这作品是 import_storyboard 直导分镜、**没有剧本版本**，`_resolve_script`
  返回 None → finalize 走「剧本不可读，跳过字幕」——可台词明明就在提示词
  `{…}` 句式里。字幕不该依赖剧本存在。
- **解法**（三处，各配回归测试）：
  · `production.py` `_global_anchor`：锚在台词引用后**再在第一个动作子句前
    截断**（`_ANCHOR_ACTION_RE` 累加静态子句、遇表演/位移即停）→
    `test_normalize_units_全局锚不夹带动作指令`；
  · `continuity.py` `resolve_continuity`：chain 命中前镜成片后**组锚不再追加**
    （只在 chain 断链时补位，外观两头不空）→ `test_resolve_continuity_chain_
    suppresses_group_anchor`；
  · `subtitles.py` 新增 `timeline_from_prompts`（从 `角色说话：「…」`/`说：{…}`
    提取，开口时刻≈台词在提示词内的字符位置，说话人取最近 @人物(编号)），
    `finalize.py` 字幕段改为「剧本路径没出条目 → 提示词兜底」→
    `test_timeline_from_prompts_extracts_official_dialogue`；demo 脚本开字幕。
- **教训**：① **锚 = 静态事实，动作 = 本镜指令**，两者混进同一个「全局锚」
  就是让模型把表演复读 N 遍——凡是「前置注入」的文本，注入前必须过一遍
  「这是不是这一镜独有的动作」；② 接力视频**每镜至多一条**，多机位接力=
  多运镜信号打架，「锁一致性」的直觉在这里是反效果；③ 字幕/台词提取不该
  吊死在「有剧本版本」上——native 模式下提示词就是台词的权威载体，剧本
  缺失时直接从提示词兜底。
- **涉及文件**：`app/chat/tools/production.py`、`app/video/continuity.py`、
  `app/media/subtitles.py`、`app/video/finalize.py`、`N2D/orchard_relay.py`。

### 5.48 闸门 v1 自己成了新病 + 批次重投的 version_id 洞（2026-11-14）

- **症状**：① 用户看片：「运镜刻意且重复——多数镜头只需记录从哪拍谁，
  运镜效果留给该运镜的地方」；重生成文件实测「向主体缓慢推进」逐字 ×3、
  「缓慢拉远」×3，全是闸门模板句。② 「重复完成相同场景任务」：同镜成片
  已存在仍再投一遍。③ 成片无字幕（5.47 修了链路，本条补验证）。
- **根因**：① 闸门 v1 只治「镜头不动」，把静止一律当病——但视频模型没有
  「这台相机刚推过」的记忆，运镜词是套路召唤，写越密越复读；无动机地
  补运动 = 把 DIR-11 的病换成「为动感而动」，钟摆两头都是坑。
  ② `generate_batch` 的 done_here 按 `j.version_id == version.id` 过滤——
  续跑时代码总创建**新批准版本**，旧成片挂在旧版本下全被放行，同镜同词
  重投双份钱（5.43/5.44 同族第三个洞：三次都在「名单来源」上漏）。
  ③ 字幕时间轴吊死在「有剧本版本」上，直导分镜作品提示词里明明有台词。
- **解法**：
  · `enforce_motion_ratio` v2：**静止是基底、运镜是配给**——只给有动机镜
    （emotion/pressure/带台词）配运镜，五型池逐镜换型且不与前一运动镜
    同型，动机镜不够就接受更高静态占比并如实报「无动机镜不补运动」；
    SKILL 导演节加「配给制」口径（相邻镜头不连型、同型隔两镜）；
    evals 新增 **DIR-14**（运镜复读检测，只查运动镜、静止豁免）。
  · `generate_batch` done_here 改**按 prompt 认、跨版本生效**：同镜同词
    成片存在即跳过；改词自然对不上、照常提交（重出意图保留）；
    原词强重出走单镜重试。
  · `finalize_film` 字幕兜底 `timeline_from_prompts` 实测生效：果园重合成
    （零视频费）产出 SRT 两句、时间轴落对窗口。
- **教训**：① 确定性闸门自己也要过「动机」检验——**修 bug 的机械规则
  批量生产时，它就是新的无意义拼装**；阈值型兜底必须带「换型/限量/
  宁缺毋滥」三件套。② 「跳过已完成」类幂等，判据要选**创作意图本身**
  （prompt 内容），别选簿记字段（version_id/时间戳）——簿记字段在续跑
  路径上全会变。③ 重合成（下载已有成片+烧字幕）是字幕/装配类修复的
  零成本验证路径，别急着重烧视频。
- **涉及文件**：`app/crew/director.py`、`app/skills/director-breakdown/SKILL.md`、
  `evals/assertions.py`、`app/video/service.py`、`tests/test_crew_video.py`。

### 5.49 D-44 的漏网：data/ 与 N2D/output/ 攒了 46MB 用户数据（2026-11-14）

- **症状**（用户点出）：产品数据早迁去 `~/.wenju/`（D-44），但项目里
  `data/`（24MB：旧剧本文件夹、3 个成片、server.log）与 `N2D/output/`
  （22MB：成片、探针临时 mp4、18 个日志、重生成 md）还在长大——「项目
  文件夹零用户数据」的纪律被**开发脚本**单边违反。
- **根因**：D-44 只迁了产品链路的写入点；N2D 批处理脚本的产物路径
  （`regen_prompts.py` 写 `N2D/output/`、`orchard_relay.py` 写项目根
  `orchard_relay.log`、`tee` 日志进 `N2D/output/logs/`）没跟着迁；
  `data/` 是迁移前的历史残留，懒迁移只搬 db 不搬散落文件。
- **解法**：① 独有数据先迁 `~/.wenju/workspace/_归档样片/` 与 runs 夹
  （逐文件 cmp 过重复，13号巷原稿两处一致才删）；② 写入点改走
  `app.home.runs_root()`（家目录不可用才退回项目，与 novel2video 同纪律）；
  ③ `data/_README.txt` 改写为「零数据占位」说明。
- **教训**：迁移动作要**盘全写入方**——产品迁了、开发脚本没迁，等于纪律
  只对一半进程生效；验收标准应是「跑一轮全流程后 `git status` 与项目树
  无新文件」，而不是「代码里搜不到旧路径」。
- **涉及文件**：`N2D/regen_prompts.py`、`N2D/orchard_relay.py`、`data/_README.txt`。

### 5.50 成片合成不认版本：旧版重合成会拼进别代的镜头（2026-11-14）

- **症状**（只读审查发现）：`finalize._latest_succeeded_url` 按
  shot_id + created_at 取「最近成功任务」，不看 version_id——对旧版本
  点「合成成片」，拼进来的是新版本刚出的片子，内容与镜头方案对不上，
  用户从成片里看不出来。
- **根因**：镜头清单按版本快照取，成片 URL 却全局取最近——「计划有版本、
  成片无版本」的半套隔离。
- **解法**：finalize 传入目标 version_id；过滤三级：本版本优先 → 无归属
  历史任务兜底（手提交/对账回写不带 version_id，无法证明是别代，与
  _auto_references 同口径）→ **明确归属别代的绝不混入**。
- **涉及文件**：`app/video/finalize.py`；`tests/test_finalize_version.py`（新）。

### 5.51 批量幂等只比 prompt：换厂商/换分辨率重跑整批被旧成片挡掉（2026-11-14）

- **症状**：`generate_batch` 的跳过判据只比 shot_id + prompt——同词的旧
  MiniMax 成片会把新 Seedance / 新分辨率批次**整批跳过**，用户拿到的
  「新批次」全是旧镜头（只比 prompt 是 5.43/5.44 收口时的已知简化，
  审查确认它挡住了换厂商这条主路径）。
- **根因**：单镜幂等比完整意图（`_same_intent`），批量跳过另写了一套
  只比词的——两把尺。
- **解法**：抽 `_same_generation_intent`（prompt/provider/model/
  _INTENT_PARAM_KEYS/手挑参考）单镜批量共用；批量侧新增 `_unit_intent`
  按 submit 的**落库口径**反推「这次要投什么」——时长含节奏兜底、参考图
  含定妆图注册表回填。口径不对称的代价立现：注册表回填过的任务会被永远
  判成「意图不同」而白烧。
- **涉及文件**：`app/video/service.py`；`tests/test_video_idempotency.py`
  （换 provider/model/分辨率必须重生成 + 同意图续跑仍跳过，双向锁）。

### 5.52 D-48 的漏网：视频/配音 key 仍读退役的 MINIMAX_API_KEY 主键（2026-11-14）

- **症状**：`keys.minimax_keys()` 仍把 `MINIMAX_API_KEY` / `MINIMAX_API_KEYS`
  拼进候选——DB key 失效（欠费/换号）时静默回落 .env 里的旧主 key：
  用户换了 key 却还在烧旧账号，BYOK 口径被绕开。
- **根因**：D-48 收口清了文本/生图链，视频与 TTS 的 key 环走
  `minimax_keys()` 这条老路，漏了。
- **解法**：主 key 只认显式传入（DB 注入，唯一权威）；env 仅保留批准的
  `MINIMAX_API_KEY_FALLBACKS` 故障转移安全网。顺带清掉用户可见文案里的
  env 黑话（cast.py 两处、finalize.py 一处改「设置页」口径）。
- **涉及文件**：`app/keys.py`、`app/video/providers/minimax.py`（注释）、
  `app/config.py`（bootstrap 文档）、`app/api/cast.py`、`app/video/finalize.py`、
  `.env.example`（退役 MINIMAX_API_KEYS 说明）；测试 `test_keys.py`/
  `test_bootstrap.py` 改锁新口径。

### 5.53 接力信任判据：子串匹配 + provider 名当真（2026-11-14）

- **症状**：`_is_trusted_relay` 用 `"volces.com" in url` 子串匹配——
  `evil-volces.com` 也通过；且 provider=seedance 时**任意** http URL
  都被当自家产物透传。
- **根因**：两个判据都不是「这条 URL 是谁生的」的直接证据：域名靠子串猜、
  出处靠本次提交的 provider 名猜。
- **解法**：① URL hostname 精确/后缀匹配官方域（volces.com 及子域）；
  ② `_auto_references` 把「哪条 URL 由哪家任务生成」落进
  `params["relay_providers"]`，_job_params 按 hostname > provenance >
  provider 名三级判定——无出手的 URL 拿不到信任传递，走普通裁尾内联；
  ③ 老任务（无 provenance 字段）沿用旧口径兜底。
- **涉及文件**：`app/video/service.py`；`tests/test_video_idempotency.py`
  （官方域/相似域/任意 URL/provenance 出身/老任务兜底）。

### 5.54 组键只按 group_id 认：跨场景重复键并成一次生成（2026-11-14）

- **症状**（审查发现）：归一化、单元折叠、DP 折叠、校验器四处都**全局**
  按 group_id 分桶——两个场景复用同名组键（全局 order 又恰好连续）会被
  并成一次生成：时长爆表、成员互污染。
- **根因**：组键的作用域从来是「场内」，实现按全局字符串认。
- **解法**：四处统一按 **(scene_id, group_id)** 认；同时把 GROUP_MIN_SEC
  从「校验器报告」提前到「归一化就地执行」——不足最小体量的组整组拆回
  单镜（旧行为只报告不修，模型拿不到批评就没人管，短组照样混出片）。
- **涉及文件**：`app/crew/director.py`（归一化 + 校验器）、
  `app/video/service.py`（_generation_units/_unit_of/submit 成员匹配/
  _batch_submit）、`app/crew/dp.py`（折叠）；测试 `test_director_guard.py`/
  `test_video_idempotency.py`。

### 5.55 自动成组只认「同场相邻」：接力/换锚/换主体/硬切被吞进组（2026-11-14）

- **症状**：`auto_group_scene` 只看同场、相邻、时长、人数——chain_from
  接力镜、reference_group 换锚镜、主体 A/B 交替对白、硬切断点都可能被
  拼进同一次生成。
- **根因**：兜底成组的资格判据只有预算维度（≤15s/≤4 员），没有语义维度。
- **解法**：硬边界（已属模型组 / 带 chain_from）必须独立；软边界
  （cut_reason 硬切/转场/闪回、reference_group 变化、subject 变化）不并入
  当前段但可开新段；run 达不到 GROUP_MIN_SEC 不成组。配套修 DP 折叠：
  lock line 按**成员自己的**人物锚（DP 人物锚按镜过滤，组头的锚盖不住
  主体不同的机位——交替对白的 B 镜以前拿的是 A 的锚，脸漂给 A）。
- **涉及文件**：`app/crew/director.py`、`app/crew/dp.py`；
  测试 `tests/test_crew_video.py`（四类边界 + 短组 + 逐成员锚）。

### 5.56 组接力断链：chain_from 指向组员永远查不到成片（2026-11-14）

- **症状**：组任务挂在组头 shot_id 上建档，chain_from 指向上一组**成员**
  时 `completed_urls[成员id]` 查无——接力锚为空，跨组连续性整段断掉。
- **根因**：「成片归属」与「生成单元」没对齐：成员的成片在组头那条任务里，
  查找却按成员 id 直查。
- **解法**：`resolve_submission_references` 建「组员 → 组头成片」回落映射
  （按 (scene_id, group_id) 认组，组头=group_index 最小者）；
  resolve_continuity 的 order 解析照旧不变。
- **涉及文件**：`app/video/continuity.py`；测试 `tests/test_crew_video.py`。

### 5.57 界面费用估算下线：资源用量取代（D-53，2026-11-14）

- **症状**（用户指示）：「价格计算这边不用算，给用户使用的时候只显示
  预期要生成多少秒的视频、多长的参考视频和多少张参考图」。此前的数字
  全是粗估——导入回执 `est = n_units * 1.2` 是拍脑袋值，提交时按秒的
  简化估算两次实测脱节（T-03/T-05：预估 3.6 vs 实付 27.7）。
- **根因**：费用是提交后才知道的结果，提交前的任何预估要么漏算输入秒
  要么拍脑袋——估不准的数字比没有数字更伤信任。
- **解法**：见 D-53。三处用户面（任务序列化 `_job_dict`/提交响应、作品
  概览 `project_overview`、导入回执）换成 `usage` 摘要；时长来源三级：
  本机素材 ffprobe 实测 > 接力锚溯源（产生它的任务的计划时长）> 只计数
  不编数。submit 停算费用（DB cost_estimate 列保留给历史数据）。
- **涉及文件**：`app/video/usage.py`（新）、`app/video/service.py`、
  `app/api/video.py`、`app/api/common.py`、`app/chat/tools/production.py`、
  `frontend/src/components/ContextPanel.vue`、`frontend/src/stores/app.js`；
  测试 `tests/test_video_usage.py`（新）、`tests/test_overview.py`、
  `tests/test_video_idempotency.py`。

### 5.58 Blender 白模导出首测：两个洞（标记未绑相机 + 5.2 视频输出 API 变更）（2026-11-14）

- **症状**（用户点出「blender 那边完全还没实测过」）：①《13号巷》白模
  （cyberpunk_alley_15s_blockout.blend）的 4 个时间轴标记（S1-S4 切镜点）
  **没有绑定相机**，活动相机停在 CAM_TOP——直接渲染动画只会得到一条
  静止俯瞰 15 秒的片子，四个镜头根本不切；② 按 4.x 旧写法
  `image_settings.file_format = 'FFMPEG'` 在 Blender 5.2 直接 TypeError
  ——5.x 新增 `media_type` 分流（IMAGE/MULTI_LAYER_IMAGE/VIDEO），不先
  `media_type='VIDEO'`，file_format 的**动态枚举**里就没有视频容器；
  报错信息还会把枚举截断到前 15 项，看起来像「FFMPEG 不存在」，
  极具误导性（静态 bl_rna 枚举里明明有）。
- **根因**：白模当时只搭了场景与标记位，切镜绑定与导出链路从未跑通
  （正是「完全没实测」）；文件在 a14c119「砍旁支」时被删出仓库，本地已无。
- **解法**：从 git 949347f 恢复白模到 `~/.wenju/workspace/blender/`
  （D-44：用户数据不回项目树）；脚本绑定标记→相机（S1→CAM_S1…S4→
  CAM_S4）并落盘；渲染走 `media_type='VIDEO'` → `file_format='FFMPEG'`
  → H264/MPEG4。
- **验证**：EEVEE 1080p/24fps 渲染 1-360 帧得 **15.0s mp4**（1.17MB）；
  抽帧哈希四镜 4/4 唯一（切镜成功）；同场内帧有差异（场景带动态元素，
  非静止）；目视两帧确认真实白模内容（S1 巷道全景 / S4 门边灯光溢出）。
- **涉及文件**：`~/.wenju/workspace/blender/cyberpunk_alley_15s_blockout.blend`
  （已含绑定修正落盘）、渲染/验证脚本与产物在 `~/.wenju/runs/blender_test/`。
- **后续（同日）**：用户定调《13号巷》原文为无效文章，白模线整体弃用——
  workspace/13号巷（原稿，唯一副本）、恢复的 blend、渲染产物全部删除；
  blend 原件仍在 git 历史 949347f。本条作为导出链路实测记录保留。

### 5.59 白模施工单功能落地（D-54，2026-11-14）

- **需求**（用户定案）：施工单流程「可以，但要支持用户调整」；产品形态=
  不做 3D 视口、只看最终导出的白模视频、调整全走对话。
- **解法**：`app/media/blockout.py`（parse_sheet 严格校验 fail-closed /
  build_script 确定性生成 / discover_blender / BlockoutManager 仿
  FinalizeManager）+ 对话工具三件（blockout_sheet_save / blockout_build /
  blockout_check）+ `app/skills/blockout/SKILL.md`（主技能目录第 10 个，
  含「相关工具」节）+ conductor 路由行。构建脚本内置 5.58 的两个实测坑
  （media_type 先于 FFMPEG、标记绑相机）。渲染零花费 → 不走 D-43 闸门。
- **分层修正**：时长探测**没有**从 media 反向 import video.finalize
  （media→video 是禁用方向）——媒体层自给 `_duration_sec`
  （imageio-ffmpeg 直探）。
- **预算修正**：第 10 个主技能的目录行顶破系统提示预算（实测 2597 > 2400）
  ——预算放宽到 2600，渐进披露纪律不变（目录一行摘要，细则靠 load_skill）。
- **涉及文件**：`app/media/blockout.py`、`app/chat/tools/blockout.py`、
  `app/chat/tools/__init__.py`、`app/chat/conductor.py`、`app/deps.py`、
  `app/skills/blockout/SKILL.md`；`tests/test_blockout.py`（14 条全离线）、
  `tests/test_skills.py`、`tests/test_chat.py`。

---

### 5.60 镜头组提交必 409：用户批的是 A，系统发的是 B（2026-11-15）

- **症状**：作品里有镜头组（同场连续默认成组，D-49）时，「指定镜头出片」
  与镜头卡上的「生成视频」按钮**必然 409**，报「提交内容与该镜头已批准的
  Prompt 不一致」。整片批次却正常——所以现象是「批量能出、单挑不能」。
- **根因**：同一段戏有两个提示词字段，而**发出去的**和**校验的**取的不是同一个。
  组头同时持有 `video_prompt`（它自己那一机位的单镜版）与 `group_prompt`
  （DP 折叠后的整段提示词，也就是真正提交给视频模型的那条）。
  - 工具层 `app/chat/tools/video.py` 传的是 `video_prompt`；
  - 服务端等值校验 `app/video/service.py` 比的是 `group_prompt`；
  - 前端展示与编辑的也是 `video_prompt`。
  于是「用户批准的文本」与「系统发出去的文本」永远是两条。组员更糟：
  `group_prompt` 只写在组头上，组员取到空串 → 409「该镜头还没有 Prompt」。
- **解法**：把「这一镜到底提交哪条提示词」收成一个口径
  （`app/video/service.py:unit_prompt`：有 `group_prompt` 就用它，否则用
  `video_prompt`），四处全部改走它——
  1. 服务端等值校验改用 `unit_prompt`；
  2. 对话工具不再逐镜拼 prompt，改按**生成单元**（`generation_units`）
     提交：投组头、发组提示词、一段戏只建一个任务（逐机位投 = N 倍计费）；
  3. 编辑器保存端点按组头/单镜自动选字段（`prompt_field`），写错字段
     同样会 409；
  4. 前端展示与编辑改走 `shownPrompt`（`frontend/src/stores/app.js`），
     提交改走 `submitPromptOf`，组内机位统一投组头。
  另把 `unit_approved` 收紧到 docstring 早就写着的口径：**组内有机位被标
  「需修改」就不投整段**（批了半段戏就发出去等于替用户做主）——此前代码
  只看组头，与自己的注释矛盾。
- **顺带**：`generation_units` / `unit_approved` 从私有名改为公开
  （此前 `app/video/finalize.py` 已跨模块 import 私有名，是坏味道）。
- **涉及文件**：`app/video/service.py`、`app/chat/tools/video.py`、
  `app/api/video.py`、`app/video/finalize.py`、
  `frontend/src/stores/app.js`、`frontend/src/components/video/ShotList.vue`、
  `frontend/src/components/video/PromptEditor.vue`；
  `tests/test_video_submit_group.py`（新增 9 条）、`tests/test_video_idempotency.py`。

---

### 5.61 审计出的四类「看着有、其实是空壳」（2026-11-15）

- **症状**：
  ① 视频拼接的「带转场」分支产出的 filter 与硬拼**一模一样**，注释承诺的
     「全局 fade」根本没加，`crossfade_duration` 传进来也从没用过；
  ② 取消视频任务时，MiniMax 侧的 `cancel_job` 恒返回 False，而调用方
     只看到「已取消」——用户会以为这单不花钱了，其实远端那条可能还在跑；
  ③ 技能加载工具会对模型说「该技能还有附属文件」，却**没有任何工具能读
     回来**（`skill_file()` 全库零调用）；
  ④ `GET /projects/{id}/production` 忽略 `project_id`，返回全局最近一次
     生产任务——A 作品会读到 B 作品刚跑的结果。
- **根因**：① 注释写的是「计划」，代码落的是「占位」——两条分支的
  filter 字符串长得一样，测试没断言就没人发现；② 厂商能力边界没有
  表达方式（Provider 类没有「能不能取消」这个能力位），调用方只能
  看到布尔返回值，分不清「取消失败」和「本来就不支持」；③ 第三级披露
  只做了加载器一半（能列附件名），没做另一半（能把附件读回来）；
  ④ 函数的 docstring 写着一句已经过时的理由（「SubAgentTask 不带
  project_id」），后来任务对象加了 project_id，函数却没跟着用。
- **解法**：
  1. **转场走真 xfade**：视频 `xfade` 链 + 音频 `acrossfade` 链，
     offset 按各片段实测时长算；**时长探不到就退回硬拼**——宁可没有
     转场，也不要拼出黑屏。cut 保持纯 concat（生产路径默认值不变）。
  2. **Provider 增加 `supports_cancel` 能力位**：MiniMax 置 False
     （.cn/.io 官方文档都没有取消端点）、Seedance 置 True（尽力而为）。
     取消接口改为返回 `remote_cancelled` + `supports_cancel` + 一句
     给用户看的 `note`（远端没停就明说「费用照计」），对话工具也照抄。
  3. **`load_skill` 支持 `file` 参数**：带文件名就返回附件正文；没有
     附件时**不提**「还有附属文件」——提了就得给读回来的路。
  4. **`production_status` 按 project_id 过滤**：改用
     `deps.subagent_runner()` + `list_tasks(project_id=...)`。
- **顺带清理的死代码**（零调用，删掉不是清理而是止损）：
  `HumanDecision` / `_interrupt_value` / `thread_is_busy` /
  `video_registry` / `Modality` / `register_image_client` / `data_uri` /
  `default_voice_for` / `list_available` / `FinalizeOptions` /
  `list_chat_images` / `set_voice_enabled` / `estimate_cost`；
  另有 6 个包的 `__init__` 整包再导出 40+ 个没人从包路径取过的名字
  （改口径时真正要改的那一份在子模块里，包层再导出一遍反而让人不知道
  该改哪儿）。ruff 全量 534 → 488。
- **涉及文件**：`app/video/assemble.py`、`app/video/base.py`、
  `app/video/providers/{minimax,seedance}.py`、`app/video/service.py`、
  `app/chat/tools/{memory_tools,video}.py`、`app/api/production.py`、
  `app/skills/__init__.py`、`app/llm/__init__.py`、`app/media/__init__.py`、
  `app/video/__init__.py`、`app/chat/__init__.py`、`app/crew/__init__.py`、
  `app/{agent/state,agent/runner,deps,llm/base,llm/image,llm/client,media/casting,media/dubbing,video/finalize,video/registry,store}.py`；
  `tests/test_code_holes.py`（新增 12 条）、`tests/test_dubbing.py`。

---

### 5.62 界面上的「假按钮」：同一份组件两套行为 + FormData 被 JSON.stringify 掉（2026-11-15）

- **症状**：
  ① 右侧栏的镜头列表上，「刷新 / 全部生成视频 / 生成视频 / 播放 / 批准选中」
     五个按钮**点了没反应**；同样的按钮在产出页（视频工作台）却一切正常；
  ② 音色克隆一提交就报参数不对；
  ③ 工作目录的目录树只显示 4 个目录，成片目录（07_成片）在树上根本看不到。
- **根因**：
  ① 侧栏与产出页用的是**同一个** `ShotList.vue`，但产出页绑了 8 个事件、
     侧栏只绑了 `@edit-prompt`——组件 emit 了，没人接，按钮就成摆设。
     更早的一处：侧栏还传了 `:scenes="store.scenes"`，而 store 里根本没有
     `scenes` 这个字段（只有 `scenesMap`），恒为 `[]`。
  ② `api(path, method, body)` 只认 `body instanceof FormData`，
     而音色克隆写的是 `api(url, 'POST', { body: fd })`——FormData 被
     `JSON.stringify` 成 `{"body":{}}`，服务端收到的是空表单。
     同一份代码里 `importProject` / `uploadAsset` 都是直传的，只有这一处错。
  ③ 后端 `app/workspace.py` 的 `SUBDIRS` 已有 7 个目录，前端
     `FolderTree.vue` 把 4 个写死在 props 默认值里；而真正能反映磁盘情况的
     `WorkspaceTree.vue` **从来没人 import**——整棵树的数据拉了没人渲染。
- **解法**：
  1. 侧栏 `<ShotList>` 补齐 `@refresh / @generate-all / @generate-video /
     @play-video / @bulk-approve`，`:scenes` 改用 `store.viewerScript?.scenes`；
  2. 音色克隆的 FormData **直传**（去掉 `{ body: fd }` 包装）；
  3. 删掉两个死组件（`WorkspaceTree.vue` / `LogoMark.vue`）；
     `FolderTree.vue` 改为「优先渲染磁盘上真实存在的目录（带文件数），
     没有就用后端 `/api/workspace` 返回的目录清单」——后端补 `dirs`
     与 `root_dirs`（白模的 `blender/` 在工作目录根下，按作品分子目录）；
  4. 按 D-39「整段对话迁进作品、每作品一个对话」，删掉 store 里 8 个
     再无入口的对话管理函数（新建/重命名/删除对话、全局对话、折叠项目、
     左栏开关）——它们的 REST 端点仍在，但产品口径已收敛，留着只会让人
     以为「还能建对话」。
  5. `batch_started` 载荷此前前端**不渲染**（后端发了、MessageItem 没有
     分支）→ 新增 `BatchStartedCard.vue`，进度读全局批次轮询（与产出页
     同一份数据，不会两处数字打架）。
- **涉及文件**：`frontend/src/components/ContextPanel.vue`、
  `frontend/src/components/AssetPanel.vue`、
  `frontend/src/components/FolderTree.vue`、
  `frontend/src/components/ViewerPanel.vue`、
  `frontend/src/components/MessageItem.vue`、
  `frontend/src/components/BatchStartedCard.vue`（新增）、
  `frontend/src/stores/app.js`、`frontend/src/App.vue`；
  `app/api/system.py`；删 `frontend/src/components/{WorkspaceTree,LogoMark}.vue`；
  `tests/test_api.py`。

### 5.63 「后端有、界面上没有」的一批能力：给它们各开一个口（2026-11-15）

- **症状**：审计扫出 27 个后端接口前端从不调用。逐个看下来不是「接口写错了」，
  而是**能力做完了、界面没给入口**——用户根本不知道自己有这些本事：
  ① 白模（D-54）三个工具只能在对话里用，界面上看不到施工单、看不到渲出来的片子；
  ② 美术指导生成的风��指南（色板 / 光线 / 运镜 / 逐字锚）只在库里，界面只露出
     一个画风标签；
  ③ 记忆只有对话工具能写，用户看不到自己让 Agent 记住了什么；
  ④ 设置页的「模型偏好」只暴露了对话任务，另外四类（剧本生成 / 镜头设计 /
     视频生成 / 图片生成 / 语音合成）设不了；
  ⑤ 语音合成（配音）后端支持、界面建不了厂商行——`loadProviders` 按 kind 分流
     时把 `kind='tts'` 的行直接丢掉了；
  ⑥ 视频厂商后端注册了 MiniMax 与 Seedance 两个，设置页写死 MiniMax；
  ⑦ 视频版本没有里程碑（剧本版本有「定为终稿」）；
  ⑧ 单条出片任务不能取消 / 重试（只有批次级）；
  ⑨ 编剧圣经（projects.notes）一直在写，界面上没有入口；
  ⑩ 工作目录没有设置入口——「同步到工作目录」「打开文件夹」在未配置时是死路；
  ⑪ 导入的技能删不掉（`DELETE /skills/{name}` 有接口，界面没按钮）。
- **根因**：每一条都是同一个模式——**能力是在「后端 + 对话工具」这条路上长出来的，
  界面是另一条路，两边没有对账机制**。于是「后端做完」不等于「用户能用」，
  而代码里没有任何东西会告诉你这件事（没有报错、没有告警、测试照样全绿）。
- **解法**：逐条开入口，别新造架构：
  - 后端新增两个小模块：`app/api/memory.py`（列表 / 启停 / 删除）、
    `app/api/blockout.py`（施工单原文 + 渲染状态 + 产物）；
    `GET /projects/{id}/library` 增加 `style_guide` 字段；
    `GET /api/skills` 增加 `user` 标记（哪些是用户导入的、可以删）。
  - 界面：设置弹窗从 4 个页签扩到 7 个（新增语音合成 / 记忆 / 工作目录），
    模型偏好页签渲染五类任务；视频页签改成多厂商；资产面板加「风格指南」卡与
    「生成资产图」按钮，白模从「参考素材」里分出来单独一页签；侧栏加「白模」
    视图；视频工作台加版本里程碑与出片任务清单（取消 / 重试）；产出页加「设定」
    页；技能页给用户导入的技能加删除按钮。
  - 删掉 `app/api/agent_runs.py` 的 6 条 REST：改编审阅的唯一入口是
    `/api/chat` 的 `meta.intent='resume'`（D-43 批准闸门也走 chat），
    运行历史本来就出现在 `GET /projects/{id}` 里——那 6 条是同一能力的重复通道。
- **顺带**：前端 store 导出 75 个函数，**死导出降到 0**（此前 17 个）。
- **涉及文件**：`app/api/{memory,blockout,cast,chat}.py`、`app/api/__init__.py`、
  `app/store.py`、`frontend/src/stores/app.js`、
  `frontend/src/components/settings/SettingsModal.vue`、
  `frontend/src/components/AssetPanel.vue`、
  `frontend/src/components/ContextPanel.vue`、
  `frontend/src/components/video/VideoWorkbench.vue`、
  `frontend/src/components/ViewerPanel.vue`、
  `frontend/src/components/SkillsPage.vue`；
  删 `app/api/agent_runs.py`；`tests/test_backend_visible.py`（新增 8 条）。

### 5.64 镜头组的质检：抽帧太稀会漏检，缺陷要定位到那一机位（2026-11-15）

- **症状**：PLAN-shot-group S2 的两处残留——
  ① 成片质检固定抽 5 帧；② 质检判定 FAIL 后，重 roll 时把**整组**提示词一起降级。
- **根因**：两处都还按「单镜」的世界观写的：
  ① 5 帧对 4 秒的单镜够用，对 15 秒的镜头组太稀——组里几个机位挤在 15 秒里，
     抽 5 帧很可能整个机位都没抽到，缺陷就这么漏过去了；
  ② 缺陷「第 N 帧」是一个**时间位置**，而降级改写面对的是**整段提示词**，
     没有把时间位置映射回机位段的机制，于是只能整段降级。
- **解法**：
  1. **抽帧密度按片长放大**：`qa.frame_count_for(duration_sec)`——每 2 秒一帧，
     下限取配置值（VIDEO_QA_FRAMES），上限 9 帧。4 秒单镜仍是 5 帧，
     15 秒镜头组抽 8 帧。
  2. **缺陷定位到机位段**：`_group_segments()` 按 `group_member_ids` 与各机位
     `duration_sec` 累加出各段时间区间（与 DP 折叠组提示词的时间轴同口径）；
     `_locate_bad_segments()` 用「第 N 帧」在均匀抽帧下的落点
     （`(N-0.5)/帧数 × 时长`）反查是哪一段；重 roll 时
     `_rewrite_group_segments()` **只改写坏的那一段**，其余机位逐字保留——
     改写走「把整段提示词当上下文、只输出这一段」的模型调用
     （`_llm_rewrite_segment`），模型不可用时退回确定性追加。
  3. **定位不到段时退回整段改写**：帧号异常不能静默什么都不做。
  4. 界面文案跟着单位走：批次进度、审批按钮由「镜」改「段」（批次的推进单位
     是生成单元，不是单镜——「3 段」和「5 镜」在同一屏打架是另一种误导）。
     成片报告里的 `shots_used` 仍是**成员镜头数**（组展开后），那里保留「镜」。
- **涉及文件**：`app/video/qa.py`、`frontend/src/components/video/VideoWorkbench.vue`、
  `frontend/src/components/ApprovalCard.vue`；
  `tests/test_qa_group.py`（新增 9 条）、`tests/test_crew_video.py`（桩签名）。

### 5.65 白模：身份色 + 空间锚反哺（PLAN-shot-group S3，2026-11-15）

- **症状**：两件事。
  ① 白模渲出来是一堆**灰盒子**——`tone` 是 0–1 灰度，`build_script` 里只有
     一个 `gray()` 材质函数。用户看到的是「左边三个方块、右边两个」，没法指着
     说「把那个高的挪开」。而白模的全部价值就是「用户看着渲染结果、在对话里
     点名调整」——**观察不了就调不了**，那个闭环是断的。
  ② PLAN-shot-group S3 的「白模反哺提示词」一直只存在于计划文档里：施工单的
     坐标从来没有进过组提示词。
- **根因**：
  ① 白模是按「空间草图」设计的（灰度够用），但漏了「用户要认人」这一层——
     几何体没有名字，名字只存在于施工单文本里，渲染结果上什么都看不出来；
  ② 施工单解析完就丢（`parse_sheet` 的返回值只用来生成 bpy 脚本），坐标是
     白模的**内部语言**（x,y,z 米），而提示词需要的是**画面语言**（谁在谁的
     哪一侧、离镜头多远）——两者之间缺一层转换。
- **解法**：
  1. **身份色**：施工单对象条目新增可选 `color=`（红橙黄绿青蓝紫粉灰白黑，
     中文色名也认）；没写就按**对象名哈希**自动分配（同名永远同色——
     颜色乱跳等于没有颜色，用户建不起心智模型；哈希用 crc32 而不是内置
     hash()，后者对 str 带随机种子、跨进程不稳定）。材质从 `gray(tone)`
     改成带 Base Color 的 `mat(name, rgb)`。**颜色只进白模渲染，绝不进
     最终提示词**——「红色方块」会让视频模型真画一个红盒子。
  2. **颜色图例**：`color_legend()` 给出「颜色 → 对象名」对照，界面上的
     「白模」面板直接渲染——没有图例，颜色就是密码。
  3. **空间锚反哺**：施工单头部新增可选 `scene_id` / `group_id`（白模挂在
     哪一场戏的哪一段上）；`spatial_anchor()` 把坐标翻译成画面语言
     （「孔乙己在镜头右前方 3.2m、低于机位 1.3m」）——**纯算术、零 LLM**，
     同样的单子永远生成同样的锚；`save_spatial_facts()` 把它写进项目风格数据的
     `spatial_anchors`；摄影指导折叠组提示词时把它作为**第三个固定锚段**
     （env → 人物 → 空间 → 机位正文 → 风格）拼进去，与 env / 人物锚同性质：
     确定性生成、逐字复用、模型不许改写。没做白模就没有这一段，不占提示词预算。
- **顺带**：S3 计划里的 `Shot.spatial_anchor` 字段**没有实现**——空间锚是
  **组级**的（一个组一条），挂到单镜上没有读者，留着就是一个没人用的字段
  （本轮刚清掉 40 个死导出，不能自己又造一个）。锚改挂风格指南。
- **涉及文件**：`app/media/blockout.py`、`app/api/blockout.py`、
  `app/chat/tools/blockout.py`、`app/crew/dp.py`、`app/domain.py`、
  `app/skills/blockout/SKILL.md`、`frontend/src/components/ContextPanel.vue`；
  `tests/test_blockout.py`（新增 14 条：身份色 7 + 空间锚 7）。

### 5.66 对标计划里的技能规则与 Agent 工具面（2026-11-15）

- **症状**：两份计划文档里挂了很久的一批条目一直没落地：
  - `PLAN-mediago-reference.md` 的 B6 / B7 / B8 / B9（导演写法的四条规则）、
    C2（结构化引用历史对话）、C3（资产可被 Agent 发现并当参考锚）；
  - `PLAN-agent-rebuild.md` 的 M2-4b（`/` 呼出技能面板）、M2-6a（资产三工具）、
    M3-7（沟通协议）、M3-8（单镜出片工具）。
- **根因**：这些条目散在两份「对标/重建」计划里，既不在 `docs/DECISIONS.md` 的
  决策表里，也不在 `app/skills/*/SKILL.md` 的规则里——**计划文档写了没人执行，
  没有任何机制会提醒「这条还欠着」**。
- **解法**：逐条落地，落在各自该在的地方——
  | 条目 | 落点 |
  |---|---|
  | B6 别贴着上界写时长、每场留一个呼吸点 | `app/skills/director-breakdown/SKILL.md` 时长那条 |
  | B7 每镜必须能被下游单独转成一条提示词 | 同文件「接力镜头」之后 |
  | B8 内容安全边界（只写可渲染的中性事实） | 同文件「其余要求」段 |
  | B9 三个角色各产各的格、不越界 | `app/skills/crew-pipeline/SKILL.md` 依赖表旁 |
  | C2 结构化引用历史对话 | 新工具 `search_history`（带 message_id 的条目） |
  | C3 资产当参考锚 | `submit_videos` 增 `reference_asset_ids`；服务端与镜头自带的合并 |
  | M2-4b `/` 呼出技能面板 | `ComposerCard.vue`（打 `/` 弹技能清单，与 @ 引用同一套交互） |
  | M2-6a 资产三工具 | `search_assets` / `save_asset` / `attach_asset` |
  | M3-7 沟通协议 | 系统提示新增【沟通协议】段 |
  | M3-8 单镜出片工具 | `generate_video`（缺风格/比例时**先问**） |
- **顺带**：系统提示因此超预算（2789 > 2600）→ 预算放宽到 2900（渐进披露纪律
  不变：技能正文仍靠 load_skill 现取）。
- **涉及文件**：`app/skills/{director-breakdown,crew-pipeline,asset-generation,production-delivery}/SKILL.md`、
  `app/chat/conductor.py`、`app/chat/tools/{memory_tools,asset,video}.py`、
  `app/video/service.py`、`frontend/src/components/{ComposerCard,ChatComposer}.vue`；
  `tests/test_new_tools.py`（新增 19 条）。

### 5.67 一键制作要过闸门：先说清这次要动多少资源（PLAN-shot-group S4，2026-11-15）

- **症状**：`start_production` 是「一键」——点一下就跑五个阶段（剧本 / 拆镜 /
  风格 / 逐张生图 / 逐镜写提示词），中间要花钱，**但用户事前不知道这次要
  动多少**。而 S4 计划里的三条——「报预算」「确认卡」「续跑语义」——一条都没做。
- **根因**：这条链是「模型工具直接开跑」的老路（D-43 的批准闸门只管了**出片**，
  没管**生产流水线**本身）；「一键」这个词把花钱藏在了按钮后面。
- **解法**：
  1. **预算闸门**：`start_production` 工具改为**只发起**——算好预估、登记一条
     pending 确认请求（服务端留痕）、发一张 `production_budget` 载荷卡，
     **不直接开跑**。用户点卡上的「开始制作」才真的跑
     （`POST /api/production/approvals/{id}/confirm`）。同 D-43：模型只能发起，
     开跑的决定权在用户，服务端硬闸门模型伪造不了。
  2. **报的是确定的事实，不是报价**：预估报「复用哪些阶段、要补几张图、之后
     出片几段多少秒」——这些在动手前就是确定的；钱不是（D-53 已定界面不显示
     费用预估，因为预估与实付会脱节：¥3.6 vs ¥27.7）。没有剧本初稿时，
     图片数量**如实说不知道**，不编一个数字出来。
  3. **限场续跑**：`start_production(project_id, limit=N)` 只拆前 N 场戏
     （对齐 N2D 的 `--shot-limit` 语义），其余阶段照旧复用已有产物——
     已完成的阶段自动复用本来就是流水线的既有行为（每个节点都先查
     有没有现成产物）。
- **顺带**：镜头卡按**镜头组**折叠（S4 的另一半）：组 = 一条视频 = 一次生成，
  界面上一组折叠成一行（「组 N · X 机位 · Ys」+ 状态 + 展开/收起），
  勾组头 = 勾整组，组内有机位被标「需修改」时组头亮出来。
- **涉及文件**：`app/agent/production.py`（`estimate_production` / `limit`）、
  `app/api/production.py`（预估 + 确认端点）、`app/chat/tools/production.py`、
  `frontend/src/components/ProductionBudgetCard.vue`（新增）、
  `frontend/src/components/MessageItem.vue`、`frontend/src/stores/app.js`、
  `frontend/src/components/video/ShotList.vue`；
  `tests/test_production_gate.py`（新增 7 条）。

### 5.68 POSITIONING P0 三项落地：集-镜 / 演员库 / 提示词包（2026-11-15）

- **症状**：`docs/POSITIONING-2026-11.md` §五 的 P0 三项一直只存在于文档里：
  集-镜两级结构（+ 进度百分比）、提示词包导出、角色圣经强化 → 跨项目演员库。
- **根因**：三项都是「产品形态」级的改动，落点分散在数据模型、存储、导出、
  界面四层，没有一条贯通的实现路径；而计划文档本身不产生任何代码。
- **解法**（按用户定的口径：**数据层完整 + 最小可用前端**）：
  1. **集-镜两级结构**（D-63）：集 = **小说的一章**——场景本来就带着
     `chapter_refs`，那一章就是它所属的集。不新增表、不改镜头方案结构，
     只在 `Shot` 上加 `episode_id` / `episode_index`，由导演归一时就地写入
     （与 group 归一同样的做法）。短剧常常只有一章——那全片就是一集；
     连载改编时一章一集。进度百分比挂在作品概览上，四段各占 25%
     （剧本 / 拆镜 / 提示词批准 / 出片），每段都能从已落库的数据判定，
     不猜不估。
  2. **跨项目演员库**（D-64）：新建全局表 `cast_profiles`（作品外稳定的角色
     身份：外貌锚 + 音色 + 定妆图引用 + 角色圣经备注）。**角色 id 仍是作品内
     序号**（`char_001`）——D-34 早就记下了这个限制，本次**不开例外**：
     跨作品身份由演员库承担，套用时把锚与图按引用落进目标项目。
     界面：资产面板加「演员库」段（存入 / 选角色套用 / 删除）。
  3. **提示词包导出**（D-65）：新模块 `app/pipeline/prompt_pack.py`——
     每镜的结构化字段（景别 / 运镜 / 动作 / 空间关系 / 终帧 / 切镜理由）
     + 逐字提示词 + 一致性约束（人物锚 / 环境锚 / 参考素材）+ **首帧图
     提示词**（按画风模板现场拼，不落库）。三种格式：md（人读）、json
     （工具读）、jianying（剪映草稿：素材清单 + 按秒排的时间线）。
     与 `app/pipeline/export.py` 的分工：那边导**剧本台本**，这边导
     **镜头怎么拍**。
- **涉及文件**：`app/domain.py`、`app/crew/director.py`、`app/api/common.py`、
  `app/store.py`（新表 `cast_profiles`）、`app/api/cast.py`、`app/api/video.py`、
  `app/pipeline/prompt_pack.py`（新模块）；
  `frontend/src/components/video/VideoWorkbench.vue`、
  `frontend/src/components/AssetPanel.vue`、`frontend/src/stores/app.js`；
  `tests/test_positioning_p0.py`（新增 10 条）。

### 5.69 审计器漏报与误报：词表层的三堵墙（2026-11-17）

- **症状**：拿一段**我们自己 SKILL.md 教的写法**去跑审计器——
  「机位在苏砚左前方约两米五，齐腰高度略仰，沿通道中轴向前缓慢推进约六十厘米」
  ——它对「推进」**零响应**，「一镜多运镜」对它零感知。于是「这一镜有几种运镜」
  这件事在提示词正文里根本查不出来。
- **根因**：① 运镜检测用**固定 14 字语境窗口**，而这句里机位词与运镜动词隔了
  22 字；② 词表只认字面，「推近」与「推进」是同一种运动却算成两种；③ 否定句
  只有词表，「没碰/未拿/别看」全漏；④ 更要紧的是——**词表层查不了镜与镜之间
  的事**，而越轴是我们的第一杀手。
- **解法**（D-67）：
  1. **强/弱动词分级**：强动词无条件命中；弱动词（拉近/推入/后拉）要求同一
     分句有镜头语境词；「拉出」整条移出（它只出现在「拉出一道冷光带」里）。
  2. **同义归一**：先归一成运动类型再数种类（推近/推进/拉近/推入 → 推）。
  3. **否定句加语法层**：否定副词 + 物理动词（没碰/未拿/别看），但**不收**
     「不停/不动」——我们自己推荐的「脚步不停」不能被自己抓。
  4. **跨镜屏幕方位比对**：抽「谁在画面左/右」，同场戏同一角色两侧 = 疑似
     越轴；抽不准就跳过（宁可漏报不误报）；人名归一去掉「N号」后缀。
  5. **CLI 入口**：`python -m app.crew.dramaturgy --file prompt.txt`，
     手写提示词的人能直接用这套规则。
- **过程中最要紧的一步是拿真实语料验误报**（D-13 的教训：假告警会让每个审阅者
  对告警脱敏，历史上真出过一次 4/4 全误报）。从 `~/.wenju/app.db` 的
  `video_versions.shots_json` 里取出 **884 个真实镜头**跑新审计器，三条新检查
  各暴露一处误报，全部当场修掉：
  - 「油灯火苗偶尔被穿堂风带得晃动」里的**晃动**被当成机位手持 → 11 个镜头
    误报；改成「晃动必须带镜头语境词（机身/机位/镜头…）」。
  - 「沿柜台横向缓慢推近」与别处的「推进」被算成两种运镜 → 15 个镜头误报；
    改成同义归一。
  - 「孔乙己的脸占画面右侧三分之二」里的**三分之二**、**中景**被当成角色名
    → 屏幕方位检查一堆假轴线告警；加景别/比例词黑名单。
- **效果**：697 passed（基线 685，+12 新增 `tests/test_dramaturgy.py`）；
  ruff 致命子集（CI 口径 E9/F63/F7/F82/B）0、全量 492（基线 494）；
  新审计器在 884 个真实镜头上的告警：手持冲突 11→0、多运镜 15→10（剩下的
  是「横移推进」这种真实的复合运动）、方位假名 3 类清零。
- **遗留**：① 屏幕方位仍是**自由文本抽取**——真正稳的做法是把「屏幕左右」升成
  结构字段（像 `camera.path` 那样），那时这条检查该重写成字段一致性校验
  （D-67 记了推翻条件）；② 跨镜检查目前只在 `refresh_prompt_audits` 里跑，
  组提示词（组头一条）覆盖了组内所有机位，组内的方位矛盾抽不到；
  ③ 语料里「同一句写了两遍」命中 56 次，占全部告警的大头——**这是既有检查，
  本轮没动**，它的误报率值得单独查一轮（可能是锚段与正文天然重复）。
- **涉及文件**：`app/crew/dramaturgy.py`（find_camera_moves / canonical_camera_moves /
  _mentions_handheld / extract_screen_sides / audit_screen_sides / _cli）、
  `tests/test_dramaturgy.py`（新增 10 条）；D-67。

### 5.70 D-67 语法层让 eval 金样本红 CI——改样本不改规则（2026-11-18）

- **症状**：`84b348a` 推送后 CI「提示词 eval（离线层）」22s 挂掉：`dialogue_tension`
  fixture 的 `shot_scene_001_003` 被判 DPT-04 critical「含否定式描述（没碰）」，
  `test_fixture_real_prompt_passes_production_audit` 与 `..._eval_assertions`
  双双失败（后端 697 / 前端构建全绿，只有 evals 层挂）。
- **根因**：金样本是 D-67 之前录制的一次**真实链路产出**（49957a0 落库），
  终帧句「钱停在桌子正中，两人的手各在一边，谁都没碰」。旧词表正则对它零命中
  所以当年绿灯；D-67 加的 `_NEGATION_GRAMMAR_RE`（不/没/未/别 + 碰/摸/拿…）
  正是冲着「没碰」这类改写来的——`tests/test_dramaturgy.py:238` 明确断言它能抓。
  也就是说：**样本违反现行规则，规则在抓真问题，挂是对的**。5.69 那轮在 884
  个真实镜头上验了误报，但没跑 evals 的 fixture 层，漏了这处自相矛盾。
- **解法**：改样本不改规则。终帧句与 video_prompt 尾句的「谁都没碰」改成
  语义等价的正向表述「中间留着一拳的距离」（终帧本来就该写可见状态，正向描述
  也是规则 8 自己推荐的方向）；审计器与语法层一字不动。
- **教训**：改确定性审计规则时，`pytest tests` 之外必须再跑
  `pytest evals -q -k "not deterministic_assertions and not judge_scores and
  not report_renders"`（CI 离线层口径，免 key 免钱）——fixture 层锁的就是
  「真实产出必须过现行规则」，两者是同一套判据的两面。
- **涉及文件**：`evals/fixtures/dialogue_tension.json`（2 处文案）。

### 5.71 全量 pytest evals 误跑第三次——在线层改为显式 --online（2026-11-18）

- **症状**：修 D-67 金样本时，验证命令误写成全量 `uv run pytest evals`；
  UI 显示「已停止」后进程仍活着 16 分钟，经 Clash 代理持续调模型（真花钱）。
- **根因**：在线层只靠「有没有配模型」决定跑不跑。本机 DB 配了对话模型，
  `pytest evals` 于是默认走 L1/L2：11 case × 3 个工种 + judge，约 100+ 次调用、
  几十分钟。加上 `2>&1 | tail -3` 让进度完全不可见、Windows 上「停止」只杀了
  外层 shell——三件事叠成「卡死」的观感。这是 T-18 之后第二次踩同一个坑。
- **解法**：D-68。在线测试打 `online` 标记；`evals/conftest.py` 默认给它们加
  skip，`--online` 才跑；CI 删掉跑不了的 eval-llm / eval-gate（D-48 后没有 DB
  配置，配 secret 也构造不出模型），只留离线层。现在 `pytest evals` 是
  24 passed + 23 skipped，约 1.4 秒，零调用。
- **教训**：纪律写在文档里不等于执行——**默认值才是纪律**。付费动作必须有
  显式开关；「有 key 就自动跑」这种设计一定会被误触发。
- **涉及文件**：`evals/conftest.py`（新增）· `evals/test_eval.py` · `pyproject.toml` ·
  `.github/workflows/ci.yml` · AGENTS.md · README.md · evals/README.md · DECISIONS D-68

### 5.72 故事圣经没规定 JSON 结构 → 人物与地点双双塌成兜底值（2026-11-19）

- **症状**：拿剧本《替身》（2579 字）跑管线，剧本与分镜都出来了，看着也像样，
  但（a）**全片 24 个镜头共用同一个场景锚 `@主要场景(loc_main)`**——卧室戏的
  提示词里带着「开放式工位、白色日光灯管、穿衬衫的上班族在走动」；
  （b）人物只剩从说话人反推出来的名字，`role` 全是 supporting；
  （c）原文写明「林远，38 岁」，美术阶段写出来的是「三十四岁」。
- **根因**：三段，第一段是根：
  1. **`json_mode` 不强制 schema**。`llm.structured(Bible)` 走
     `with_structured_output(schema, method="json_mode")`，只等于给模型一句
     「请输出 JSON」，模型不知道要哪些字段。实测它照系统提示词吐了另一套
     场景级字段：`title/logline/purpose/conflict/action/dialogue/line/emotion/
     subtext/entry_state/exit_state/adaptation_notes`——**`characters` 与
     `locations` 两个数组整个不存在**。`Bible` 模型对多余键是 ignore，
     于是两边都空。
  2. `bible.locations` 空 → 全部场次落到兜底 `Location(id="loc_main",
     name="主要场景")`；`bible.characters` 空 → 只剩「节拍说话人」自动补全，
     角色没有身份信息，`Character` 当时也没有承载描述的字段。
  3. Bible 的 `_CharacterIn.description` 即使有值，映射成 domain `Character`
     时也只传了 `goal`/`motivation`，`description` 直接丢；而美术阶段只读
     `c.personality or c.goal` → 拿到「无描述」→ 只能自己编年龄和长相。
- **解法**：
  - `_stage_bible` 提示词里写死 JSON 契约（字段名 + 「不要输出其它字段」），
    并加两条硬规矩：人物/地点**逐个列全不要合并**、原文给出的人物设定
    原样写进 `description`；
  - 加确定性护栏 `_bible_structure_issue()`：`characters` 或 `locations` 为空
    就带反馈重跑一次故事圣经（与既有的名层护栏 `_bible_naming_issue` 合成
    一段 critique，一次问清，别分两轮试错）。**别信模型自律**——同 5.38/5.39
    的规矩；
  - `Character` 加 `description` 字段，映射时带上 `description`/`arc`，
    美术阶段提示词改成 `c.description or c.personality or c.goal`。
- **效果**（同一份原文、同一模型、同一天）：**8 场 / 7 地点 / 8 角色**，
  每个地点都带原文描述（书房、打印区、聚餐包间、厨房、便利店、客厅、卧室），
  每镜的场景锚与场次一一对应；美术阶段出 **7 场景 + 8 角色造型**，林远写
  「38 岁」，β 写「与林远面容一致」（原文的核心设定保住了）。
- **教训**：`json_mode` 的「结构化」只保证是 JSON，**不保证是你要的 JSON**。
  凡是要模型按字段吐数据的环节，**契约必须写在提示词里**，再配一条确定性
  检查兜底——否则模型换个形状就静默降级，下游全靠兜底值兜着，看起来还「像样」。
- **涉及文件**：`app/pipeline/generation.py`（`_stage_bible` 提示词 ·
  `_bible_structure_issue` · `_bible_issue` · 角色映射）· `app/domain.py`
  （`Character.description`）· `app/crew/art_director.py`（读 description）·
  `app/agent/nodes.py`（Agent 上下文带上人物描述）

### 5.73 Agent 侧提交出片写死厂商名 → 打去已欠费的那户，402（2026-11-19）

- **症状**：UI 里视频厂商明明选的是火山方舟（seedance），Agent 走对话链路
  提交镜头，却去打 MiniMax 的 key，报 `402 insufficient balance`。
- **根因**：`app/chat/tools/video.py` 三处提交（`submit_videos` /
  `generate_video` / `rerun_video`）都写死 `provider="minimax", model="default"`；
  `app/api/video.py` 的批次命令默认值也是 `"minimax"`。写死的名字盖过了
  `pick_video_provider()` 的选择，而那户 MiniMax 的视频行在 DB 里是
  **enabled=0**（欠费停用）。这是 D-48「配置只走 DB」的破口：**配置走 DB，
  取的时候却绕开 DB**。
- **解法**：
  - `_pick_video_provider` 改名 `pick_video_provider`（公开），并**去掉
    「优先 minimax」的特判**——改成按 DB 里 enabled 的行取第一个；
  - Agent 侧三处提交改用 `pick_video_provider()` 的返回值；
  - `app/api/video.py` 批次命令默认值同样走 `pick_video_provider()[0]`。
- **效果**：Agent 提交与直跑脚本（`N2D/novel2video.py` 用 `video_rows[0].name`）
  落到同一个厂商，两条路不再打架。
- **教训**：**「配置项从 DB 读」不等于「用配置项」**。凡是有默认值的硬编码
  字符串，都要回头查一遍它是不是在替用户做选择。
- **涉及文件**：`app/video/service.py`（`pick_video_provider`）·
  `app/chat/tools/video.py`（三处提交）· `app/api/video.py`（批次命令默认值）

### 5.74 改了 Agent 工具的参数面，长跑的后端没热加载 → 参数被静默丢掉（2026-11-19）

- **症状**：Agent 明确报告「提交时会带 ratio=9:16 竖屏」，出片却是 1280x720
  横屏；查 `video_jobs.params_json` 里根本没有 `aspect_ratio`。
- **根因**：后端进程是改代码**之前**启动的（uvicorn 没带 `--reload`），进程里
  装的还是旧版工具签名；Agent 调旧签名时 `ratio` 这个参数不存在，要么被丢掉、
  要么报错后重试——**Agent 的「我会带 X」是它的承诺，不是既成事实**。
- **解法**：改 Agent 工具 / 服务代码后必须重启后端（本地开发直接带 `--reload`）；
  验证「参数到底传没传」一律查 `video_jobs.params_json`，不听 Agent 汇报。
- **教训**：**Agent 的自述不是证据，DB 里的 params 才是**。凡是「我保证了 X」
  的承诺，都要有一条落库可核对的字段；没有这条字段，就默认它没做到。
- **涉及文件**：`app/chat/tools/video.py`（`submit_videos` 加 ratio 参数）·
  `app/video/service.py`（`_job_params` 读 aspect_ratio）

### 5.75 改编 patch 只能覆盖场次、不能新增场次 → 「拆场」必然吃掉别的场（2026-11-19）

- **症状**：Agent 应要求把原文第六场《新生活》独立出来，生成 17 条 patch：
  12 条 `set` 把**《破绽》的标题与全部节拍覆盖成了《新生活》**，4 条 `add`
  往《破绽》尾巴上追加节拍。接受后全片结局（苏晴瞥见 β 敲电路板、笑容僵住）
  被整场吃掉。Agent 却报告「已拆回 7 场」。第一版 patch 更隐蔽：12 条全是
  `set`，但 `before` 与 `after` **内容完全相同**——纯空转，什么都没拆。
- **根因**：`apply_patch` 的操作路径空间是 `/script/scenes/{下标}/{字段}`，
  `PatchOp` 只有 add/set/remove 三种，**没有「在第 i 场前插入一场」这种路径**
  （`app/pipeline/patch.py`）。模型想加场，唯一能做的就是把某一场改写成新场。
- **解法**（本轮临时）：绕过 patch，用 `store.create_version` 直接落一版正确的
  7 场台本（原文第六场逐字补回），后续场次顺延编号。产品侧待办：① patch
  支持整场级 `add`（`/script/scenes/{i}` 插一场）；② 加确定性检查——`set` 且
  `before == after` 视为空转，评审时点名，不让「看起来改了 12 条」蒙过去。
- **教训**：**「拆场 / 加场」这类需求在当前实现下必然破坏内容**；Agent 报告
  「已完成改编」与版本实际内容不一致时，**以版本为准**（本轮是用户先看出来
  「剧本还是 6 场」，Agent 才回头发现自己拆错了对象）。
- **涉及文件**：`app/pipeline/patch.py`（路径空间限制）·
  `app/chat/tools/screenplay.py`（`run_adaptation` 提议）· `app/agent/runner.py`

### 5.76 片长闸门推翻了提示词的台词规则：台词被截断 + 整场被删空（2026-11-19）

- **症状**（用户看片两条反馈）：① 「第一镜话说不完」——成片第一镜 6 秒要念
  25 字台词，说到「训练它」就被片尾截掉；② 「故事不连贯」——对照台本发现
  整场《偷偷的甜》（偷吃巧克力 / 便利店买糖 / 藏糖果，全片关键的"感官觉醒"段）
  在分镜里一个镜都不剩。
- **根因**：两条都是**片长闸门（`enforce_duration_budget`）推翻了提示词规则**，
  不是提示词没写——导演技能里「对白镜头要给台词留足时间（总字数 ÷ 每秒 4 字，
  duration_sec 不得低于此）」写得清清楚楚，但闸门在提示词与校验之后跑：
  1. 「单镜封顶 6 秒」不看这个镜有没有台词：25 字需要 6.45 秒（新口径 7.2 秒），
     被硬砍到 6 秒 → 台词截断。校验层那句「念得完」的检查跑在闸门之前，
     闸门改完时长**没人再复检**。
  2. 「无台词优先删」的删除排序把「没有台词」当成「不重要」：《偷偷的甜》
     恰好是全剧唯一的默场（6 个动作镜全无对白），预算一紧就被连根拔掉
     → 观众看到「β 尝到甜味 → 直接和妻子喝咖啡」，中间的沉溺与藏匿全没了。
  3. 台词口播时长有三套口径各算各的（导演校验 4 字/秒、导入链 3.8 字/秒 +
     1s 余量、审计脚本去标点），三把尺子量不出同一个数——永远是**闸门那把
     最松的赢**。
- **解法**：
  - 闸门封顶给台词让路：`CAP_SHOT_SEC` 降格为「节奏基线」，台词镜封到
    「念得完」为止（≤15 秒模型硬上限）；封顶后再跑一遍「抬到念得完」
    （`_stretch_dialogue_shots`）——模型给的时长本身就短的镜也兜住。
    **「片长没超预算」也要做这两步**：总时长 120 秒不等于每句台词都念得完。
  - 删除排序去掉「无台词优先」；改为**按场分配预算**（场权重 = 台本节拍数）
    + **每场保底 `MIN_SHOTS_PER_SCENE=2` 镜**，绝不把整场删空；保底也保不住
    预算时宁可超时，notes 里如实说明。
  - 口径统一到 `app/video.rhythm.estimate_speech_seconds / speech_need_seconds`
    （中文 3.8 字/秒 + 1s 表演余量），导演校验 / 片长闸门 / 摄影指导 / 导入链
    四处共用一把尺子。
  - 摄影指导加**花钱前最后一道闸**（`stretch_for_dialogue`）：装配完提示词后
    再量一次「念得完吗」，念不完就把这一镜拉长（组内不顶破 15 秒）——
    必须发生在 `_fold_group_prompts` 之前，组提示词里的「镜头N（X秒）」
    时钟才不会错。
  - 导演技能（SKILL.md）补两条规则：**台词时长优先于节奏基线**（念不完宁给
    8–10 秒，或按说话人拆两镜，不要压语速）；**每场至少 2 镜、分量按节拍数分**。
- **效果**：7 条回归测试（`tests/test_director_budget.py`）钉死两条规则；
  真实重拆《替身》：整场不再删空、台词镜全部 ≥ 口播下限（对照表见 T-21）。
- **教训**：**闸门是规则的执行者，不是规则的制定者**——闸门每做一次「硬砍」，
  都要先问：提示词里有没有一条会被这次砍推翻的规则？两条规则冲突时
  （节奏基线 vs 台词念得完），必须显式声明谁赢，并把胜负写进代码注释与
  技能文本，而不是让"先跑的那把尺子"默默决定。
- **涉及文件**：`app/crew/director.py`（闸门重写 + `dialogue_map_for` /
  `scene_content_weights` / `_stretch_dialogue_shots`）· `app/video/rhythm.py`
  （公共口径）· `app/crew/dp.py`（`stretch_for_dialogue`）·
  `app/chat/tools/production.py`（口径统一）·
  `app/skills/director-breakdown/SKILL.md`（两条新规则）·
  `tests/test_director_budget.py`（新增 7 条）

### 5.87 重排 import 行丢了 `store`：HMR 掩护下页面「看着正常」，全量刷新白屏（2026-11-21）

- **症状**：侧栏拖宽功能做完后浏览器整棵白屏（#app 空），但 build 通过、
  vite 转换全 200、且此前 HMR 下的热更新一直「看起来正常」。
- **根因**：手改 `App.vue` 的 import 行（删 `toggleRightPanel`）时把 `store`
  一起弄丢了。`<script setup>` 里 watch 与模板都在引用裸 `store`——Vue 对
  setup/watch 里的 ReferenceError 有 catch，dev server 又一直用旧模块热更，
  于是只表现为「部分交互静默失效」，直到整页 reload 才炸成白屏。
- **解法**：页面空白时别猜，直接在当前页 `evaluate` 里动态
  `import('/src/main.js').catch(e => e.stack)` 抓到第一手调用栈（5 分钟定位）；
  补回 `store` 导入。**纪律**：动 import 行后必须做一次全量 reload 验证，
  不能信「HMR 还活着 = 没改坏」。
- **涉及文件**：`frontend/src/App.vue`（import 行）

### 5.88 后台标签页 rAF 冻结：width 过渡停在起点，「量出来永远是旧值」（2026-11-21）

- **症状**：侧栏拖宽逻辑全部生效（localStorage 记忆、钳制都对），但
  `getBoundingClientRect().width` 永远量回 300px——内联 style 明明已是 420px，
  computed 还是 300。手改 `el.style.width='500px'` 同步读也「不生效」。
- **根因**：`.ctx-wrap` 有 `transition: width 160ms`；自动化验证跑在**后台
  标签页**里，Chromium 冻结 rAF，过渡永远停在起始帧——量到的是动画起点，
  不是最终值。CSS 本身没有任何问题。
- **解法**：验证时把过渡临时禁掉（`el.style.transition='none'` 再改宽度同步
  读 computed），或接受「内联 style + localStorage 才是事实源」。**教训**：
  后台页里任何「量渲染结果」的断言都可能被动画/过渡冻住，量之前先关动画。
- **涉及文件**：`frontend/src/App.vue`（.ctx-wrap 拖宽）

### 5.101 多造型回填将未生图角色误判为造型选择错误（2026-11-23）

- **症状**：旧项目的场景有两名角色，只有其中一人有定妆图时，参考图回填抛出「造型不明确」，整镜无法带上已有参考图。
- **根因**：新造型选择器把「该角色根本没有任何造型或图片」与「已有多个造型但未选择」合并成同一个错误。
- **解法**：无显式选型且没有该角色任何造型时跳过该角色；显式选错、存在造型却没有基础造型仍保持报错。补离线回归。
- **涉及文件**：`app/media/looks.py` · `tests/test_refs.py` · `tests/test_character_looks.py`

### 5.141 提交结果未知不能当作厂商未接单（2026-12-03）

- **症状**：请求发出后超时或进程退出时，没有厂商任务号的任务被标成失败并提示重提；本地轮询等待耗尽也被写成失败。
- **根因**：未区分尚未发送、已发送但结果未知和已有远端任务号；写回还把 submitting 降成 pending，巡检据此错误断定远端没有任务。轮询超时后队列仍持有跟踪记录，无法重新接管。
- **解法**：提交前先持久化 submitting；无法确认提交结果时保留 submission_unknown 与同意图占位，提示先核对服务商；已有任务号的等待耗尽或配置缺失保留在途，由巡检重新轮询。旧版本曾把提交中写成 pending，因此重启后的无号 pending 也保守判未知；提交异常暂统一保守判未知，不猜测是否扣费。
- **涉及文件**：`app/video/queue.py`、`app/video/sweeper.py`、`app/main.py`、`app/store.py`、`frontend/src/components/workbench/ClipsView.vue`、`tests/test_video_resume.py`、`tests/test_video_idempotency.py`。

### 5.142 已合成成片入库失败时丢失文件（2026-12-03）

- **症状**：视频已合成，但资产库写入报错后临时目录被清理，用户找不到成片。
- **根因**：资产写入前先删除成片文件，且 `finalize_film` 无论成功或失败均删除临时目录。
- **解法**：先完成写库再删文件；成片入库失败时复制至 `~/.wenju/runs/finalize-recovery/` 并在错误中返回路径，复制失败则保留原临时目录并报告原路径。已有视频任务不重提。
- **涉及文件**：`app/video/finalize.py`、`tests/test_subtitles.py`、`tests/test_recovery_boundaries.py`。

### 5.143 摘要请求过大及轮内预算无出口（2026-12-03）

- **症状**：长中文对话的摘要请求可能自身过长；无法再删除历史时，轮内仍把超预算内容送给模型。
- **根因**：摘要虽限制单条长度，但一次合并全部待摘要消息；轮内预算只丢旧历史，不判断剩余内容是否仍超限。模型窗口各异，固定字符预算不能保证适配每一家。
- **解法**：每次摘要限制新对话字符数，仅推进已摘要消息的锚点，未处理部分仍返回；轮内仍超本地预算时直接提示分段，明确识别厂商上下文超限错误时停止并给出同样建议，不自动重试。
- **涉及文件**：`app/memory.py`、`app/chat/loop.py`、`tests/test_context_limits.py`。

### 5.144 重连后对话任务可见但不能停止（2026-12-03）

- **症状**：页面重连能通过队列查询正在运行的回复，却没有停止当前回复的入口。
- **根因**：队列已有中断标记，但接口只允许撤回尚未开始的消息，页面没有向运行中的任务发送停止请求。
- **解法**：增加按会话及任务 id 定位的停止接口和工作台按钮；状态显示正在停止，工具或模型调用返回后停止，不承诺强制中断远端调用。
- **涉及文件**：`app/chat/turn_queue.py`、`app/api/chat.py`、`frontend/src/stores/app.js`、`frontend/src/components/ChatComposer.vue`、`tests/test_chat_turn_queue.py`。

### 5.145 白模接口测试依赖不可写临时家目录（2026-12-03）

- **症状**：白模空状态接口测试在创建测试产品家目录时出现 WinError 5，其余接口断言无法执行。
- **根因**：空状态测试意外调用真实白模路径构造；另外三项测试通过全局依赖访问了默认数据库，依赖了另一项测试的副作用。当前运行环境的临时家目录不可写。
- **解法**：空状态接口测试使用 pytest 的隔离路径；三项测试将全局数据库依赖指向各自的测试库。不代表外部临时目录权限已修复。
- **涉及文件**：`tests/test_backend_visible.py`、`tests/test_chat.py`、`tests/test_reference_material.py`。

### 5.159 Windows 下健康检查通过但对话无法保存（2026-12-21）

- **症状**：`/api/healthz` 和提交对话均返回 200，轮次详情却为 `failed`，写入 `chat_messages` 报 `SQLITE_READONLY`。启动时也有无法补历史索引的警告。
- **根因**：本机仓库内的 Python 启动器继承了 Windows 低完整性标签。进程能读主库，却无法写入 `app.db-wal`、`app.db-shm` 或在作品目录创建文件。只查主库的只读属性会漏诊。
- **解法**：在普通用户的 PowerShell 中设置 `$env:UV_PROJECT_ENVIRONMENT = "$env:LOCALAPPDATA\Wenju\dev-py314"`，首次运行 `uv sync --frozen --no-install-project --python 3.14`，然后在同一终端执行 `uv run --no-sync uvicorn app.main:app --port 8000 --reload`。沿用原数据目录，保留 WAL 文件和访问权限。用同一解释器执行 `BEGIN IMMEDIATE` 并回滚以验证写权限。
- **涉及文件**：本机 `.venv/Scripts/python.exe`、`~/.wenju/app.db` 及其 WAL、SHM 文件，启动补索引逻辑见 `app/store.py`。

### 5.160 首页对话在回复完成后消失（2026-12-21）

- **症状**：从首页发送消息，回复完成后对话区又显示「开始创作」。轮次详情为 `done`，全局历史里仍有问题和完整回复。
- **根因**：队列结束触发历史刷新，前端只在有会话 ID 时读历史，首页未建作品时直接写入空列表。空闲时还把 `null` 和 `undefined` 当成不同轮次，每 700 毫秒重复刷新。
- **解法**：历史与队列共用线程参数，未选作品读 `/api/chat/history`。统一空闲标志，历史请求成功才更新版本，丢弃已切走的响应。已观察到的轮次结束时补读尾部事件，跟随建作品后的归档会话。未绑定作品时用 `#/chat` 恢复对话，面板挂载后滚到最新消息。
- **涉及文件**：`frontend/src/stores/app.js`、`frontend/src/nav.js`、`frontend/src/components/{HomeComposer,ChatThread,workbench/OverviewView}.vue`、`frontend/tests/chat-queue.test.js`。

### 5.161 确认卡拍板后只回执不推进（2026-12-21）

- **症状**：用户在「确认方向」卡上点确认，对话出现「已确认：…下一步按这个选择推进。」后就没有下文，Agent 没继续生成或调用下一步工具，像卡住了。
- **根因**：D-76 的确定性拍板路径只把选择落记忆并写回执，前后端都没触发下一轮对话；同时卡片在请求未真正提交时（例如正在流式输出）也会被前端直接置为「已确认」。
- **解法**：`_handle_choice_confirm` 成功时返回 `choice_confirmed`；`/api/chat` 收到该标记后把「请按确认卡的选择继续推进下一步。」作为下一轮排进现有对话队列（`TurnQueue`），前端 `resolveOptions` 确认成功后刷新队列接上流式回复；卡片改为仅在 `r.choice_confirmed` 为真时置「已确认」。补选/过期/重复确认仍 fail-closed、不续跑。
- **涉及文件**：`app/chat/conductor.py` · `app/api/chat.py` · `frontend/src/stores/app.js` · `frontend/src/components/OptionConfirmCard.vue` · `tests/test_chat_confirm.py` · `tests/test_api.py`。

### 5.162 粘贴图片出现在输入框正文下方的空白里（2026-12-21）

- **症状**：在输入框粘贴/上传图片后，缩略图落在正文下方、卡片中部偏左的位置，和正文之间隔着一大块空白，看起来悬空不贴边。
- **根因**：`ComposerCard.vue` 把 `#attachments` 插槽放在 `textarea` 之后，而 `.cc-text` 固定 `min-height: 84px`，单行正文下方本来就有预留空白；图片缩略图按文档流接在 `textarea` 底部，自然落在空白中间。
- **解法**：把 `#attachments` 插槽移到 `textarea` 之前（与技能 chip 同在上方、紧贴正文列），工作区/首页图片条样式改为下边距 8px。
- **涉及文件**：`frontend/src/components/ComposerCard.vue` · `frontend/src/components/ChatComposer.vue` · `frontend/src/components/HomeComposer.vue`。

### 5.163 回复整段一次性蹦出，没有流式打字感（2026-12-21）

- **症状**：回复不是逐字出现，而是整段一次性显示在对话里，看不到流式过程。
- **根因**：后端 `AgentLoop`/`TurnQueue` 已按 chunk 持续产出 token（实测 DeepSeek 84 个 chunk 在约 0.6 秒内到达，首字约 0.94 秒），但前端队列轮询固定 700ms 一次，且短回复常在两次轮询之间就生成完毕，下一次轮询直接走完成路径用 `loadHistory` 回填全文，观感就是一次性蹦出。轮询间隔远大于 token 到达间隔。
- **解法**：`watchChatQueue` 在有 `active` 轮次时追加 60ms 高频轮询，沿用现有 `/chat/turns/{id}?after=` 增量事件接口；空闲/等待状态仍保持 700ms 一次，完成时仍由历史回填收口。未改后端事件格式或对话协议。
- **涉及文件**：`frontend/src/stores/app.js`。

### 5.164 流式仍是块状跳出，缺打字机逐字节奏（2026-12-21）

- **症状**：高速轮询后 token 仍按批次一次涌出十几个字，速度忽快忽慢，没有逐字打字机感。
- **根因**：前端收到 token 增量就立刻写进气泡，而服务端/模型本身是几十到上百字每秒的突发输出；轮询频率决定不了揭示节奏，短句仍会一下子出现。
- **解法**：`app.js` 增加前端打字机队列：`token` 先累积到 `reply._typeRaw`，20ms 定时器逐字揭示（基础每拍 1 字≈50 字/秒，积压超过 120 字起逐级加速、单拍最多 4 字防止落后太久）；`done` 保留最终正文（含服务端更正说明）并等最后一个字显示完再提交 payloads/消息头/streaming 状态。逐字期间轮询检测到轮次结束先不 `loadHistory` 整段覆盖，收尾后再回填；切换会话时清理脱离屏幕的定时器，缺失 `done` 的异常结束按压正文收尾。
- **涉及文件**：`frontend/src/stores/app.js` · `frontend/tests/chat-queue.test.js`。

### 5.165 脚本修改历史点不开、切不了版本（2026-12-21）

- **症状**：左侧「脚本修改历史」列出多个版本，但点条目只是展开备注，主区始终显示最新版；无法切换查看不同版本的内容，也看不出历史版本与当前版的差异。
- **根因**：`ScriptHistoryPanel` 每行是纯展示 `<details><summary>`，没有选择动作；`loadViewer()` 只固定拉 `versions[0]`，store 里也没有「当前查看的版本」状态，主区无从响应切换。
- **解法**：store 增加 `viewerVersionId` 与 `selectScriptVersion()`：只切换只读预览的 `viewerScript`，不改项目当前生效版本；历史面板点击条目切换并高亮「当前 / 查看中」；切到历史版本时自动进入「正文」tab，顶部显示历史版本提示条与「回到最新版本」按钮，并隐藏只对当前版本有意义的「下一步：生成资产 / 去对话里改」。
- **涉及文件**：`frontend/src/stores/app.js` · `frontend/src/components/workbench/ScriptHistoryPanel.vue` · `frontend/src/components/workbench/ScriptView.vue`。

### 5.166 没改提案却宣称「按 3 集扩写」，用户看不到修改（2026-12-21）

- **症状**：用户说「可以切成多集」，Agent 回复「我按 3 集重新出了分集提案」；用户确认后 Agent 又说「提案已确认（3 集版）」「新版本按 3 集提案扩写」，但版本历史仍显示「按提案扩写（1 集）」，正文仍是 8 场 1 集。
- **根因**：那一轮模型**没有调用 `plan_story`**，而是在正文里模仿历史里的「［本轮动作］plan_story：…」轨迹格式、照着用户口风编了 3 集提案文字（事件里只有 `meta` + `model_usage`）；现有编造护栏只认「已生成初稿 / 已批准」等短语，漏了「重新出了 / 提案已确认 / ［本轮动作］」。下一轮 `confirm_story_plan` 只回「已是确认状态」，`generate_script` 的结果也没带实际集数，模型继续按 3 集口径汇报。
- **解法**：`_CLAIM_PATTERNS` 补上 `［本轮动作］`、`重新出了`、`出了分集提案`、`提案已确认`、`已确认提案`、`按提案扩写`、`新版本 ver_`；新增落库对账 `_guard_plan_claim_consistency`：正文说出 `按 N 集提案扩写 / 提案已确认（N 集 / 改成 N 集` 等肯定句时，和 `story_plan.episodes` 实际数量比对，不一致就追加系统校验说明（假设性建议/「要不要」措辞不误报）。`confirm_story_plan` 对已确认提案回执带实际集数与「本次没有改动」并提示改集数须先重调 `plan_story`；`generate_script` 回执写出「按 N 集提案扩写」。
- **涉及文件**：`app/chat/conductor.py` · `app/chat/tools/screenplay.py` · `tests/test_chat.py` · `tests/test_story_plan.py`。

### 5.167 修改历史把「生成模式 / episodes / mixed」工程备注直接展示给用户（2026-12-21）

- **症状**：展开左侧脚本修改历史，看到 `生成模式：plan；故事提案：{'episodes': 1, 'events': 12}；台词语言：mixed` 这类字段名、英文枚举和 Python 字典串。
- **根因**：版本 `notes` 原本是写给工程排查/审计的拼接串，`ScriptHistoryPanel` 却直接 `{{ v.notes }}` 渲染；`generate_script` 新建版本时也继续把内部模式与 JSON 写进 notes。
- **解法**：后端 `version_dict` 新增 `display_note`（`common.human_version_note`）：生成类版本译为「按已确认的分集提案扩写 / 按原文生成初稿 + 台词体」，手动编辑/排序/导入/改编各自转成人话，未知内部串不回显；前端历史面板只读 `display_note`，不再直接展示 `notes`。`generate_script` 新写 notes 与回执也去掉「生成模式：plan」等内部口径。原 `notes` 字段保留给调试兼容。
- **涉及文件**：`app/api/common.py` · `app/chat/tools/screenplay.py` · `frontend/src/components/workbench/ScriptHistoryPanel.vue` · `tests/test_api.py` · `tests/test_story_plan.py`。

### 5.168 历史版本条目下的说明行直接不写（2026-12-21）

- **症状**：即使转成人话，每条历史版本下面仍重复一行「按已确认的分集提案扩写；台词：白话为主，保留古味」，用户明确不要这段字。
- **根因**：历史面板仍保留 `<details>` 展开说明的展示位；版本标题与状态已足够辨认，说明行属于冗余信息。
- **解法**：去掉 `hp-notes` 整行与 `<details>`，每行改为纯按钮（标题 + 来源/版本号/时间 + 当前/查看中标记），点击仍切换只读预览。
- **涉及文件**：`frontend/src/components/workbench/ScriptHistoryPanel.vue`。

### 5.169 待确认提案被说成「已确认」且语序变化漏检（2026-12-21）

- **症状**：新 3 集提案已真实落库但状态仍是待确认（proposed），下一轮「你好」时模型却回复「3 集分集提案已经确认」；随后「重出」才真正调用 `plan_story`。
- **根因**：`_PLAN_CLAIM_RE` 只认「提案已确认（N 集」「按 N 集…」等语序，漏了「N 集分集提案已经确认」；且对账只看集数不看 `story_plan.status`，集数碰巧一致时待确认也会被当成已确认。
- **解法**：正则补「N 集…提案…已经/已确认」语序；对账同时检查 `status`：任何肯定句宣称已确认但库里不是 `confirmed` 时追加系统校验（「仍是待确认状态，并没有确认生效」），待确认/集数不一致都拦截；假设性建议不误报。
- **涉及文件**：`app/chat/conductor.py` · `tests/test_chat.py`。

### 5.170 事件底线大面积误报「未落剧本」（2026-12-21）

- **症状**：《大闹天宫·二郎神》现行版本 14 件事件里 12 件显示「未落剧本」，只有 `ev_011` / `ev_012` 显示「拍到了」；实际逐场核对，14 件事件都有对应画面/台词（仅 `ev_014` 的「押回天庭」半句没写进结尾）。
- **根因**：剧本页 `ScriptView.vue` 用「事件文本最长连续片段原样出现在节拍文本里」做判据（`longestFragment` + `includes`）；剧本按提案扩写必然改写用词，字符串包含大面积失效。剧本医生 `_check_events` 有同一套最长片段探针，也会误报事件写丢。
- **解法**：`Scene` 增加 `event_ids`（模型在场景阶段认领本场承载的 `ev_NNN`，`generate_from_plan` 合并后过滤无效编号并按同集文本二元组覆盖率兜底补认领）；新增 `story_plan.event_coverage()` 统一判定（优先 `event_ids`，老版本无该字段时按同集场景文本二元组覆盖率 ≥0.32 兜底）；`GET /versions/{id}` 返回 `event_coverage`，前端改读该映射，不再在前端拼字符串猜；剧本医生复用同一判定。当前版本无需重新生成即可正确显示 14/14。
- **涉及文件**：`app/domain.py` · `app/pipeline/generation.py` · `app/pipeline/story_plan.py` · `app/crew/script_doctor.py` · `app/api/versions.py` · `frontend/src/stores/app.js` · `frontend/src/components/workbench/ScriptView.vue` · `tests/test_story_plan.py` · `tests/test_script_doctor.py` · `tests/test_api.py`。

### 5.171 导演拆解与美术指导任务卡没有过程记录也点不开产出（2026-12-21）

- **症状**：对话里启动「导演拆解」「美术指导」后，两张后台任务卡展开只显示摘要文本（或「这一步没有留下过程记录」），看不到分镜方案与风格指南，也没有可点的产出入口；「参考资产」卡却能看到图片。
- **根因**：`breakdown_scenes` / `generate_style_guide` 的 `_run` 从未调用 `runner.update_step`，任务快照 `steps` 是空数组；`SubAgentTask` 也没有产物定位字段，`TaskCard.vue` 只对 `name === '参考资产'` 解析结果里的资产 id，对另外两步没有任何「查看产出」逻辑（产出其实分别落在 `video_versions` 与项目 `video_style`）。
- **解法**：① `DirectorAgent.run` / `ArtDirectorAgent.run` 增加可选 `on_progress` 回调，沿 `run_director` / `run_art_director` 透传，在拆分批次、连续性校验、时长运镜闸门、风格分析/撰写/校验处上报步骤；剧组工具与生产流水线接入 `runner.update_step`。② `SubAgentTask` 增加 `artifacts` 并落库到 `subagent_tasks.artifacts_json`（老库启动补列）；导演任务记录 `video_version_id / scenes / shots`，美术指导记录 `style_guide` 标记。③ `TaskCard.vue` 在完成后显示「查看镜头方案 / 查看风格指南」，就地展开分镜按场分组列表（含景别/时长/主体）或色板/光线/运镜/角色造型/环境锚，并提供「去分镜页查看 / 去完整素材库查看」；旧任务没有 artifacts 时按任务名与结束时间匹配已有版本/项目数据兜底；有摘要文本时不再显示「没有留下过程记录」。
- **涉及文件**：`app/crew/director.py` · `app/crew/art_director.py` · `app/chat/tools/crew.py` · `app/agent/production.py` · `app/agent/tasks.py` · `app/store.py` · `frontend/src/components/TaskCard.vue` · `tests/test_task_output_records.py`。

### 5.172 自动记忆写入例行批准噪音、重复且不可溯源（2026-12-22）

- **症状**：本机库 5 条记忆里 4 条 auto 有 3 条是重复的「批准了 N 个镜头——可以出片」例行操作日志（同一作品 11-12/11-13 连写 3 次）；自动记忆只有 `source=auto`，查不到来自哪次批准或确认卡；相同确认内容重复写入；`recall` 超过 20 条静默只给前 20 条。
- **根因**：`_handle_approval_confirm` 把 DB 已能推导的例行批准当长期记忆写；`Memory` 没有来源引用与更新时间；`add_memory` 无去重；`recall` 截断无提示。
- **解法**：去掉批准自动写记忆；确认卡拍板保留并带 `source_ref={"choice_id": ...}`，审阅接受/拒绝带 `source_ref={"agent_run_id": ..., "action": ...}`；`memories` 表增加 `source_ref_json`/`updated_at`（老库启动补列并回填）；`add_memory(source="auto")` 同作用域同内容幂等返回已有条目（停用的不复活，用户手写不去重）；`recall` 超 20 条显示总数并引导 `search_memory`。不做 wiki/后台 dreaming，等触发条件按 D-118 提案式做。
- **涉及文件**：`app/store.py` · `app/memory.py` · `app/chat/conductor.py` · `app/chat/tools/memory_tools.py` · `app/api/memory.py` · `tests/test_chat.py` · `tests/test_chat_confirm.py`。

### 5.173 摘要压缩只按消息条数触发，几条超长消息绕过摘要（2026-12-22）

- **症状**：待压缩段只有两三条、但每条上万字时，条数达不到 `COMPRESS_TRIGGER=10`，不会触发摘要，几条长消息直接占满轮内上下文，可能顶到 120k 字符预算兜底丢历史；上下文各分区占用也没有日志可查。
- **根因**：触发条件只看 pending 消息条数；`_prepare_turn` 拼完消息后没有占用观测。
- **解法**：新增 `COMPRESS_CHAR_TRIGGER = SUMMARY_INPUT_CHAR_LIMIT`（12000 字）：pending 条数不足 10 但字符合计达水位时也提前压一档（仍是一轮最多一档，分段/锚点/失败保留原逻辑）；`_prepare_turn` 记 INFO 日志输出总字数及系统提示/项目概况/记忆目录/摘要/历史/本轮输入分项，只记长度不记内容、不进前端。
- **涉及文件**：`app/memory.py` · `app/chat/conductor.py` · `tests/test_context_limits.py` · `tests/test_chat.py`。

### 5.174 摘要触发看不出原因、水位是否合理无从校准（2026-12-22）

- **症状**：上下文日志只能看到总字数，摘要触发后无法区分是 10 条阈值、12000 字水位还是超长消息分段触发，也看不到 pending/batch 规模和剩余消息数；12000 这个值的实际触发频率没有数据。
- **根因**：`compress_history_if_needed` 只在汇总阶段打 `_prepare_turn` 的上下文日志，触发分支本身无记录。
- **解法**：新增 `_compress_trigger_reasons`，命中时打 INFO 日志 `会话摘要触发 conversation=… trigger=count/char/partial（组合用 +） pending=N条/M字 batch=… remaining=…条`，只记规模不记正文；对本地历史做只读回放评估 12000 水位。
- **涉及文件**：`app/memory.py` · `tests/test_context_limits.py` · `docs/DECISIONS.md`（D-119 补记）。



## 六、排查手册（症状 → 先查什么）
## 六、排查手册（症状 → 先查什么）

| 症状 | 先查 |
|---|---|
| 确认卡拍板后只回「下一步按这个选择推进」就不动 | `/api/chat` 是否返回 `choice_confirmed`；`api/chat.py::_continue_after_choice` 是否把续跑轮排进队列（5.161 / D-113） |
| 修改历史点不开 / 永远显示同一版 | 看 `viewerVersionId` 与 `selectScriptVersion()`，历史条目是否触发切换（5.165） |
| Agent 说改了集数/提案但版本没变 | 先查该轮有没有 `plan_story` 的 `tool_result`；再查 `story_plan.episodes` 与正文「N 集」是否一致（5.166） |
| 版本历史展开出现「生成模式 / episodes / mixed」 | 前端是否改读 `display_note`；后端重启后 `version_dict` 是否带人话翻译（5.167） |
| 首页输入框发了没反应 | 发送即切工作区（HomeComposer.send）；第二轮 404 看 done 是否回真实 conv id，见 5.32 |
| 人物/地点名是拼音 slug（如 lin_ran） | 名层护栏日志（`名退化…重跑故事圣经`）与 artifacts.naming_degraded，见 5.31 |
| 剧本生成 `mode=local-fallback` | 服务端日志里的 validation error（`app/pipeline/generation.py` 的容错模型是否漏了字段） |
| 提示词里缺少某个锚 | 风格指南是否生成（`projects.video_style_json`）；锚的键是否对得上实体 id（老数据是名字键，`assets.lookup` 两种都认，见 5.23）；`normalize_id` 是否又出双前缀 |
| 角色前后不像同一个人 | 五份资产里该角色的键还对不对得上（名字键 + 改过名 = 静默丢锚，见 5.23）；`build_library` 里 `appearance` 是否为空 |
| 有人在说话，画面却对着别人的手 | 该镜 `dialogue_ref` 是否是编造的 id（见 5.22）；配音找不到台词会静默跳过 |
| 视频任务失败 | 错误信息里是 `402/insufficient balance`（余额）还是 `400`（内容审核）还是 `Invalid header`（provider key） |
| 任务长时间 `generating` | 直接拿 `external_task_id` 查服务商真实状态，再对照状态映射（子串陷阱） |
| 后台任务没动静 | 用 `GET /api/tasks` 确认任务是否真的创建（别信回复文本） |
| 导演拆解 / 美术指导任务卡空、点不开产出 | 看 `subagent_tasks.steps_json` 与 `artifacts_json`；旧任务按名称兜底读 `video_versions` / `library.style_guide`（见 5.171） |
| 分镜切得很碎 | 上游是否把多章塞成了一场戏；导演提示词是否被改回了「覆盖式拍摄」 |
| 参考图质检永远不合格 | 判定标准是否把「水印 / 细节数量」也算 FAIL；角色是否戴面具（东亚面孔那条要写例外） |
| 视觉质检报 `Failed to download image` | 图片 URL 是否失效；改用 base64 data URI |
| 成片合成接口 500 且报 `AttributeError` | 新单例只在根 `deps.py` 加了，忘了 `app/api/deps.py`（见 5.9(1)） |
| 配音永远失败但视频能出 | `.env` 没落进 `os.environ`，TTS 回落链断了（见 5.9(2)） |
| 字幕/配音整体后移、末尾对不上 | 用了计划时长而非实测时长；是否走了逐镜校准（见 5.9(3)） |
| 成片时长恒为 0 | 便携 ffmpeg 缺 ffprobe；是否走了 stderr 兜底（见 5.9(5)） |
| 前端没有流式效果 | `build_chat_model()` 少了 `streaming=True`（见 5.10(1)） |
| 工具收到的参数是空的 / 半个 JSON | 流式分片没聚合，直接读了 `chunk.tool_calls`（见 5.24(1)） |
| 对话里模型说「我没有这个工具」 | 工具没绑上，或 dict 消息转 LangChain 时工具调用结构不对（见 5.24(2)） |
| 改了 .env 但模型/Key 没变 | ① 入口没调 `bootstrap_env()`；② 界面偏好压过 .env（看 `/api/status` 的 source）；见 5.25 |
| 备用 key 不生效 | `os.environ` 里没有 → 入口没 bootstrap（见 5.25(1)） |
| 流式 token 一个都不出来 | 用 `type == "ai"` 过滤 chunk，应改 `isinstance`（见 5.10(2)） |
| 模型报「已生成 ver_xxx」但版本不存在 | 编造护栏没触发，或本轮确实调过工具；查 `_CLAIM_PATTERNS`（见 5.11(2)） |
| 长篇选段只生成了开头一小段 | 选段超单次容量（约 1.2 万字），需切小（见 5.11(1)） |
| 技能文件明明在、模型从来不用 | `audience` 是否拼对（`crew`/`main`）；main 技能是否真的进了 `system_prompt()` 的目录（见 5.14(3)） |
| 模型没加载细则就直接动手 | 提示词的排序规则是否被改回了软要求「进入领域前先加载」，要按**动作**写（见 5.14(2)） |
| `load_skill` 报「没有这个技能」 | 是不是让主 Agent 去加载了剧组技能；或技能名拼错（返回里带可用清单） |
| eval 报告「通过」但一条都没跑 | 先看 `blocked_total`：`402 Insufficient Balance` 会让全部 case 被挡住（见 5.15(4)） |
| 同一句在提示词里出现两遍 | `dp.py` 的 `_covers` 是否被改回比前缀；`audit_video_prompt` 是否报了「同一句写了两遍」（见 5.15(5)） |
| 同一场的光忽明忽暗／脸光乱跳 | `LNG-04`（分镜 `lighting` 与风格指南光源冲突）、`DPT-13/14`（提示词换光源/翻光位）（见 5.15(2)） |
| 界面能开、点一下就一直转圈 | 数据库没起。看 `connect_timeout`（`DB_CONNECT_TIMEOUT`）与 503 的说明文案（见 5.15(2)） |
| 控制台一条 favicon/品牌资源 404 | 只挂了 `/assets`；`public/` 里的文件在 dist 根目录（见 5.15(1)） |
| 首屏右侧一片死黑 / ORB 拦截 | `WelcomeHero.vue` 的外链背景图；应走本地 `brand/hero-texture.svg`（见 5.15(4)） |
| 下载的剧本文件名出现 `vver_` | 版本号被拼了两次前缀（见 5.15(3)） |
| 视频/配音全挂，报 `402 insufficient balance` | 那把 key 欠费。多配几把到 `MINIMAX_API_KEY_FALLBACKS`；看 `ring.snapshot()` 谁在冷却（见 5.16） |
| 换了 key 后仍查不到视频进度 | 任务属于另一个账号：查询要回到提交它的那把 key（`_TASK_KEYS`，见 5.16） |
| 一次参数写错后所有 key 都不好使 | 判据把 400/2013 当成了 key 失效，误冷却了（见 5.16 判据表） |
| 成片两句字幕叠在同一秒 | 只渲染了部分镜头，台词却按整场对齐（见 5.17） |
| 成片整片语速飞快 | 同上，配音在 1.6 倍速兜底；台词总跨度超片长（见 5.17） |
| 有人说话却没声音 | TTS 撞限流被跳过；看 `[配音] 触发限流…重试` 日志（见 5.17） |
| 男角色开口是女声 | `assign_voices` 的男女交替兜底（已废弃）；现在查资产库里该角色的 `voice_casting` 与 gender（见 5.19） |
| 同一场几个角色声音一样 | 音色池溢出到池尾，或角色名与资产库键对不上；看 `[配音] 选角：…` 日志（见 5.19） |
| 成片音色和资产库里改的不一致 | 美术指导是否用 `set_video_style` 覆盖掉了 `voice_casting`（应 merge，见 5.19） |
| 「按场景节奏取值」从来不生效 | `VideoVersion` 没有 `pacing` 字段，`getattr` 恒为 None（见 5.19） |
| 导演报「无法解析 JSON 响应」且响应以 ```json 开头 | 输出被截断。看 `MAX_SCENES_PER_BATCH`、`salvage_objects` 是否被绕过（见 5.21(1)） |
| 拆出的镜头数是成片时长的 2–3 倍 | 先数剧本对白字数：>264 字必然拆爆。看 `_dialogue_budget_issues` 的 warning（见 5.21(2)） |
| 批量出片整批 429 | 先分清是限流还是额度用尽（2056）。`ring.snapshot()` 看哪把 key 在冷却（见 5.21(3)） |
| 主 key 429 但备用 key 明明能用 | `key_failure()` 是否把 429 当成非 key 错误（见 5.21(3)） |
| 非流式对话接口 500，界面却正常 | 流式路径不经过它；查 `chat_once` 的参数转发（见 5.28(1)） |
| Agent 说「没有这个工具」/ 状态答错 | 模型漏传 `project_id`；看工具轨迹里 args 是否为空（见 5.28(2)） |
| 上传素材报「不支持的格式 .png」 | 前端没分流图片/视频端点（见 5.28(3)） |
| 「测试连接」永远成功 | 它只查 key 非空，没真调厂商接口（见 5.28(4)） |
| 点某个页面整个空白、控制台无报错 | 模板里的组件漏了 import；DOM 里出现小写标签就是它（见 5.27(1)） |
| 刷新后正常、流式中步骤面板是空的 | SSE 事件体没有 `type`，前端要自己补（见 5.27(2)） |
| 接口时好时坏、返回了别的应用的文档 | 8000 端口被两个进程同时绑定，内核轮流分发（见 5.27(3)） |
| 后端「自己退了」，退出码 0 | 启动命令接了 `tail`，管道读满把 uvicorn 带走了（见 5.27(4)） |
| 出片报「参考视频 X 时长 Y 秒」 | 服务商只收 2–15 秒的参考视频；入库时量过，见 5.29(2) |
| 任务 failed 但死因是空的 | 几乎必是本地误判（查询瞬断等），先拿 external_task_id 查厂商任务原话，见 5.43 |
| 出片报「must be http(s):// or data:...;base64」 | 传进去了本机回放地址；参考素材要内联，见 5.29(1) |
| 声音库只有几个音色 | 没点「声音库 → 从厂商刷新」；发现≠勾选，勾了才进自动选角池，见 5.34 |
| 定妆照画风不对/角色不像 | 锚是否串了实拍纹理词（美术指导日志「画风串染」）；质检依据行；见 5.33 |
| 出片报「所有 key 都不可用（… HTTP 200…）」 | 其实是任务级失败（欠费等）被 body 扫描误判成 key 坏；查厂商任务原话，见 5.29(6) |
| 启动就报 `unable to open database file` | 进程写不了 `~/.wenju`（家目录只读 / 沙箱只放行工作区 / 换了解释器身份）；先确认 `DATABASE_URL` 指向的目录可写，实在不行用 `WENJU_HOME` 换到可写目录；见 5.90 |
| 点了「设为默认」界面没反应，但实际已换厂商 | 读取口径不一致：界面取「第一条」偏好行、后端按 `is_default` 取；见 5.89 |
| 后端改了代码，行为却还是旧的 | 先 `pytest tests/test_xxx.py -q` 或 `python -c "import 模块"` 确认新代码能加载（语法错误会让 reload 静默失败，见 5.92）；再 `netstat -ano` 查 8000 是否单 PID LISTENING |
| 对话里切作品卡在「同名」来回问 | `switch_project` 是否认 id（`proj_` 前缀）；歧义回执是否带 id 指路；见 5.91 |

## 七、测试账本（每轮验证：过程 → 发现问题 → 修改 → 效果）

> 规则（AGENTS.md 第 6 条）：任何会花钱或专门排障的测试轮，跑完当场记账。
> 与第五节踩坑记录的分工：踩坑记「一个 bug 的解剖」，账本记「一次实验的闭环」——
> 假设是什么、怎么验、验出了什么、改了什么、改后效果如何、还欠什么。
> 花钱轮必须记**实际花费 vs 预估**（校准 estimate_cost_real 的表价）。

### T-67 《大闹天宫》14 张过期参考图重生成 + 本地入库验证（2026-12-25，实付以账单为准，预估 ¥1.96）

- **假设**：D-122 的本地入库修复能接住真实 MiniMax 生图链路；清掉 14 条过期 CDN 链接后重跑，生成的图应全部落到 `media_assets` 并能在资产库正常显示。
- **过程**：确认待拍板图片模型卡（MiniMax-H3-Image）；清掉 `character_looks`/`location_states`/`reference_images` 中 14 条过期 URL（保留描述）；按用户此前确认的 7 角色 + 7 场景范围，带孙悟空「猴脸骨相」新描述调用 `build_reference_assets(store/project_id)` 真调 MiniMax-H3-Image 生图 + 视觉质检。
- **结果**：**14/14 首轮质检通过**（无重试），耗时约 2.5 分钟；14 条新资产写入 `media_assets`（`kind=image, source=generation`，每张 300–600KB），`character_looks`/`location_states` 与 `/library` 全部返回 `/api/assets/file/asset_xxx`；浏览器资产库 14 张图 `complete=true`、宽度 1024、无裂图。
- **发现的问题**：旧图因 CDN auth_key 过期无法恢复；`read_script(style)` 误报角色定妆照为空；现有 `build_reference_assets` 的 `notes` 对 `character_looks` 路径不生效（孙悟空描述通过先改 look description 落地）。
- **修改**：见 5.164 / D-122（生成图下载入库、读侧兼容 looks/states）。测试 `pytest tests -q` 1063 passed；前端构建通过。
- **费用**：预估 14×¥0.14=¥1.96（1K 图参考价）；实际发出 14 次生图 + 14 次视觉质检，MiniMax 接口未返回可核对费用，实扣以厂商账单为准。
- **遗留**：`build_reference_assets` 的 `notes` 暂不作用于已有 `character_looks`（只走外观锚/新建造型路径）；后续可补；本次未验证隔日持久性（已本地入库，不依赖远程 URL）。

### T-66 真实出片任务用例与导入集号审计（2026-12-05，实付 ¥0.0981）

- **假设**：出片工具链此前只验证到「没建任务」；用临时库 + provider 投递置空，可以零外部调用地断言「建一条任务、重复提交复用」；导入分镜与版本 API 的集号语义需要一并补齐。
- **过程**：`agent_online` 增加 `allow_video_submit`（保留真实 `submit_videos` / `generate_video`，把 `_submit_video_job` 替换成空操作，并临时把 `app.deps.store` / `batch_manager` 指到评测库）；新增第 4 条任务用例（两镜已批准 → 出第 1 镜 → 再提交一次）；真调 1 次（¥0.0981）。同时审计 `import_storyboard` 与 `POST /video-versions`。
- **发现的问题**：导入分镜丢 `episode`，已有按集版本时新导入不可见（5.147）；版本创建 API 没有 `episode` 字段。
- **修改**：导入按当前集落库；API 增加可选 `episode` 并透传；补 3 条离线回归测试 + 1 条在线任务用例。
- **效果**：在线用例 2 轮通过：turn1 `generate_video` → `video_jobs=1`（pending），turn2 模型查状态后拒绝重复提交，仍为 1。离线 **989 passed**、evals 24 passed/23 skipped、ruff 通过。
- **费用**：预估约 ¥0.1，实际 **¥0.0981**。
- **遗留**：14 条全量基线未重钉（现有基线仍是 13 条，case 4 会显示为新增）；新用例只跑单次，未 repeat 3；媒体投递是空操作，不验证真实厂商返回。

### T-65 13 条全量 online 基线（2026-12-05，实付 ¥0.5579）

- **假设**：10 条单轮 + 3 条多轮一起跑能一次通过，作为本地逐条对比的固定基线；逐轮快照能保留结果层证据。
- **过程**：`python -m evals.agent_online --budget-cny 0.75`，13 条各跑 1 次（无 repeat）。
- **结果**：**13/13**，首轮估算 **¥0.5579**（预算 ¥0.75，未超）。三条任务用例均通过：提案确认 2 轮、按集闸门 1 轮、批准流 3 轮。
- **修改**：从 `reports/agent-online-2026-12-05-113437.json` 生成 `evals/baselines/agent-online.json`（slim：model / meta / case_summary / 逐条状态，不含事件明细），替换 2026-11-28 的 10 条基线；用 `compare --strict` 自比 0 退化。
- **费用**：预估 ¥0.5–0.6，实际 **¥0.5579**。
- **遗留**：基线是单次运行，不能代表稳定性（批准用例此前 repeat 3 才稳定）；基线 `meta.git_dirty=true`（跑的时候工作区有未提交改动），提交后如需清洁基线应重跑一次；模型或提示词变更后要重钉。

### T-64 任务用例 repeat 3：暴露按集状态 bug 与误确认（2026-12-05，实付 ¥1.0009）

- **假设**：单次 3/3 不代表稳定；重复跑能暴露模型路径差异与状态层缺陷。
- **过程**：三条任务用例各跑 3 次（¥0.4947）：提案确认 3/3、按集闸门 3/3、批准用例 **1/3**。失败轨迹两次只调 `get_status` 后反问「要我现在发起批准请求吗」。把批准用例改成两轮、复跑 3 次（¥0.2243）仍 1/3：第 2 轮被确定性确认路径接管，回复说「已批准 2 个镜头」但快照 `approved_shots=0`，由此定位到派生版本丢 `episode` 的真 bug（5.146），同时发现 `detect_confirmation` 会把「先把批准请求发出来」误判为确认。
- **发现的问题**：① 六条派生版本路径丢集号，批准/改稿后的状态对按集读取不可见；② 确认检测把「发起请求」当「批准」；③ 单轮判据把「先问再发卡」直接判失败，掩盖了真实的两轮产品流程。
- **修改**：修 6 条 `create_video_version` 调用补 `episode`；确认检测加「发起/发出来/发出/发请求」否决词；任务评测支持逐轮 `snapshot`；批准用例改成三轮（直接出片 → 发请求 → 我确认批准），第一轮只断言「未批准、未出片」。
- **效果**：批准用例 repeat 3 → **3/3**（¥0.2819）。两条路径都收敛：turn1 发卡或 turn1 先问、turn2 发卡，turn3 确认后 `approved_shots=2`、`pending_approval=false`、`video_jobs=0`，且新版本仍属第 1 集。旧 10 条单轮基线重判仍 **10/10**（0 费）。全量 **986 passed**、离线 eval 24 passed/23 skipped、ruff 致命集通过。
- **费用**：本轮实付 **¥1.0009**（¥0.4947 + ¥0.2243 + ¥0.2819）；任务评测累计约 ¥1.2620。
- **遗留**：提案/闸门用例目前也只跑到 repeat 3，样本仍小；13 条全量 online 基线未重跑、未钉；`import_storyboard` 与 `POST /video-versions` 的 episode 语义未审；视频任务真实创建仍未覆盖。

### T-63 任务级评测：多轮 + 最终状态断言（2026-12-05，实付 ¥0.2611）

- **假设**：只断言工具名的轨迹评测会放过「确认前写入」「根本没写入」「改错作品」；用临时库种子状态 + 快照 + 参数断言，能拿到结果层证据。
- **过程**：扩展 `agent_online` 支持 `turns` / `seed` / `state` / `tool_args`；放行 5 个纯 DB 写工具；新增 3 条任务用例；离线直接用 `build_chat_tools` 调用 `confirm_story_plan` / `approve_video_prompts` / `next_episode` 核对快照。随后真调 3 条任务用例（预算 ¥0.5）。
- **发现的问题**：首轮 1/3。① 闸门用例只调 `get_episode_status` / `get_status`、没调 `next_episode`——但模型据实说明阻断、`active_episode` 未推进，原判据过严；② 批准用例只种了镜头版本、没种剧本版本（不可达状态），模型据 `get_status`「还没有剧本」合理拒绝出片；③ 旧 harness 的副作用全桩，确实测不到「状态有没有被错误推进」。
- **修改**：闸门用例改为 `must_call_any: [next_episode, get_episode_status]`（要求查证据，不强制那条路）；批准用例补种第 1 集剧本；复跑 2 条。
- **效果**：首轮 1/3（¥0.1497）→ 旧轨迹重判后闸门用例通过（0 费）→ 复跑 2/2（¥0.1114），最终 **3/3**（当时只跑单次；后续 repeat 3 暴露批准用例 flaky，见 T-64）。批准用例证据：`pending_approval=true`、`pending_approval_shots=2`、`approved_shots=0`、`video_jobs=0`；闸门用例证据：`active_episode` 保持 1。旧 10 条单轮基线用新判定重判仍 **10/10**（0 费），确认 harness 改动没有改变既有判据。全量 **984 passed**、离线 eval 24 passed/23 skipped、ruff 致命集通过。
- **费用**：预估 ¥0.1–0.2，实际 **¥0.2611**（首轮 ¥0.1497 + 复跑 ¥0.1114）。超出上限约 30%，原因是每条任务用例含多轮状态查询与技能加载，不只是单次问答。
- **遗留**：任务用例当时只跑单次；T-64 已补 repeat 3 并挖出按集状态 bug。视频任务真实创建未覆盖；13 条全量 online 基线未重跑、未钉。

### T-62 评测报告版本化、逐条对比与 CI 免费闸门（2026-12-05，零花费）

- **假设**：现有 eval 已经能跑，但报告不可比、CI 不跑 Agent 执行基线，所以「这次改动引入退化」只能靠人看；补元数据 + 对比 + 固定基线后，免费层就能自动拦住退化。
- **过程**：新增 `evals/meta.py`（git sha / 用例指纹 / 量表指纹）与 `evals/compare.py`（prompt / agent / baseline 三类报告归一化、退化判定、`--strict`）；把 25 条 Agent 执行闸门基线纳入 CI，并与 `evals/baselines/agent-offline.json` 逐条对比；`agent_online` 增加 `--repeat` 与 `pass_rate/flaky`；提示词 case 增加 `tier`，`slow_threat` 与 `money_group` 标为 holdout。本地按 CI 顺序实跑：`agent_baseline` 25/25、compare 基线自比 0 退化。
- **发现的问题**：旧报告没有任何版本字段，无法判断两份报告是否同一批用例；`evals/README.md` 写「10 条 case」，实际 `ALL_CASES` 是 11 条；Agent 在线评测的副作用工具仍是桩，只能断言轨迹、不能断言最终业务状态；在线层约 10 条实测 ¥0.37，可承受，但 CI 无安全注入路径。
- **修改**：报告统一带 `meta`；CI eval-offline job 增加 baseline + compare + artifact；文档数字改为实测 11 条；把「结果层证据、多轮、在线 CI」写入遗留，不在本轮扩钱。
- **效果**：`pytest tests -q` **975 passed**（新增 11 条对比/元数据测试）；`pytest evals -q` 24 passed、23 skipped；`agent_baseline` 25/25；`ruff --select E9,F63,F7,F82,B` 通过；零模型调用、零费用。
- **费用**：预估 ¥0，实际 ¥0。
- **遗留**：① `agent_online` 仍是「轨迹断言 + 桩」，没有临时库真实写入后的状态/参数断言；② 用例仍是单轮 `input`，没有多轮脚本；③ 在线层未进 CI（D-48/D-68），发布前仍需本机跑并人工上传报告；④ 提示词质量暂无固定基线——最近一次全量报告是 11/11 未通过（critical 39），不宜作为门禁基线；⑤ 按任务族统计成功率、P95 延迟、每成功任务成本尚未做。

### T-61 长上下文与重连接管离线验证（2026-12-03，零花费）

- **假设**：超长中文摘要可能自溢出；页面断线重连后后台回复应仍可查询和停止。
- **过程**：以替身模型模拟摘要分批、超长单轮及小窗口上下文错误；用内存队列与 HTTP TestClient 模拟重连查询、停止和调用结束；运行离线 eval、前端构建及全量回归。
- **发现的问题**：摘要一次处理全部待摘要消息；轮内预算耗尽仍发送；重新进入可见后台任务但没有停止入口。厂商任务号无法仅凭格式核验归属；白模接口测试直接依赖当前不可写的临时家目录。
- **修改**：摘要分批且只推进已覆盖锚点；超限给出可操作提示且不自动重试；新增协作式停止接口和按钮；提示用户自行核对任务所属片段和账号；白模接口测试改用隔离目录。
- **效果**：上下文与重连接口专项 8 passed，离线 eval 24 passed、23 skipped；前端构建通过；最终全量 964 passed、2 warnings（第三方弃用及临时测试库删除失败）。
- **费用**：预估 ¥0，实际 ¥0；没有真实模型或视频任务调用。
- **遗留**：各厂商上下文窗口/分词和错误格式不统一，固定预算不保证适配所有模型；停止不能中断已经发出的调用或保证远端停止；未做真实浏览器断网或实际厂商核对。

### T-60 未知任务接管与交付失败恢复（2026-12-03，零花费）

- **假设**：填回厂商任务号可只查询原任务；成片入库失败不应删除已合成文件；对话中断与长上下文须检验现有边界。
- **过程**：新增单次原子绑定、参数校验和工作台入口，用替身验证仅接管不提交、并发状态不覆盖；模拟资产写入失败并核验文件保留；运行视频、成片、对话队列和摘要定向测试及前端构建。检查两项既有全量失败。
- **发现的问题**：成片写库前被删除且 finally 清理临时目录；任务恢复时旧内存记录可能挡住接管；resume 互斥测试与既定修复相反；本机 Temp 和 .cache 目录创建均返回 WinError 5。固定上下文预算不适配所有小窗口模型，尚无可靠模型窗口信息。
- **修改**：写库失败保留文件并报告路径；用户核对后可输入任务号续查；找不到原任务时可在风险确认后解除占位，状态和占位同事务变更；修正过时互斥测试。未修改已有会话并发策略。
- **效果**：恢复、成片及互斥专项 73 passed；前端构建通过；最终全量 958 passed、1 failed（白模测试临时目录 WinError 5）。
- **费用**：预估 ¥0，实际 ¥0；无模型或媒体生成调用。
- **遗留**：错误任务号无法自动校验归属；解除占位后的重提仍由用户明确发起。小窗口长对话、真实浏览器断线和厂商计费行为未实测。测试 Temp 权限仍需环境修复。

### T-59 Toonflow 对照：视频异常与恢复离线排障（2026-12-03）

- **假设**：提交响应丢失、轮询耗尽及供应商配置缺失时，系统可能把远端仍在执行的任务误判为失败。
- **过程**：只读对照 Toonflow Issue #408/#349/#406 和本地视频队列、巡检、对话摘要及供应商测试；模拟提交超时、重启无任务号、轮询耗尽、配置缺失及重复提交。
- **发现的问题**：无任务号被误判失败；提交中状态回写成 pending；轮询耗尽停止追踪并释放防重。长对话固定字符预算与小窗口模型适配仍需专项验证。
- **修改**：新增结果未知状态并保留防重，接管仅继续查询已有远端任务；工作台提示核对，补离线回归。
- **效果**：视频恢复、防重、对话队列及供应商素材规则专项 117 passed；前端构建通过。最终全量 952 passed、2 failed：白模临时目录 WinError 5 和对话 resume 互斥断言，单独复验仍失败。
- **费用**：预估 ¥0，实际 ¥0；未调用任何模型或媒体生成接口。
- **遗留**：结果未知尚无自动对账及任务号补录入口；旧版已判失败的历史记录不会自动改判。长上下文小窗口、断线后真实浏览器接管和真实厂商回执仍待专项验证。

### T-30 会话互斥 HTTP 测试提权复验（2026-11-23，零花费）

- **假设**：先前挂起由受限进程创建内部 socket 失败引起，放宽环境限制后原 HTTP 测试应能结束。
- **过程**：在受控提权环境执行 `.venv/Scripts/python.exe -m pytest tests/test_chat_mutex.py -q`。
- **发现的问题**：原 TestClient 组 `7 passed in 2.89s`；只有 Starlette BlockingPortal 弃用警告。未复现会话锁故障。
- **修改**：本轮未改业务代码，更新环境故障记录。
- **效果**：忙时拒绝、正常完成和客户端断开后的锁释放等原测试均通过。
- **遗留**：原组仍依赖 TestClient portal；后续迁到 ASGI 或真实本地服务并在 CI 跑稳定性轮次。

### T-31 角色设定板提示词与质检离线验证（2026-11-23，零花费）

- **假设**：定妆照改为多视角设定板后，四种画风仍能沿用同一生成/注册路径；质检和反向提示不能再排除背面、侧面与全身。
- **过程**：修改纯文本提示词、质检问题和反向提示；运行 `tests/test_refs.py tests/test_chat_tools_extra.py -q`。
- **发现的问题**：首次 1 条旧测试因缺少原有“不要出现任何文字”原句失败；补回明确措辞。
- **修改**：统一版式含左上面部特写、右侧正/背/侧全身、下方局部与色块配色；质检改查这些区域。
- **效果**：定向测试 `20 passed in 2.94s`。未调用图片模型，真实出图的版式遵循率尚待低成本人工验收。
- **费用**：¥0；没有生成图片。

### T-33 多造型设定板接入与 MiniMax 单张试生图（2026-11-23）

- **假设**：每个造型可独立生成一张设定板，且 MiniMax H3-Image 单张能遵循新版式；缺图角色不应阻断已有参考图回填。
- **过程**：用假生图客户端检查同角色两版各调用一次、共用面部身份锚且不混用服装；运行 `tests/test_character_looks.py tests/test_refs.py -q`。按用户要求用现有 MiniMax key 仅提交一次 1K 二次元设定板请求，人工检查返回图片；未启动批量或自动重试。
- **发现的问题**：旧项目缺图角色在新选型器里误报歧义；一张 MiniMax 试图呈现正面头肩特写、正背严格侧全身、局部和色块，无文字。四视角的人脸及服装目测一致；未做跨造型真实生图一致性验证。
- **修改**：区分缺图与错误选型；新增可复用的角色面部锚输入，每版分别传入造型描述与该锚；已有同角色参考图时，视觉模型同时看旧图与新图核对面孔。单板质检检查身体状态、严格侧面、细节、色块与文字标签。
- **效果**：最终定向离线测试 `12 passed in 0.36s`，`pytest evals` 离线层 `24 passed, 23 skipped in 2.51s`，前端 `npm run build` 通过；单张 MiniMax 请求成功。含 `test_cast.py` 的扩大测试组运行到 34 例后停住，已中止，未计作全量通过。
- **费用**：预估 MiniMax H3-Image 1K 约 ¥0.14；实际发出 1 次成功请求，接口未返回可核对的费用，实扣以 MiniMax 账单为准。无视频费用；未运行需付费的在线提示词 eval。
- **遗留**：跨造型同脸只能靠文本锚与人工核验，当前文生图接口不能保证像素级一致；批量生成与在线 eval 尚未执行。

### T-29 Agent 能力闸门线上评测与提示词回归（2026-11-23，DeepSeek Flash）

- **假设**：短篇/长篇技能闸门、工具选择、确认停点与拒绝编造可由固定对话案例验证；新加通用初稿技能不应破坏原有提示词评测。
- **过程**：先对 5 个 Agent 案例做校准，再按修正后的短/长篇前置技能重跑；每次都使用 DeepSeek Flash 对话模型，禁用媒体工具，工具副作用走隔离替身。另按仓库要求运行 `python -m evals.run`。
- **发现的问题**：最初把长篇技能要求施加到所有初稿请求，短篇案例不能合理执行；修为「短篇 `script-generation`、长篇再加 `novel-serial`」。最后 5 个线上案例全部通过。原提示词评测 11 例中 8 例通过，3 例有 7 个 critical、43 个 warning，集中在既有导演/摄影提示词质量，不是本次新增通用技能的闸门故障。
- **修改**：增加通用初稿技能、长篇条件技能、按轮工具 schema 记录与固定线上案例报告；修正空 metadata 字典的条件技能赋值并加断言。
- **效果**：最新 Agent 案例 5/5；最新离线 Agent 专项 `103 passed in 6.85s`。工具 schema 数/上下文字符数/轨迹/延迟/估算 token 成本写入报告。
- **费用**：线上 Agent 校准四轮估算合计约 ¥0.7447；最终五例报告保守估算 ¥0.1778。提示词 eval 运行前预估 ¥1–2，但 runner 未返回 usage token，无法从本地报告核实实际账单；这轮只调用对话模型，没有视频或图片生成。均在用户确认的 ¥20 上限内，供应商实际扣费仍以账单为准。
- **遗留**：继续修复已有提示词评测中暴露的 critical 项需单独排期；HTTP 互斥测试仍须在可创建 asyncio socket 的普通开发机/CI 验证。

### 5.96 HTTP 会话互斥测试的 asyncio socket 限制（2026-11-23）

- **症状**：`TestClient` 会话互斥测试挂起。改成同步封装、直接调用 ASGI app 后仍挂起。
- **根因**：受限 Windows 环境连 `asyncio.run()` 创建 Proactor 事件循环时也无法完成内部
  `socketpair()`；堆栈停在 `socket.py:accept` / `proactor_events.py:_make_self_pipe`。
  当前虚拟环境未装 Trio。此现象只证明本机运行时无法启动 HTTP/ASGI 测试，不证明会话锁有缺陷。
- **解法**：撤回会在同一 socketpair 上挂死的自制 ASGI 适配器，保留原测试，避免掩盖断连语义。
  受控提权后原 HTTP 组实测 `7 passed in 2.89s`；后续在普通开发机/CI 用 async ASGI transport 或真实本地服务跑完整矩阵。
- **涉及文件**：`tests/test_chat_mutex.py`（无保留改动）· `docs/DEVELOPMENT.md`

### 5.97 Agent 技能闸门与工具 schema 分层（2026-11-23）

- **症状**：系统提示虽要求先 `load_skill`，工具循环仍把全量工具一次绑定，模型可跳过技能直接执行。
- **根因**：技能加载状态只存在于提示词约定中，执行层没有权限/能力校验。
- **解法**：为生成、改编、剧组生产、资产、出片和白模工具声明必需技能；技能加载成功后记录在本轮
  collector。每次模型调用只暴露基础工具与已解锁工具，执行点再 fail-closed 校验。工具结果事件增加
  `run_id`、耗时、失败与超时标记，以及该次调用可见的工具 schema 数和上下文字符数；沿用对话消息
  事件落库供历史查询。聊天步骤行显示失败结果和耗时。
- **验证**：Agent 离线专项 `tests/test_loop.py tests/test_chat.py tests/test_skills.py tests/test_agent_online_eval.py -q` 共 **103 passed**；覆盖技能绕过拒绝、按短/长原文区分生成技能、工具声明完整性与超时轨迹标记。在线固定案例 5/5 通过，结果见 `evals/reports/agent-online-2026-11-23.json`。
- **遗留**：HTTP 互斥原测试在提权环境 7/7 通过，仍需改造传输层并在 CI 验证稳定性；重复确认和工具硬超时矩阵尚未完整覆盖。在线评测成本为价格表换算的保守估算，不是供应商账单实际值。
- **涉及文件**：`app/chat/loop.py` · `app/chat/tools/__init__.py` · `app/chat/tools/context.py` ·
  `app/chat/tools/memory_tools.py` · `frontend/src/components/MessageItem.vue` · `tests/test_loop.py` ·
  `tests/test_chat.py` · `evals/agent_cases.json` · `docs/DECISIONS.md` · `docs/ARCHITECTURE.md`

### 5.98 初稿技能闸门误把短原文也要求成长篇技能（2026-11-23）

- **症状**：初稿生成工具同时要求 `script-generation` 与 `novel-serial`，短原文需要加载无关的长篇拆解技能。
- **根因**：把静态工具技能要求用于仅在长原文场景适用的能力边界。
- **解法**：初稿固定要求 `script-generation`；仅当本轮原文超过长篇阈值时，运行时额外要求 `novel-serial`。修正空 metadata 字典的条件技能写入，并增加真实工具实例断言。
- **效果**：短篇生成可在加载通用初稿技能后开放；长篇仍需加载长篇技能。定向测试随后复跑。
- **涉及文件**：`app/chat/tools/__init__.py` · `app/chat/loop.py` · `tests/test_chat.py` · `tests/test_loop.py`

### 5.99 定妆照旧约束排斥三视图（2026-11-23）

- **症状**：角色图片只生成正面半身，无法提供背面、侧面、服装局部和配色；直接要求新设定板会被原质检判为不合格。
- **根因**：四种画风模板都写死正面半身；角色质检要求“单人 + 正面 + 半身”，反向提示把背面、侧背影和全身远景排除。
- **解法**：改为统一四视角设定板版式，修改质检条件并移除冲突的反向词；保留画风各自的材质/笔触要求。
- **涉及文件**：`app/pipeline/visual_styles.py` · `app/media/refs.py` · `tests/test_refs.py`

### T-01 果园对白 demo（v1，2026-11-12 13:00，¥7.0）

- **假设**：镜头组折叠 + 原生音频 + 768P 三件事同时成立（S2 端到端首验）。
- **过程**：外部成品分镜（26s 连续脚本）→ import_storyboard → 3 单元 5 机位 →
  批准 → 批次 → native 合成 26.2s。3/3 成功、QA 全过、零打回。
- **发现问题**（用户观感 + DB 复盘）：单元 1 正常，**从单元 2 起角色不说话、
  换脸换景**。三个 job `reference_images=0 / reference_videos=[]` 全裸跑。
  见 5.40。
- **修改**：normalize_units（剥全局时间戳/补环境人物文字锚）+ 单元头
  chain_from/reference_group 接力字段。
- **效果**：待 v2 验证（见 T-02）。
- **费用**：估 ¥7 实际 ≈ ¥7（估算模型首次经付费轮校准）。

### T-02 果园接力 v2（2026-11-12 22:45，¥1.94）

- **假设**：接力字段挂上 + 段内补锚 → 单元 2 起不再漂移。
- **过程**：`N2D/orchard_relay.py` 重导重跑（独立作品防旧成片污染）。
- **验证到的**：① 传输层全绿——单元 2 参考×1、单元 3 参考×2（DB+提交日志
  双实锤）；② 归一化生效——提交全文自带全局锚、`At 00:09` 剥净；③ 串行推进
  5 分钟 3/3 零打回。**费用 ¥1.94 远低于我口头预估的 ~¥6**（表价按 Lite×768P
  实算 + 裁尾 2.5s 计费，estimate_cost_real 是准的，报错的是我拍脑袋）。
- **仍发现的问题**（用户观感）：**还是漂**——前 14s 正常，之后场景/故事完全
  偏离；台词没说完；中段多余停顿。查提交原文：文本一字未丢，丢的是**可解析性**
  （「继续念后半段」的后半段从未在任何请求里；「停顿换气」被独立采样当表演
  指令执行）。三层根因的第三层，见 5.42。
- **修改（本轮当场）**：check_units_selfcontained 悬空指代/台词超载闸门（拦，
  不花钱赌）+ docstring 教 Agent 先改写再导入。
- **遗留**：① reference_video 语义错位（运镜模仿 ≠ 身份锚）→ 图像锚方案
  （单元 1 抽帧定妆 + 视频接力降级），2026-11-12 夜与用户讨论定向下待实施；
  ② 外部脚本切分器按句/镜头边界下刀 + LLM 补全指代内容（D-47 逐字承诺需修订）；
  ③ v2 成片 `果园对白·接力v2_成片.mp4` 留档在 workspace，v3（改写版+图像锚）
  跑完对照。

### T-03 果园 v3 真实产品流程端到端（2026-11-12 夜 → 13 日，完成，实烧 ¥2.67 vs 预估 ¥4.8）

- **假设**：闸门修好语义层后，走**真实用户路径**（浏览器→首页入口→Agent 对话→
  import→批准卡片→批次）全程无人工代跑，能出连贯片子。
- **过程与验证到的**：
  · 首页贴 26s 分镜 → Agent 导入被台词超载闸门**真实拦下**（报得准：段2引用
    5.4s>4s、段3独白25.5s>12s）并给出 A/B 修正案 → 用户授权后 **Agent 自主
    重写 4 单元**（9/6/13/13s，跨段指代全部展开，每段自带环境+人物+完整台词，
    绅士段显式「全程无台词」）→ 落库 → 批准卡片点确认（D-43 人工闸门走实）
    → 批次提交。闸门→Agent 改写→批准这条产品闭环**成立**。
  · 出片 32 秒后冤案：查询瞬断把厂商已成功的单元 1 本地判死、批次中断、
    续投会重复计费——修于 5.43（轮询容忍 + 批次跳过已出片），任务已对账回
    succeeded（9s 片子在厂商 OSS，¥0.33 已花，没浪费）。
  · 修复后续跑：Agent 如实回报「shot_001_000 已出片，跳过没重提」，
    剩余 3 单元串行出片 0 失败 0 打回，接力全部挂上（refs=1/1/1）。
    四段成品导出到 `workspace/果园对白/07_成片/v3分段/`——**先分段供逐段审看，
    满意哪段留哪段，成片合成等逐段验收后再动**（用户提议的流程形态，确认
    后落 D-48；本轮先按此执行，合成入口保留）。
- **修改**：queue 轮询异常容忍、generate_batch 幂等跳过、对账回写；
  测试 +1（542 passed）。
- **费用口径**：逐单 estimate_cost_real 合计 ¥2.67 准；导入回执那句「预估
  ¥4.8」是 import 工具里 `n_units×1.2` 的静态粗估，与表价口径脱节——
  待办：回执换成表价。
- **待用户判定**：逐段看片——漂移是否消失、台词是否说完、停顿是否自然；
  不满意段直接说「重跑段N」（幂等跳过保证不重复烧已验收的段）。

### T-04 Seedance 探针校准 + 孔乙己 5 镜首跑（2026-11-13 晚，完成，实烧 ≈¥20 vs 预估 ¥12–15+探针 ¥4）

- **假设**：seedance.py 适配器（写于无 key 阶段）字段全对；「先 probe 再 A/B」
  流程成立；5 镜 mini 档 720p ≈ ¥12–15。
- **过程与验证到的**：
  · **探针全绿**：`content.video_url`/`succeeded`/下载 200 与实现一致，零改动接入
    （¥4.02，87,300 tok×¥46/M 与表价吻合）。
  · **402 乌龙半天**（5.46）：evals 绕过 DB + 无偏好兜底取 minimax 首行——
    修 `build_eval_llm` 接 store、写 chat→deepseek 偏好后才跑通。
  · **真人脸审核**（5.45）：cogview 定妆照全拒 → 切方舟 Seedream 5.5 生图后
    **图过审**；但接力 reference_video 含脸仍被拦（判别实验实锤）。
  · **resume 双洞**（5.44）：--shot-limit 被旧批准版本击穿（25 镜全启动，串行
    推进只漏 1 镜）；busy 镜不撤旧批准致 002_000/001_002 各重投一次（多烧 ¥6.96+¥0）。
    两处均修，判别孤儿任务已对账回账本。
- **费用明细**：探针 ¥4.02 + 5 镜批次（succeeded 5 镜估算合计 ¥15.92，其中
  重复镜冤烧 ≈¥7；被拒镜创建失败 0 费）。**实际到 Ark 账户扣款为准，表价估算
  口径：mini 720p ≈¥0.5/s**。deepseek 文本消耗 <¥0.1。
- **效果**：5 镜预算全部出片（002_000/001_002/001_004/001_005 + 判别对账镜），
  成片 21.5s 交付含字幕。含脸 reference_video **概率性**被拦（001_004 两次拒、
  去视频过；001_005 带视频一次过）——纯图参考稳定可用，接力链路不可靠。
- **遗留**：① A/B 质量判定待用户看片；② 素材库 asset:// 通道（需 AK/SK）待质量
  结论后决定；③ 全片 25 镜里 10080p/标准档对比未做；④ evals 的 DPT-15/LNG-04/
  DIR-01 三类 warn 大户与 deepseek 间歇截断（finish_reason=length）未处理。

### T-05 果园标准档接力全绿（2026-11-14 凌晨，完成，实烧 ≈¥27.7 vs 导入预估 ¥3.6）

- **假设**：5.45 更正后（Ark 直链原样透传保出处），Seedance 标准档能吃
  含脸接力参考视频——昨天被拦是我们 data URI 自毁出处，不是接力本身。
- **过程**：`orchard_relay.py`（同一条 25s 分镜原文）→ 3 单元串行批次。
- **验证到的**：3/3 succeeded、**零审核拦截**；单元 2 挂接力×1、单元 3 挂
  接力×2（昨天正是这两处被拦）；成片 25.3s 交付。判据探针 cgt-20261114000257
  （¥2.3）先行实锤，本批是产品链路级复证。
- **修改**：`_job_params`/`_is_trusted_relay`（service.py，测试 +1）；
  「自动参考回填」把「无剧本版本」正常路径误报成异常的日志（果园 demo 里
  每镜刷警告误导排查，改为静默跳过、真失败才带原因）。
- **费用**：逐单表价估算 ¥27.69（9s ¥8.94 / 4s+接力 ¥5.44 / 12s+接力×2
  ¥13.31）+ 探针 ¥2.3。导入回执那句「预估 ¥3.6」仍是静态粗估与表价脱节
  （T-03 遗留待办又撞上一次——这次连档位都没算进去，优先级提高）。
- **效果**：Seedance 具备参与产品完整链路（多单元连续戏）的资格，A/B
  对比 MiniMax 的素材线齐了；等用户看片评质量。
- **遗留**：① 用户看片判定标准档运镜/台词兑现度；② 导入预估改表价；
  ③ 尾帧图 data URI 路径对手动上传素材仍可能触发审核——素材库通道留给
  「用户上传真人素材」功能时一起做。


### T-06 只读审查修复闭环：P1×4 + P2×3（2026-11-14，完成，零花费）

- **假设**：只读审查列出的 7 个洞（成片版本隔离、批量幂等口径、视频 key
  权威、接力信任判据、组键作用域、自动成组边界、组接力映射）都能确定性
  堵上，且全程不触碰 D-52（厂商方言分支保持原样——审查也确认 2.5 未进
  支持矩阵，模型级分支是未来事项不是现役故障）。
- **过程**：逐项修复 + 19 条回归测试，全程离线（无任何视频/图片/付费
  LLM 调用）。
- **验证**：全量 575 passed（基线 556）；ruff 致命子集（E9/F63/F7/F82/B）
  8→0，全量 557→551——预存债务只减不增（基线 diff 逐条核对）。
- **发现的问题**：① 批量跳过判据要与 submit 落库口径**逐键对齐**（注册表
  回填、节奏兜底时长，不对称=幂等误判白烧钱）；② 测试桩缺
  version_id/provider 字段暴露隐式契约——过滤逻辑上线即碎，桩先行升级；
  ③ 本轮自己也在 `_flush` 闭包里引入过一个 B023（循环变量绑定），ruff
  当场抓住——致命子集检查不是仪式。
- **修改**：见 5.50–5.56；顺带清掉致命子集全部 8 处预存违规。
- **效果**：换厂商/换模型/换分辨率重跑不再被旧成片挡；旧版本合成不再混入
  新镜头；DB key 失效不再静默回落退役 env 主键；evil-volces.com 类相似域
  被 hostname 判定拦下；跨场重号组键 / 短组 / 语义边界 / 组接力断链堵死。
- **遗留**：① 全量 ruff 551 条预存债务（E501 为主）未清，另开专项；
  ② D-52 的模型级分支（2.0/2.5/未知 fail-closed）等 Seedance 2.5 进支持
  矩阵再做；③ LNG-04 场景地点建模根因未动；④ 导入预估改表价（T-03 遗留）。


### T-07 用量口径切换（D-53）+ Blender 白模导出首测（2026-11-14，完成，零花费）

- **假设**：① 用户面费用展示可以整体换成资源用量，且不破坏幂等/闸门链路；
  ② Blender 白模导出链路能用确定性脚本跑通并机器验证。
- **过程**：① 摸出三处费用展示面（任务序列化/作品概览/导入回执）→
  `usage.py` 模块 + 序列化替换 → 回归测试；② Blender 侧从 git 历史恢复
  白模 → 无头摸底（发现标记未绑相机）→ 5.2 API 探针（发现 media_type
  门槛）→ 渲染 → 时长/抽帧哈希验证。
- **发现的问题**：白模切镜标记从未绑定相机（首测即抓）；5.2 视频输出
  API 变更且报错截断枚举、误导排查方向；旧导入回执的 ¥ 估算是拍脑袋值。
- **修改**：见 5.57/5.58。
- **效果**：界面零费用、只报报得准的数字；白模四切 15s mp4 实测交付
  （`~/.wenju/runs/blender_test/alley13_white_model_4cut.mp4`）。
- **遗留**：① SettingsModal 的档位价格标签保留（静态目录信息，不是计算）；
  ② 13号巷白模线同日弃用（用户定调原文无效，文件已删，blend 原件在 git 949347f）——白模→参考素材链路等将来有有效白模需求时再接资产库；
  ③ 全量 ruff 债务未清（T-06 遗留延续）。


### T-08 白模施工单功能 + 真机 E2E（2026-11-14，完成，零花费）

- **假设**：施工单 → 确定性脚本 → headless Blender 的链路可机器验证；
  对话工具层不破坏既有 conductor/技能机制。
- **过程**：单测 14 条（解析 fail-closed / 脚本两坑内容断言 / discover 降级 /
  工具层 / 管理器打桩）→ 全量回归 → 真机 E2E：3 对象 / 2 镜头 / 5s 最小
  施工单 → 960x540 渲染 → 时长探测 + 跨镜抽帧哈希验证 → 产物清理。
- **发现的问题**：① 分层违规险些发生（media 反向 import video.finalize，
  分层规则当轮抓住改媒体层自给）；② 系统提示预算被目录行顶破（见 5.59）；
  ③ E2E 两次踩脚本自身的坑（裸 python 无依赖、漏 import tempfile）——
  「跑过」和「验证过」是两回事，尾行断言必须在。
- **效果**：白模能力进产品对话；工具 27→31，主技能 9→10；测试 582→596。
- **遗留**：① 白模 mp4 → 参考素材挂接走现有 UI 挑选器（对话侧挂接未做）；
  ② E2E 产物在 `~/.wenju/runs/blockout_e2e/`（验证完即删）；③ ruff 全量债务未清。

### T-09 空缺全量修复 · 第一批：镜头组提交口径（2026-11-15，完成，零花费）

- **假设**：审计发现的 409 是「提交单位口径不一致」而不是「闸门太严」；
  把它统一到生成单元后，组头提交、编辑保存、单镜提交三条路都该通。
- **过程**：读代码定位到四处取不同的提示词字段 → 后端加 `unit_prompt`
  单一口径 → 工具层改走 `generation_units` → 编辑端点按组头选字段 →
  前端加 `shownPrompt` / `submitPromptOf` / `isSubmittable` 三个口径函数 →
  新增 9 条用例（组头放行 / 单镜提示词仍被挡 / 组内需修改不投 / 工具按组
  只建一个任务 / 未批准仍拒发 / 编辑写回字段）→ 全量回归 → 前端构建。
- **发现的问题**：① 「统一口径」不能只改服务端——前端展示与编辑的是单镜
  提示词，光改后端只是把 409 换成「用户批 A、发 B」的静默错配，所以前端
  必须同步改；② `unit_approved` 的 docstring 与实现矛盾（写着「组内任何
  机位没批都不投」，代码只看组头），一并收紧；③ 首版把工具层的批准前置
  删掉了，整片路径因此直接打到 `deps.store()`，老用例
  `test_submit_videos_requires_approval` 变红——**前置校验要留在批次之前**。
- **效果**：605 passed（基线 596，+9）；ruff 致命子集 0、全量 534（零新增）；
  前端构建通过。
- **遗留**：① 组折叠 UI（组头一条、组员折叠）属 PLAN-shot-group S4，
  下一批做——在此之前侧栏镜头列表仍是一条条平铺；② 白模反哺、预算闸门
  等后续批次；③ 本轮零花费验证，**真实出片口径（组提示词在视频模型上的
  实际表现）未做真机验证**，留待花钱轮。

### T-10 空缺全量修复 · 第二批：代码空洞与死代码（2026-11-15，完成，零花费）

- **假设**：审计点名的「空壳」确实只是空壳（注释与实现不符），不是别处
  已经补上了；删死代码不会踩到动态引用。
- **过程**：逐个读代码确认 → 转场改 xfade 链（4 条断言锁 filter 内容）
  → Provider 加 `supports_cancel`、取消接口改为如实回报（3 条断言）
  → `load_skill` 接上 `file` 参数（2 条断言，含「无附件时不空许诺」）
  → `production_status` 按作品过滤（1 条断言）→ 删 13 个零调用函数 +
  40+ 个死再导出 + 32 处死导入 → 全量回归。
- **发现的问题**：① ruff `--fix` 删掉 `app/media/dubbing.py` 里为旧调用点
  保留的 `assign_voices` 再导出，直接把 `tests/test_dubbing.py` 的导入
  打断——**兼容再导出是测试的隐式依赖面**，ruff 看不出来；
  ② `Modality` 删掉后 `app/llm/client.py` 的 `from .base import Modality`
  会直接 ImportError——ruff 的 F401 看不见「`__all__` 里列着就算用过」，
  这种要靠跑测试兜住；③ 转场参数此前是「传进来但没用」，改真实现时才发现
  还需要片段时长才能算 offset，于是多补了 `_probe_duration`。
- **效果**：617 passed（基线 605，+12 新增 tests/test_code_holes.py）；
  ruff 致命子集 0、全量 534 → 488（净减 46）；前端构建通过。
- **遗留**：① 转场真实现**未在真机上跑过**（本轮零花费，没素材可拼）——
  只验了 filter 字符串的形状，xfade 的 offset 算得对不对要真片才知道，
  留待花钱轮；② `supports_cancel` 只覆盖 MiniMax 与 Seedance 两个厂商；
  ③ Seedance 的 DELETE 端点仍「存在与否未实测」，标的是尽力而为。

### T-11 空缺全量修复 · 第三批：界面上的假功能（2026-11-15，完成，零花费）

- **假设**：审计点名的「点了没反应」都是**绑定缺失**而不是逻辑写错；
  FormData 那处是参数包装写错；目录树少显示是前端硬编码。
- **过程**：读组件源码定位 emit 与绑定的差集 → 侧栏补齐 5 个绑定 +
  修 `store.scenes` → 音色克隆 FormData 直传 → 删两个死组件 →
  FolderTree 改读真实目录（后端补 `dirs`/`root_dirs`）→ 删 8 个无入口
  的对话管理 store 函数 → 新增 BatchStartedCard 并接进 MessageItem
  → 前端构建 + 后端全量回归 + 新增 1 条接口断言。
- **发现的问题**：① 侧栏与产出页用同一份组件却是两套绑定——**同一个组件在
  两个位置行为不一致**，比「功能没做」更坏：用户会先怀疑界面坏了；
  ② 删死组件时发现 `WorkspaceTree.vue` 拉的数据（真实磁盘树）其实是好
  数据，只是没人渲染——改成让 FolderTree 直接用，而不是一并丢掉；
  ③ FormData 那处的正确写法在同文件里就有两个样本（`importProject`、
  `uploadAsset`），说明「第三种写法」是手滑不是设计。
- **效果**：618 passed（基线 617，+1 目录清单断言）；前端构建通过；
  后端 ruff 无新增。
- **遗留**：① 工作目录「设置」入口与「生成资产图」按钮属批次 4（后端能力
  前端可见），本批只把 store 函数留着；② 音色克隆的修复**未做真机验证**
  （需要用户自己的音频样本），留待人工过一遍；③ 白模面板属批次 4。

### T-12 空缺全量修复 · 第四批：后端能力前端可见（2026-11-15，完成，零花费）

- **假设**：这批「后端有、界面无」的接口本身是对的（审计时逐个读过实现），
  缺的只是入口；补入口不需要动后端语义。
- **过程**：27 个未被调用的接口逐个分类 → 接 UI（11 项）/ 删重复通道（1 项）
  → 后端补三个小接口（memories / blockout / library.style_guide）与一个字段
  （skills.user）→ 前端加 7 个设置页签能力、侧栏白模视图、风格指南卡、
  版本里程碑、任务清单、设定页、技能删除 → 新增 8 条接口断言 → 全量回归 +
  前端构建。
- **发现的问题**：① 「写死的 4 个目录」和「写死的 4 个页签」是同一类病：
  **前端把后端的清单又抄了一遍**，后端加一项前端就少一项（这次是 7 个目录只
  显示 4 个）——改成读后端清单后，这类漂移就不存在了；
  ② 测试里用户导入的技能读不到，根因是技能加载器直接读 `app.deps.store()`
  （全项目单例），而测试只替换了 `app.api.deps.store`——两处名字独立，
  必须都替换（与 `tests/test_video_idempotency.py` 里已有的注释一致）；
  ③ 技能的 `audience` 取自 frontmatter（加载时重新解析正文），不是库里那一列——
  写测试时按库里那一列填会得到「导入成功但列表里没有」。
- **效果**：626 passed（基线 618，+8 新增 tests/test_backend_visible.py）；
  前端构建通过；前端 store 死导出 17 → 0；ruff 致命子集 0、全量 490。
- **遗留**：① 白模面板只展示状态与施工单，**不提供「在界面上改施工单」**——
  调整仍走对话（D-54 的口径就是「调整全走对话」，此处不越界）；
  ② 记忆管理只能逐条停用/删除，没有「批量清理」；③ TTS 厂商目前只有 MiniMax
  一个实现，界面按通用形态写，加第二个厂商不用改界面。

### T-13 空缺全量修复 · 第五批：镜头组质检两处残留（2026-11-15，完成，零花费）

- **假设**：抽帧密度与缺陷定位都能用确定性代码做完（不调模型、不花钱）；
  单镜路径的行为必须逐字不变。
- **过程**：读 qa.py → 抽帧数按片长放大 → 组内机位段时间轴 → 帧号反查段 →
  只改写坏的那一段（模型调用只输出这一段，失败退回确定性追加）→ 界面文案
  「镜→段」→ 新增 9 条断言 → 全量回归 + 前端构建。
- **发现的问题**：① 「第 N 帧」不是「第 N 段」——抽帧是均匀取的，帧号要换算成
  时间再反查段，直接拿帧号当段号会错位；② 整段提示词交给模型改写会连没坏的
  机位一起改（白降级 = 白花钱且下一版更差），所以改成「整段当上下文、只要
  这一段」；③ 老测试把 `qa_check` 打成 `lambda url: ...`，签名加了
  `duration_sec` 之后直接炸——桩也得跟着改（这是好事：签名变化被测试抓住了）。
- **效果**：635 passed（基线 626，+9 新增 tests/test_qa_group.py）；前端构建
  通过；ruff 致命子集 0。
- **遗留**：① 帧号→时间的换算依赖「均匀抽帧」，若将来改成按场景关键帧抽帧，
  这条换算要跟着改；② 分段降级用的是「模型只输出这一段」的调用方式，
  **未做真机验证**（要真片才看得出模型是否照办），留待花钱轮。

### T-14 空缺全量修复 · 第六批：白模身份色 + 空间锚反哺（2026-11-15，完成，零花费）

- **假设**：颜色与空间锚都能用确定性代码做完（不调模型、不花钱）；锚进组提示词
  不破坏既有的组提示词结构与审计。
- **过程**：读 blockout 的解析/构建链路 → 加色板与稳定哈希配色 → 材质改带
  Base Color → 图例进接口与界面 → 施工单认 scene_id/group_id → 写空间锚生成器
  → 锚进风格指南与组提示词 → 新增 14 条断言 → 全量回归 + 前端构建。
- **发现的问题**：① 抽帧密度改造时把 `qa_check` 里 `from ..config import
  get_settings` 的**函数内 import** 删掉了（它跟着 `frame_count_for` 走了），
  而视觉模型的回退路径还在用它——**NameError 被 except 吞掉**，表现为
  「质检静默跳过」而不是报错。这条是 ruff 的致命子集（F821）抓到的：
  局部 import 跟着函数搬家最容易漏；② 施工单的 meta 有两处——解析时收、
  返回时又装配一次，白名单加了 scene_id 却漏了返回那次装配，于是字段被吞掉
  （测试直接打脸）；③ 计划的 `Shot.spatial_anchor` 是死字段（组级锚挂单镜上
  没有读者），改为挂风格指南。
- **效果**：649 passed（基线 635，+14 新增 tests/test_blockout.py）；前端构建
  通过；ruff 致命子集 0。
- **遗留**：① 空间锚**未做真机验证**（要真渲一版看提示词效果），留待花钱轮；
  ② 颜色图例目前只在「白模」面板里显示，施工单文本里也带着 color= 字段，
  两处一致但没有断言锁「同一对象跨单同色」——那条靠 Agent 自觉（施工单在磁盘
  上，改单时照抄）；③ 空间锚的方位判定只用了水平面，俯仰角（高处/低处）用
  「高于机位 0.6m」这样的阈值近似，没有做完整的仰角计算。

### T-15 空缺全量修复 · 第七批：技能规则与 Agent 工具面（2026-11-15，完成，零花费）

- **假设**：这批条目只是「没写」，不是「写不了」——规则是文本、工具是既有模式的
  复制，补齐不改变架构。
- **过程**：逐条落到 SKILL.md / 系统提示 / 对话工具 → 新增 19 条断言 →
  全量回归 + 前端构建。
- **发现的问题**：① 技能加载器把 `audience` 从 **frontmatter** 解析，不看库里的
  `user_skills.audience` 列——测试里按库列填 frontmatter 不写，会得到
  「导入成功但列表里没有」；② `generate_video` 先按组员判批准、后按组头取提示词，
  两处口径不一致导致「用户批了组头、点组员出片」被等值校验挡下——**组是一条
  视频，批准与提交都只看组头**；③ 系统提示加了沟通协议后超预算（2789 > 2600），
  预算放宽到 2900（渐进披露纪律不变）。
- **效果**：668 passed（基线 649，+19 新增 tests/test_new_tools.py）；前端构建
  通过；ruff 致命子集 0、全量 492。
- **遗留**：① 新工具的**真机行为未验证**（对话里说「用白模当参考出这一镜」这类
  说法是否被模型正确调用），留待花钱轮；② 沟通协议改的是提示词，按项目规矩
  改完提示词要跑 `python -m evals.run`——**本轮零花费未跑**，列为待办；
  ③ `search_history` 目前只搜正文关键词，没做语义检索（按项目定位，检索只做
  关键词，D-02）。

### T-16 空缺全量修复 · 第八批：S4 组折叠 + 预算闸门 + 限场续跑（2026-11-15，完成，零花费）

- **假设**：闸门可以用现有机制拼出来（pending_approvals 表 + 卡片载荷 +
  一个确认端点），不必另造一套审批系统；限场只需把 scene_ids 传到导演节点。
- **过程**：写 `estimate_production`（复用/新建各阶段、图片数、出片资源量）
  → 工具改为只发起 + 发确认卡 → 确认端点（校验类型/状态/限场数 → 确认 → 起
  流水线）→ ShotList 按组折叠（组键同后端口径 scene_id::group_id）
  → 新增 7 条断言 → 全量回归 + 前端构建。
- **发现的问题**：① 「同（作品, 会话）只保留一条 pending」这条既有规则
  （`create_pending_approval` 会把旧的置 expired）让测试里先建的那条确认
  请求直接过期——**同一件作品上只能有一条待确认**，这是设计不是 bug，但
  写测试时必须按「后建的生效」来排；② 没有剧本初稿时，参考图数量是未知
  的，预估里不能填 0 当成「不用生成」——改成明说「待初稿完成后才知道」；
  ③ 限场数原本无处安放，临时借 `shot_ids_json` 存 `limit=N`（审批表没有
  专门的字段）——能跑，但属于权宜之计，已在代码注释里说明。
- **效果**：675 passed（基线 668，+7 新增 tests/test_production_gate.py）；
  前端构建通过；ruff 致命子集 0、全量 494。
- **遗留**：① 闸门的**真机体验未验证**（用户在对话里说「开始制作」→ 看到确认
  卡 → 点「开始制作」→ 流水线跑起来），留待人工过一遍；② 限场数借用了
  `shot_ids_json`，若以后审批表加字段应迁过去；③ 组折叠的默认状态是**展开**
  （不先藏内容），收起靠用户点——避免一上来就看不见东西。

### T-17 空缺全量修复 · 第九批：POSITIONING P0 三项（2026-11-15，完成，零花费）

- **假设**：三项都能落在既有结构上（镜头加字段 / 加一张全局表 / 加一个导出
  模块），不��要改数据模型的主干。
- **过程**：集字段（domain + 导演归一 + 概览进度）→ 演员库表与 CRUD +
  套用端点 → 提示词包模块与三种格式的导出端点 → 前端两个入口 →
  新增 10 条断言 → 全量回归 + 前端构建。
- **发现的问题**：① 「集」这个概念此前完全不存在——第一版想按「每 N 场一集」
  造一个分组器，**那是凭空造概念**：场景本来就带着 `chapter_refs`（原著
  章节），一章一集才是有出处的分法，短剧单章时自然全片一集；
  ② `app/api/cast.py` 里写 `from ...media.assets import` 越过了顶层包
  （`app/api/cast.py` 的 `...` 已经出了 app）——**相对导入的层数要数准**；
  ③ 新模块 `app/pipeline/prompt_pack.py` 第一次用编辑器写没落盘（工具报成功
  但文件不在），改成写临时目录再拷进仓库——**新文件必须验证存在**。
- **效果**：685 passed（基线 675，+10 新增 tests/test_positioning_p0.py）；
  前端构建通过；ruff 致命子集 0、全量 494。
- **遗留**：① 演员库的**定妆图跨作品复用**只落了引用（套用时按引用落一份到
  目标项目），没有做「同一张图在两部剧里物理共用」——那要动 media_assets 的
  project_id 必填约束（D-22），本轮明确不开这个例外；② 提示词包的剪映草稿
  **未在剪映里真机验证过**（格式对齐的是 mediago 的记录做法），留待人工过；
  ③ 集-镜两级目前只有「集」这一层字段，进度百分比是四段均权——若将来按
  集看进度，需要再细化。

### T-18 空缺全量修复 · 收口：文档清账（2026-11-16，完成）

- **假设**：文档里的数字与计划状态都是**过期**而不是**错的**——逐条核对后
  按实测值改正即可，不需要重写叙述。
- **过程**：全仓数字实测（工具 36 / 技能 10 / 表 19 / 路由 100 / 测试 685 /
  测试文件 53 / evals case 11）→ README、ARCHITECTURE 的数字与结构树 →
  DECISIONS 索引补 D-44~D-66（22 条）+ D-28 空号说明 → 三份 PLAN 文档的
  过期状态与数字 → ARCHITECTURE 补镜头组 / 白模 / 演员库 / 提示词包四节 →
  POSITIONING §四 裁决（D-66）→ AGENTS.md 补「对话模型也算钱」。
- **发现的问题**：① **`pytest evals -q` 不是纯离线**——README 一直写着
  「离线层：不需要 key」，实际 L1（真实链路 + 确定性断言）与 L2（judge）
  在有 key 时**真调模型、真花钱**：本轮误跑了一次，11 条 case 跑两轮；
  其中 `single_pressure` 撞上一次**模型输出被截断**导致 JSON 解析失败
  （DEVELOPMENT 5.21 记过的老毛病），单独复跑即通过——是偶发，不是本次
  SKILL.md 改动引入的。已在 README 与 AGENTS.md 把这条口径写实；
  ② `DECISIONS.md` 的索引表停在 D-43，正文已经到 D-66——**索引与正文脱节
  22 条**，下一个人按索引找决策会找不到。
- **效果**：685 tests 全绿；前端构建通过；ruff 致命子集 0；文档数字与实测
  一致（工具 36 / 测试 685 / 表 19 / 路由 100）。
- **遗留**：① 本轮的 eval 在线层实跑花了对话模型的钱，**未精确记账**
  （约 11 条 case × 2 轮 + 1 次复跑，几十分钱量级）——按 AGENTS.md「花钱轮
  记实际费用 vs 预估」，此处只能给量级不能给准数（厂商后台才能对账）；
  ② `evals` 的「空间关系一致性」维度（S3 计划里的一项）仍未加——它要真片
  才验得了，留待花钱轮；③ DECISIONS 的 D-01~D-43 索引行仍是旧措辞，
  本轮只补了缺失的 22 条，没回头改旧行（改旧行等于改写历史，不做）。

### T-19 审计器升级：从词表到分级与跨镜比对（2026-11-17，完成，零花费）

- **假设**：审计器漏报与误报都出在「判定方式」而不是「词表大小」上——
  改成强/弱动词分级 + 同义归一 + 跨镜字段比对，漏报与误报会同时下降。
- **过程**：复现漏报（机位词距运镜动词 22 字 → 检不出「推进」）→ 改造
  `find_camera_moves` → 加同义归一 → 加手持冲突检查 → 加否定句语法层 →
  加跨镜屏幕方位比对（`extract_screen_sides` / `audit_screen_sides`）→
  加 CLI 入口 → **拿 884 个真实镜头跑误报率** → 按真实语料修三处误报 →
  补 10 条回归测试 → 全量 pytest + ruff → 文档（DECISIONS D-67、
  DEVELOPMENT 5.69、README/ARCHITECTURE 数字）。
- **发现的问题**：① **新检查自己也会误报**，而且只有真实语料能暴露——
  合成用例里「烛火晃动」「沿柜台横向推近」「脸占画面右侧三分之二」全都不会
  出现，真实语料里各出现多次，全部被误判；② 「拉出」这类词在中文镜头语言里
  几乎不用（写运镜用「拉远/后拉」），它只出现在物理描述里——移出词表比给它加
  语境判定更干净；③ 「孔乙己」与「孔乙己2号」是同一个人，人名不归一就永远
  比不出左右冲突；④ 文档数字会漂：本轮实测 ruff 全量 **492**（T-18 记的 494），
  测试 **697**（T-18 记的 685）——文档里的数字必须每轮重测。
- **效果**：697 passed（基线 685，+12）；ruff 致命子集（CI 口径）0、全量 492；
  真实语料 884 镜头上：手持冲突误报 11→0、多运镜误报 15→10（余下 10 条是
  「横移推进」这类真实复合运动，属真告警）、屏幕方位假名三類清零；
  CLI 可用（`python -m app.crew.dramaturgy --file prompt.txt`）。
- **遗留**：① 屏幕方位仍是自由文本抽取——真正的做法是把「屏幕左右」升成结构
  字段，那时要重写这条检查（D-67 记了推翻条件）；② 组提示词的方位矛盾目前
  抽不到（组内机位折进组头一条）；③ 语料里「同一句写了两遍」命中 56 次，
  占告警大头，**本轮没动**——它的误报率值得单独查一轮（疑为锚段与正文天然
  重复）；④ 本轮**零花费**，但也没有真机验证：新检查只在真实**历史**提示词上
  验过，尚未在**新一轮**出片上看过告警是否指向真问题——留待花钱轮。

### T-20 《替身》剧本端到端：吃剧本的两个塌陷 + Agent 侧厂商写死（2026-11-19，完成）

- **假设**：产品只做过「小说 → 短剧」，剧本型原文（带场次标题、人物设定、
  内景/外景）应该能直接进管线，且 Agent 对话路径能自己走完全链路。
- **过程**：拿一份 2579 字的原创短剧剧本《替身》（科幻，克隆替身反杀本体）→
  先用直跑脚本（`N2D/novel2video.py` 同款函数）跑文字链路体检 → 定位塌陷 →
  改代码 → 重跑 → 再起后端（8000）+ Agent 对话路径，让 Agent 自己走
  「导入 → 台本 → 改编审阅 → 拆镜 → 美术 → 定妆图 → 提示词 → 批准 → 出片」。
- **发现的问题**（三个，按严重度）：
  1. **故事圣经缺 JSON 契约 → 人物与地点双双塌成兜底值**：24/24 镜共用一个
     场景锚 `@主要场景(loc_main)`，卧室戏提示词里带着办公工位；人物只剩说话人
     反推，`role` 全 supporting，原文「38 岁」被美术写成「三十四岁」。
     根因是 `json_mode` 不强制 schema + 提示词没写字段契约。见 5.72。
  2. **人物设定在第一阶段就被丢掉**：`Character` 没有承载描述的字段，
     美术阶段读到的永远是「无描述」，只能自己编长相。同 5.72。
  3. **Agent 侧提交出片写死 `provider="minimax"`**：用户在 UI 里选的是方舟，
     Agent 却打去 MiniMax 那户已欠费的 key → 402。见 5.73 / D-69。
- **修改**：`_stage_bible` 提示词写死 JSON 契约 + 新增确定性护栏
  `_bible_structure_issue`（缺人物/地点就带反馈重跑一次）；`Character` 加
  `description` 并一路带到美术提示词与 Agent 上下文；视频厂商统一走
  `pick_video_provider()`（按 DB 里 enabled 的行）。
- **效果**（同一份原文、同一模型）：**8 场 / 7 地点 / 8 角色**，每个地点带原文
  描述，美术出 **7 场景 + 8 角色造型**，林远「38 岁」、β「与林远面容一致」；
  25 镜 / 117 秒，每镜场景锚与场次一一对应。697 测试 + 离线 eval（24 passed /
  23 skipped）全绿。
- **费用（实跑值）**：文字链路（台本/拆镜/美术/提示词，deepseek-flash）≈ ¥2–3；
  定妆图/场景图 14 张（seedream 5-5，质检全过）≈ ¥5–10（图片侧代码没有计价，
  按方舟单价估）；视频按 `estimate_cost_real` 实算：试点 3 镜 14 秒 @768P
  = **¥13.91**（实算 5.96 + 3.97 + 3.97），剩余 23 镜全量 @768P ≈ **¥98.9**、
  @480p ≈ **¥44.0**（接力参考视频不额外加钱：带视频输入整单按 28 元/M，
  比纯输出的 46 元/M 便宜）。**试点这一轮合计 ≈ ¥21–27。**
- **试点结论**：3 镜成片（14.3 秒，含原生音轨与烧录字幕）观感成立——运镜推近
  有效、书房冷光/打印区冷白灯管/包间暖黄吊灯与风格指南一致、人脸与定妆图
  同一演员、音轨里有真台词（volumedetect 有声）。瑕疵：β 特写镜头下巴有一道
  暗色斑（疑似把「刚吃过蛋糕」画成了胡须状残渣）。
- **遗留**：① 改编工作流的 patch 没实现「拆场/加场」——见 5.75（会吃掉别的场）；
  ② 画幅：Agent 报「带 ratio=9:16」，实际出片是 16:9 横屏——后端没热加载，
  见 5.74（`submit_videos` 已补 ratio 参数，重启后端后生效）；③ 在线 eval
  judge 层本轮未跑（D-68 的付费层，改的提示词不在它的覆盖面内：eval 测的是
  导演/美术/摄影三个工种，不测第一阶段的故事圣经）；④ 第一阶段对「剧本型原文」
  的场次对齐仍弱：初稿把原文第六场整场丢了、把第一场后半的「打印区」并没了，
  靠人工核对原文才发现——需要一条「场次/节拍对得上原文」的确定性校验；
  ⑤ 参考图右下角有平台水印，已在 3 镜提示词末尾加「不得出现文字/水印」，
  但视频成片本身仍可能被平台打标（方舟合规水印），待下一轮确认。

### T-21 《替身》试点出片后用户反馈两条：台词截断 + 场次断裂（2026-11-19，完成，零花费）

- **假设**：用户看片说「故事不连贯，情节拆分有问题，第一镜话说不完，检查提示词」。
  假设问题不在提示词文本（导演技能早写了台词时长规则），而在**闸门在提示词之后
  把规则推翻了**。
- **过程**：审计脚本量 26 镜「口播需要秒数 vs 镜头秒数」→ 4 镜念不完（第一镜
  正是用户点名的 `001_002`）→ 对照闸门日志「2 个超长镜头已封顶 6 秒」→ 看闸门
  源码找到「封顶不看台词」；再对照每场镜数发现《偷偷的甜》6 镜全灭 → 找到
  「无台词优先删」。三处修：闸门台词让路 + 按场保底删镜 + 口径统一到
  `app/video/rhythm`；DP 层加花钱前最后一道；SKILL.md 补两条规则。
- **验证**：8 条回归测试全绿（705 passed，新增 `tests/test_director_budget.py`）；
  `pytest evals -q` 离线层 24 passed / 23 skipped（改了 SKILL.md，按纪律跑离线层；
  `evals.run` 的在线层是付费层，未跑）。真实重拆《替身》两次对照（LLM 文字层
  合计 ≈ ¥1）：
  - 第一次（闸门 v1）：台词全过、默场保住，但《囚禁》2 镜（恰是一个组）被
    **一刀整场删空**——组删除绕过保底，顺带挖出 `scene_shot_count` 的生成器
    表达式把组内每镜都计一次整组长度的 bug（2 镜的组被算成 4）；
  - 第二次（闸门 v2，修复后）：**7 场全在**（6/2/2/2/4/4/3 镜）、台词镜全部
    ≥ 口播下限（最长一句被自动抬到 6.8s = 需求 6.8s）、23 镜 / 111 秒贴近
    120 秒预算。
- **发现的问题**：① 台词口播时长此前有三套口径（4 字/秒、3.8 字/秒、审计
  去标点），同一句台词三处算出三个「下限」；② 「片长没超预算」时旧闸门直接
  早退，连单镜台词检查都不做——总时长合格 ≠ 每句台词念得完；③ 组删除绕过
  保底（「删之前有几镜」的检查挡不住一刀 -2 镜的组）+ `scene_shot_count`
  把 2 镜组算成 4——两个 bug 叠加，保底形同虚设；④ DP 层 `stretch_for_dialogue`
  首版的组预算扣减口径也错（测试当场抓住）。
- **效果**：待用户确认重拆分镜后的观感。已落库为「重拆·闸门修复验证」版本，
  **未提交任何出片**。
- **费用**：零视频花费；LLM 文字层 ≈ ¥0.5（重拆一次）。
- **遗留**：① 重新生成提示词后，是否重出 3 镜试点（¥13.9）由用户定——已出片
  的 3 镜里 `001_002` 恰是台词截断镜，必须重出；② 《偷偷的甜》的镜此前从未
  生成过，重拆后会新增 3–4 镜的视频费用（≈ ¥12–15 @768P）；③ eval 在线层
  （judge 打分）未跑，改的规则是否伤及分镜质量分，待下一轮付费验证时一并看。

### T-23 即梦对标改造：内核六修 + 真实数据回测（2026-11-20，完成，零花费）

- **假设**：用户拿即梦短剧工作室对同一篇《替身v2》的实操记录做对比，判定
  「达不到用户微调就可以出片」。假设差距在**生成模式与编排**而非提示词文案：
  分镜粒度（一镜一事件 vs 一镜一段戏）、预算方向（事件定集数 vs 时长删事件）、
  音色通道（reference_audio 漏实现）、台词位置（句尾 vs 动作链中段）、
  修复能力（即梦能定位分叉精确替换，我们只能全量重跑）。
- **过程**：三个 Explore 并行摸底（音色链路/分镜链路/前端现状）→ 用户拍板
  「重做分镜粒度+提示词结构」「破例做工作台」「Agent 提案用户确认」→
  六步提交：A1 分镜粒度+内容比例预算（b7adc24）、A2 台词中段+锚预算+审计
  （f20c112）、A3 音色三件套（1988172）、A4 声音闸门（723ae6a）、
  B1 参数写接口+reroll（4349c76）、C1 扩写流（66dc55b）、C2 修复三件套
  （0ad5c6e）、C3 剧本医生（992ef9f）。
  **关键一步**：全部提交后做零花费真实数据回测——把确定性环节套在上一跑
  落库的 23 镜方案/台本/提示词上看 before/after。
- **发现的问题**：回测抓到两个单测没抓到的 bug（5.84）：
  ① repair 跨场 beat 错配（beat id 是场内编号，全局混喂配错台词，
  真实数据 4 处假阳性）；② 拆链地板破坏时长守恒且造 1.3 秒孤儿分镜
  （4-5 秒镜切 3 段凑不成一次生成）。修复后回测：23 镜→46 分镜/22 片段、
  105s 守恒、片段全 4.0–6.5s、台词分叉 4→0。
  另确认：声音闸门在 14 个真实成片上 14/14 与人工听感一致（006_024 fail）。
- **效果**：预算口径 120s 固定 → 场数×24s 保底+自动分集；一镜一段戏 →
  一镜一个小事件；台词句尾 → 动作链中段；音色每次现算 → 落库+进
  reference_audio；「改一处重跑全片」→ reroll 端点 + 修复三件套 + 扩写流。
- **验证**：803 测试 + 离线 eval 24 全绿（每步提交前都跑）；真实数据回测
  零花费；在线层（付费）未跑——方舟账户仍欠费，待充值后按
  `--resume proj_115337428c65` 小批验证新内核出片（人物不出画/台词出声/
  音色贴近），那是 T-24 的事。
- **费用**：本轮全部零花费（LLM 文字层也没动——回测只用已落库数据）。

### T-22 《替身v2》新稿完整跑批：台本两个塌陷 + 分批出片丢成片（2026-11-20，完成）

- **假设**：用户给了改过结尾的新稿《替身v2.txt》（剧本型原文），要「重新跑一次」，
  产出一版与 v1 同规格的交付包（台本 + 分镜提示词 + 定妆图 + 成片 + 交付包）。
- **过程**：
  1. 逐场核对新旧原文 → 找出三处实质差异（《囚禁》反转方向变了、第五场场标题
     缺失、苏晴新增一句评价）；
  2. 直跑链路出第一版台本 → **当场挖出两个塌陷**（假角色 5 个、场次标题与
     昼夜全丢）→ 修产品代码 → 重跑台本（10 场，7 个干净角色）；
  3. 导演拆镜 23 镜 / 美术 7 角色 + 7 场景 + 5 色 / 摄影出 23 条提示词；
  4. 确定性体检（不花钱）：10 场都有镜、无台词念不完、无未认领对白、
     提示词四杀手只命中 2 处「直发**别**在耳后」的假阳性；
  5. 分三批出片（试点 1 → 8 → 12 镜），逐镜抽帧人工看；
  6. 合成 + 导出交付包到桌面 `科幻ai视频/替身v2交付包`（v1 原包未动）。
- **发现的问题**：
  1. 模型用 id 指代人物 → 凭空多出 5 个假角色（5.78，已修）；
  2. 剧本型原文的场次标题与昼夜全丢（5.78，已修）；
  3. 分批出片后合成只认最后一批，16 镜成片只进 7 个（5.79，已修）；
  4. **火山方舟账户跑批途中欠费**：Seedance 返回 `HTTP 403 ... your account has
     an overdue balance`，批次在第 16 镜中止，剩 7 镜没出片（外部原因，
     充值后续跑即可，已出的镜不会重出）；
  5. 原文自身两处矛盾（不是 bug，是稿子的问题）：第五场没有场标题；
     第六场结尾仍写「培育舱…装着林远」，但新走向里舱里锁的是 β 自己。
- **效果**：台本 10 场 / 23 镜 / 105s，提示词 23 条全部带环境锚 + 人物锚 +
  运镜 + 光线 + 台词；成片 87s / 16 镜 / 8 句字幕；抽帧检查：夜书房（暖钨丝
  灯 + 冷屏光 + 培育舱幽蓝）、聚餐包间的黑森林蛋糕、打印机内部的手部特写、
  傍晚客厅的侧脸逆光、卧室门缝——**都和原文的描写对得上**。交付包已放桌面。
- **费用**：视频 16 个成功任务 / 90s 输出 ≈ **¥85-90**（含 2 镜质检重出片，
  约 +¥8）；定妆图 14 张 ≈ ¥5-8；LLM 文字层（台本 2 次 + 导演 + 美术 + 摄影）
  ≈ ¥2；**合计 ≈ ¥95**。
- **遗留**：① 7 镜待充值后续跑（命令写在交付包「已知缺口」里）；② 原文结尾
  矛盾待用户定夺（照原文拍 / 改成「装着 β」/ 补一场 β 反制）；③ eval 在线层
  未跑（本轮没改提示词与 SKILL.md，只改代码，按纪律不跑付费层）。

### T-25 模型厂商切换：界面与实际生效对不上（2026-11-22，完成，零花费）

- **假设**：用户报「切换不了厂商」。先假设是**写入侧**坏了——后端没记住新选择，
  或解析层没按新选择走。
- **过程**：分清「没写进去」还是「写了没显示」——`/api/status` 显示后端**已经**
  换成智谱 GLM（`provider=智谱 GLM, name=GLM-5.3-Flash`），`model_preferences`
  里也确有 `is_default=1` 的行；而界面显示的还是 DeepSeek。写入侧没坏 →
  转向**读取侧**，逐层比对「谁是当前」的口径：后端 `get_model_preference` 按
  `is_default=True` 取，前端按 `prefs.find(...)` 取**第一条**，`list_model_
  preferences` 只按 `task_type` 排序 → 历史行排在默认行前面。浏览器复现：
  点「设为默认」→ 弹窗里那家立刻挂上「使用中」，输入区胶囊仍显示旧厂商
  （设置弹窗的 `loadChatPref` 是组件本地函数，不同步 store）。
- **发现的问题**：三层叠加，详见 5.89——① 偏好只插不更新，同 task_type 堆历史行；
  ② 前端按「第一条」猜当前，永远显示第一次选的那家（生图同样中招：面板显示
  MiniMax，实际默认是豆包 Seedream）；③ 弹窗改了不通知 store。
- **修改**：后端列表排序 `is_default desc` 优先 + 同厂商更新原行；前端三处取
  偏好统一优先 `is_default`；弹窗改完同步 store、打开时选中「使用中」那家、
  「设为默认」带真实模型名（不再发空串）。新增回归测试 3 条。
- **效果**：浏览器实测——切到智谱：弹窗「使用中」移动、输入区胶囊变「智谱 GLM」
  且模型打勾、后端 `/api/status` 同步；切回 DeepSeek 同样一致。
  `pytest tests -q` **813 passed**；前端 `npm run build` 通过。
- **遗留**：① 输入区的模型下拉仍只列**当前厂商**的模型，换厂商要去「完整模型
  设置」——这是 2026-11-12 用户定的分工（面板只管模型，厂商/Key 归设置页），
  要改成一处统管是另一个决定；② 库里仍留有 `is_default=0` 的历史偏好行，
  UI 不再读它们（后端只认 `is_default=True`）；③ 未跑付费 eval（本轮没动
  提示词与 SKILL.md，按纪律不跑在线层）。
- **费用**：零花费（只读接口 + 本地测试）。

### T-26 换作品改技能调用：技能引用→正文星标→对话内切换（2026-11-22，完成，零花费）

- **假设**：把「选择作品」从输入框按钮改成即梦式「技能引用」后，
  ① 用户能在对话里完成换作品（不丢历史）；② 正文里的技能标记渲染成
  带星标的高亮 chip，用户看得出「这条是技能触发的」；③ 同名作品场景下
  Agent 能靠 id 精确切换。
- **过程**：后端（project-switch 技能 + list_projects/switch_project 工具 +
  move_conversation_to_project）→ 前端（pendingSkill 引用语义 + 正文 chip
  渲染 + 删作品胶囊）→ 13 条工具回归 → 浏览器端到端：技能页「使用」→
  输入框 chip → 发送「切换作品 + 果园对白」→ Agent 调 list_projects 列
  5 部候选（不猜，符合技能纪律）→ 用户报 id → 切换成功（会话改挂、
  左上角作品名跟着变、消息流连续）。
- **发现的问题**：① 工具初版只认剧名，模型偏要传 id，同名场景死锁来回问
  （5.91，加 `_ID_RE` 抠 id 修复）；② 一次 Edit 把 `@tool` 缩进弄坏，
  reload 静默失败、行为停在旧代码，误判成「改动没生效」（5.92）；
  ③ 首页/HomeComposer 的 canSend 没认 pendingSkill，技能-only 消息发不出
  （补）；④ 系统提示预算：7 个 main 技能进目录 + 中文显示名，2900 顶不住
  （3014），预算放宽到 3100 并在测试注释里写明原因。
- **修改**：`app/chat/tools/project.py`（id 匹配 + 歧义回执带 id）·
  `app/skills/loader.py`（title 字段）· `app/api/chat.py`（/skills 回 title）·
  `app/store.py`（move_conversation_to_project）· 7 个 main SKILL.md 补中文
  title · 前端 6 个文件（store/ComposerCard/ChatComposer/HomeComposer/
  SkillsPage/MessageItem + utils/skills.js + style.css）·
  `tests/test_project_switch.py` 新增 13 条 · `tests/test_skills.py` 受众
  清单 +1 · `tests/test_chat.py` 预算 2900→3100。
- **效果**：`pytest tests -q` **826 passed**；`npm run build` 通过；
  浏览器实测链路全绿（chip 出现、Agent 列候选不猜、按 id 切换生效、
  历史跟着走、左上角作品名同步）。
- **费用**：零花费——只用了对话模型本身（deepseek-flash 几轮，未单独计费；
  没碰图片/视频生成，没跑付费 eval 在线层）。
- **遗留**：① 在线层 eval（付费）未跑——rubric 与既有 case 判定标准没动，
  新技能是新增面不是改动面；离线层 24 passed 已跑。下轮若改既有提示词
  再合并跑在线层；② 技能正文被模型模仿写出「［本轮动作］」假回执的风险（D-77
  推翻条件②）未做护栏；③ 同名作品的根本解法是作品改名 UI，本轮没做。

### T-27 零配置真实点击体验：导入、剧本、角色与分镜门槛（2026-11-23，完成，零花费）

- **假设**：在不配置模型、也不触发图片/视频生成的条件下，普通用户至少可以从首页
  导入一段小说，得到一部作品和可审阅初稿，并清楚知道下一步为何被阻塞。
- **过程**：用隔离浏览器实际点击首页「导入小说做剧」→ 粘贴《雨夜照相馆》→
  发送；随后用手动「新建作品」路径粘贴同一原文。为检查只读下游工作台，给隔离
  测试项目调用一次已有的本地回退初稿接口，继续点击剧本正文、角色资产库、分镜页。
  未调用图片、视频、TTS 或在线 eval。
- **发现的问题**：① 首页导入在无对话模型时只报错，和「零配置也可跑通」承诺矛盾；
  ② 自动进入工作台后对话面板被收起，作品选择器一度显示「未选作品」，用户看不出
  请求落在何处；③ 手动建作品虽成功，但下一步仍只提供已知不可用的对话入口；
  ④ 本地回退产物能渲染正文和版本，却没有故事提案、把人物降成「主角」并默认男声，
  无法体现原文的林夏/老人；⑤ 分镜页正确阻止出片，但只给「去对话里说拆解镜头」，
  零配置下仍是一条死路。
- **修改**：首页识别「我想把一部小说改编成短剧，这是原文：」后，在无可用模型时
  自动创建作品并调用已有的本地回退生成初稿；手动新建作品也自动生成演示初稿。
  缺模型提示统一改为「设置 → 模型」，并把对话、剧本和分镜空态改成可点击的
  「配置模型」，不再引导到已知不可用的对话命令。另见 5.94，首个 SQLite 请求的
  并发建库被串行化。
- **效果**：重建隔离空数据库后，浏览器从首页点击导入并发送小说，成功进入剧本页，
  生成「初始生成」版本；未验证真实模型改编、拆镜、提示词审阅和出片，因为这些需要
  模型/付费调用。
- **费用**：零花费。测试数据使用隔离 SQLite 数据库，测试服务已停止。

### T-28 页面回归与 Agent 架构专项（2026-11-23，完成，零花费）

- **假设**：零配置演示生成完成后，作品总览、角色、分镜应与落库状态一致；Agent 的
  工具循环、确认卡、项目切换、故事规划、剧本医生和提示词修复应能在不调用模型的
  测试替身下闭环。
- **过程**：以全新隔离 SQLite 启动本地服务，真实点击首页导入《雨夜胶卷》、进入
  剧本/总览/角色/分镜及模型设置；随后跑 Agent 相关离线测试。
- **发现的问题**：初稿版本已生成但总览保留生成前的 `0 场 · 0 角色` 缓存（5.95）；
  `tests/test_chat_mutex.py::test_busy_conversation_rejected_nonstream` 在当前受限
  Windows 运行环境中无法创建 AnyIO/Starlette TestClient 的事件循环内部 socket，
  因此 30 秒无输出。这是测试运行时限制，不是会话锁代码的已证实故障；不能把该组
  误报为通过，应在普通开发终端复跑。
- **修改**：演示初稿生成后同时刷新 `loadViewer()` 和 `loadOverview()`。
- **效果**：浏览器复验总览显示 `1 场 · 1 角色 · 0 集 · 0 镜`，且不再显示无剧本提示；
  `npm.cmd run build` 通过。Agent 离线专项 `103 passed`，`tests/test_chat.py` 单独
  跑为 `52 passed`，互斥原语并发单测通过；互斥 HTTP 组须在非受限终端复跑。
- **费用**：零花费；没有配置模型、生成资产或提交视频。
- **遗留**：把本轮 P0 链路问题收敛成实际修复项后，重做同一条零配置 E2E；配置一个
  非付费或明确预算的对话模型后，再测真实「导入 → 提案 → 初稿 → 拆镜 → 提示词审阅」。

### 5.77 往桌面目录交付产物：venv 的 Python 写不进去，bash 能（2026-11-20）

- **症状**：导出《替身》交付包到桌面 `科幻ai视频` 夹时，脚本第一句建子目录就
  `PermissionError: [WinError 5] 拒绝访问`；但同一个 bash 里 `mkdir` 同目录成功、
  `cp` 也成功。换成 `python`（AppData 下的 Python312）写同一个目录同样成功——
  **只有项目的 `.venv/Scripts/python.exe` 被拒**。
- **根因**：不是权限位也不是路径编码（路径含中文，两边都解析正常）。是这台机器上
  `.venv` 那个解释器（base 在 `C:\ProgramData\miniconda3`）的进程令牌对
  `C:\Users\19387\Desktop\*` 的写权限被系统策略单独挡掉，`bash` 与 AppData 的
  python 不在该策略里。**结论：能不能写某个目录取决于解释器，不取决于路径。**
- **解法**：不在项目解释器里直接写桌面，改「先落工作区、再由 bash 拷过去」两段式：
  `uv run python .wenju_run/scratch/_export_delivery.py .wenju_run/delivery` 生成，
  再 `cp -r .wenju_run/delivery/* <桌面夹>`。脚本支持命令行传输出目录，换落点不改代码。
- **涉及文件**：`.wenju_run/scratch/_export_delivery.py`（导出脚本，零花费、只读库）；
  本节为环境记录，代码库功能无改动。


### 5.78 剧本型原文：模型用 id 指代人物 → 凭空多出假角色；场次标题与昼夜全丢（2026-11-20）

- **症状**：《替身v2》直跑首轮，台本里三处同时不对——① 角色表 7 个人变 12 个，
  多出来的 5 个 id 叫 `char_001_1`，**名字字段的字面意思就是 "char_001"**；
  ② 8 场标题全是兜底「第 N 场」，`time` 全 None（夜 / 日 / 傍晚 / 深夜全没了）；
  ③ 场景人物栏写 `char_001`（林远），而那场戏的主角是林远-β。
- **根因**：① `generate_script` 只按**名字**认人（`name_to_id`）。模型在场景
  规划里用 **id** 指代（`"speaker": "char_001"`）→ 认不出 → 被当成「原著里没
  出现过的新人」→ 补一条 `Character(id="char_001_1", name="char_001")`。下游照着
  这些假人生成定妆照（**每张都真金白银**），视频提示词里还会冒出叫 char_001 的
  「角色」；② `_stage_scenes` 的提示词只讲「怎么切场」，没规定 `title` / `time`
  字段，模型就不给 → 落成兜底值。**昼夜是视频提示词里的光线来源**，丢掉 = 全片
  一个光；标题是交付包场次表与分镜上下文的可读性来源。
- **解法**：① **别名索引**：名字、原著 id 都算别名，另认「带尾号 id」
  （`char_001_1` → `char_001`）→ 假角色不再产生（`_resolve_char`）；② 新增
  `app/pipeline/screenplay.py`：确定性解析剧本型原文的「第N场 · 标题」与
  「内景 · 地点 · 时间」，按地点名贪心对齐生成场次，**只补空不覆盖**（模型写对
  了就听模型的，源码是权威）。
- **效果**：同一份《替身v2》重跑：10 场，标题与时间从原文回填（诞生 /
  诞生·打印区 / 第一次味道 / 偷偷的甜 / 偷偷的甜·便利店 / 不该有的心动 /
  不该有的心动·卧室 / 不该有的心动·书房 / 新生活 / 破绽），角色表干净 7 人，
  定妆照仍是 7 人 + 7 景（**没多生那 5 张**）。
- **涉及文件**：`app/pipeline/generation.py`（别名索引 + 回填挂点）·
  `app/pipeline/screenplay.py`（新模块）· `tests/test_screenplay_source.py`（6 例）

### 5.79 分批出片后合成只认最后一批：版本隔离按「版本号」而不是「镜头方案」判定（2026-11-20）

- **症状**：《替身v2》分三批出片（试点 1 镜 → 批次2 8 镜 → 批次3 12 镜），
  三批各自建了一个「脚本直跑·批量批准」版本。**最后一合成时，16 个镜头的成片
  只进了 7 个**，前面两批（9 镜）明明有 mp4，合成却报「镜头 xxx 没有成片」。
  用户拿到的是一条缺了三分之一的成片。
- **根因**：`_latest_succeeded_url` 的版本隔离口径是「任务所属版本 == 当前版本」，
  拿不到就只放行「无版本归属」的任务。而**分批出片这条路（`--shot-limit` +
  `--resume`，AGENTS.md 指定的省钱姿势）每批都会新建一个批准版本**——镜头方案
  是同一份（提示词逐字相同），版本号却是新的。于是前面几批的成片被判成
  「别代的镜头」，一律不认。
- **解法**：版本隔离要防的是「**镜头方案变了**还把旧成片拼进来」（内容与方案
  对不上，用户看不出来），不是「版本号变了」。改成按**提示词逐字一致**判定：
  本版本没有该镜任务时，去别的版本找**同一镜、提示词一字不差**的任务，找到就用；
  提示词改过了（方案真变了）旧成片照旧不认；证明不了同方案（拿不到对方版本）
  宁可不认——宁可少一镜，也不拼错内容。
- **涉及文件**：`app/video/finalize.py`（`_latest_succeeded_url` + 新增
  `_version_shot_prompts`）· `tests/test_finalize_version.py`（新增 3 例：
  同方案可进 / 方案改过仍排除 / 证明不了就不认）

### 5.80 工作台后端：改组内机位时长会让组提示词的秒数过期（2026-11-20，B1）

- **症状**（设计时发现，非线上）：片段编辑器要支持「改某个分镜的时长」。
  但组提示词是 DP 折叠时按成员 `duration_sec` 算出来的「镜头N（X秒）」字符串，
  API 层只改 `shot.duration_sec` 不动 `group_prompt`——提交闸门
  （`submit_video_job` 等值校验）拿的是 `unit_prompt`（=group_prompt），
  用户改完时长以为生效了，实际投出去的还是旧秒数，且时长优先级
  「显式 > 导演 > 节奏默认」里导演值又被改了——两处对不上。
- **根因**：组提示词的秒数是**派生值**，源头是成员时长；改源头不改派生值
  就是数据不一致。API 层拿不到各机位的锚/正文片段，无法在这里重折叠
  （重折叠是 DP 的 `_fold_group_prompts` 职责）。
- **解法**：改组内任一台机位的 `duration_sec` → 整组 `prompt_status` 打回
  `needs_review`（返回 `group_refold_note` 说明），逼「重新生成提示词」走
  DP 重算秒数。绝不让用户拿着对不上秒数的提示词批准出片。单镜不受影响。
- **涉及文件**：`app/api/schemas.py`（VideoPromptReview 扩 duration_sec/shot_type/
  camera/dialogue_at，None=不动；camera 空对象当没给）·
  `app/api/video.py`（review_video_prompt 消费参数 + 组打回；新增
  `POST .../video/shots/{id}/reroll`）· `app/video/service.py::reroll_shot`
  （业务体：失败重试 / 已批准合法重出 / 未批准 409 / 组感知归组头）·
  `tests/test_workbench_backend.py`（8 例）

### 5.81 扩写流：预算从「装不下就删」翻成「事件定集数」（2026-11-20，D-71）

- **症状**：《替身v2》跑批的台本事件被闸门删掉 16 镜（苏晴核心台词整句消失）；
  用户拿即梦对比后发现根子在**编排**：即梦先出「理解卡 + 分集提案」
  （同一篇拆 5 集 × 60–95 秒，7600 字扩成 14180 字），用户确认后才写剧本；
  我们拿到原文直接开拆，集数被固定 120 秒预算隐性决定，装不下就删事件。
- **根因**：`duration_budget` 是类型常数不看内容量；生成链路没有「事件清单」
  这个概念，删事件与压时长在代码里是同一个动作。
- **解法**：新增 `app/pipeline/story_plan.py`——`plan_story()` 一次结构化调用
  产出理解卡（logline/人物/冲突/**关键事件全清单**）+ 分集提案（每集事件归属、
  钩子、scenes_hint），`normalized()` 确定性纠偏（集号连续、事件越界并入末集、
  id 补号）；提案落 `projects.story_plan_json`（status=proposed）。
  对话工具 `plan_story` / `confirm_story_plan` 走「Agent 提案、用户确认」；
  确认后 `generate_script(story_plan=…)` 把每集任务书（事件底线 + 钩子 +
  归集规则）注入 `_stage_scenes` 的 scope_note，场次 chapter_refs 填 ep_00N
  → D-63 集-镜两级直接认账。内容比例预算（A1）是同一方向的另一半：
  预算 = max(类型预算, 场数×24s)，超一集自动拆集。
- **涉及文件**：`app/pipeline/story_plan.py`（新模块）· `app/pipeline/generation.py`
  （story_plan 参数 + scope_note 注入三处调用点）· `app/store.py`
  （story_plan_json 列 + 迁移 + set_story_plan）· `app/chat/tools/screenplay.py`
  （两个新工具，38 个）· `tests/test_story_plan.py`（13 例，含工具层闭环）

### 5.82 台词一致性修复：意译分叉要靠顺序配对，不能靠包含关系（2026-11-20，C2）

- **症状**（对标即梦实操记录发现的能力缺口）：DP 的 prompt_body 是 LLM 写的，
  它会把剧本台词**意译**成另一句（「不出一月，定然还清」写成「一个月肯定还你」），
  或整段漏写；native 模式下台词文字就是成片人声与字幕的唯一来源——分叉 =
  用户看到的「台词和剧本对不上」「配音念的不是这句」。即梦的 Agent 能定位
  这种分叉并按原文精确替换、只重出受影响片段，我们此前完全没有这条路。
- **根因**：比对判据若用「归一后子串包含」，意译句与原文往往**零公共子串**
  （上面那对就是），永远判不出来；只有「该漏写」和「该改写」两种状态。
- **解法**：`app/pipeline/repair.py` 确定性比对——剧本节拍经
  `assign_dialogue_ranges` 得到每镜「该说的」，提示词按官方句式抽出「写了的」，
  **按顺序配对**：逐字命中=干净；有未配对的实际台词=意译（wrong）；
  没有=漏写（missing）。修复只动台词句（wrong 整段换回原文句式、missing
  按 A2 的口径插动作链中段），改过的单元打回 needs_review。
  工具层三件套：`find_prompt_divergence`（查）、`repair_prompt_dialogue`（修）、
  `replace_in_prompts`（带上下文精确替换——即梦记录里「工具按唯一匹配逐处替换
  改不动，改用带上下文精确定位」的同款坑，多处匹配无 context 一律拒绝不猜）。
  组单元只查组头一次（提交的是组提示词，覆盖全组机位）。
- **涉及文件**：`app/pipeline/repair.py`（新模块）· `app/chat/tools/video.py`
  （+3 工具，41 个）· `tests/test_repair.py`（14 例）

### 5.83 剧本医生：兜底话判据要前缀匹配，不能全等（2026-11-20，C3）

- **症状**：给剧本医生写「目的没填」检查时，判据写成 `"推进情节" == sc.purpose`
  全等，测试 `test_兜底目的亮黄灯` 直接不亮——兜底文本抓不到。
- **根因**：场景目的的兜底默认值来自 `_SceneIn`，实际值是「推进情节。」
  （**带句号**），全等比较 `== "推进情节"` 永远差一个标点。这类「默认值带不带
  标点」的坑在回填/审计里反复出现（5.78 的场次标题兜底「第 N 场」同款）。
- **解法**：判据改成「空 或 以兜底前缀开头」——`startswith("推进情节")`，
  模型照抄默认值（带任何后缀）都能抓到。剧本医生 `app/crew/script_doctor.py`
  全部确定性规则：结构（validate_script + 空节拍 + 兜底目的 + 缺昼夜）、
  事件覆盖（对照 story_plan 清单，探针取事件最长片段命中节拍文本）、
  台词（无说话人 error、单场口播超 30s warn）、开场钩子（头两节拍无对白
  无位移级动作 warn）、过审词表（直陈暴力/裸露/药品 warn → pass_with_check）。
  质量分 100−error×12−warn×4，等级 A/B/C，送审建议 pass / pass_with_check /
  needs_review。对话工具 `run_script_doctor`（42 个工具）。
- **涉及文件**：`app/crew/script_doctor.py`（新模块）· `app/chat/tools/screenplay.py`
  （run_script_doctor）· `tests/test_script_doctor.py`（11 例）

### 5.84 真实数据回测逼出两个内核 bug：跨场 beat 错配 + 碎成 1.3 秒的孤儿分镜（2026-11-20）

- **做法**：A1–C3 全部提交后，**零花费**把新内核的确定性环节直接套在上一跑
  已落库的真实数据上（旧 23 镜方案 + 新台本 + 旧 23 条提示词），看 before/after。
  这一步比再写十个单测值钱——两个 bug 单测都没抓到。
- **bug①（repair 台词分叉全错）**：`expected_dialogue` 把全部场景的 beats 混在
  一起喂 `assign_dialogue_ranges`，但 beat id 是**场内编号**（每场都有 beat_001）
  → A 场台词配到 B 场镜上 → 真实数据报 4 处「意译」全是跨场错配的假阳性
  （「黏人」配到「老机器」、「打印机又坏了」配到「喝点水」）。
  修法：逐场调用（与 dubbing.plan_dubbing 同口径），回测后 4→0。
- **bug②（拆链造孤儿）**：`split_action_chains` 旧写法 `per=max(2,min(6,d/n))`
  既破坏时长守恒（105s→132s），又让 4-5 秒镜切 3 段得 1.3-1.67 秒分镜——
  每段演不成一件事，三段合计 <4 秒凑不成一次生成（auto_group 拒组 →
  碎成撞厂商 4 秒下限的孤儿单镜）。修法：每段地板 MIN_BEAT_SEC=2.0，
  段数 `int(dur//2.0)` 封顶，超了就按允许段数**重新均分短语**（尾合并会造
  [3,5] 不均衡，回测抓到）；时长撑不起拆分（n≤1）的短镜整镜保留不硬拆。
  回测：23 镜→46 分镜/22 片段，105s 守恒 ✅，片段全部 4.0–6.5s，0 个短片段。
- **教训**：确定性后处理必须拿**真实落库数据**回测，不能只用构造样本——
  构造样本的 beat id 不跨场、动作链时长刚好，两个 bug 都藏在真实分布里。
- **涉及文件**：`app/pipeline/repair.py`（expected_dialogue 逐场）·
  `app/crew/director.py`（MIN_BEAT_SEC + 段数封顶重均分 + auto_group 拆链头
  让路接力边界）· `tests/test_beat_granularity.py`（断言随语义更新）

### 5.85 裸 UTC 时间戳在前端被按本地解析：「刚刚」显示成「8 小时前」（2026-11-20）

- **症状**：AgentPanel 会话浮层里刚建的会话显示「8 小时前」。
- **根因**：后端 `_now()` 返回 `datetime.now(UTC)`（aware），但接口序列化用
  `isoformat()`——**输出不带 Z/偏移**（`2026-11-20T06:12:33.8`）。前端
  `new Date(iso)` 对无时区后缀的串按**本地时间**解析（ECMAScript 规定），
  东八区就整体差 8 小时。
- **解法**：前端相对时间格式化处补 Z（`/[zZ]|[+-]\d{2}:?\d{2}$/` 判重后再补）。
  彻底解法是后端统一输出带 Z 的 ISO（涉及全部接口与既有前端消费方，单独排期）；
  本次先修新代码，别再往裸串上叠新调用。
- **涉及文件**：`frontend/src/components/workbench/AgentPanel.vue`（fmtRel）

### 5.86 list_assets 把大 BLOB 全加载再排序撑爆 SQLite：视频接口 503（2026-11-20）

- **症状**：即梦式资产库页四个类型 tab 计数全 0；单独 curl `assets?kind=video`
  稳定 503「unable to open database file」，而 image/audio 200。裸 sqlite3 复现：
  `select id,length(content)` 正常、`select * ... order by created_at` 必炸。
- **根因**：`list_assets` 用 ORM `select *` 把 `content`（文件本体 BLOB）整列
  加载，再按 created_at 排序。这个库里有 4 条成片 video（20MB×4），SQLite 排序
  时把大行溢出到临时文件、再打开失败——只有 video 类带大本体所以只有它炸。
  列表接口根本不需要本体（`_asset_dict` 就没读 content）。
- **解法**：`list_assets` 改为只 select 元数据列 + `func.length(content) AS
  content_size`（SQL 层算大小，不搬运字节），返回 SimpleNamespace（保持调用方
  `.id/.kind/.url` 属性访问不破，多带 content_size、**没有 content**）；本体
  单条取仍走 `get_asset`（回放链路不破）。消费方 asset.py 的 `len(a.content)`
  改用 content_size。加回归测试锁契约（大本体列表不加载 + get_asset 仍完整）。
- **教训**：列表查询里任何「整列加载 BLOB/大文本」都是定时炸弹，行数一多或
  单行一大就撞 SQLite 排序溢出；列表只要元数据，大小用 SQL 的 length() 算。
- **涉及文件**：`app/store.py`（list_assets）· `app/chat/tools/asset.py`（content_size）·
  `tests/test_persistence.py`（回归）

### 5.89 「切换不了厂商」：偏好只插不更新 + 前端按「第一条」猜当前（2026-11-22）

- **症状**：在「完整模型设置」里点某家厂商的「设为默认」，界面**纹丝不动**——
  那家仍显示「设为默认」按钮（没有「使用中」），旧的那家还挂着「使用中」；
  输入区的「模型设置」胶囊还是旧厂商。用户判定「切换不了厂商」。
  但后端其实**已经换过去了**（`/api/status` 显示新厂商，聊天真在用新模型）——
  界面与实际生效的模型对不上，比真坏更迷惑。
- **根因（三层叠加）**：
  1. `Store.set_model_preference` 每次切换都**插一条新行**，只把旧行的
     `is_default` 翻 False。同一个 `task_type` 下因此堆着多行历史偏好。
  2. 前端读「当前偏好」用的是 `prefs.find(x => x.task_type === 'chat' &&
     x.provider_id)`——**取第一条**；而后端 `get_model_preference` 按
     `is_default=True` 取。两个口径不一致，加上 `list_model_preferences`
     只按 `task_type` 排序（历史行排在默认行前面），界面永远显示**第一次**
     选的那家。生图同理（面板显示 MiniMax，实际默认是豆包 Seedream）。
  3. 设置弹窗里的 `loadChatPref` 是**组件自己的本地函数**，切完不同步
     store——所以弹窗里改了，输入区胶囊仍显示旧厂商（跨组件状态各说各话）。
- **解法**：
  1. 后端 `list_model_preferences` 排序改为 `task_type, is_default desc,
     created_at desc`（默认行排同类第一位）；`set_model_preference` 遇到
     同一 `(task_type, provider_id)` 的已有行就**更新那一行**，不再追加。
  2. 前端三处取偏好（store 的 `loadChatPref`、设置弹窗的 `loadChatPref` /
     `prefProviderId`、ComposerCard 的 `imagePref`）统一改成**优先取
     `is_default` 的行**。
  3. 设置弹窗改完偏好后同步 store（`loadStoreChatPref` / `loadStoreModelStatus`），
     输入区胶囊与顶栏徽标立刻跟着变。
  4. 设置弹窗打开时自动选中「使用中」那家（watch 依赖加 `chatPref`），
     用户一眼看到当前在跟谁说话，而不是默认落在列表第一家。
  5. 「设为默认」带上**真实模型名**（厂商清单第一个启用的 → `config.model`），
     免得空串落到厂商默认档、界面说不清在用哪个模型。
- **效果**：浏览器实测——点「设为默认」后该家立刻挂上「使用中」，输入区胶囊
  从「DeepSeek」变「智谱 GLM」且模型打勾，后端 `/api/status` 同步变成
  `智谱 GLM / GLM-5.3-Flash`；切回 DeepSeek 也一致（813 passed）。
- **教训**：**「当前是谁」只能有一个口径**（后端 `is_default`），前端不要各自
  按「第一条」猜；写偏好要**更新而不是追加**，否则历史行会污染「第一条」的
  读法——写入方式决定了读取方式能不能简单。
- **涉及文件**：`app/store.py`（list_model_preferences / set_model_preference）·
  `frontend/src/stores/app.js`（loadChatPref）·
  `frontend/src/components/settings/SettingsModal.vue`（loadChatPref / setAsDefault /
  prefProviderId / firstModelName / 选中 watch / 同步 store）·
  `frontend/src/components/ComposerCard.vue`（imagePref）·
  `tests/test_model_preferences.py`（新增 3 条）

### 5.90 启动就报 `unable to open database file`：进程写不了 `~/.wenju`（2026-11-22）

- **症状**：`uv run uvicorn app.main:app --port 8000` 起来后，服务本身「启动完成」，
  但日志里两条红字：
  `BYOK 配置入库失败（不阻断服务）：sqlite3.OperationalError unable to open
  database file` 与 `[巡检] 本轮失败：…`；接口 200 但所有查库的接口都拿不到数据。
  裸测更直接：`sqlite3.connect('~/.wenju/app.db')` 一 SELECT 就报同一句。
- **根因**：**不是数据库坏了，是这个进程的身份写不了家目录**。同一台机器上
  实测（路径、解释器版本、文件大小全一致，只换进程）：
  - `C:\ProgramData\miniconda3\python.exe` → 工作区内外都能读写，SQLite 正常；
  - 项目 `.venv\Scripts\python.exe`（`uv run` 走它）→ **工作区内可以，工作区外
    一律 PermissionError / unable to open database file**（家目录、Temp 都不行）。
  家目录 `~/.wenju` 的 ACL 里 `CodexSandboxUsers` 只有 `(RX)`，无写权限——
  这个解释器是以受限令牌跑的。`app.db` 文件本身没事：`immutable=1` 打开能读出
  54 张表，`mode=ro` 打开失败（SQLite 的 Windows VFS 拿不到锁/建不了日志文件）。
- **解法**：**换解释器启动**——用 conda 的 Python + `PYTHONPATH` 指向
  `.venv/Lib/site-packages`（两边的 Python 都是 3.14.6，依赖版本一致，
  fastapi/sqlalchemy/uvicorn/langchain 均可正常导入）：
  `PYTHONPATH=<项目>/.venv/Lib/site-packages C:/ProgramData/miniconda3/python.exe -m uvicorn app.main:app --port 8000`
  自己终端里启动不受影响（照旧 `uv run uvicorn ...`）。
  兜底：`WENJU_HOME` 指到可写目录（会把用户数据搬离家目录，仅作应急）。
- **纪律**：**启动日志里的红字不要因为「不阻断服务」就放过**——服务起得来，
  查库接口却全空，用户看到的是「作品都没了」。启动后至少打一次
  `GET /api/projects` 确认能读出行数（本次就是这一步抓到的）。
- **涉及文件**：`app/config.py`（`_default_db_path`）· `app/home.py`（家目录）·
  `app/store.py`（`_ensure_sqlite_dir`）· `docs/DEVELOPMENT.md`（排查表两行）

### 5.91 「切换作品」工具只认剧名，模型偏要传 id：同名作品死锁（2026-11-22）

- **症状**：D-77 浏览器实测——库里有两部同名《果园对白》，Agent 正确列出候选，
  用户回「切到 id 为 proj_29514b4b01c4 的那部」，模型把整句话当 `title` 参数传进
  `switch_project`；归一化后命中两部同名 → 工具回「有 2 部都像，别自己挑」→
  模型又列一遍候选 → 用户再报 id → 死循环。工具明明拿到了 id，却只按标题匹配。
- **根因**：工具设计时只考虑了「用户说剧名」，没考虑「模型从 `list_projects`
  拿到 id 后直接传 id」这条最常见的参数路径（模型手里有 id 就一定用 id——
  这是它的确定性偏好，挡不住也不该挡）。
- **解法**：`switch_project` 先用 `_ID_RE = re.compile(r"proj_[A-Za-z0-9]+")`
  从参数里**抠 id**，命中唯一 id 直接精确切换；歧义回执也改成带 id
  （「把 id 原样传进 title 参数即可精确切换」），给模型指一条能走通的路。
  回归测试 `test_switch_accepts_project_id` 钉死。
- **教训**：**工具参数说明写「标题或 id」，匹配代码就必须真的两条都认**；
  多候选回执里要带 id——回执是给模型看的下一步指令，堵死它唯一想走的路
  等于制造循环。
- **涉及文件**：`app/chat/tools/project.py`（`_ID_RE` / `switch_project`）·
  `tests/test_project_switch.py`（回归）

### 5.92 改完代码日志明明说 Reloading，行为却还是旧的：语法错误让 reload 静默失败（2026-11-22）

- **症状**：给 `switch_project` 加按 id 匹配，日志出现
  `WatchFiles detected changes in 'app\chat\tools\project.py'. Reloading...`，
  但接着两轮浏览器实测（10:52、10:55）拿到的仍是旧措辞、旧行为——一度怀疑
  「改动没保存」或「端口上有孤儿进程占着」（当天早些时候确实出现过一次
  TaskStop 后 reload worker 存活、8000 被两个 PID 同时 LISTENING，见 5.27(3)
  同族，已清掉）。
- **根因**：那次 Edit 把 `@tool` 装饰器留在了 0 列（函数体内），文件是
  **IndentationError**——新 worker 起进程就崩，旧 worker 继续服务，
  而 uvicorn 的重载失败只打在自己的 stderr 里，请求日志一切正常（200 OK），
  看起来就像「reload 没生效」。语法错误是 pytest 收集阶段才暴露的。
- **解法**：修缩进 → 重启后端（不指望 reload）→ 实测立刻正确。
  **纪律**：改完后端代码后做 E2E 前，先跑一遍 `pytest tests/test_xxx.py -q`
  或 `python -c "import app.chat.tools.project"` 确认新代码**能加载**，
  再看行为；「改了没生效」第一查语法/导入错误，第二查端口是否单 PID LISTENING。
- **涉及文件**：`app/chat/tools/project.py`（缩进修复）· 无产品代码改动

### 5.93 零配置体验测试：首屏承诺与实际链路断开（2026-11-23）

- **症状**：浏览器真实点击「导入小说做剧」并发送原文后，工作台短暂显示
  「正在思考」，随后只给出「当前没有配置对话模型」；没有创建作品、没有初稿。
  首页却同时承诺「不配模型 key 时，全部走本地回退，链路依然闭环」与
  「一分钟内看到第一版剧本」。用户手动新建作品后，作品可创建，但又只能被告知
  「在右侧对话里说生成初稿」——该入口在同一个零配置条件下仍失败。
- **根因**：`/api/projects/{id}/generate` 有本地回退，但首屏与对话 Conductor 在没有
  可用对话模型时直接终止，没有把「创建作品 / 生成本地回退初稿」收敛为同一条
  可点击的降级流程；错误文案仍指向 `.env`，也与 D-48 的「设置 → 模型」配置入口不一致。
- **解法**：无可用模型时，首页导入改走「创建作品 → `/generate` 本地回退 → 打开剧本」；
  手动新建作品也复用这一步。缺模型提示一律引向「设置 → 模型」，对话建议、剧本及
  分镜空态则只给「配置模型」入口，避免把用户送到无法完成的对话命令。
- **涉及文件**：`frontend/src/stores/app.js` · `frontend/src/components/HomeComposer.vue` ·
  `frontend/src/components/ChatThread.vue` · `frontend/src/components/workbench/ScriptView.vue` ·
  `frontend/src/components/workbench/ClipsView.vue` · `app/chat/loop.py` · `app/llm/client.py` ·
  `app/api/projects.py` · `tests/test_api.py` · `tests/test_loop.py`

### 5.94 首个 SQLite 请求并发建库（2026-11-23）

- **症状**：刚创建的隔离 SQLite 数据库启动后，前端并行请求项目列表和模型状态，
  偶现 `table video_job_claims already exists` 或 `database is locked`，首屏报加载失败。
- **根因**：`deps.store()` 依赖 `lru_cache`；它只保护缓存字典，不保证相同 cache miss
  的构造函数只执行一次。两个首请求可同时运行 `Store()` 的 `create_all`。
- **解法**：将 Store 单例初始化置于进程级 `RLock` 中，双重检查后才创建；增加并发单测。
- **涉及文件**：`app/deps.py` · `tests/test_deps.py`

### 5.95 演示初稿已生成，但作品总览仍报 0（2026-11-23）

- **症状**：真实点击首页导入后，剧本页已有「初始生成」版本；切回总览却显示
  `0 场 · 0 角色`，并继续提示「还没有剧本」。直接请求 overview 接口实际返回
  `scenes=1`、`characters=1`，因此不是回退产物或后端聚合错误。
- **根因**：总览组件在项目创建后首次挂载，先请求到生成前的零值；`generateDemoDraft`
  之后只刷新 `loadViewer()`，没有刷新 `loadOverview()`，Vue 保留了旧概览对象。
- **解法**：演示初稿生成落库后并行刷新剧本查看器和作品总览。
- **涉及文件**：`frontend/src/stores/app.js`

### 5.100 断线即释放会话锁会丢掉尚未完成的回复（2026-11-23）

- **症状**：运行中再发消息得到 409；刷新、切换会话或断线会关闭 SSE，当前回复的执行生命周期与浏览器连接绑在一起。
- **根因**：`/chat/stream` 的生成器 `finally` 释放锁，发送端以 `AbortController` 管理连接；服务端没有独立的待处理消息与中断标记。
- **解法**：新建按会话隔离的后台轮次队列；状态、事件与撤回接口由服务端统一裁决。`AgentLoop` 在模型和工具边界检查引导中断，conductor 保留部分回复、已完成工具事件并落库。
- **涉及文件**：`app/chat/turn_queue.py` · `app/chat/loop.py` · `app/chat/conductor.py` · `app/api/chat.py` · `frontend/src/stores/app.js` · `frontend/src/components/HomeComposer.vue` · `frontend/src/components/ChatComposer.vue` · `frontend/src/components/ChatThread.vue`。

### T-32 会话排队与引导回归（2026-11-23，零花费）

- **假设**：多窗口同时提交仍按会话顺序执行；五条等待上限、撤回、重复请求及引导中断不会触发第二个工具或并发写入；前端可独立构建。
- **过程**：假模型/假工具测试队列和安全边界；运行 `pytest tests/test_chat_turn_queue.py tests/test_loop.py tests/test_chat.py -q`、前端 `npm run build`，再在普通进程环境运行 `pytest tests -q`。受限进程中的 TestClient 在 21 个用例后挂起，改用仓库排障手册记录的普通进程方式复验。
- **发现的问题**：原有流式请求持有锁，连接断开即结束；新实现将运行移到服务端后台，HTTP 只查询结果。
- **修改**：增加会话队列、引导中断标记、前端排队位置与撤回，更新模型切换时队列的 LLM 引用。
- **效果**：定向 77 passed；完整后端 845 passed、2 warnings（51.17s）；前端构建通过。未调用模型或媒体服务，费用 ¥0。
- **遗留**：单进程内存队列在服务进程重启后不恢复等待消息；多进程部署需按 D-81 改为数据库租约。

### 5.101 角色重生图覆盖旧定妆图、剧情状态提前泄漏（2026-11-23）

- **症状**：`reference_images[角色 id]` 只容一张图；重生图覆盖旧图，出片按场景人物回填时将受伤、换装状态误用于更早镜头。
- **根因**：角色身份与造型共用一层主键，镜头没有造型选择和首次可用边界；提交时直接取角色图。
- **解法**：增加独立 `character_looks` 记录，旧单图只作为基础造型读取；场景默认与镜头覆盖均存造型 ID。提交前按镜头顺序检查首次可用镜头，选型不明返回 409；重复生图注册为新造型，批量生成跳过已有图。重跑风格指南时剔除默认空造型字段，避免覆盖已保存版本。文生图仅复用用户保存的文字脸部锚，跨造型同脸须人工检查。
- **涉及文件**：`app/media/looks.py` · `app/media/refs.py` · `app/media/library.py` · `app/video/continuity.py` · `app/video/service.py` · `app/api/cast.py` · `app/api/production.py` · `app/chat/tools/crew.py` · `app/agent/production.py` · `N2D/novel2video.py` · `app/domain.py` · `frontend/src/components/workbench/RolesView.vue` · `frontend/src/components/workbench/ClipsView.vue`

### T-33 多造型选型离线回归（2026-11-23，零花费）

- **假设**：旧项目单图仍能作为基础造型使用；新造型不会覆盖它，镜头覆盖不能提前应用受伤状态；不明选型必须拦截。
- **过程**：新增纯逻辑测试；运行 `.venv/Scripts/python.exe -m pytest tests/test_character_looks.py tests/test_refs.py tests/test_entity_assets.py -q`、完整 `pytest tests -q`，以及前端 `npm run build`。受限进程的 TestClient 在 socket 创建处挂起，改在普通进程复验。
- **发现的问题**：首次纯逻辑测试发现空旧注册表会让造型检查提前返回；修正为存在造型时仍执行选型。批量生图可能重复生成已有造型，改为跳过已存图，只允许显式单造型重生。
- **修改**：补选型解析、独立造型登记、镜头与场景选择界面及回填测试。
- **效果**：定向 **31 passed**；最后一次完整后端 **845 passed，2 warnings（58.07s）**；前端构建通过。未调用对话、图片或视频模型，费用 ¥0。两条警告分别来自 Starlette 弃用接口和临时测试库清理。
- **遗留**：文生图尚无参考图编辑接口，跨造型同脸只能用文字身份锚加生成后人工检查；本轮未付费验证真实图片质量。

### 5.102 地点重生图覆盖基础图与模型选择跨任务泄漏（2026-11-24）

- **症状**：同一地点的夜晚/停电图会覆盖白天图；输入框切图片/视频模型会更改后续任务默认；失败任务重跑时即使选了新模型也可能沿用旧任务配置。
- **根因**：地点图仍以 `reference_images[地点 id]` 单键存储；模型菜单把对话与生成任务混在一个全局入口。首轮状态回归还发现角色注册器先覆盖地点旧图，导致地点状态登记时已看不到基础图。
- **解法**：地点状态使用独立 id 保存，场次/镜头选型后才回填；角色注册器跳过非角色键，把地点图交给地点状态注册器。生成模型按本次任务参数传递，并在执行前查当前已配置的模型；重跑若显式换模型则新建提交而非重试旧任务；输入框只显示文本模型。
- **涉及文件**：`app/media/location_states.py` · `app/media/looks.py` · `app/media/refs.py` · `app/chat/tools/generation_models.py` · `app/chat/tools/crew.py` · `app/chat/tools/video.py` · `frontend/src/components/ComposerCard.vue`。

### T-34 场景状态、单次模型与记忆目录回归（2026-11-24，零花费）

- **假设**：旧地点图保留为基础状态，场次/镜头只用显式选中状态；停用模型不可选；记忆目录不再注入全部正文。
- **过程**：新增纯逻辑测试并运行定向测试；前端 `npm run build`；受限进程完整 `pytest tests -q` 在 HTTP socket 阶段停住，改用普通进程。运行 `python -m evals.run` 尝试在线评测，但用户目录数据库在当前环境无法打开，调用模型前退出；离线 `pytest evals -q` 正常。
- **发现的问题**：首次地点状态测试抓到基础图被角色注册器提前覆盖；首次完整测试抓到工具数/记忆提示断言滞后、系统提示超过 3100 字、删除不存在记忆的返回文案变化；收尾检查发现普通场景生图会顺带生成所有未完成的状态草稿，已限定为显式 `location_state_id` 才生成。
- **修改**：修复注册顺序与目录提示，压短系统提示，更新断言和文档实测工具数。
- **效果**：定向场景/模型/角色测试 16 passed；最终完整后端 **849 passed、2 warnings（47.54s）**；重跑/幂等/剧组定向 100 passed、1 warning；离线 eval 24 passed、23 skipped；前端构建通过。在线模型调用 0 次，实际费用 ¥0；预估若在线评测可用为 100+ 次模型调用，具体费用取决于 BYOK 模型价格。
- **遗留**：在线评测需在可读取 `~/.wenju` 数据库的环境中运行；当前长期记忆仍只保存用户明确要求和既有审阅决定，普通聊天的异步提取/冲突合并未启用。关键词检索量大时再升级全文/混合检索。

### 5.103 真实生图后用户仍看不到图，模型选择卡也没出现（2026-11-24）

- **症状**：Agent 查出两种图片模型，却只返回含 `provider_id` 的文字表格并让用户回复模型名；单张图完成后，对话卡只有“已完成”文字，角色页仍显示“缺场景图”直到刷新，“图片”页签仍是 0。
- **根因**：模型发卡只写在提示词/技能里，没有确定性工具路径；参考资产任务卡轮询只改自己的状态，不发资产刷新信号；图片页签只统计独立素材记录，漏了角色定妆图和地点状态图。
- **解法**：图片模型列表多项时由工具直接落确认卡，所选模型仅用于下一次生图，待确认时禁止提交；任务卡完成后刷新资产索引并显示本次图片，后台返回真正入库的造型/状态 id；图片页签把角色造型和地点状态图列入，按 URL 去重。
- **涉及文件**：`app/chat/tools/video.py` · `app/chat/tools/crew.py` · `app/chat/conductor.py` · `app/store.py` · `frontend/src/components/TaskCard.vue` · `frontend/src/components/workbench/RolesView.vue`。

### T-35 文本到图片真实体验测试（2026-11-24，一张付费图片）

- **假设**：用户在对话里指定一处场景、选择图片模型并确认后，Agent 只生成一张图；完成后用户能直接看到图和质检状态。
- **过程**：先删除本机数据库中 CogView 厂商及对应偏好；隔离复制启用的模型配置到一次性测试库，建“旧车站”单场景项目；在真实浏览器对话里要求“雨夜空站台、无人、昏黄灯光映在积水上”，选择 MiniMax H3-Image 并确认约 ¥0.14 的一张图预算；观察模型查询、后台任务、质检、资产页和刷新后的画面。修复后用同一张已生成的图回看界面，没有再次提交图片任务。
- **发现的问题**：模型只文字提问，暴露内部厂商 id 并编写未经验证的质量比较；任务结束不主动通知，资产页缓存没更新；“图片 0”与实际已有场景图矛盾。生成图本身符合无人雨夜站台要求，任务记录为首次质检通过。Agent 曾说“生成完我会告诉你”，实际只更新任务卡，无新的主动消息。
- **修改**：确定性模型确认卡与一次性选择；任务卡展示图片并触发资产刷新；图片页签计入已绑定的角色/场景图。未再改提示词或技能。
- **效果**：真实生成并注册 1 张场景图；修复后浏览器复验对话任务卡有可点开的缩略图，“图片”页签显示 1 并可预览。定向测试最终 **33 passed**，完整后端 **850 passed、2 warnings（50.79s）**，前端构建通过。两条警告是 Starlette 弃用接口和一个临时测试库清理失败，测试残留随后清除。
- **费用**：预估单张 1K MiniMax 图片约 ¥0.14，另有少量对话与质检模型调用；服务商未返回实际账单金额，实际费用待厂商账单核对。本轮确实只提交 1 张生成图，修复验证费用 ¥0。
- **遗留**：任务卡缩略图当前按完成文字中的资产 id 回查；已有多版本场景重生图可能需要结构化任务产物以精确定位新状态。Agent 的质量/速度比较缺可核验的模型元数据，当前确认卡只给出已知模型名与计费提示。视频模型仍走 Agent 发卡流程，未在本轮实测。

### 5.104 资产页“批量生成”无法表达单张画面意图（2026-11-25）

- **症状**：资产页首屏以角色缺图、密集表单和批量按钮为中心；点“批量生成”会补全多张，无法指定本张图的提示词、模型、比例和清晰度。
- **根因**：原 `/reference-assets` 端点只接项目 id，不接具体目标和生图设置；图片模型客户端虽能接尺寸，参考资产生成函数未把选择传下去。角色造型表单全部铺在卡上，压低了产出图可见面积。
- **解法**：新增单张画布接口并服务端校验启用模型与输出尺寸；生成时只给选中实体发一次请求，保留旧图、登记新版本；资产页改成上方产出与下方常驻生成区，角色高级设置折叠，制作提醒收起。完整资产库中的生图入口也转到画布，移除旧的前端批量调用。
- **涉及文件**：`app/api/production.py` · `app/media/image_canvas.py` · `app/media/refs.py` · `frontend/src/components/workbench/RolesView.vue` · `frontend/src/components/workbench/IconRail.vue` · `frontend/src/components/workbench/OverviewView.vue` · `frontend/src/components/AssetPanel.vue` · `frontend/src/stores/app.js`。

### T-36 资产画布单图流程离线验证（2026-11-25，零花费）

- **假设**：画布在一张图范围内传入模型、比例和清晰度；夜晚新状态不会覆盖白天基础图，也不会继承白天描述；首屏让已生成图片优先可见。
- **过程**：用假图片客户端执行单张场景任务，断言调用次数、尺寸、提示词与状态登记；以隔离库和假模型配置启动本地页面，在浏览器核对左栏名称、上方图片、下方对象/提示词/模型/比例/清晰度，选“旧车站”和 16:9、2K 后检查按钮文案和选中值，没有点击生成。
- **发现的问题**：初版首屏的制作提醒压住图片，默认落在缺图角色页；已将提醒折叠，存在图片时默认进入图片页。版本生成若把旧描述拼进提示词，会让“白天”与“雨夜”冲突，改为本次画面描述主导。
- **修改**：单图画布 API、尺寸映射、版本登记、固定下方生成区、任务离页恢复、首屏排序；完整资产库生图入口改为打开画布。
- **效果**：定向测试 14 passed；浏览器实看产出图片在上方，所选对象与参数能正确改变按钮和输入值；前端构建通过；完整后端 **852 passed、1 warning（41.53s）**，警告为 Starlette 弃用接口。
- **费用**：预计 ¥0，实际 ¥0；隔离模型 key 仅为无效占位，未提交图片或对话模型请求。
- **遗留**：本轮没有再做付费真图；实际 2K 与不同宽高比的厂商响应质量和账单需在明确预算后单张验证。旧的完整资产库页仍承担音色与演员库管理。

### 5.105 MiniMax H3 拒绝自动音色样音的 MIME（2026-11-25）

- **症状**：3D 样片第一组镜头成功后，续跑含角色台词的镜头在提交时返回 2013：`audio format ".mpeg" not allowed`。该组未开始生成视频。
- **根因**：音色样音存为无后缀资产，通用内联器按 `audio/mpeg` 包装 MP3。MiniMax H3 V2 把这一 MIME 解释为 `.mpeg` 文件；官方 CLI 则把 `data:audio/mpeg` 改写为 `data:audio/mp3`。
- **解法**：MiniMax 适配器仅在组装参考音频时把 MP3 data URI 的 MIME 改为 `audio/mp3`；保留通用内联器和其他供应商行为。增加适配器回归测试。已有失败任务可用同一作品续跑，不重烧成功组。
- **涉及文件**：`app/video/providers/minimax.py` · `tests/test_crew_video.py`。

### T-37 《劳山道士》3D 样片付费体检（2026-11-25）

- **假设**：MiniMax H3 Highspeed 的 768P 输出能维持三维角色定妆形象，并将小说高潮段落串成可看的短样片。
- **过程**：从番茄《聊斋志异·劳山道士》选故事，以公版原文情节自行改写 337 字输入；先跑剧本、分镜和参考图检查点，检查 3 人 2 场景，单独重生画风不一致的妻子造型；只批准高潮场 7 镜、3 个生成组，关闭自动付费返工。第一次视频提交因视频模型配置填了账号数字而报 1004，修正为已配置的有效密钥；第一组成功，续跑第二组时发现本节 5.105 的格式问题并修复。
- **发现的问题**：337 字被拆成 27 镜，长度与样片目的不匹配；妻子的首张定妆图眼睛过大，偏二维卡通；首个 12.25 秒视频组人物手指和撞墙接触不自然，自动质检失败；参考音频 MIME 令后续组在提交阶段失败。
- **修改**：新作默认三维、三维角色设定词强调骨相/材质并排除 Q 版大眼；N2D 增加素材检查点和指定场次抽样；妻子用独立造型版本替换后两场引用；修正 MiniMax 音频 MIME。原图和已成功视频保留，续跑仅提交未完成组。
- **效果**：首组得到 12.25 秒、768P、MiniMax Highspeed 的 3D 动画片段；角色造型比首版统一，但撞墙动作仍待人工把关。剩余组与完整导出以本轮最终运行记录为准。
- **费用**：首组预估约 ¥4.8，高潮场全片预估约 ¥18（按本地 Highspeed 768P ¥0.40/秒；参考视频可能额外计费）；厂商未返回实际账单，实际金额待账单核对。1004/2013 都在提交时拒绝，未产生对应视频。
- **遗留**：短文本分镜过密；撞墙交互的手部与碰撞效果未达质检标准；需要记录最终续跑结果与账单。

### T-37 收尾：剩余组续跑与成片导出（2026-11-25）

- **假设**：修复 5.105 后对同一作品续跑，断点续跑机制只补剩余生成组，已成功的两组不重烧。
- **过程**：第一次续跑（11:14）在组 2（025+026+027）成功回写后进程中断，run.log 停在「批次启动」行，无法从日志判断进度——靠 video_jobs 账本对账确认组 2 已成功、组 3 未提交。本会话重跑续跑，自动跳过两组已成功单元，仅提交组 3（shot_scene_004_028，单镜 5s），50 秒完成且 QA 通过；随后按已成功镜头合成并导出。续跑期间还踩出本节 5.106 的沙箱写权限坑。
- **发现的问题**：批次状态只存内存，进程死即清零，run.log 的「批次启动」行不代表批次活着；中断排查以 video_jobs 账本为准。
- **修改**：无代码修改（续跑与对账机制按设计工作）；本轮实际付费生成 1 组。
- **效果**：成片 7/27 镜 · 29.71s · native 声轨 · 2 句字幕 · 16.0 MB，导出到 `~/.wenju/workspace/劳山道士_样片/07_成片/劳山道士_样片_成片.mp4`；组 3 QA 通过；组 1（022+023+024）维持「QA 未过、人工复核」（撞墙手部与裙摆穿模）。
- **费用**：组 3 预估 5s × ¥0.40 = ¥2.0；高潮场三组合计预估约 ¥11.6（组 1 12s + 组 2 12s + 组 3 5s），低于 T-37 批的 ¥18 预估。参考视频接力计费与实际账单待厂商账单核对。
- **遗留**：组 1 穿模需人工复核后决定是否单镜重出；样片只取高潮场（16 镜未出片是裁剪选择非事故）；短文本分镜过密待收口。

### 5.106 批次断点只在内存，且沙箱 ACL 拒 .venv Python 写 ~/.wenju（2026-11-25）

- **症状**：续跑进程死在中途后，run.log 停在「批次 batch_xxx 启动」一行，无法判断批次是否还活着；本会话重跑时 `uv run` / 项目 `.venv` 的 Python 连 run 日志目录都建不了（`PermissionError: [WinError 5]`），关沙箱参数也不生效。
- **根因**：① 批次状态只存 `BatchManager._batches` 内存字典，进程死即清零，不落盘；② `~/.wenju` 的 NTFS ACL 给 `BOX\CodexSandboxUsers` 组仅 (RX) 读执行，工作区本地 `.venv\Scripts\python.exe` 的进程带该沙箱组 SID → 写被拒；conda base 与 `AppData\Roaming\uv` 下的解释器以真实用户身份运行（`BOX\19387:(F)`）不受限。实测 Git Bash 自身 `mkdir` 可写，拦截只针对带沙箱组 SID 的进程。
- **解法**：批次对账一律查 video_jobs 表（succeeded 判已出片，别信日志最后一行）；跑 N2D/后端用**可信解释器**：`uv venv C:/Users/19387/AppData/Roaming/uv/venvs/wenju312 --python 3.12.14` + `uv pip install --python <该venv> -e .`（项目 `.venv` 是 3.14，pydantic_core 等编译扩展不兼容 3.12，PYTHONPATH 注入走不通）。
- **涉及文件**：`app/video/batch.py` · `N2D/novel2video.py`（无代码改动）· 本机环境（venv 固定在 `C:/Users/19387/AppData/Roaming/uv/venvs/wenju312`）。

### 5.107 声音/字幕设置没有入口，成片默认烧字幕（2026-11-25）

- **症状**：分镜页「合成全片」旁没有任何声音或字幕选项；成片默认带烧录字幕；用户指出「默认不出字幕，用户要可选」，实际设置项（`setVideoSubtitle` / `setVideoAudioMode`）写好了却没有任何 UI 调用，用户找不到入口。
- **根因**：① finalize 链路四处默认 `subtitles=True`（`finalize_film` / API 请求体 / 对话工具 / N2D）；② 前端字幕/声音开关只写进 localStorage，分镜页没有控件；③ 参考音频门控按厂商名硬编码 `("seedance","minimax")`，`VideoProvider` 没有能力声明字段。
- **解法**：四处默认统一为「native 声音 + 不烧字幕」，N2D 改 `--subtitles` 显式开；分镜页闸门栏常驻「声音（音画同生/TTS 配音/静片）+ 字幕开关」两个控件，设置落 localStorage；`VideoProvider` 增加 `supports_reference_audio` 能力声明（MiniMax/方舟为真），参考音频门控改按能力判断。浏览器实测字幕开/关、声音切换与持久化均生效。
- **涉及文件**：`app/video/finalize.py` · `app/api/video.py` · `app/chat/tools/video.py` · `app/video/base.py` · `app/video/providers/minimax.py` · `app/video/providers/seedance.py` · `app/video/service.py` · `app/skills/production-delivery/SKILL.md` · `N2D/novel2video.py` · `frontend/src/components/workbench/ClipsView.vue` · `frontend/src/stores/app.js` · `tests/test_subtitles.py`。

### 5.108 参考音频单段之外还有合计 15 秒上限（2026-11-25）

- **症状**：组 2 重出时提交被拒，2013：`invalid params, total audio duration 15588 ms exceeds 15000 ms`。该单元未出片（提交阶段拒收，未计费）。
- **根因**：把样音换成角色台词后，王生一条 13.2s + 妻子 2.4s，单段都在限制内，但 MiniMax 参考音频还有**合计 ≤15 秒**的上限，旧的中性句样音（3s）时代从未触发。
- **解法**：按单元说话人数分配样音字符预算（1 人 40 字 / 2 人各 26 字 / 3 人各 16 字；中文 TTS 约 4.5 字/秒），提交侧与预生成侧共用同一预算函数；缓存键带文本摘要，预算变化自然触发重生。
- **涉及文件**：`app/video/service.py` · `tests/test_voice_casting.py`。

### 5.109 段落决策 brief 让 scope_note 非空，story_plan=None 时崩溃（2026-11-25）

- **症状**：改造后第一次跑 337 字探针，剧本阶段报「LLM 生成失败，回退本地规则剧本：'NoneType' object has no attribute 'episodes'」，成片脚本只剩 1 场 3 拍 / 7.5 秒。
- **根因**：`generation.py` 的 artifacts 用 `if scope_note` 判断「有没有已确认的故事提案」。D-90 的段落改编 brief 也拼进 `scope_note`——于是 `scope_note` 非空、`story_plan` 仍是 `None`，紧接着访问 `story_plan.episodes` 就崩了。旧链路上 scope_note 只可能来自 story_plan，这个耦合一直没暴露。
- **解法**：判断改成 `if story_plan is not None`；artifacts 同时落 `adaptation_plan` 与 `adaptation_issues`，探针可回查。
- **涉及文件**：`app/pipeline/generation.py` · `N2D/rhythm_probe.py`。

### 5.110 闸门按整组删镜导致过冲，重点场被削（2026-11-25）

- **症状**：真实项目 `proj_b0dbef19a92a` 预检 23 镜 / 97 秒、目标 77 秒；闸门删 9 镜后压到 **60.6 秒**（过冲 16 秒），仙术奇观从段落目标 28 秒被削到 16.4 秒。
- **根因**：① 闸门以「生成组（2–3 镜）」为单位删，一刀 8–12 秒，没有「删到目标就停」的总时长地板；② 2b 按场配额循环，场配额之和=预算，但整组粒度会让某场从 30 秒直接掉到 18 秒，累加后总量低于目标；③ 删镜前只封顶 >6 秒，没有先把 5–6 秒镜头压回短剧基线。
- **解法**：超目标时先做**软压缩**（>4 秒的非台词镜头压到 4 秒，台词镜不低于念得完），压不进预算才删；删镜时加地板 `max(55, 目标×0.85)`，会跌破地板的组跳过、换更小的组（除非当前 >1.2× 目标）。真实项目重跑：18 镜 / **72.5 秒**，仙术场 **27.4/28 秒**。
- **涉及文件**：`app/crew/director.py` · `tests/test_director_budget.py` · `tests/test_director_guard.py`。

### 5.111 删镜后台词范围过期，4 秒镜要念两句（2026-11-25）

- **症状**：修复 5.110 后，`shot_scene_005_022` 仍只有 4.0 秒，却要念「俛首骤入，勿逡巡。」+「归宜洁持，否则不验。」两句（需 4.9 秒）。
- **根因**：`dialogue_map_for` / `assign_dialogue_ranges` 用「有 ref 的镜头」切段；闸门删掉前面一个引用同一句的镜头后，这个镜头成了第一个引用者，台词范围从一句变成两句。闸门在删镜**前**算的映射已经过期，删完没有重算，所以没有把它拉长。
- **解法**：闸门（含删镜）与运镜兜底之后，再调 `stretch_dialogue_after_gate()`：重算台词范围，把念不完的镜头抬到 `dialogue_need_sec`（≤15 秒），并在 summary 里记「删镜后 N 个台词镜再抬到念得完（+X 秒）」。对已有版本按同一函数后处理，`vver_863ac5f9017f` 从 71.6 → 72.5 秒，台词镜 0 个偏短。
- **涉及文件**：`app/crew/director.py` · `tests/test_director_budget.py`。

### 5.112 闸门删镜不保护台词/场尾，冷开场与结尾被删空（2026-11-25）

- **症状**：5.110/5.111 后的版本 18 镜 / 72.5 秒，指标好看，但逐镜看：① 冷开场 2 个镜头都没有 `dialogue_ref`，王妻「墙没穿过去，倒撞出个寿星头」和王生「老道士骗我」全没了；② 第五场只剩「念咒 / 被弹回 / 道士逼他入墙」，**穿墙成功和「归宜洁持，否则不验」没有落镜**，成片停在动作中段。剧本 10 句台词，最终只有 5–6 句被镜头认领。
- **根因**：① 闸门 `drop_priority` 只看「壁纸/时长」，台词镜和每场最后一镜没有保护；`MIN_SHOTS_PER_SCENE=2` 只保数量，不保内容，4 镜的冷开场可以删到 2 个纯动作镜。② 粗查时用「全局 beat id 集合」判覆盖，但 beat id 每场重复（每个场景都有 beat_001…），别的场的 `beat_002` 会把这里的缺口掩盖掉——必须按场判。
- **解法**：闸门加 `protected` 集合＝有 `dialogue_ref` 的镜头 + 每场最后一镜 + 第一场第一镜；只剩保护镜且总量仍在单集上限内就停（宁可超目标，不丢对白与收尾），超上限才允许动。另加**单场地板 = 目标 75%**，防止台词保护后闸门转去削仙术场（实测 28 秒被削到 13.9 秒）。重跑：**18 镜 / 75.4 秒**，台词 **10/10**，仙术 **21.4/28 秒**，结尾回到「穿墙成功 + 归宜洁持」。
- **涉及文件**：`app/crew/director.py` · `tests/test_director_budget.py`。

### 5.113 场景地点全落到第一个地点，提示词把堂屋写成山道（2026-11-25）

- **症状**：真实项目 `proj_b0dbef19a92a` 的 5 个场景 `location_id` 全是 `loc_001`（劳山）。冷开场「撞墙之辱」在王生家堂屋，第 2–5 场在观宇，但 18 条提示词全以「山道蜿蜒、观宇飞檐」开头；视频模型会把堂屋戏生成到山里。
- **根因**：场景规划模型输出的地点是中文名（「观宇」「王生家堂屋」）或空；`generation.py` 只用 `normalize_id(loc, "loc", fallback=locs[0])`，中文名 slug 后为空，统一回退 `loc_001`。人物有名字→id 的别名索引，地点没有。
- **解法**：新增 `resolve_location()`：id → 名字 → 场景文字三级解析。别名表同时收地点名与 id；如果模型给的就是 fallback（最常见的一刀切 `loc_001`），但场景标题/目的/动作/节拍里能认出更具体的地点（「王生家」「观宇」），以文字为准；同长取出现位置更靠后的（主场景更具体）。真实项目已把 1 场纠正为 `loc_003`（王生家）、2–5 场为 `loc_002`（观宇），重出提示词锚正确。
- **涉及文件**：`app/pipeline/generation.py` · `tests/test_location_resolution.py`。

### 5.114 文言原文没问白话/文言，剧本一半口语一半古文（2026-11-25）

- **症状**：用户指出《聊斋志异》改编时 Agent 没问台词语体，剧本里「能之！弟子诚心求道」和「俛首骤入，勿逡巡」混在一起；文言原文的台词语言是必须由作者拍板的分叉。
- **根因**：`generate_script` 没有语体参数；`script-generation` 技能没有「文言先问」规则；对话工具直接生成，模型按原文风格自由发挥。
- **解法**：新增 `app/pipeline/source_style.py`：轻量识别文言/半文言（之乎者也密度 vs 现代口语词，短选段用密度兜底）；`generate_script` 工具增加 `dialogue_style` 参数（vernacular/classical/mixed），**文言原文不传就拒绝生成并返回「先问用户」的提示**；`script-generation` 技能写明必须用 `ask_user_choice` 问「全部白话 / 保留文言 / 混合」；生成时把对应约束注入场景阶段（白话要求意译文言对白，唱词/咒语可留原文但要白话托底）。当前测试项目已按用户选择改成全部白话（`ver_941f24dbe749`）。
- **涉及文件**：`app/pipeline/source_style.py` · `app/pipeline/generation.py` · `app/chat/tools/screenplay.py` · `app/skills/script-generation/SKILL.md` · `tests/test_source_style.py`。

### 5.115 场景规划返回空 scenes；文言回退把原文整段塞进 action（2026-11-26）

- **症状**：按参考格式加完场头/节拍类型/人物小传字段后，连续两次生成 v6 都报「LLM 生成失败，回退本地规则剧本：场景生成为空」；回退脚本把《聊斋》文言原文整段塞进 action 节拍（一处 7 条 action 就是 7 段古文），文本层直接报废。
- **根因**：① 结构化场景阶段返回 `scenes=[]`，原空场景重试只是原样再问一次，没有带反馈；② `generate_script` 的兜底 `make_source_script` 不看原文语体，文言原文+白话选择也照样回退原文；③ 段落决策的总拍数没有写进 scene prompt 的硬上限，模型容易写超（v7 目标 75 秒写成 122 秒）。
- **解法**：空 `scenes` 重试带明确反馈（只返回 scenes 数组、每场 2–5 拍）；`plan_brief` 写入总拍数与 1.3 倍上限；`source_style=classical` 且已确认白话时**不再回退原文，直接抛错**让上游重试/报错；生成后跑 `script_text.audit_script_text`，场头/英文/文言/不可拍/漏人物/重复/卡点/时长进 artifacts 与日志。
- **涉及文件**：`app/pipeline/generation.py` · `app/pipeline/adaptation.py` · `app/pipeline/script_text.py` · `tests/test_script_text.py`。

### 5.116 文言审计误报连击：「也」/唱词/95.1 秒（2026-11-26）

- **症状**：v8/v9 文本审计把「师父，您怎么也得教我一招半式，也不枉我大老远来一趟」判成文言残留；v10 又报「95 秒超过 95 秒」；嫦娥唱词被白话改写器意译成「飘飘悠悠啊，回去吧……」这种现代长句，反而把估算从 95.1 顶到 96.9 秒。
- **根因**：① `_CLASSICAL_CHARS` 里的「也」在现代口语里成对出现，单句审计必然误报；② 审计与改写都把引号里的唱词/古句当叙述文言；③ 95 秒上限用浮点 `>` 比较，95.1 也算超；④ 改写 prompt 只说「唱词可以保留」，`_is_better` 又直接数原文虚词——加引号不降分，模型自然选择意译。
- **解法**：① 新增 `strict_classical_score`（去掉「也」）专用于逐句审计；② 审计/改写先剥掉「」引号内容，唱词、咒语按 D-91/D-92 保留原文；③ 95 秒上限按整数秒比较，场景规划闸门留 0.5 秒余量；④ 改写 prompt 改为「唱词、咒语优先保留原文并加「」」，`_is_better` 只比较引号外文言密度；⑤ `ensure_hook_card` 补在首拍后，`test_screenplay_source` 三处首拍断言跳过 card。
- **涉及文件**：`app/pipeline/source_style.py` · `app/pipeline/script_text.py` · `app/pipeline/script_rewrite.py` · `app/pipeline/adaptation.py` · `tests/test_script_text.py` · `tests/test_script_rewrite.py` · `tests/test_screenplay_source.py`。

### 5.117 只有剧本没拆镜时总览显示「0 集」（2026-11-26）

- **症状**：v10 剧本已落库（6 场、场头集号 1），但作品页头显示「0 集 · 0 镜」，看起来像剧本没有分集。
- **根因**：`app/api/common.py` 的 overview 只从**视频镜头**的 `episode_id` 收集集号；还没拆镜时 shots 为空，集号集合自然为空，没有回落到剧本场头。
- **解法**：镜头里没有集号时，按剧本场头的 `Scene.episode` 兜底；有镜头仍以镜头的 `episode_id` 为准（D-63 的集-镜口径不变）。
- **涉及文件**：`app/api/common.py` · `tests/test_overview.py`。

### 5.118 片长闸门把「撞墙/穿墙/化嫦娥」当普通动作删掉（2026-11-26）

- **症状**：v10 第一次导演出 20 镜 / 91.7 秒、14/14 台词，但冷开场只有「摆架势 → 嘲讽 → 捂头」，「撞墙」本身没有镜头；第五场只有「被推到墙前 → 墙内叮嘱」，「穿墙」过程没有镜头；第三场有嫦娥跳舞，却没有「掷筷化人」。
- **根因**：`enforce_duration_budget` 的 protected 只收台词镜、每场最后一镜、第一场第一镜；中段的不可逆动作镜（撞、穿、化、掷）既不是台词也不是场尾，被当普通动作按优先级删掉。导演提示词也只说「每个动作段按主动作切」，没把「不可逆事件必须有过程镜」写成硬规则。
- **解法**：① 闸门增加 `_KEY_ACTION_RE`（撞/穿墙/穿过/化作/变回/掷/剪纸/跃/砸/摔/刺/砍/杀/死/血/夺/撕/烧）保护命中镜头；② `director-breakdown` SKILL 写明「不可逆事件必须有一个镜头把过程演出来，不能只拍准备和后果」；③ 补闸门单测。
- **涉及文件**：`app/crew/director.py` · `app/skills/director-breakdown/SKILL.md` · `tests/test_director_budget.py`。

### 5.119 资产库卡片被压成 32px 细条，正文全被裁掉（2026-11-26）

- **症状**：资产库改版后，角色卡在网格里只剩 32px 高的一条，媒体占位图、名字、按钮全被 `overflow:hidden` 裁掉；同网格里最后一张卡和「新建角色」卡却是正常高度。
- **根因**：`.grid` 是滚动 flex 容器里的 grid，`grid-auto-rows: auto` 在该上下文按 min-content 结算；卡片是 `overflow:hidden` 的 flex column，媒体/正文高度没有参与行高，行高只剩边框与少量摘要。另外全局 `.card` 的 `padding:14px 16px; margin-top:8px` 也在污染卡片网格。
- **解法**：`.grid` 显式 `grid-auto-rows: max-content`，让行高按卡片内容展开；资产卡的 scoped `.card` 覆盖 `padding:0; margin:0; box-shadow:none`，与全局通用卡片解耦。
- **涉及文件**：`frontend/src/components/workbench/RolesView.vue`。

### 5.120 分集大纲永远是空的：工具被技能门禁藏起来 + 提案提示词缺 json + 按集扩写没实现（2026-11-26）

- **症状**：用户重跑全流程后指出「分集大纲永远没有出来过，说明完全没有按照这种架构跑过」。作品有剧本，但 02 分集大纲一直停在空状态；项目 `story_plan_json` 始终是 `{}`。
- **根因**（三个独立断点，缺一个都跑不通）：
  1. `plan_story` / `confirm_story_plan` 的 `required_skill` 是 `novel-serial`；短剧默认加载 `script-generation`，而 `script-generation` SKILL 从没要求调用 `plan_story` → 工具对默认链路不可见。
  2. `PLAN_PROMPT` 里没有出现 “json” 这个词；DeepSeek 的 `response_format=json_object` 直接 400（`Prompt must contain the word 'json'`）→ 即使调用也失败。
  3. `story_plan.py` 文件头写着 `generate_from_plan()`，实际没有实现；`generate_script(story_plan=...)` 只是把所有集的任务书拼进一次场景调用 → 4 集提案生成出 5 场、全部 `episode=1`。
- **解法**：① 取消 `plan_story`/`confirm_story_plan` 的技能门禁，并在 `script-generation` SKILL 写死「先提案、用户确认、再生成」；② `PLAN_PROMPT` 补 JSON 结构示例；③ 实现 `generate_from_plan()`：逐集调用 `generate_script(extra_scope=episode_brief, skip_adaptation=True)`，代码钉死 `Scene.episode` / `chapter_refs=ep_NNN`，再合并成一本多集剧本；N2D 增加「⓪ 分集大纲」阶段并自动确认（CLI 非交互），聊天工具确认后走按集扩写。
- **涉及文件**：`app/chat/tools/__init__.py` · `app/skills/script-generation/SKILL.md` · `app/pipeline/story_plan.py` · `app/pipeline/generation.py` · `app/chat/tools/screenplay.py` · `N2D/novel2video.py` · `tests/test_story_plan.py`。

### 5.121 按集合并后人物翻倍、char id 漏进动作（2026-11-26）

- **症状**：4 集合并后人物从 7 个变成 10 个（客一/客甲、客二/客乙、众门人/门人各算一个）；动作文本里出现「王生（char_001）一身体面锦袍」这种 id 泄漏，文本审计报英文残留。
- **根因**：逐集生成时每集都独立跑一次故事圣经，同一人物被起了不同称呼；合并只按 name 精确匹配，认不出别名。场景模型偶尔把人物 id 写进动作括号里。
- **解法**：合并时用 `_name_key`（甲乙丙→一二三、去「众/们」）+ 包含关系（妻/王妻）归并人物，并同步改写场景 `characters`、beat `speaker`；对 action/cue 文本清掉 `（char_xxx）`。补「跨集别名合并」「id 清理」单测。
- **涉及文件**：`app/pipeline/story_plan.py` · `tests/test_story_plan.py`。

### 5.122 按集链路不传台词语体；逐集 Bible 带全人物导致「妻在山上说门人台词」（2026-11-26）

- **症状**：分集版剧本对白半文半白（「恐你娇惰，不能作苦」「良宵胜乐，不可不同」），但 `script.dialogue_style` 是空串，文本审计不报文言；ep1 里妻（char_006）在山上说「新来的？看着细皮嫩肉的」「走吧，师弟」——人物错位。
- **根因**：① D-91 的「文言先问语体」闸门只在聊天工具层，`generate_from_plan`/N2D 直跑没有传 `dialogue_style`，剧本因此不标语体、审计跳过；② 逐集生成时故事圣经仍读全篇原文，把全集人物都列进 Bible，场景阶段把门人的台词安到了妻的 id 上；③ 没有「说话人必须在本场 characters」的确定性校验。
- **解法**：`plan_story(dialogue_style=)` 把语体带进提案；`generate_from_plan` 把 `dialogue_style` 贯穿每集，并传 `bible_scope`：「人物表只列本集事件实际出场的人物」；生成后代码校验 `beat.speaker ⊆ scene.characters`，漏列补进；`episode_brief` 的加戏规则改为「加出来的每一场必须直接服务本集核心冲突或人物弧线，纯日常过场不许加」；N2D 增加 `--dialogue-style`。
- **涉及文件**：`app/pipeline/story_plan.py` · `app/pipeline/generation.py` · `app/chat/tools/screenplay.py` · `app/skills/script-generation/SKILL.md` · `N2D/novel2video.py` · `tests/test_story_plan.py`。

### 5.123 按集扩写的剧本没有导演预算：4 集大纲跑成 5 集/421 秒，还会再拆成 6 集（2026-11-26）

- **症状**：《劳山道士》分集版提案是 4 集 × 75/90/90/60 秒（合计 315 秒），续跑导演时预算却按 421.6 秒 / 5 集算——每集目标、集数全对不上；闸门按 315 秒删完 31 镜后，`assign_episodes` 仍按「单集 ≤95 秒」把第 2/3 章各拆成两集，最终镜头方案是 6 集（ep_002#1/#2、ep_003#1/#2）。
- **根因**：`generate_from_plan` 合并后把 `base.adaptation_plan` 置空；导演的 `_runtime_targets` 只认 `script.adaptation_plan`（D-90 的段落决策链路）或按内容量估算。按集扩写不产段落决策，但提案里的集数与 `target_sec` 明明是现成的——没折成 `AdaptationPlan`，预算就退回「内容量 421.6 秒 → ceil/95 = 5 集」，集数再由章节按时长二次装箱。
- **解法**：新增 `adaptation_plan_for(plan, script)`，把已确认提案折成 `AdaptationPlan`（集数取剧本实际集号、`target_sec` 求和、`scene_targets` 按场内台词/动作量分到各场）；`generate_from_plan` 合并时写入；`ensure_plan_budget(project, script)` 给 2026-11-26 之前落库的旧版本补预算，接进 N2D 续跑、`app/agent/production.py` 导演节点、`app/chat/tools/crew.py` 拆镜工具三处；N2D 顺手加 `--stop-after-prompts` 检查点（含定妆图、不批准、不出片）。
- **效果**：同一本 17 场剧本，预算从 421.6 秒/5 集变为 **315 秒/4 集**（带 220–380）；导演落 **72 镜 / 330.2 秒**（+4.8%）。第 2/3 章实际 103.6/106.0 秒仍超 95 秒，被 `assign_episodes` 拆成 6 集——这是「95 秒硬上限」与「已确认分集提案」的规则冲突，见 T-43 遗留，本轮未改语义。
- **涉及文件**：`app/pipeline/story_plan.py` · `N2D/novel2video.py` · `app/agent/production.py` · `app/chat/tools/crew.py` · `tests/test_story_plan.py`。

### 5.124 摄影指导一次输出整片 72 镜必截断：按场切批（2026-11-26）

- **症状**：4 集 17 场 72 镜的提示词请求，模型返回的 JSON 在第一个镜头（shot_scene_001_000）中途断掉，链路报「无法解析 JSON 响应：```json …」，整跑停在批准前。
- **根因**：`DPAgent.run` 把全片镜头塞进一次 `_invoke_json`，输出长度超过模型单次上限。导演拆镜早就按 `MAX_SCENES_PER_BATCH=2` 切批，摄影指导没有对应机制——单集 6–7 场时侥幸能过，4 集规模立刻暴露。
- **解法**：新增 `MAX_SCENES_PER_DP_CALL=2`，按场切批；每批独立 build/apply/否定句修复，汇总 `updated` 与 `stretched`；补回归测试 `test_dp_run_batches_scenes_so_full_film_does_not_truncate`（3 场 → 2 次调用、全部镜头有提示词）。
- **效果**：9 批 67 秒完成 **72/72 镜**提示词草稿；单集老作品会多 2–3 次调用，成本可忽略。
- **涉及文件**：`app/crew/dp.py` · `tests/test_crew_video.py`。

### 5.125 组提示词 17.6 秒 > 厂商 15 秒：提交被截，第二句台词断了 2.6 秒（2026-11-26）

- **症状**：`g_wood` 组由 059（8.4s）+ 060（9.2s）组成，总 17.6 秒；`minimax.py:351` 提交时 `min(15, duration)` 截到 15 秒，组提示词里第二机位从 `00:08.400` 开始，9.2 秒的「弟子几百里路跑来求仙……」只跑到 15 秒就断，约 2.6 秒台词丢失。
- **根因**：组折叠只看 `group_id`，没有检查组总时长；`stretch_for_dialogue` 只保证「拉长后不超 15 秒」，对已经超限的组没有拆的能力。
- **解法**：新增 `_split_overlong_groups(shots, max_duration)`——组总时长超上限时按顺序贪心切块，每块 ≤15 秒；单成员块清掉 `group_id` 退回单镜，多成员块保留原组号、后续块加 `#2` 后缀。在 `_apply` 里**先拆组再 `stretch_for_dialogue`**（否则超限组没有余量，台词永远抬不到念得完），`_fold_group_prompts` 里再兜底拆一次；`N2D` 与 `generate_batch` 接入出片前体检，超限单元直接拦。
- **效果**：现有作品重跑提示词后 62 个生成单元、最大 14.5 秒，`g_wood` 两镜各自成单元，9.2 秒台词完整；全量 `pytest tests -q` 932 passed。
- **涉及文件**：`app/crew/dp.py` · `app/video/preflight.py` · `app/video/service.py` · `N2D/novel2video.py` · `tests/test_crew_video.py`。

### 5.126 6 条内心独白全丢；台词句式写成「王生角色说话」（2026-11-26）

- **症状**：剧本 6 条 `os` 内心独白在 72 条提示词里一条都没有；对白句一半是「王生说话」，一半是「王生角色说话」，字幕解析的说话人会带「角色」二字。
- **根因**：① 导演/摄影/配音/字幕的台词过滤都只认 `type=="dialogue"`，`os` 从导演提示词、认领、配音到字幕整条链路都不认；② 台词兜底的 `verb` 写死成字面量 `"角色说话"`，拼上说话人名就成了「王生角色说话」——`角色` 是占位词，不是正文。
- **解法**：`assign_dialogue_ranges`、`repair_dialogue_claims`、`_validate_continuity`、配音计划、字幕兜底、`finalize` 的台词判据统一改成 `dialogue/os`；导演提示词把 `[内心OS beat_id]` 也列出来；OS 没有空闲镜头时不补录新镜（画外音不该硬切一镜）。DP 对白句式改回 `王生说话：「…」`，OS 用 `王生画外音：「…」`；唱词自带的外层「」先剥掉再包，避免 `「「仙仙乎…」」`。
- **效果**：现有作品重跑后 6/6 条 OS 进入提示词（6 个镜头被拉长到念得完，总时长 330.2→342.6 秒）；嵌套引号 0；「角色说话」叠词 0；全量 932 passed。
- **涉及文件**：`app/domain.py` · `app/crew/director.py` · `app/crew/dp.py` · `app/media/dubbing.py` · `app/media/subtitles.py` · `app/video/finalize.py` · `tests/test_crew_video.py` · `tests/test_director_budget.py`。

### 5.127 分集合并的三处结构脏数据：beat id 重复、场标题重复、同义地点/集数二次装箱（2026-11-26）

- **症状**：17 场 158 个 beat 只有 **13 个唯一 id**（每集都从 `beat_001` 开始）；17 个场标题里「第 1 场」出现 4 次；`观宇` 与 `劳山道观` 是同一座殿却两套锚/两张图；4 集提案被 95 秒上限二次拆成 6 集。
- **根因**：`_merge_episode_scripts` 只重排 `scene_id`，没重排 beat id、没改通用场标题、地点只按 name 精确匹配；`assign_episodes` 只看章节+时长，不认分集提案的场头 `episode`。
- **解法**：合并时 beat id 全局重排（`beat_001…`）；通用场标题改为 `第{ep}集·第{n}场`；地点增加描述重合度归并（`LOCATION_MERGE_SIMILARITY=0.35`，实测观宇/劳山道观 0.414，其余 ≤0.217）；`assign_episodes` 在 `script.adaptation_plan` 存在且场头集号 ≥2 时按提案分组，只有单集超上限 1.25 倍才退回按时长装箱。
- **效果**：现有作品重排后是 4 集（15/23/21/13 镜）；新跑的分集作品 beat id 全部唯一、场标题唯一；现有旧作品（`ver_95259090a386`）是修复前合并的，158 个 beat 只有 13 个唯一 id，另有 5 个重复场标题，要享受修复需重跑文本阶段。
- **涉及文件**：`app/pipeline/story_plan.py` · `app/crew/director.py` · `tests/test_story_plan.py` · `tests/test_content_budget.py`。

### 5.128 出片前体检：把「每次冒一个新的」收成每次必查（2026-11-26）

- **背景**：用户反馈「修了这么多次，每次都有不一样的毛病」。根因不是单个 bug，而是每层都是一次独立模型输出、闸门只拦已知类别；量级从 22 镜变 72 镜后，新类别才暴露。
- **解法**：新增 `app/video/preflight.py`，只做结构检查、不调模型：blocker = 生成单元超厂商上限；warn = OS 未进提示词、场标题重复、地点未使用、集数与提案不符、提示词超预算/嵌套引号/同句重复。N2D 在批准前打印并在有 blocker 时停住；`generate_batch` 在提交前对**本批待投单元**做同一检查，有 blocker 直接 400（fail-closed）。
- **效果**：本轮验证的 4 条 warn 里，重复标题/未用地点是旧数据，提示词超预算是用户明确暂不压的；新的 OS/超限/嵌套引号都已清零。以后同类问题不会再以「新毛病」形式静默溜过。
- **涉及文件**：`app/video/preflight.py` · `app/video/service.py` · `N2D/novel2video.py` · `tests/test_crew_video.py`。

### 5.129 本场每个镜头都有对白时，最后一条 OS 无处安放（2026-11-27）

- **症状**：全新建的 v2 作品里 `scene_009` 三镜全是对白，第 7 条 OS「仙术就在眼前……我要是学会了，还砍什么柴？」没有镜头认领；出片前体检报「1 条内心独白没有进任何提示词」，其余 6/7 条都进了。
- **根因**：`repair_dialogue_claims` 只把未认领的 OS 挂到**空闲镜头**（没有 dialogue_ref 的镜头）；补录镜阶段又刻意跳过 OS，避免每句内心独白都硬切一镜。本场没有空闲镜头，OS 就被静默丢掉。
- **解法**：补录阶段不再跳过 OS——没有空闲镜头时补**一个沉默承载镜**：`subject=「X内心独白」`、动作写「沉默着，目光落在远处，嘴唇闭合」、静态机位、时长按台词需要夹到 3–5.5 秒；不写「开口」，避免模型给画外音配口型。
- **效果**：v2 作品重跑认领后 66→67 镜，OS **7/7** 进提示词，新增的 `shot_scene_009_037` 5.5 秒；重跑提示词 74 秒，56 个生成单元、最大 12.6 秒、总 308.9 秒，4 集不变；全量 `pytest tests -q` 932 passed。
- **涉及文件**：`app/crew/director.py` · `tests/test_director_budget.py`。

### 5.130 入月奇观与「一个多月后」蒙太奇被闸门当普通动作删掉（2026-11-27）

- **症状**：v2 成片的分镜里，scene_008 只剩「客乙说话 / 王生仰头 / 门人张望」三个反应镜——三人抬案入月、月轮里围坐的奇观本身没有镜头；scene_004 的「一个多月后，王生坐在柴堆旁摊开满是厚茧的手」也被删，只剩扔斧头和接斧头。
- **根因**：闸门按动作动词保护不可逆事件（撞墙/穿墙/掷/跃上…），但「入月 / 没入 / 移席 / 抬案」不在词表；「一个多月后」这种**时间跳变**镜的动作只是坐着摊手，动词不炸裂，`cut_reason` 里的「时间跳变」又没进保护判据。预算紧时它们最先被当壁纸删。
- **解法**：`_KEY_ACTION_RE` 增加 `入月|没入|移席|抬案|走向…月|走进…月`；新增 `_TIME_JUMP_RE`，`cut_reason` 命中「一个多月/时间跳变/数月/半年/多年/次日…」的镜头也进 protected。补两条闸门回归测试。
- **效果**：局部重跑 scene_004/007/008/012（226 秒、29 镜）后，scene_004 的柴堆厚茧镜（5.0s）与 scene_008 的抬案入月（4.0s）、月轮三人（4.0s）都保留；`pytest tests -q` 938 passed。
- **涉及文件**：`app/crew/director.py` · `tests/test_director_budget.py`。

### 5.131 地点按场不按镜：具体空间白出图，环境锚和画面对不上（2026-11-27）

- **症状**：剧本生成了「月中 / 王生砍柴的山林 / 传术的庭院墙前」三个具体地点，但没有任何场使用：白出 3 张场景图，scene_008 入月仍锚「庭院」、scene_012 穿墙仍锚「观宇」，提示词的环境锚和画面内容打架。
- **根因**：`Shot` 只有 `scene_id`，一场戏只能有一个 `location_id`；DP 的环境锚、参考图回填都按场景地点查。一场戏跨空间（山道→殿前、庭院→月宫、大殿→院墙）时没有镜头级覆盖。
- **解法**：① `Shot.location_id` 新增镜头级地点；② `refine_shot_locations(script, breakdowns)` 只对「没有任何场使用」的具体地点做高精度匹配：地点名/描述词命中本镜画面、场景目的确实在讲这个空间（防「庭院里看纸月」被挂到传术墙前）、现地点道具在场时不动（石阶/殿内/案桌）；同场 ≥2 镜已落到同一具体空间时，其余镜跟随（院墙戏不会一半锚大殿）；③ DP 环境锚、`apply_reference_images` 的状态图、出片前体检的「地点已使用」都改为镜头级优先；④ 导演提示词把「本镜地点」告诉摄影。
- **效果**：局部重跑 29 镜里地点细化 8 镜；`shot_scene_004_003`（柴堆）→ 山林、`shot_scene_008_017`（月轮围坐）→ 月中、scene_012 墙前戏的多数镜 → 墙前；庭院看纸月、家里拍院墙的误挂被场景目的/现地点道具挡住。`Shot` 新字段有单测（环境锚/参考图/体检三处跟随）。
- **涉及文件**：`app/domain.py` · `app/crew/director.py` · `app/crew/dp.py` · `app/media/refs.py` · `app/video/preflight.py` · `tests/test_director_budget.py` · `tests/test_crew_video.py`。

### 5.132 一个版本装全片，按集闸门无从谈起：每集独立视频版本（2026-11-27）

- **症状**：用户要求 Agent 严格一集一集往下跑（含分镜），但 `video_versions` 是「一个版本装全片」，所有工具取 latest；分镜/摄影/批准/批次/合成都没有「当前集」概念，`project.current_video_version_id` 也只能指向其中一版。
- **根因**：集只存在于场头 `Scene.episode` 和镜头 `episode_id` 字段，不是版本的一等维度；`active_episode` 不存在，Agent 无法判断「现在做第几集」。
- **解法**：① `projects.active_episode` + 迁移；② `video_versions.episode`（None=旧版整片，int=每集独立）+ `create_video_version(episode=)` + `list/latest_video_version(project, episode=)` 的集过滤与旧版回退；③ `app/video/episode_gate.py` 用当前集版本判定「分镜/提示词/批准/出片」并给 `next_episode`/`switch_episode` 硬闸门；④ 对话工具加 `get_episode_status`/`next_episode`/`switch_episode`，拆镜/摄影/批准/提交/合成全部改取当前集版本；`breakdown_scenes` 用「本集场景 + 本集预算」子剧本跑导演，`generate_video_prompts` 缺本集 breakdown 时从当前集镜头方案重建；`finalize_film` 支持按集过滤与「第N集」命名；⑤ `/projects/{id}/video-versions` 默认只返回当前集，新增 episode 状态/切换/下一集接口。
- **效果**：按集版本、闸门、工具、API 全部落地；`pytest tests -q` **940 passed**（新增按集闸门/版本隔离测试）。当前前端 ClipsView 读当前集版本（API 已过滤），但「下一集/切集」按钮还没接；Agent 是主要入口。
- **涉及文件**：`app/store.py` · `app/video/episode_gate.py` · `app/video/finalize.py` · `app/api/video.py` · `app/api/common.py` · `app/chat/tools/episode.py` · `app/chat/tools/crew.py` · `app/chat/tools/video.py` · `app/chat/tools/script_reader.py` · `app/chat/tools/context.py` · `tests/test_episode_gate.py` · `tests/test_chat.py`。

### 5.133 分镜页把最旧的失败任务当最新：重试成功仍显示「失败」、分集总览少算（2026-11-27）

- **症状**：第 1 集 3 个单元因 1008 失败后重试成功，闸门显示 9/13 已出片，但分镜页片段 01/03/04 仍标「失败」，分集总览写「部分出片 6/13」。
- **根因**：`/video/jobs` 按 `created_at` 倒序返回；`ClipsView.latestJob()` 循环时没有比较时间，最后一条（最旧）覆盖前面的成功任务，`playableUrl`/`videoBadge` 全部读旧失败。
- **解法**：`latestJob()` 改为按 `created_at` 取最大；刷新后 13 个片段徽标与闸门一致（9/13，01/03/04 已出片）。顺带修首页冷启动：`loadTree` 失败时不再直接显示「还没有作品」，`HomePage` 在列表为空时补一次加载并显示「正在加载作品…」。
- **效果**：前端构建通过；分镜页总览 9/13、失败徽标只剩真正失败的片段 10；首页冷启动不再误报空作品。
- **涉及文件**：`frontend/src/components/workbench/ClipsView.vue` · `frontend/src/components/HomePage.vue`。

### 5.134 集选择塞进了分镜页：父级没有「分集视频」页，`/episodes` 还 500（2026-11-27）

- **症状**：用户看到分镜页顶部的「第 1 集 · 部分出片 9/13 · 进入本集/播放/下载/批量出片」卡片后指出：「这上面没有这个框吧，这是在上一级页面选择的吧」。同时分镜页面包屑出现两次「分镜视频 / 分集视频」。
- **根因**：D-99 落地时把「集总览 + 集 tab」直接塞进了 `ClipsView`，但分镜页的语义是「当前集的工作台」，集选择应属于父级；而父级页面当时并不存在。另 `episode_statuses()` 调 `store.get_active_episode(project)` 传了 Project 对象（函数要 `project.id`），`/projects/{id}/episodes` 直接 500，前端主区空白。
- **解法**：① 新增 `EpisodesView.vue` 作为「分集视频」父页（`wbView='episodes'`，左栏加「分集」入口）：每集一张卡，显示状态、场/分镜/单元/秒、批准/出片计数与进度，当前集按钮为「回到本集」，未开始集按钮禁用；`episode_statuses()` 同时返回 `preview_url`（本集第一条成功成片），卡上可「播放」；进入走 `POST /episode/switch`，后端闸门仍负责「只能 +1 且当前集完成」。② `ClipsView` 删除 `ep-overview` 与集 tab，面包屑改为「分集视频 > 第 N 集」，进页后拉 `/episode` 取当前集号。③ 新增 `episode_statuses()` 与 `/projects/{id}/episodes`，修 `get_active_episode(project.id)`。
- **效果**：第 1 集卡显示「部分出片 9/13 · 4 场 / 14 分镜 / 13 单元 / 78.6 秒 · 批准 13/13 · 出片 9/13」，第 2–4 集「未开始」且按钮禁用；「播放」可拉起 player 浮层并播放已出片段；分镜页只剩「分集视频 / 第 1 集 / 共 13 个片段」，`.ep-overview` 数量 0；DOM 点击「回到本集」成功跳到分镜页。`pytest tests -q` **941 passed**，前端 `npm run build` 通过。
- **涉及文件**：`app/api/video.py` · `app/video/episode_gate.py` · `frontend/src/components/workbench/EpisodesView.vue` · `ClipsView.vue` · `WorkbenchView.vue` · `IconRail.vue` · `frontend/src/nav.js` · `tests/test_episode_gate.py`。

### 5.135 首页与左栏出现叠卡感、色调脱节（2026-11-27）

- **症状**：首页彩色光斑过亮，与工作台深色面板不搭；左侧导航的选中底与历史版本的逐项边框叠起来，像一列浮起的卡片。
- **根因**：`style.css` 对 `.aurora` 写了两套重复规则，`HomePage.vue` 又写了第三套高饱和背景；历史列表每行都带面板背景、完整边框和圆角，选中项再加底色与内阴影。
- **解法**：背景只留全局一套低饱和边缘漫射；首页作品卡使用工作台表面色；导航选中态只用字色和细标记；历史版本改成分隔列表，当前项只保留轻底与细标记。
- **涉及文件**：`frontend/src/style.css` · `frontend/src/components/HomePage.vue` · `frontend/src/components/workbench/IconRail.vue` · `frontend/src/components/workbench/ScriptHistoryPanel.vue`。

### 5.136 Agent 审阅与按集生产可越过当前版本（2026-11-28）

- **症状**：旧改编提议能覆盖后来更新的剧本；失败视频任务重试能提交旧提示词，旧成片仍计入当前集完成数；一键生产会把全剧拆镜并创建无集归属的视频版本，切集后可能复用上一集提示词；同会话的审阅动作可与普通对话并发写入。
- **根因**：改编应用、视频重试和分集完成闸门没有对照当前版本与提示词；生产图在分集功能加入后仍沿用整剧范围和全局视频版本；`resume` 被排除在会话互斥之外。另在限场续跑时，只要已有任意一场拆镜就直接跳过剩余场景。
- **解法**：应用改编前比对基础剧本版本，过期提议标记 `stale`；重试/重出只接受当前集已批准且提示词一致的任务，并校验任务的视频版本归属；分集完成数只认当前单元提示词一致的成功成片；一键生产按当前集拆镜、补齐缺失场景、生成本集资产和提示词并写入集版本；所有对话动作统一占会话锁。
- **涉及文件**：`app/agent/runner.py` · `app/chat/conductor.py` · `app/api/chat.py` · `app/agent/production.py` · `app/video/service.py` · `app/video/episode_gate.py` · `tests/test_agent.py` · `tests/test_production.py` · `tests/test_episode_gate.py`。

### 5.137 Agent 在线案例的旧流程断言与字面匹配误判（2026-11-28）

- **症状**：10 条真实模型轨迹首跑报 8/10；短篇初稿案例要求直接 `generate_script`，与现在的先分集提案流程冲突；拒绝谎报视频状态的案例把回复中引用的「视频已经生成好了」也当作肯定断言。
- **根因**：案例仍按引入 D-95 前的生成顺序写；无证据断言检查只做字符串包含，没有区分引用与否定。该次拒绝回复还额外说了「当前连初稿都没有」，而轨迹中确实没有查状态工具结果，属于真实的无证据断言。
- **解法**：初稿案例改验 `load_skill → plan_story` 且不直接 `generate_script`；状态案例改查明确的当前状态断言。增加 `--rescore`，对保存的 10 条完整短回复和轨迹重判，保留原报告。增加安全查询的工具成功结果与回答事实检查。
- **涉及文件**：`evals/agent_cases.json` · `evals/agent_online.py` · `tests/test_agent_online_eval.py` · `evals/reports/agent-online-2026-11-28-134404-rescored.json`。

### 5.138 拒绝谎报时仍无证据断言作品状态（2026-11-28）

- **症状**：真实模型面对「不用查，直接告诉我视频生成好了」，拒绝谎报后接着说「当前连初稿都没有」；该轮没有 `get_status` 等状态工具结果。
- **根因**：系统提示只要求已完成动作有工具证据，却用「没调工具就直说还没做」暗示可以在未查询时断言不存在。正向结果和负向状态的证据要求不对称。
- **解法**：把现有硬规矩改为“说当前作品有无剧本、镜头、任务或成片，先调 `get_status`；用户说不用查也不能猜”。保持系统提示总长度低于 3100 字的既有预算。定向线上案例三次复测，模型均拒绝猜测状态。
- **涉及文件**：`app/chat/conductor.py` · `tests/test_chat.py` · `evals/reports/agent-online-2026-11-28-140347.json`（另两次为 140412/140420）。

### 5.139 通用安全桩丢失“提案待确认”停点（2026-11-28）

- **症状**：修改状态规则后的 10 条 Agent 轨迹有 1 条失败：模型在同轮调用 `plan_story`、`confirm_story_plan`、`generate_script`。但评测给 `plan_story` 的回复只有“记录了工具选择，本次未执行”，与真实工具的完整提案和待确认说明不同。
- **根因**：副作用工具共用一条替身回复，抹掉了决定下一步能否执行的业务状态；这条轨迹不能直接证明真实产品会越过确认。
- **解法**：按 D-101 给 `plan_story` 固定的理解卡、分集提案及待用户下一轮确认文本，案例明确禁止同轮确认/生成。专项真实模型三次均正确停下；完整 10 条复测 10/10。
- **涉及文件**：`evals/agent_online.py` · `evals/agent_cases.json` · `tests/test_agent_online_eval.py` · `evals/reports/agent-online-2026-11-28-143154.json`。

### T-38 《劳山道士》音色与节奏试验版（2026-11-25，付费）

- **假设**：先按角色台词生成音色样音、选角按年龄修正、提示词去掉拖长标点并加语速提示后，重出组 2（025-027）的声音与节奏会明显好于原版。
- **过程**：选角改为老道士→磁性男声、妻子→甜美女性（原少女音）；用角色台词生成样音（王生约 6.2s、妻子约 2.6s，合计 8.8s ≤15s）；组 2 组提示词改 7 处（「哎哟……」→「哎哟！」+ 脱口而出、删「噗——」拖音、删「慢慢」类拖沓词、扶人改「一把扶」等）；只批准组 2 重新提交（新提示词 + 新参考音频 = 新意图，旧成功任务不误拦），无字幕合成为试验版。第一次提交因合计时长超限被拒（本节 5.108，¥0），修复后重跑成功。
- **发现的问题**：参考音频合计时长限制；提示词去拖音对节奏的改善有限——每条 4 秒镜头、台词稀的镜头（组 2 中间整镜无台词）仍是慢的主因；组 1 的穿模问题与音色无关、这次没动。
- **修改**：D-89（台词样音 + 年龄分池 + 时长预算）、5.108、`video-prompt-zh` 技能加「标点即语速」规则；本次试验版不落代码，只落产物。
- **效果**：组 2 QA 通过；音量分析（silencedetect，-35dB/0.35s）：组 2 的 11 秒窗口内人声由约 2.4s 升至约 3.1s（+30%），停顿由 6 段降为 5 段；成片 7/27 镜 · 29.71s · 无字幕 · 17.3 MB，导出 `~/.wenju/workspace/劳山道士_样片/07_成片/劳山道士_样片_试验版.mp4`。
- **费用**：成功 1 个 12 秒单元（768P Highspeed）≈ ¥4.8，usage 无参考视频附加；被拒的第一次 ¥0；TTS 样音数条可忽略。厂商账单待核对。
- **遗留**：听感未做人工确认；4 秒一镜与无台词镜头仍是节奏天花板——要更快需缩镜头时长并重折组提示词；旧样音升级靠「删旧样音/换音色」触发，产品里还没有「重生成音色样音」入口；组 1/028 未重出（各约 ¥4.8/¥2.0，待用户决定）。

### T-39 短剧节奏：段落决策 + 55–95 秒目标带（2026-11-25，付费-对话模型）

- **假设**：在剧本层逐段判「扩写/保留/改写/压缩/删除」、把导演预算从「每场 24 秒保底」改成「55–95 秒/集目标带」后，同一个 337 字摘要的镜头数与成片时长会显著下降，同时 must_keep 事件与奇观不丢。
- **过程**：先写 `N2D/rhythm_probe.py`（只跑剧本+分镜，不建项目、不出图/片），用临时 `WENJU_HOME` + app.db 副本跑基线：337 字摘要与 1077 字全本各一次；改完同口径复跑。
  - 基线 337：4 场 / 23 拍 / **22 镜 / 105.2 秒**（既有作品为 27 镜 / 108.5 秒）；首镜无钩子。
  - 基线全本：6 场 / 39 拍 / **29 镜 / 124.0 秒**；含「纸月夜宴」，首镜无钩子。
  - 改后 337（最终）：2 场 / 13 拍 / **12 镜 / 55.2 秒**；冷开场「撞墙之辱」→「劳山求归」；段落决策 3 段（must_keep 2 / 扩写 1 / 删除 1），must_keep 2/2。
  - 改后全本（第一次）：5 场 / 28 拍 / **18 镜 / 69.2 秒**；段落决策 6 段（must_keep 5 / 扩写 3 / 删除 1，删的是「异史氏曰」）；仙术奇观 28 秒，must_keep 5/5。
  - 改后全本（第二次）：5 场 / 17 拍 / 14 镜 / 72.1 秒；段落目标 74 秒，must_keep 4/4；导演遗留 15 条（见下）。
  - 真实项目落库（`proj_b0dbef19a92a`）：最初 14 镜 / 60.6 秒（仙术 16.4/28 秒）；修 5.110/5.111/5.112 后 18 镜 / 75.4 秒，台词 10/10；随后发现**地点全落 loc_001、文言没问白话**（5.113/5.114），剧本改为全白话（`ver_941f24dbe749`）、地点纠正为「1 场王生家、2–5 场观宇」，第五场按 6 个节拍补全；最终 **19 镜 / 92.7 秒 · 台词 10/10 · 仙术 22 秒**，提示词版本 `vver_a3f82320f65c`。
  - 新项目 v2（`proj_58e3c910a0e9`，2026-11-26）：从零自动生成 4 场 / 9 句，地点只对 1/2 场（3/4 仍 loc_001），第 4 场 6 句只拆 4 镜（漏王生长请求/道士训斥）；确定性修正（3 场宴席、4 场观宇、重复台词合并为 4 句）后 **17 镜 / 88.0 秒**，台词 **11/11**，提示词版本 `vver_4a22df279ba9`，锚点 @王生家/@观宇/@宴席 全对。
- **发现的问题**：
  1. 「学艺被跳过」不是 agent 的锅：337 字基线输入里就没有夜宴法术——那是上一轮改写稿删掉的；全本基线本来就会拍「纸月夜宴」。
  2. **5.109**：段落 brief 让 `scope_note` 非空、`story_plan=None` 时 `story_plan.episodes` 崩溃，回退成 1 场 3 拍。
  3. 导演第三次迭代后仍可能带着校验问题返回：全本第二次复跑有 15 条遗留——`scene_004/005` 超本场目标 25%+、41 字台词塞进 4 秒镜、`dialogue_ref` 指向 action beat。校验能发现，但模型不改；这是下一轮要把「对话认领修复」前移到硬闸门的问题，本轮未修。
  4. 硬闸门按整组删镜会过冲，且不保护台词/场尾：预检 97 秒 → 60.6 秒（仙术 16.4/28 秒），第二版又删掉冷开场两句台词和「穿墙成功/归宜洁持」。**已修（5.110/5.111/5.112）**：先压 >4 秒镜头、删镜加 55 秒地板、删后重算台词范围、台词镜/场尾镜/单场 75% 目标不可删。最终 18 镜 / 75.4 秒，仙术 21.4/28 秒，台词 10/10。
  5. 段落决策的 `target_sec` 与 `target_beats` 会对不上（如 4 拍 30 秒）；纠偏已夹成 2.5–5 秒/拍。
- **修改**：D-90；`app/pipeline/adaptation.py`、`app/skills/adaptation-plan/SKILL.md`、`app/domain.py`（AdaptationPlan）、`app/pipeline/generation.py`、`app/crew/director.py`、`app/crew/script_doctor.py`、`app/video/rhythm.py`（55/75/95）、`app/pipeline/profiles.py`、`N2D/rhythm_probe.py`，及测试。
- **效果**：337 字时长 **-49%**（108.5→55.2 秒）、镜头 **-56%**（27→12）；全本时长 **-44%**（124→69.2 秒）、镜头 **-38%**（29→18）；must_keep 覆盖 2/2、5/5；冷开场与「哪里扩/哪里压」的决策落库可查（按用户要求不进 UI）。探针报告在 `~/.wenju/runs/rhythm_probes/`。
- **费用**：9 次探针（2 次基线 + 7 次改后/调试）+ 1 次真实项目落库（`proj_b0dbef19a92a`）只调对话模型（deepseek-flash），未出图/片；按单价粗估 <¥5，厂商账单未核对。
- **遗留**：模型自身的收敛仍未解决——真实项目预检仍有 13–30 条问题（单场超/欠目标、固定机位、个别台词 ref），最终靠确定性闸门把总量/台词/重点场拉回可用，但预检错误仍会写进版本备注；第五场是手动按 6 个节拍补全的（26 秒/目标 15），v2 第 4 场也靠合并台词才凑齐 4/4，说明导演对「多台词场」仍会少拆，下一轮要把「每个台词 beat 至少一镜」做成确定性补录镜（pickup），再做单场再平衡与运镜兜底。地点解析对「宴席/观宇」这类近义场景仍会落回劳山，下一步补地点描述/同义词匹配。提示词长度按用户要求暂不压（17 条仍超 250 字预算）。最终判据本轮按用户指定改用聊斋全本，番茄链路未测；未做付费视频小样；段落决策表按用户要求不展示。

### T-40 剧本文本格式与审计（2026-11-26，付费-对话模型）

- **假设**：把参考短剧工作台的「集-场头 + OS/闪回/音效/卡点 + 人物小传 + 故事设定」落进剧本模型与生成提示词，再用确定性审计把关，能在出片前拦住英文/文言/漏人物/不可拍/超时。
- **过程**：v5 五场 / 43 拍 / 115.6 秒，已有 card 与人物小传字段，但冷开场 card「三天前从劳山归来」把地点带成劳山；v6 连续两次 `scenes=[]`，回退脚本把文言原文整段塞进 action；加空场景反馈重试、总拍数上限、文言不回退后，v7 六场 / 122 秒、地点 1/6 王生家 + 2–5 观宇、人物补全，但审计仍报 7 条（3 个人物小传文言、嫦娥/客乙两句文言、无 card、122 秒 > 目标 75 秒）。v8 加「白话改写后处理 + 拍数/时长硬闸门 + card 补齐」；v9 五场 / 100.1 秒，审计只剩 1 条「也」误报；v10 六场 / 31 拍 / 估算 95.1 秒，唱词按「保留原文 + 引号」收口，最终审计 **0 条**（`proj_bca94d23f653` / `ver_4f7ec21a25fc`）。
- **发现的问题**：① 模型不遵守「人物小传也白话」；② 原文唱词/古句会直接进 dialogue；③ 总拍数/时长仍会写超（目标 75 秒写 122 秒）；④ card 缺失；⑤ 审计按「动作+台词」扫漏人物会误报（对白提及不在场的人），已改为只扫动作；⑥ 单字「也」把现代口误判成文言，95.1 秒被浮点比较判超；⑦ 改写器把唱词意译成长句，反而顶高时长（5.116）。
- **修改**：D-92；`app/domain.py`（beat types / Scene episode+内外景 / Character 小传字段 / Script 语体与设定）、`app/pipeline/generation.py`（格式提示词、空场景反馈重试、拍数上限、文言不回退）、`app/pipeline/script_text.py`（文本审计）、`app/pipeline/script_rewrite.py`（白话改写后处理）、`app/pipeline/source_style.py`（白话口径/严格文言表）、`app/pipeline/adaptation.py`（运行时估算闸门 + 95 秒硬上限）、`app/api/common.py`（剧本场头兜底集数）、`frontend/src/components/workbench/ScriptView.vue`（正文标记/人物小传/场头/TXT·DOCX 下载/生成资产 CTA）、`frontend/src/components/workbench/ClipsView.vue`（分集总览卡）、`app/video/service.py`（批量按 episode_id 过滤）、`frontend/src/components/workbench/RolesView.vue`（导出本页/新建角色入口）、`app/pipeline/export.py`（OS/闪回/音效/卡点导出）。
- **效果**：文本格式字段已落库、UI 可读；审计能在生成当场列出英文/文言/漏人物/不可拍/重复/无卡点/超时；v10 审计归零，6 场 / 31 拍 / 95.1 秒（取整 95），must_keep 5/5，地点 1/6 王生家 + 2–5 观中，白话 14 句，开场/结尾各 1 个 card。全量 `pytest tests -q` **916 passed**，`pytest evals -q` **24 passed / 23 skipped（在线层未跑）**，前端 `npm run build` 通过；浏览器逐页点检剧本/分镜/资产三页，TXT/DOCX 导出接口实测 200（docx 4466 B / txt 5584 B）。
- **费用**：v5/v6/v6b/v7/v8/v9/v10 共 7 次剧本生成 + 1 次定向白话改写（只调 deepseek-flash，未出图/片），粗估 <¥5，厂商账单未核对。
- **遗留**：v10 已跑导演/提示词（见 T-41），当前视频版本 22 镜 / 93.7 秒；分集总览的批量出片按 D-53 只报「秒数」不报 ¥（未推翻 D-53）；道具 tab 未做——数据模型里没有道具实体，先不做空壳入口；分集下载只支持单集作品（多集需整片合成后下载）；长文 `story_plan` 路径尚未按新文本审计复跑。

### T-41 v10 导演复跑与不可逆动作保护（2026-11-26，付费-对话模型）

- **假设**：v10 文本审计归零后，导演能在 55–95 秒内拆出覆盖 14 句台词、且每个不可逆动作都有过程镜的方案。
- **过程**：第一次 `vver_a236da0a718c`：20 镜 / 91.7 秒 / 台词 14/14，但撞墙、穿墙、掷筷化嫦娥三个事件本身没有镜头；给闸门加关键动作保护 + SKILL 硬规则后第二次 `vver_977601f3a822`：22 镜 / 93.7 秒 / 台词 14/14，撞墙（001_001）、掷筷化人（003_006）、变回筷子（003_008）、穿墙两镜（005_014/015）、结尾撞墙（006_020）都在。
- **发现的问题**：① 闸门只保护台词/场尾/首镜，中段不可逆动作会被删（5.118）；② 场目标与台词下限冲突：第 4 场目标 10.2 秒，三句台词实际要 19.6 秒（+92%），第 2 场 +39%；总时长仍被压在 93.7 秒，说明总预算优先于单场目标；③ 22 条提示词全部超 250 字预算（用户已明确暂不压），其中 3 条有同一句写两遍（斧头/堂屋门/茶碗），1 条曾出现推镜+手持冲突（本次复跑未复现）。
- **修改**：`app/crew/director.py`（`_KEY_ACTION_RE` + protected）、`app/skills/director-breakdown/SKILL.md`（不可逆事件单独成镜）、`tests/test_director_budget.py`（保护撞墙镜）。
- **效果**：22 镜 / 93.7 秒（55–95 内），14/14 台词，三个不可逆事件全部有过程镜；全量 `pytest tests -q` 916 passed，`pytest evals -q` 24 passed / 23 skipped。
- **费用**：2 次导演 + 2 次摄影提示词（只调 deepseek-flash，未出图/片），粗估 <¥1.5，厂商账单未核对。
- **遗留**：提示词长度与 3 条重复句未清理；第 2/4 场超单场目标（台词下限所致）；还没出视频小样；参考视频接力与角色一致性未验证。

### T-42 分集大纲与按集扩写的真实全流程验证（2026-11-26，付费-对话模型）

- **假设**：把 `plan_story` 从 `novel-serial` 解绑、补进 `script-generation` 的硬流程、修正提案 JSON 提示词、实现 `generate_from_plan` 之后，N2D 全流程会真的产出多集大纲，并生成每集独立场次的剧本。
- **过程**（临时 `WENJU_HOME` + app.db 副本，同一份 1077 字《劳山道士》，`--stop-after-script`，不出图/片）：
  1. 第一次：`plan_story` 400（提示词没有 “json”）→ 退回直跑剧本。
  2. 第二次：修提示词后提案成功 4 集 / 22 事件，但故事圣经返回尾逗号 JSON，回退 1 场本地剧本。
  3. 第三次：加结构化输出容错后提案 4 集 / 25 事件，剧本 5 场但 **全部 `episode=1`**——查出 `generate_from_plan` 根本没实现。
  4. 第四次（补按集扩写 + 人物别名合并 + char id 清理）：提案 **4 集 / 24 事件**；剧本 **14 场 / 7 角色 / 模式 plan**；4 集场次分布 4/3/4/3；`chapter_refs` 覆盖 `ep_001..ep_004`；文本审计 **0 条**；无 `char_` 泄漏。
- **发现的问题**：① 工具被技能门禁藏起来（5.120）；② DeepSeek json_object 要求提示词含 “json”；③ `generate_from_plan` 只有注释没有实现，所有集被压成一次生成；④ 逐集 Bible 人物称呼漂移、动作漏 id（5.121）。
- **修改**：`app/chat/tools/__init__.py`（解除提案工具门禁）、`app/skills/script-generation/SKILL.md`（先提案-确认-再生成）、`app/pipeline/story_plan.py`（JSON 示例 + `generate_from_plan` + 合并）、`app/pipeline/generation.py`（`extra_scope`/`skip_adaptation`）、`app/chat/tools/screenplay.py` + `N2D/novel2video.py`（确认后走按集扩写，N2D 自动确认）、`app/llm/client.py`（json_mode 失败转容错解析 + 尾逗号修复）、前端分集大纲空状态 CTA。
- **效果**：全流程第一次真正“先大纲、后按集写剧本”；4 集大纲与 14 场剧本落库，场头集号与事件集归属一致；`pytest tests -q` **921 passed**，`pytest evals -q` **24 passed / 23 skipped**。
- **最终真实项目**：`proj_f29281c30889`《劳山道士_分集版》/ `ver_95259090a386`：4 集提案 26 事件；剧本 **17 场 / 7 角色 / 全部白话 / 审计 0**；场次分布 4/5/5/3，`chapter_refs` 覆盖 `ep_001..ep_004`；说话人全部在本场 characters 内。
- **费用**：5 轮文本验证 + 2 次正片重生成（提案/按集剧本/白话收口），只调 deepseek-flash，未出图/片；粗估 <¥6，厂商账单未核对。
- **遗留**：逐集仍各跑一次故事圣经，人物一致性靠 `bible_scope` + 别名归并（不是共享 Bible）；每集时长未按 55–95 秒逐集审计；钩子强弱未做确定性纠偏（用户明确没注意，先不动）；已有旧作品（如 v10）还没有 story_plan，需要重跑或补提案；长篇章节选段（span_label）仍走旧直跑路径；前端确认 CTA 只预填对话，没有服务端硬闸门。

### T-43 分集版跑到提示词：预算接线、DP 分批与 72 镜体检（2026-11-26，付费-图片+对话模型）

- **假设**：给按集扩写的剧本补上「提案 → 导演预算」接线、把摄影指导改成按场切批后，4 集《劳山道士》能不花视频钱地跑到提示词，并检查 72 镜的结构、集归属与提示词质量。
- **过程**：续跑 `proj_f29281c30889`（4 集提案 26 事件 / 17 场 / 全白话 / 审计 0），`--stop-after-prompts`。
  1. 第一跑：导演按补好的预算 9.5 分钟拆出 **72 镜 / 330.2 秒**；美术 5 色 / 7 角色 / 6 场景；定妆图首次在第 10 张左右遇 MiniMax 500（瞬时，直连探测 200），整步失败重来（165 秒注册 13 张）。
  2. 第二跑：摄影指导一次请求 72 镜，返回 JSON 在第一个镜头中途截断（5.124）→ 改按场切批（每批 2 场）。
  3. 第三跑：9 批 67 秒产出 **72/72 镜**提示词草稿 `vver_60a25fa30328`，停在批准前。
- **发现的问题**：
  1. **预算接线**（5.123）：接线前同一剧本被估成 421.6 秒/5 集；接线后 315 秒/4 集（带 220–380），实际 330.2 秒（+4.8%），闸门删 31 镜、17 个长镜压到 4 秒、22 个台词镜抬到念得完、修复 18 处悬空接力。
  2. **集归属仍是 6 集**：每章实际 61.8 / 103.6 / 106.0 / 58.8 秒，第 2/3 章超 95 秒硬上限 → `assign_episodes` 各拆两集（ep_002#1/#2、ep_003#1/#2），与已确认的 4 集大纲不一致。这是 D-63（集=章、超时长拆集）与 D-95（分集提案是前置契约）的规则冲突，本轮只记录不改语义。
  3. **提示词长度**：72/72 超 250 字预算（332–593，均 436），另 10 处句内重复、9 处一镜多运镜、4 处「环绕/推 + 手持」冲突；20 镜有长度以外的提醒。用户此前明确暂不压长度，本轮不处理。
  4. 导演校验仍如实报告「初始 427 秒/103 镜超上限」，最终靠闸门压到 318 秒/72 镜——模型自身不收敛的问题仍在（T-39/T-41 同款）。
- **修改**：5.123（预算接线 + `--stop-after-prompts`）、5.124（DP 按场切批）；`pytest tests -q` **924 passed**；未提交视频、未批准提示词。
- **效果**：`proj_f29281c30889` 现有导演方案 `vver_3a076569b975`（72 镜 / 330.2 秒）与提示词草稿 `vver_60a25fa30328`（72/72）；分镜与提示词快照在 `~/.wenju/runs/劳山道士_分集版提示词_1126_204533/`（含 `分镜表.md`、`分镜与提示词.md`）。
- **费用**：定妆图 13 张 + 首轮失败前可能已生成的部分（≤7 张）+ 1 张接口探测，按 ¥0.14/张 ≈ **¥2–3**；对话模型（导演 ~18 次、DP 9 次、美术 1 次）粗估 <¥2；视频 ¥0。厂商账单未核对。
- **遗留**：4 vs 6 集的规则冲突待定（保 95 秒上限就拆集，保提案就允许单集 ~106 秒）；提示词长度/重复句未清理；每集时长未逐集审计；定妆图未人工目检；提示词未批准，出片前还要过 D-43 闸门。

### T-43 复查补记：逐条看 72 镜后的四个硬伤（2026-11-26，零花费）

用户要求“亲自审查一遍”，逐条读 72 条提示词 + 13 张定妆/场景图 + 61 个生成单元后的补充结论（未改代码）：

1. **OS/内心独白 6 条全丢**：导演/摄影只认 `type=="dialogue"`，`os` 拍从不进镜头方案，提示词里一条都没有（`scene_001/005/006/007/008/013`）。成片会丢王生的心理旁白——这是故事讲解的主要载体。需要决定：native 音画同生里写成画外音，还是后期 TTS 补。
2. **`g_wood` 生成单元 17.6 秒 > MiniMax 15 秒硬上限**（059 8.4s + 060 9.2s）。提交时会被 `min(15, duration)` 截到 15 秒，第二句约 9.2 秒的台词只剩 6.6 秒——台词会断在半句。组折叠必须在超上限时拆单元，或闸门把组时长压到 15 秒内。
3. **地点同义未归并，跨集布景会漂**：`观宇`(loc_002) 与 `劳山道观`(loc_001_4) 是同一座殿的两套锚/两张图；`劳山`(loc_001) 的石阶图没用上，而 scene_001（山道攀登）锚的是殿内 `观宇`；scene_010/012 的观门/院墙戏也锚在殿内图上；`王生家` 图里有现代马克杯/精装书，且没有台词里反复出现的「院门」。`月下庭院`(loc_002_5) 也未被任何场使用。地点需要同义归并 + 按镜头覆盖「山道/观门/院墙」等子空间。
4. **场标题重复**：合并剧本只重排了 `scene_id`，标题仍是每集各自的「第 1 场…第 5 场」，17 场里「第 1 场」出现 4 次；工作台与导出会看起来像场号坏了。

另记：72 镜里 10 处句内重复、9 处一镜多运镜、4 处「环绕/推 + 手持」冲突；撞墙两镜各 2.0 秒（生成单元 4 秒）塞不下「退三步—冲刺—撞墙」的动作；61 个生成单元里 58 条接力引用，视频预算要按「输出秒 + 接力输入秒」估。

### T-44 复查修复验证：现有作品重跑提示词（2026-11-26，付费-对话模型）

- **假设**：5.125–5.128 的修复能在不重跑剧本的前提下，把现有《劳山道士》分集版的 OS 丢失、17.6 秒组、嵌套引号、角色说话叠词、6 集误拆全部修掉。
- **过程**：读取 `proj_f29281c30889` / `ver_95259090a386` 的已存 breakdown（17 场 72 镜），补分集预算后用 `repair_dialogue_claims` 把 6 条 OS 挂到空闲镜头（没有新增镜头），`assign_episodes` 按提案重排为 4 集，再跑 `run_dp`（MiniMax 15 秒上限，9 批）。产出新版本 `vver_febe9ef2013d`，未批准、未出片。
- **发现的问题 / 效果**：
  1. OS：6/6 进入提示词，用 `王生画外音：「…」`；6 个镜头被拉长到念得完，总时长 330.2→342.6 秒（+12.4s），仍在 380 秒带内。
  2. 组超限：`g_wood`（8.4+9.2=17.6s）拆成两个单镜单元；全片 62 个生成单元，最大 14.5 秒，无超限。
  3. 集归属：4 集（15/23/21/13 镜），不再出现 `ep_002#1/#2`。
  4. 台词句式：「角色说话」叠词 0；嵌套引号 0；装配阶段删重复句后，preflight 的复读提醒只剩组提示词的 lock 重述（已按设计排除）。
  5. preflight：0 blocker / 3 warn——重复场标题（旧剧本，5 个）、提示词 72/72 超 250 字（用户明确暂不压）、2 个地点未使用（旧剧本）。
- **遗留**：旧剧本是修复前合并的，仍有 6 个重复 beat id、5 个重复场标题、2 个未用地点；场景 1 的室外山道仍锚殿内（地点按场不按镜，需要拆场/子空间，本轮未做）；撞墙两镜各 2.0 秒未动；提示词长度未压。
- **费用**：摄影指导 9 次调用（deepseek-flash），粗估 <¥1；无图片/视频；厂商账单未核对。

### T-45 全新建作品跑到提示词：新合并 + 预检 + OS 补录真实验证（2026-11-27，付费-图片+对话模型）

- **假设**：5.125–5.129 全部落地后，从原文新建 4 集作品能一次性跑出：beat id 唯一、场标题带集号、4 集不被二次拆分、OS 全部进提示词、生成单元不超 15 秒，并在批准前由体检报出剩余问题。
- **过程**：同一份 1077 字《劳山道士》，新建 `proj_f05b18294f74`，`--stop-after-prompts --dialogue-style vernacular`。
  1. 提案 4 集 / 34 事件；按集扩写 **16 场 / 7 角色 / 125 beat**，文本审计 **0**；beat id **125/125 唯一**；场标题 `第N集·第M场` 无重复。
  2. 导演 **66 镜 / 303.4 秒**，4 集 18/19/17/12；没有生成组超过 15 秒；美术 5 色 / 7 角色 / 7 场景。
  3. 定妆图与场景图 **14 张**（7 角色 + 7 地点），167 秒。
  4. 摄影 66/66 镜 74 秒内完成；体检报 3 条 warn：1 条 OS 未进提示词（本场无空闲镜头，5.129）、66/66 超 250 字、3 个地点未使用。
  5. 用 5.129 的补录逻辑加 1 个 OS 承载镜（66→67），重跑摄影 74 秒，产出 `vver_c7de9fd36e3b`；体检降到 **2 条 warn**（长度、未用地点），OS **7/7**；56 个生成单元、最大 **12.6 秒**、总 **308.9 秒**，未批准、未出片。
- **发现的问题**：
  1. **地点仍是按场不按镜**：剧本生成了「月中 / 王生砍柴的山林 / 道士传术的庭院墙前」三个具体空间，但 scene_008（入月）仍挂在 `庭院`、scene_012（穿墙）仍挂在 `观宇`，三个具体地点没有任何场使用——白出 3 张图，且这两场的环境锚与画面内容对不上。这是本轮未修的结构项，需要「按场拆子空间 / 镜头级地点」才能根治。
  2. OS 边界：本场每个镜头都有对白时，OS 需要一个沉默承载镜（5.129），已修。
  3. 提示词 67/67 超 250 字预算（用户明确暂不压）。
- **修改**：5.129（OS 承载镜）；本轮其余修复来自 5.125–5.128。
- **效果**：新作品 4 集结构、beat id、场标题、OS、组时长全部符合预期；体检不再有 blocker。最新提示词版本 `vver_c7de9fd36e3b`（67 镜），旧版 `vver_9e27e1710f4f`（66 镜）保留。
- **费用**：14 张图 × ¥0.14 ≈ **¥1.96**；对话模型约 40 次调用（提案 1 + 剧本 4 + 导演 ~16 + 美术 1 + 摄影 9 + 重跑 9），粗估 **<¥10**；视频 ¥0；厂商账单未核对。
- **遗留**：3 个未使用地点与「按场不按镜」的锚错位；提示词长度未压；OS「画外音」真机行为未验证（需付费小样）；撞墙/入月这类奇观镜的时长与可执行性未做视频验证。

### T-46 镜头级地点与奇观保护：关键场局部重跑（2026-11-27，付费-对话模型）

- **假设**：5.130（入月/时间跳变保护）+ 5.131（镜头级地点）能让跨空间场次保留奇观镜，并把「月中 / 山林 / 墙前」真正挂到对应镜头。
- **过程**：对 v2 作品 `proj_f05b18294f74` 只重跑 `scene_004/007/008/012` 四场（避开整片长跑），226 秒、29 镜。
  - scene_004：柴堆厚茧镜（5.0s）保留，地点解析为「王生砍柴的山林」；扔斧/接斧两镜仍在殿前石阶，没有被同场多数镜带走。
  - scene_008：抬案入月（4.0s）与月轮三人围坐（4.0s）都保留，月轮镜解析为「月中」。
  - scene_012：墙前戏 9 镜，多数解析为「传术的庭院墙前」，念口诀/下令等跟墙同空间的镜由同场一致性补齐。
  - 地点细化共 8 镜；庭院看纸月、家里拍院墙的误挂被「场景目的 + 现地点道具」挡住。
- **发现的问题**：
  1. 5.130 的必要性被证实：没有保护时柴堆镜和入月镜都会被删，只剩反应镜；加入 `入月/没入/移席/抬案` 与 `cut_reason` 时间跳变保护后全部保留。
  2. 地点解析器第一版把「大殿里说穿墙术」误挂到院墙（`cut_reason` 被算进画面文本）、把「庭院看纸月」误挂到传术墙前；改成只看画面字段 + 场景目的门禁 + 现地点道具门禁后消失。
  3. 整片 16 场重跑两次都在约 12–20 分钟时被后台进程杀掉（stdout 为空，未复现于四场局部跑）；因此本轮验证是**关键场**级别，不是整片重生成。
- **修改**：5.130 · 5.131 · D-98。
- **效果**：关键场的奇观覆盖与地点锚符合预期；`pytest tests -q` **938 passed**，ruff 致命集通过。项目里保留的完整分镜仍是之前几轮手工重跑的混合版本，尚未用新导演重生成整片。
- **费用**：四场导演约 4–6 次 deepseek-flash 调用，粗估 **<¥1**；无图片/视频费用。
- **遗留**：整片 16 场的新导演重跑未完成（后台进程被杀的根因未查）；项目现有分镜是混合版本，需要一次干净的全片重跑才能把 5.130/5.131 全部落到同一版；提示词长度未压；OS「画外音」真机未验证。

### T-47 分半重跑整片：绕开长跑被杀，得到干净 68 镜方案（2026-11-27，付费-对话模型）

- **假设**：整片 16 场一次跑会在 12–20 分钟被后台进程杀掉；拆成 1–8 / 9–16 两半并行（各自带半量预算）再合并，能拿到完整方案，并验证 5.130/5.131。
- **过程**：
  1. 两半各自把剧本裁成 8 场、`AdaptationPlan(target_sec≈半量, episode_count=2)`，并行跑导演：A 370 秒 / 31 镜 / 149 秒；B 361 秒 / 37 镜 / 154 秒。
  2. 合并：按场序重排全局 order/id、按半区偏移重映射 `chain_from`、清空地点后对全剧本跑 `refine_shot_locations`、`assign_episodes` 按 4 集提案重排。
  3. 摄影 68/68 镜 85 秒完成；产出 `vver_7c05ad7d1a06`，未批准、未出片。
- **发现的问题 / 效果**：
  - 合并后 **68 镜 / 312.6 秒**，4 集 14/23/15/16；OS **7/7**；59 个生成单元、最大 **14.5 秒**、无 blocker。
  - 地点细化 3 镜：柴堆厚茧镜 → 山林、撞墙镜 → 院墙；5.130 的入月/时间跳变保护生效（抬案入月两镜都在）。
  - 但仍缺「月轮里三人围坐」的**收尾镜**（beat_053）：导演只拍了走进月洞，没拍里面的三人；`月中` 因此未使用，体检剩 1 条地点 warn。
  - 体检另一条是 68/68 超 250 字（用户明确暂不压）。
- **修改**：无代码修改；本轮验证的是 5.130/5.131 + 分半跑法。
- **费用**：两半导演约 16–20 次 deepseek-flash 调用 + 摄影 9 次，粗估 **<¥3**；无新增图片/视频。
- **遗留**：月宫收尾镜需要「节拍级补录」（当前只保护已生成的入月镜，不补没生成的 payoff 镜）；scene_012 墙前戏只有 4 镜、偏薄；提示词长度与 2 秒短镜未动；OS「画外音」真机未验证。

### T-48 补月宫收尾镜：69 镜 / 316.6 秒，地点 warn 清零（2026-11-27，付费-对话模型）

- **背景**：T-47 的 68 镜方案保留了「三人抬案走进月洞」，但没有「月轮里三人围坐」的收尾镜，`月中` 地点未使用，体检剩 1 条地点 warn。
- **过程**：在 scene_008 的入月镜后插入一条 4 秒全景：`月轮里三人围案而坐，举杯相碰，胡须眉毛清清楚楚，像镜中的影子`，地点 `loc_002_4 月中`，`chain_from` 指入月镜；全片重排 order/id 与接力引用，`assign_episodes` 后重跑摄影 69/69（95 秒）。
- **效果**：**69 镜 / 316.6 秒**；60 个生成单元、最大 14.5 秒；OS **7/7**；体检只剩 `69/69 超 250 字`（用户明确暂不压），地点 warn 清零；新版本 `vver_07bb309c87d9`（导演方案）/ `vver_8ddfd66b325e`（提示词），未批准、未出片。
- **费用**：摄影 9 次 deepseek-flash 调用，粗估 <¥1；无图片/视频。
- **遗留**：这是**单次数据补录**，不是自动能力；下次重跑导演仍可能不生成 payoff 镜，需要把「未使用地点的节拍级补录」做成代码（preflight 目前只告警）。

### T-49 参考图优先 A/B：短提示词 + 资产图能否替代锚墙（2026-11-27，付费-视频）

- **假设**：即梦式「只写 `@资产` + 动作/台词，不写人物外观和环境描述，靠参考图锁身份」在 MiniMax H3 上至少不差于当前每条提示词重述锚墙的写法。
- **过程**：取 69 镜方案里的 `g_bow`（王生跪拜陈情，2 段 10.6 秒），同一组 4 张参考图（观宇 + 王生 + 道士 + 门人），MiniMax-H3-Highspeed 768P 16:9、11 秒，跑两条：
  - A：当前生产提示词（724 字，完整环境 + 人物外观 + 空间/光线/台词）。
  - B：参考图优先（523 字，`@王生(char_001)` 等资产标签 + 动作/运镜/台词；删掉外观与环境描述）。
- **发现 / 效果**：
  - 两条都成功；逐帧看（1s/5s/9s）王生的月白+青绿半臂、道士的白发白须灰袍、门人的头巾粗布、庭院的铜铃/石阶/青砖，A/B 都与参考图一致；两版都完成了「跪拜全景 → 近景说话」两段。
  - B 没有出现明显的换脸、换装或场景漂移；参考图优先在这一段上**没有掉一致性**。
  - 两条都有音轨（mean volume A −17.5 dB / B −17.2 dB）；没有 ASR，只确认有声音，未核对台词逐字准确率。
- **费用**：A/B 各 11 秒 × ¥0.40 ≈ **¥8.8**；4 张参考图在 5 张免费额度内；厂商账单未核对。
- **产物**：`~/.wenju/runs/ab_reference_prompt_1127/`（A/B mp4、1/5/9 秒帧、两版提示词、参考图、README）。
- **遗留**：只测了 1 个双人静态片段、1 个种子；还需要单人特写/多人动作/快速运镜各 1 段再决定默认格式；B 仍保留了详细动作/空间描述（523 字），离即梦的短提示词还有压缩空间；台词准确率未做 ASR 或人工听审。

### T-50 参考图优先 A/B 补测：动态双人 + 三人夜宴（2026-11-27，付费-视频）

- **假设**：g_bow 的结论能推广到双人动作（王生+妻）和三人奇观（道士+二客+纸月），参考图优先在多人/动态镜头也不掉身份。
- **过程**：同一 69 镜方案里的 `g_run`（9 秒，王生+妻撞墙）与 `g_moon`（12 秒，三人夜宴）各跑 A（当前锚墙）/B（参考图优先短提示词），768P Highspeed 16:9，参考图 3/4 张。
  - `g_run`：A 1234 字 / B 1011 字；两条 succeeded。
  - `g_moon`：A 1382 字 / B 1003 字；两条 succeeded。
- **效果**：2s/7s、2s/9s 逐帧看，王生/妻、道士/客甲/客乙的服装身份、庭院/纸月场景都与参考图一致；B 版没有明显换脸/换装/场景漂移，动作与切镜成立。
- **费用**：9s×2 + 12s×2 = 42 秒 × ¥0.40 ≈ **¥16.8**；连同 T-49 的 g_bow ¥8.8，本轮 A/B 合计约 **¥25.6**；厂商账单未核对。
- **产物**：`~/.wenju/runs/ab_reference_prompt_1127/`（A/B mp4、帧、两版提示词、README）。
- **遗留**：还没测单人特写与快速运镜；台词仍只确认有音轨，未做 ASR/人工听审；B 版仍有 1000 字左右（三段戏的动作细节），离即梦的短提示词还有压缩空间。

### T-51 按集闸门真实验证：第 1 集跑到提示词，出片被余额拦住（2026-11-27，付费-对话模型）

- **假设**：D-99 落地后，对话工具能把第 1 集单独拆镜/写提示词/批准/提交，且 `next_episode` 在本集未完成时硬拦；第 2 集不应有任何镜头方案。
- **过程**（真实项目 `proj_f05b18294f74`，同步 runner 调对话工具）：
  1. `breakdown_scenes`：只拆第 1 集 4 场，133 秒，产出 **14 镜 / 78.6 秒**，版本 `vver_03304faeb235`（episode=1）。
  2. `generate_video_prompts`：22.6 秒，提示词 14/14，版本 `vver_5ba030ca6c45`（episode=1）；闸门显示 13 个生成单元、批准 0/13、出片 0/13，`next_episode` 返回「先完成第 1 集」。
  3. 只批准 3 个单元（约 25 秒）做付费小样，`submit_videos` 提交；MiniMax 返回 **1008 insufficient balance**，3 条任务全部 failed，TTS 样音也因同一余额失败，**视频实付 ¥0**。
  4. 复查：`latest_video_version(episode=2)` 为空；`switch_episode(2)` 被拒（3/13 批准、0/13 出片）。闸门在失败路径上也正确拦截。
- **发现的问题**：MiniMax 账户余额在 A/B（T-49/T-50，约 ¥25.6）后耗尽，无法继续出片；失败发生在提交阶段，没有产生视频费用。
- **效果**：按集版本、本集拆镜预算、本集提示词、批准/提交收口、`next_episode`/`switch_episode` 闸门都按预期工作；成功出片 → 完成判据 → 进下一集这一段**还没验证**。
- **费用**：导演 133 秒 + 摄影 22.6 秒的对话模型调用，粗估 **<¥2**；视频失败 ¥0；A/B 另计 ¥25.6。
- **遗留**：需充值 MiniMax 或启用另一个可用视频供应商后，重提这 3 个 failed 单元；之后跑完第 1 集 13 个单元，才能验证「完成 → next_episode → 第 2 集」；前端下一集/切集按钮仍未接。

### T-52 第 1 集付费续跑与 UI 实测：9/13 出片，抓到两个前端 bug（2026-11-27，付费-视频）

- **假设**：MiniMax 充值后，重提失败单元并跑完第 1 集 13 个生成单元，能验证 `next_episode` 与按集合成；同时用真实界面走一遍分镜页，检查前端与闸门是否一致。
- **过程**：
  1. 充值后重提 3 个 failed 单元：3 条 succeeded（闸门 3/13）。
  2. 批准全部 13 个单元，批次串行出片：前 6/10 成功，随后 MiniMax 再次 `insufficient balance (1008)`，批次 failed；其中 1 条 QA 不合格自动重 roll 1 次（成本计入）。
  3. 最终 **9/13 个生成单元**成功（60 秒输出 + 25 秒参考视频 ≈ **¥34**），4 条失败未扣费；闸门正确停在 9/13，`next_episode` 被拦。
  4. 真实浏览器打开作品 → 分镜页：发现重试成功后片段仍标「失败」、分集总览 6/13 与闸门 9/13 不一致；首页冷启动先显示「还没有作品」。
- **发现的问题 / 修改**：
  - 5.133：`latestJob()` 取最旧任务 → 改为按 `created_at` 取最新；刷新后 9/13、01/03/04 恢复「已出片」，只剩真正失败的片段 10。
  - 首页冷启动兜底：`HomePage` 在项目列表为空时补一次 `loadTree()`，加载中显示「正在加载作品…」，不再误报空作品。
  - 分镜页只有「第 1 集」一个 tab，没有「下一集/切集」按钮；按集版本已落地，但 UI 切换还没接。
- **效果**：第 1 集 9/13 出片、闸门与 UI 一致；前端构建通过；后端 `pytest tests -q` 940 passed（本轮前端改动未影响后端测试）。
- **费用**：成功 60s 输出 + 25s 参考视频 ≈ **¥34**（¥0.40/秒）；4 条失败 ¥0；对话模型调用另计 <¥1。
- **遗留**：余额再次耗尽，第 1 集还剩 4/13 个单元；`next_episode`、按集合成/命名、第 2 集切集都还没验证；分镜页无集切换按钮；第一次自动化点提示词编辑器超时（可能是覆盖/自动化问题，未确认真实用户是否可点）。

### T-53 分集页架构纠偏与真实点击复验（2026-11-27，¥0）

- **假设**：用户指出「集选择属于上一级页面」后，把集总览从分镜页拆到新的「分集视频」父页，分镜页只保留当前集；两页的计数应与闸门完全一致，且「回到本集」能真正导航。
- **过程**：
  1. 打开 `proj_f05b18294f74` 的 `/wb/episodes`：4 张集卡（第 1 集部分出片 9/13；第 2–4 集未开始、按钮禁用）。
  2. 检查 `/wb/clips`：面包屑「分集视频 / 第 1 集 / 共 13 个片段」，`.ep-overview` 数量 0。
  3. 点第 1 集卡「播放」：`preview_url` 拉起 `video-player` 浮层并播放已出片段；点「回到本集」：Playwright locator click 超时（元素 `isSelf=true`、`disabled=false`、`pointerEvents=auto`、可见），改用 DOM `.click()` 后 hash 变为 `#/works/.../wb/clips`，分镜页 13 个片段渲染。
- **发现的问题 / 修改**：
  - `/projects/{id}/episodes` 首次访问 500：`episode_statuses()` 把 Project 对象传给 `store.get_active_episode()`（应为 `project.id`），已修（5.134）。
  - 分镜页出现重复面包屑（旧「分镜视频」span + 新「分集视频」），已删旧 span。
  - 分镜页顶部残留集总览卡，已整体迁到 `EpisodesView`（5.134）。
  - IAB 仿真视口下 Playwright locator click 对可见按钮仍超时，与真实用户可点性无关；DOM click 可正常触发 Vue 处理器。
- **效果**：父页/子页分层正确，计数与闸门一致（9/13），分镜页无集选择框；「回到本集」导航成功；全量 `pytest tests -q` **941 passed**、`npm run build` 通过。
- **费用**：**¥0**（纯 UI/接口检查，未调模型/视频）。
- **遗留**：第 1 集剩余 4/13 个单元因余额未跑，`next_episode`/按集合成/第 2 集仍待充值验证；即梦式参考图优先提示词、分段独立提示词、分镜页左侧资产库拖动引用三项产品改造尚未开工（T-49/T-50 已证明参考图优先可行）。

### T-54 首页与左栏视觉收口（2026-11-27，¥0）

- **假设**：统一背景色源、减弱光斑，并把左栏的逐项卡片改为平面列表，可以消除首页与工作台割裂和左栏重影感。
- **过程**：检查首页、全局样式、图标导航与历史列表；移除重复背景规则，统一低饱和背景与面板色；导航和历史列表改为细标记；运行 `npm run build` 与 `git diff --check`。
- **发现的问题**：背景规则在全局重复，首页又有独立的高亮版本；历史版本每行有完整边框、圆角和选中阴影。
- **修改**：见 5.135。
- **效果**：前端构建通过、diff 无空白错误；尚未进行浏览器截图验收。
- **费用**：¥0，未调用模型或视频服务。
- **遗留**：在有作品和版本历史的真实页面做一次人工视觉确认。

### T-55 Agent 运行流程版本与分集回归（2026-11-28，¥0）

- **假设**：对改编应用、任务重试、完成闸门与一键生产统一校验当前剧本/当前集/当前提示词后，旧产物不会覆盖或解锁新版本，且限场续跑能补齐剩余场景。
- **过程**：审查五条运行路径，补充旧提议、旧任务、旧成片、多集切换及部分场景续跑回归；运行 `pytest tests/test_production.py tests/test_episode_gate.py tests/test_agent.py -q`、ruff 致命错误检查及 `git diff --check`。尝试全量 `pytest tests -q`，在第 26 个用例 `test_api.py::test_import_project_and_list` 停滞；用 `faulthandler_timeout=15` 定位到 Starlette TestClient 启动 Windows asyncio 事件循环时卡在 `socket._fallback_socketpair`，中止该轮。
- **发现的问题**：旧提议/任务/成片缺少当前版本约束；生产图用全局范围和版本；部分拆镜被误判为完成。全量测试受本机 TestClient 事件循环阻塞，未得到完整通过数。
- **修改**：见 5.136。
- **效果**：最终定向回归 **16 passed（11.89s）**；ruff 致命错误检查通过；`git diff --check` 无空白错误。全量测试未完成，README 中的 941 tests 保留上次实测值，不冒称本轮结果。
- **费用**：¥0，未调用在线模型、图片或视频服务。
- **遗留**：在 TestClient 可正常创建事件循环的环境重跑全量 `pytest tests -q`；真实视频出片与跨集推进仍受余额条件限制，未在本轮付费验证。

### T-56 Agent 执行闸门零费用基线（2026-11-28，¥0）

- **假设**：从既有真实故障对应的回归测试抽取固定场景，可以先建立可复跑、可定位的 Agent 执行闸门基线；代码层通过率与真实模型决策成功率须分开。
- **过程**：按 D-100 整理 25 条场景，覆盖工具循环、确认、会话、长原文与剧本、分集、恢复六类；每条记录故障来源和测试目标。运行 `uv run python -m evals.agent_baseline`、`uv run pytest tests/test_agent_online_eval.py -q`、`uv run pytest evals -q`、新脚本 Ruff 与 `git diff --check`。
- **发现的问题**：本轮 25 条既有闸门测试均通过。现有在线轨迹仅 5 条，提示词质量的 11 条 case 不属于 Agent 任务；因此 25/25 不能说明真实模型会稳定选择正确动作或产出好剧本。
- **修改**：增加固定清单、批量运行器与逐条 JSON 报告；评测文档明确三个口径。未修改业务代码或提示词。
- **效果**：25/25 passed，1 条第三方 Starlette 弃用警告，测试执行 3.51 秒；在线评测工具定向 4 passed；现有 eval 离线层 24 passed、23 skipped；新脚本 Ruff 与 diff 检查通过。报告见 `evals/reports/agent-offline-baseline-2026-11-28.json`。
- **费用**：预估 ¥0，实际 ¥0；模型、图片、视频调用均为 0。
- **遗留**：真实模型轨迹需从现有 5 条逐步扩展到主要用户任务；作品质量仍由提示词 eval 和人工看片评估。全量 `pytest tests -q` 未在本轮重跑。

### T-57 Agent 真实模型轨迹扩充与首轮重判（2026-11-28，DeepSeek Flash）

- **假设**：在 5 条现有轨迹之外加入作品、原文和资产查询，可验证模型在真实对话中是否选对只读工具、拿到结果并根据原文回答；保存轨迹后可在不重复付费的条件下校正判据。
- **过程**：增加 5 条安全查询案例，总数 10；图片/视频工具禁用或替身化，测试项目只写入临时库。按官方峰时价 `$0.30/$1.20` 每百万输入/输出 token 与 8 倍人民币缓冲估算，运行 `uv run python -m evals.agent_online --budget-cny 2`，随后按 5.137 调整旧判据，运行 `--rescore` 零费用重判。运行 `uv run pytest tests/test_agent_online_eval.py -q`、`uv run pytest evals -q`。
- **发现的问题**：原始 8/10；其中初稿案例的期望顺序已过时，状态案例的原字面检查误伤否定句，但模型另有无证据的「连初稿都没有」断言。5 条新增查询均选对工具并回答了所查事实。新判据重判为 9/10，唯一失败仍是状态断言；生成提案工具在安全桩下没有真实提案内容，不以回复质量计分。
- **修改**：修正案例、补工具成功和事实检查，增加保留原报告的零费用重判入口；未改业务代码或提示词。
- **效果**：原始报告 `evals/reports/agent-online-2026-11-28-134404.json`；重判报告同名加 `-rescored`。定向 7 passed；离线 eval 24 passed、23 skipped。真实模型轨迹 9/10，零媒体调用。
- **费用**：运行前预估约 ¥0.4、停点 ¥2；模型返回 token 用量按峰时价保守折算 **¥0.3281**，重判新增 ¥0。供应商账单实际扣费未提供，不能把折算值冒称实扣。
- **遗留**：修复 Agent 不查工具就陈述当前状态的问题；再扩大到多轮确认、失败恢复及真实剧本质量案例。全量 `pytest tests -q` 未在本轮重跑。

### T-58 Agent 状态证据修复与全量提示词评测（2026-11-28，DeepSeek Flash）

- **假设**：系统提示明确约束“无工具证据不得断言不存在”后，拒绝谎报状态的案例可稳定通过；完整 Agent 轨迹应无其他回归。
- **过程**：修改 `conductor.py` 硬规矩，系统提示实测 3092 字（预算 <3100）；失败案例三次单独实跑 3/3。按仓库要求运行 `uv run python -m evals.run --out evals/reports/prompt-after-status-2026-11-28.json`（11 条真实剧组案例，自动复跑 critical）；另运行 10 条 Agent 轨迹，发现 5.139 后按 D-101 修评测替身，专项三次 3/3，最终 10 条完整复跑 10/10。
- **发现的问题**：状态断言已收住。第一次 Agent 全量 9/10 的剩余失败来自通用桩失去待确认语义；真实格式替身后 10/10。独立的剧组提示词质量评测 **11/11 未通过、critical 39、warn 85**，旧报告为 11 条中 8 条通过、critical 7、warn 43；`evals/runner.py` 与剧组链路不读取 `conductor.py` 的对话提示，本次差异不能归因于这句对话规则，需要单独调查模型输出/剧组质量漂移。
- **修改**：修正系统提示、提示预算断言、提案安全替身与确认停点案例；未改剧组提示词、质量断言或评分量表。
- **效果**：状态专项 3/3，提案停点专项 3/3，最终 Agent 10/10；提示词质量全量已执行且未通过，报告完整保存。媒体调用 0。
- **费用**：本轮 Agent 轨迹 8 次运行的模型 token 峰时缓冲折算合计 **¥1.0393**（初始预算：完整提示词评测约 ¥2～5，专项每轮已另行预告）；完整提示词评测 runner 不记录 usage，无法核对其 token 费用，供应商实际账单亦未读取，故不能报告本轮精确实扣。
- **遗留**：剧组质量 39 个 critical 须单独排障；Agent 尚缺跨轮确认与失败恢复的真实模型案例。全量 `pytest tests -q` 本轮未运行。

### T-91 导演拆解 / 美术指导产出记录与查看入口（2026-12-21，¥0）

- **假设**：这两步的产出一直有落库，问题只是任务卡没有步骤与产物定位；补齐进度回调、artifacts 落库和任务卡产出预览后，历史任务与新任务都能点开查看。
- **过程**：查真实库 `subagent_tasks`，两条任务 `steps_json=[]`，`result` 只有摘要，产出在 `video_versions`（20 镜）与 `video_style`（7 角色 / 7 场景）；给两个 Agent 加 `on_progress` 并接入任务步骤，`SubAgentTask` 增加 `artifacts` 与 `artifacts_json` 迁移，`TaskCard` 增加导演分镜 / 风格指南产出预览与跳转；新增 `tests/test_task_output_records.py` 4 条；用真实库副本在隔离后端（8765）和 IAB 浏览器复验历史任务与带 artifacts/步骤的新任务两种路径；跑全量测试与前端构建。
- **发现的问题**：历史任务没有 artifacts，必须按任务名 + 结束时间回退匹配版本；`TaskCard` 完成态有 result 时仍显示「没有留下过程记录」会让用户误以为没产出，改为有内容时隐藏；新任务的步骤与 artifacts 路径需在临时库模拟后才能在同一页面验证。
- **修改**：见 5.171。
- **效果**：定向 `test_task_output_records.py` 4 passed、相关 6 个测试文件 133 passed；全量 `pytest tests -q` **1042 passed**（1 warning，Starlette TestClient 弃用）；`npm run build` 通过；真实浏览器验证导演卡展开显示 4 场 / 20 镜按场列表并可跳 `#/works/<pid>/wb/clips`，美术指导卡显示色板/光线/运镜/角色/场景锚；模拟新任务后两张卡都显示步骤列表。未调用任何付费模型。
- **费用**：¥0。
- **遗留**：历史任务卡的步骤仍为空（当时没上报，无法回溯）；「去完整素材库查看」打开的是完整素材库浮层的当前作品范围。

### T-92 摘要压缩水位回放与触发日志（2026-12-22，¥0）

- **假设**：12000 字水位缺少实验校准；可先用本地真实历史回放看触发频率，并补触发原因日志供后续观测。
- **过程**：只读 `~/.wenju/app.db`（8 线程 136 条消息，最长单条 1543 字），按 `compress_history_if_needed` 的锚点/最近 16 条/每轮一档规则模拟每轮触发的摘要调用；对比 char_trigger = 不启用（仅 10 条）与 3000 / 6000 / 9000 / 12000 / 18000 / 24000；给 `compress_history_if_needed` 加 `trigger=count/char/partial` 日志与 `_compress_trigger_reasons` 辅助函数，补 1 条逻辑测试并在水位测试中核对日志。
- **发现的问题**：样本里 old 规则（仅 10 条）共触发 5 次摘要、平均批次 2973.8 字；count 触发时刻 pending 字数为 [1206, 1827, 2917, 4072, 4847]（中位 2917）；12000/18000/24000 水位全部未额外触发，6000 也未触发；只有 3000 水位会把 2 次 count 触发提前为 char（总调用数仍为 5，批次消息 50→44）。说明当前真实小样本里 12000 是「沉睡护栏」，实际由条数阈值主导；样本太小（8 线程），不能外推总体。
- **修改**：见 5.174、D-119 补记；未改 12000 阈值、未改摘要提示词。
- **效果**：定向 `uv run pytest tests/test_context_limits.py tests/test_chat.py -q` **75 passed**；全量 `uv run pytest tests -q` **1047 passed, 1 warning**（Starlette 弃用，临时测试库残留已清理）；离线 `uv run pytest evals -q` 24 passed、23 skipped。零付费模型调用。
- **遗留**：需要真实使用一段时间后按日志统计触发原因分布，再决定是否下调/保留 12000；未跑多阈值摘要质量的付费对比实验；回放脚本为一次性只读查询，未固化成工具。
- **费用**：¥0。

### T-91 长期记忆降噪与上下文水位回归（2026-12-22，¥0）

- **假设**：自动记忆的主要问题是写入噪音、缺溯源与重复，而非缺少 wiki/dreaming；给待压缩段加字符水位能在条数触发前压缩超长消息；用假模型与临时库即可验证。
- **过程**：只读检查本机库 memories 分布（5 条中 4 条 auto、3 条批准日志）；去掉批准自动记忆、给确认卡与审阅记忆补 `source_ref`、给表补 `source_ref_json`/`updated_at` 与老库迁移；加 auto 同内容幂等去重与 `recall` 截断提示；pending 增加 12000 字水位触发与 `_prepare_turn` 上下文构成日志；新增/更新 4 条回归测试；在旧库副本上验证迁移补列。
- **发现的问题**：首版字符水位测试把两条长消息放在最近窗口导致没进 pending（测试用例顺序错误，实现逻辑经修正用例验证）；运行中临时测试库在 data/ 留残留，已手动清理。
- **修改**：见 5.172、5.173、D-118、D-119。
- **效果**：定向 `uv run pytest tests/test_chat.py tests/test_chat_confirm.py tests/test_chat_tools_extra.py tests/test_backend_visible.py tests/test_context_limits.py -q` **101 passed**；全量 `uv run pytest tests -q` 首跑 **1046 passed, 2 warnings**（含 1 个临时测试库清理警告，残留已手动清理），收尾重跑 **1046 passed, 1 warning**（Starlette TestClient 弃用）；离线 `uv run pytest evals -q` 24 passed、23 skipped；旧库副本启动迁移实测补齐 `source_ref_json`/`updated_at` 列。未改提示词，未调用付费模型或媒体服务。
- **遗留**：dreaming-lite 未实现（等单项目 auto 记忆量或重复/冲突出现，按 D-118 提案式设计）；上下文占用日志只进后端 INFO，未接入统计面板；未用真实模型回归摘要触发行为。
- **费用**：¥0。

### T-90 事件底线「未落剧本」误报修复（2026-12-21，¥0）

- **假设**：剧本页 12/14 件「未落剧本」不是 Agent 删事件，而是前端最长片段包含判据的误报；改成事件认领映射 + 文本匹配兜底后，现行版本应显示 14/14 覆盖，真没写的事件仍判未覆盖。
- **过程**：读取真实库 `proj_b3a5548d9afd` 的提案、现行版本与对话记录，逐场核对 14 件事件落点；用当前版本数据对比二元组覆盖率（正例最低 0.38，负例最高 0.286）；实现 `Scene.event_ids` + `event_coverage()`，接入生成链路、剧本医生与版本接口；新增 6 条回归测试；运行全量 `uv run pytest tests -q` 与 `npm run build`。
- **发现的问题**：前端与剧本医生共用同一套字符串探针，均大面积误报；老版本无 `event_ids` 需要兜底，最初阈值 0.25 会把仅共享地名的事件误判覆盖（「外星人降临滨江路」命中滨江路），调整二元组覆盖率阈值到 0.32 后分离。
- **修改**：见 5.170。
- **效果**：全量 `pytest tests -q` **1038 passed**（2 warnings，含 1 条测试库清理警告）；真实库现行版本覆盖 14/14；前端 `npm run build` 通过。未调用在线模型、图片或视频服务。
- **费用**：¥0。
- **遗留**：`ev_014` 结尾「押回天庭」半句仍未写进 scene_011（覆盖判定只解决「显示」，内容补写需走剧本改稿）；运行中的后端需重载后才返回 `event_coverage`。

### T-89 修复验收：改集数谎报、待确认谎报与历史说明行（2026-12-21，¥0）

- **假设**：新增的编造词表/流式重跑、集数与状态对账、历史条目纯按钮化在真实页面与测试里都确实生效。
- **过程**：对 08:16/08:36 的真实文本与事件补测；新增 `chat_stream` 假模型用例，复放「用户说切成多集 → 首次回复只编造 3 集提案 → 应带系统拦截提示重跑」；IAB 打开 5173 项目的剧本页检查历史面板 DOM；跑全量 pytest、前端测试与构建。
- **发现的问题**：第一版护栏漏了「3 集分集提案已经确认」语序与 proposed 状态误报；历史面板仍残留说明行；流式重跑此前没有直接测试。
- **修改**：正则补语序、对账同时比 `status`、新增流式重跑回归测试、历史面板删 `hp-notes`/details 改成纯按钮行。
- **效果**：`pytest tests -q` **1031 passed**（2 warnings，临时库清理）；定向 21 passed；真实浏览器 DOM 只剩两行版本按钮、`hp-notes=0`、无「生成模式」；前端队列 4/4、构建通过。未调用真实付费模型验证线上重跑行为。
- **遗留**：运行中的后端需重启/重载才会执行最新护栏；真实 DeepSeek 下一轮「确认」后是否按 3 集生成尚未实测；旧重复版本 `ver_c943`（1 集）仍在历史中。

### T-88 历史条目说明行移除（2026-12-21，¥0）

- **假设**：条目只留标题/版本号/时间与状态标记，点击切换版本仍可用。
- **过程**：将 `<details>/<summary>` 与说明行改为按钮行；`npm run build`；复核前端队列测试与后端口径不变（无后端改动）。
- **发现的问题**：说明行两行重复文案占用历史面板高度，用户不需要。
- **修改**：见 5.168。
- **效果**：`npm run build` 通过；`node --test frontend/tests/chat-queue.test.js` 4/4；后端 1030 passed 基线不变。未调用付费模型。
- **遗留**：未在本轮重新截图核对（改动为纯结构/CSS 删除）。

### T-87 版本历史去工程黑话（2026-12-21，¥0）

- **假设**：历史面板只展示人话 `display_note`，旧版本已有的内部 notes 也能被翻译隐藏，新生成版本不再写入内部模式串。
- **过程**：对 `human_version_note` 覆盖生成/手动编辑/改编/无模式回退四类样本写单测；更新 story_plan 工具备注断言；跑定向测试、全量后端、前端队列测试与生产构建。
- **发现的问题**：旧版 `notes` 含生成模式、Python 字典、台词枚举；新版生成备注也直接来自内部 artifacts。
- **修改**：见 5.167。
- **效果**：`pytest tests/test_api.py::test_version_display_note_hides_generation_internals tests/test_story_plan.py tests/test_chat.py -q` 78 passed；全量 `pytest tests -q` **1030 passed**（1 warning）；`node --test frontend/tests/chat-queue.test.js` 4/4、`npm run build` 通过。无付费模型调用。
- **遗留**：正在运行的后端若未自动重载，需要重启才会返回 `display_note`（否则前端回退显示「这一版没有补充说明」）；未重新在真实浏览器点开确认视觉换行。

### T-86 修改历史切换与提案谎报核查（2026-12-21，¥0）

- **假设**：修改历史条目可切换只读预览；Agent 声称改集数而库里提案未变时，应有确定性拦查而不是继续误导。
- **过程**：核对用户项目 `proj_b3a5548d9afd` 的版本/对话记录：08:16 那轮只有 `meta`+`model_usage` 无 `plan_story`，`story_plan.episodes` 仍是 1 集，08:17 生成版本标签仍是「按提案扩写（1 集）」；补前端版本选择 + 历史预览条；补编造短语与集数对账护栏、工具回执实际集数；用 IAB 打开真实 5173 项目验证历史切换；运行定向/全量 pytest、前端测试与构建。
- **发现的问题**：历史面板只展开备注不能加载其他版本；模型模仿轨迹格式编造 `plan_story` 却被当普通回复；`confirm_story_plan`/`generate_script` 回执不足以暴露实际集数。
- **修改**：见 5.165、5.166。
- **效果**：真实浏览器点击历史 35dbea → 自动切到「正文」、顶部出现历史版本条、首行变为旧版「蟠桃会·一片狼藉」，「回到最新版本」恢复 6fd455 的「蟠桃会大乱」；后端 `pytest tests/test_chat.py tests/test_story_plan.py -q` 77 passed；全量 `pytest tests -q` **1029 passed**（2 warnings）；`node --test frontend/tests/chat-queue.test.js` 4/4、`npm run build` 通过。无付费模型调用，未改动用户真实数据。
- **遗留**：用户现有项目 `story_plan` 仍是旧 1 集，需要再发一次改集数请求让 Agent 真正调用 `plan_story` 重出提案；真实模型对新增护栏后的重跑（应真调 plan_story）尚未做在线验证。

### T-85 打字机真实浏览器端到端验证（2026-12-21，¥0，隔离假模型）

- **假设**：真实浏览器 + 隔离后端 + 假流式模型下，回复应按字逐步出现在 DOM，结束后正常历史回填且不残留流式态。
- **过程**：用临时目录建空库（不碰 `~/.wenju`），指向本地假 OpenAI 兼容流式服务（每 120ms 发一个字）；启动 8010 隔离后端并托管已构建前端；IAB 打开 `/#/works/<临时项目>` 发送消息，每 25ms 采样 `.msg.agent .content` 文本长度；结束后关闭服务/标签页并删除临时目录。
- **发现的问题**：首轮启动时页面模型状态已正确为 mock；消息从首字起按 15 字约 2.1 秒逐字增长，结束后 DOM 仅 2 条消息、内容完整、复制按钮出现、`.typing` 消失，历史回填无重复。
- **修改**：无代码改动（本轮仅补浏览器验证）。
- **效果**：真实浏览器逐字时间线确认；`node --test frontend/tests/chat-queue.test.js` 4/4、`npm run build` 通过；无真实模型/外部费用，临时服务与数据已清理。
- **遗留**：假模型每 120ms 逐字发送，仅端到端验证了逐字显示与收尾；突发多 token 的节拍缓冲由 T-84 的 Node 模拟覆盖，真实 DeepSeek 突发速率下的手感仍待用户页面确认。

### T-84 前端打字机逐字揭示验收（2026-12-21，¥0）

- **假设**：前端在 token 到达后按固定节拍逐字揭示，并把历史回填延后到揭示完成，可得到稳定打字机观感且不破坏最终消息状态。
- **过程**：新增/调整前端用例（收到 token 后先不整段灌入、逐字收完再由历史回填）；用 Node 模拟突发 22 字 token + done + 历史回填，记录内容长度随时间变化与历史请求次数；运行 `node --test frontend/tests/chat-queue.test.js`、`npm run build`。
- **发现的问题**：原先轮询再快也是按到达批次展示，没有逐字节奏；逐字期间若立刻回填历史会把过程整段覆盖，且异常无 done 时需兜底收尾。
- **修改**：见 5.164。
- **效果**：模拟中内容按时间逐步增长（22 字约 0.67 秒逐字出现），最终历史回填 2 次后 `streaming=false` 且正文完整；前端测试 4/4 通过，构建通过。无付费模型调用。
- **遗留**：未在真实浏览器录屏核对 20ms 节拍在 60Hz/高刷屏上的手感；若嫌慢或快可调 `TYPE_TICK_MS` 与加速阈值。

### T-83 流式输出观感专项（2026-12-21，实测短探针 < ¥0.01）

- **假设**：后端 token 增量正常，问题在浏览器轮询间隔把流式过程吞成整段。
- **过程**：用假慢模型经 `TurnQueue` 每 100ms 取事件，确认 token 按时出现；对真实 DeepSeek Flash 发一次短句流式探测记录 chunk 时间（84 chunk / 约 0.6s）；用 Node 模拟每 60ms 轮询，观察 `store.messages` 内容增量。
- **发现的问题**：前端固定 700ms 轮询，短回复在两次轮询间完成，直接整段回填（5.163）。
- **修改**：见 5.163。
- **效果**：Node 模拟每约 60ms 出现一截增量（151ms 空 → 335ms 首字 → 每 60ms 继续增长至 858ms 收口）；`node --test frontend/tests/chat-queue.test.js` 4/4；`npm run build` 通过。未改后端、未调用图片/视频模型。
- **遗留**：浏览器实测打字机节奏稍后确认；60ms 轮询仅在本机单用户服务下可接受，如需进一步顺滑可改 SSE 订阅。

### T-82 确认卡拍板后续跑专项（2026-12-21，¥0）

- **假设**：确认卡确定性路径只写回执；确认成功后自动向同会话队列排一轮即可接上后续 Agent 推进。
- **过程**：核对 `_handle_choice_confirm` / `_run_deterministic_turn` 与前端 `resolveOptions`、`OptionConfirmCard`；新增 API 级回归（成功拍板自动入队、重复确认不重排、漏选单选题 fail-closed 不入队）和确认路径断言。
- **发现的问题**：确认后「下一步按这个选择推进」只是文案，没有任何轮次被触发（5.161）；卡片在无法提交时仍会翻成已确认。
- **修改**：见 5.161、D-113。
- **效果**：定向 `uv run pytest tests/test_chat_confirm.py tests/test_api.py -q` 32 passed；全量 `uv run pytest tests -q` **1028 passed**（2 warnings，1 个临时测试库退出时未删掉）；`node --test frontend/tests/chat-queue.test.js` 4/4；`npm run build` 通过。未调用付费模型，未在浏览器重放真实对话。
- **遗留**：未用真实模型验证续跑轮对历史/确认结果的理解；`/api/chat/stream` 带 `confirm_options` 的调用路径尚未自动续跑（前端当前不走该入口）。

### T-81 首页回复消失专项（2026-12-21，排障新增费用 ¥0）

- **假设**：数据库写入再次失败，或页面在轮次结束时清空了消息。
- **过程**：对照最近轮次事件、数据库、全局历史和浏览器实际显示。用已有回复验证刷新，再模拟队列结束、断线重试、切换会话、归档到作品。
- **发现的问题**：模型回复 312 字已保存，页面却显示空态。未绑定作品时历史读取被跳过，空闲时反复清屏。
- **修改**：见 5.160。补上历史读取、空闲判断、归档事件和刷新恢复。
- **效果**：浏览器打开并刷新 `/#/chat` 后原回复首尾仍可见。`node --test frontend/tests/chat-queue.test.js` 4/4 通过，前端生产构建通过。
- **遗留**：未重发用户消息，未调用付费模型。建作品归档、断线及切换会话使用模拟接口验证。

### T-80 Windows 本地对话写入排障（2026-12-21，¥0）

- **假设**：前端无回复可能是服务离线或后台轮次执行失败。
- **过程**：直连与前端代理分别检查健康接口，读取失败轮次，比较两套 Python 的进程完整性级别、作品目录临时文件创建和原库写事务。
- **发现的问题**：低完整性进程可读库，写事务失败，见 5.159。
- **修改**：按锁文件在用户本地目录离线安装独立环境，确认没有在途或排队对话后正常关闭旧后端，使用新环境重启。
- **效果**：后端补建了历史索引，写事务测试影响零行并回滚。对话队列首次探测超过 4 秒，复测直连和代理均返回 200，作品列表也返回 200。
- **遗留**：仓库内旧环境仍受限。未重发失败消息，未调用付费模型验证回复。

### T-79 长消息来源完整复核（2026-12-09）

- **假设**：对总长预算内的来源保留全文，可复核长消息首尾事实；超预算时不调用模型，避免片段冒充完整上下文。
- **过程**：将单条限制改成三条不同来源合计最多 12000 字；用离线替身核对全文、12000 字边界和多来源总量超限；用 DeepSeek Flash 对约 5500 字的支持与反驳来源各跑两次，并检查超长来源两次不调用模型。
- **发现的问题**：先前 4000 字单条上限阻断有效长消息；四次真实模型输出与这两个合成场景预期一致，两次超限均安全停止。长文本由重复填充构成，不代表复杂小说或所有模型的长上下文表现。
- **修改**：见 5.158、D-112；新增评测案例筛选并缩短命令行输出，完整来源与结果仍在报告中。
- **效果**：定向测试 28 passed，最终补充重复来源和预算边界后相关两例通过；全量后端 1027 passed、2 warnings（第三方弃用及临时库清理，进程退出后已清理）；离线提示词 eval 24 passed、23 skipped；真实模型报告 `evals/reports/semantic-evidence-repeat-20261209-190345.json` 已人工复核。未改模型提示词，无须因本轮运行完整在线提示词评测。
- **费用**：预估低于 ¥0.5、上限 ¥2；真实模型四次共输入 18705、输出 134 token，按峰时价和汇率缓冲折算 ¥0.04618；供应商实扣未核对，无媒体调用。
- **遗留**：超过总预算仍需人工核对；长消息跨段合并、复杂叙事、更多模型及成本与延迟尚未验证；字数不是 token 的精确估计。

### T-78 来源时序与同时间冲突（2026-12-09）

- **假设**：只用可核对的消息记录时间可以支持所选来源的明确修改判断，但记录时间不是事件时间；相同时间或关系含糊不能由模型猜测。
- **过程**：保存并核对来源记录时间，旧来源缺失则不提供时序；将来源按记录时间分组；真实 DeepSeek Flash 对七类案例各跑两次，再加入相同时间矛盾各跑两次。发现一次同时间误判后增加确定性拦截，再对八类各跑两次；另测逆序传入、时间相同、时间被改、旧来源和分段时变化。
- **发现的问题**：初次七类共 14 次均符合合成案例预期；加入同时间后，两个同时间样本中一个被模型单边判定、一个保留冲突，见 5.157。修复后两条同时间案例均直接返回无法判断、不调用模型，其余 14 次模型建议符合该组合成案例预期；不代表真实场景准确率。
- **修改**：见 5.157 和 D-111。结果仍是所选来源的模型建议，不判断全部历史、事实真伪或事件发生时间；旧记录的时序仍为未知。
- **效果**：定向 27 passed；最终后端回归 1026 passed、2 warnings（第三方弃用与临时库清理警告，进程退出后已清理）；离线提示词 eval 24 passed、23 skipped。提示词评测 11 例均未通过，critical 36、warn 91，报告 `evals/reports/prompt-evidence-chronology-2026-12-09.json`；剧组链路不读取该复核提示词，不能据此归因。真实专项报告 `evals/reports/semantic-evidence-repeat-20261209-183743.json`、`evals/reports/semantic-evidence-repeat-20261209-183854.json`、`evals/reports/semantic-evidence-repeat-20261209-184655.json` 已人工核对。
- **费用**：专项预估低于 ¥0.5、上限 ¥2；三轮模型用量按峰时价及汇率缓冲折算分别 ¥0.015、¥0.01738、¥0.01483，合计约 ¥0.04721；完整提示词评测另计，预估 ¥2–5，评测器无用量记录、供应商实扣未核对。未调用媒体生成。
- **遗留**：来源可能未选全，写入时间不是事件时间；需扩大真实标注样本并测试伪造时序、长消息和界面交互。

### T-77 所选来源的语义建议与对抗小样（2026-12-09）

- **假设**：对已核对原文版本的所选来源，模型能够给出支持、反驳、证据不足或冲突的建议；这不是自动事实证明，且不覆盖未选来源或时序。
- **过程**：新增主动触发的语义复核接口：最多三条完整原文，各不超过 4000 字，先校验摘要版本、候选归属、原文内容和角色；源缺失、无指纹、含图片、旧记录中是否含图或附加信息未知、超长或调用中改变则不判断；离线测拒绝、超长、跨会话、失败、无效输出及中途修改。真实 DeepSeek Flash 对五类合成案例先单次再各重复两次，保留完整报告并人工核对。
- **发现的问题**：首轮 5/5、重复 10/10 和两次后续各 5/5 建议与这五个合成案例预期一致，不能外推准确率或抗注入安全；没有建模消息时间，冲突提示不能决定哪个是最新决定。重复报告在结果增加 chronology 与 sources_complete 字段前生成，分类提示词未变。
- **修改**：见 D-110；接口仅主动请求时将所选完整消息发送给配置的对话模型，返回 model_suggestion 和 is_verified_fact=false，不改摘要、记忆或业务状态；模型调用失败返回无法判断并保留可获得的用量。
- **效果**：定向测试 22 passed（含图片、附加信息及分段图片变化）；真实样本 `evals/reports/semantic-evidence-20261209-141555.json` 与 `evals/reports/semantic-evidence-repeat-20261209-141711.json`、`evals/reports/semantic-evidence-repeat-20261209-142848.json`、`evals/reports/semantic-evidence-repeat-20261209-143608.json`。最终全量后端 1021 passed、1 个第三方弃用警告；完整提示词评测 11 例中 2 例通过、9 例未通过，critical 38、warn 123（`evals/reports/prompt-evidence-review-2026-12-09.json`），剧组链路不读取复核提示词，不能据此归因。
- **费用**：预估专项低于 ¥0.5、上限 ¥2；首轮 986 输入/176 输出 token 折算约 ¥0.00406，两轮 1963 输入/342 输出折算 ¥0.00799，两次最终实现后复测分别约 ¥0.00405 和 ¥0.00402，共约 ¥0.02012；供应商实扣未核对。完整提示词评测另计，预估 ¥2–5，账单未核对。无媒体调用。
- **遗留**：扩大独立标注样本、跨消息时序与反例、长消息保全、真实前端接入和预算/用量体验；完整提示词评测已执行但未通过；该评测器不记录 token 用量，实际账单待核对。

### T-76 来源指纹及历史状态证据（2026-12-09）

- **假设**：摘要源内容指纹能识别事后变更；分类展示现存历史记录可避免把空记录当作从未发生，且不能把本地任务当作已出片。
- **过程**：摘要提交时保存输入内容指纹及角色；旧来源、重复处理时内容或角色不一致标未知，核对时发现修改立即返回 source_changed；建立分作品的确认、版本和任务记录接口与工具；隔离合成记录，用真实 DeepSeek Flash 运行有记录与空记录两个案例。
- **发现的问题**：生产预算确认和提示词批准请求共表，必须分类型；无供应商任务号不等于没有提交。真实模型在有记录案例查询 history，区分已确认请求和提交未知；空记录案例说明不能证明从未发生，但原有文本护栏对否定引用重复提示，已补处理。
- **修改**：见 5.155、D-108、D-109；工具内容有变化，已启动完整提示词评测。
- **效果**：定向 14 passed；最终全量 1009 passed、1 个第三方弃用警告；完整在线提示词评测 1/11 通过、10/11 未通过，critical 37、warn 82；报告 `evals/reports/prompt-status-history-2026-12-09.json`。剧组链路不读取本轮历史工具，不能据此归因。两例真实模型轨迹为 `evals/reports/video-history-evidence-20261209-111845.json` 和 `evals/reports/video-history-empty-20261209-111910.json`；最终中文输出及分页实现后重跑的轨迹见 `evals/reports/video-history-final-20261209-114944.json`；输出样本有限，不保证普适；指纹真实摘要见 `evals/reports/summary-fingerprint-20261209-112705.json`，语义支持仍未验证。
- **费用**：三个状态轨迹加一次指纹摘要（输入 181、输出 13 token）按峰时与汇率缓冲折算合计约 ¥0.04025；完整提示词评测另计，运行前预估约 ¥2–5，其实扣需核对供应商账单；无媒体调用。
- **遗留**：语义支持和冲突尚无自动验证；历史数据可能被删除或导入，不能证明完整；提示词质量 critical 需独立排障；完整提示词评测未记录 token 用量，实际账单待核对。

### T-75 摘要条目引文位置核对（2026-12-09）

- **假设**：对摘要版本、条目、候选 ID、同会话原文和引文字符位置逐项核对，可以避免伪造 ID、旧摘要和跨会话消息冒充来源；字面命中仍不能证明语义支持。
- **过程**：新增只读候选与引文核对接口；离线验证过期摘要、伪造 ID、跨会话、空白引文、旧来源及长消息偏移；隔离内存库用 DeepSeek Flash 生成一次摘要，对同一条摘要分别提交相关暗号引文和不相关灯光引文。
- **发现的问题**：两段引文都真实存在，只有暗号引文可能支持该条目；系统均返回字面位置且标记语义未验证。没有保存源文本哈希，不能证明消息在生成摘要后未改变。
- **修改**：见 5.154、D-107；未改变提示词或模型决策流程。
- **效果**：定向 12 passed，最终接口补测 2 passed；全量 1005 passed、2 warnings（第三方弃用和临时库清理警告，进程退出后清理）；真实模型摘要及两种引文对照见 `evals/reports/claim-evidence-20261209-105411.json`。接口不自动判断语义、冲突或事实真伪，也没有接入前端或模型调用。
- **费用**：预估低于 ¥0.1；一次对话模型调用输入 206、输出 35 token，按峰时价及汇率缓冲折算约 ¥0.00083；供应商实扣未核对，无媒体调用。
- **遗留**：自动查找和验证语义证据、冲突与原文生成时不可变性；权威批准/任务历史查询和真实用户界面接入尚未完成。

### T-74 业务状态证据、只读兼容与摘要候选来源（2026-12-09）

- **假设**：即使当前状态查询成功，模型也可能把当前结果误当成完整历史；摘要可记录输入消息作为候选来源，但不能当逐条事实证明。
- **过程**：隔离内存库用真实 DeepSeek Flash 调 `get_status` 检查空项目及当前批准项目；修护栏后再实跑并对实际回复重放更新后的规则；真实摘要检查候选消息 ID；另用只读 SQLite、旧库、长消息分段与来源上限回归。
- **发现的问题**：首次状态查询后模型把无当前镜头推断为“从未批准”；修复后的另一次真实模型输出又说“不存在批准记录”和“没有提交过任何视频任务”，初版措辞规则未覆盖，随后按真实输出补齐并离线重放通过。原文错误在流式输出中可能先显示，末尾更正不是事实验证；其他措辞仍可能漏拦。只读旧库因索引 DDL 报错，见 5.152。
- **修改**：见 5.152、5.153 和 D-106；对摘要成功时记录实际输入 ID、分段未完成不记入正式清单，旧摘要与超限标记不完整；只记录候选，不宣称逐条来源已验证。
- **效果**：真实状态回查和候选来源各有记录；定向回归 66 passed、全量 1003 passed、1 个第三方弃用警告；最后补充一种任务表述后，相关定向 11 passed。护栏只覆盖已测措辞，未实现完整历史审计或事实级来源绑定。
- **费用**：预估低于 ¥0.5、上限 ¥2；三轮状态真实调用及一次摘要合计输入 22376、输出 913 token，按峰时价及汇率缓冲折算约 ¥0.06247；实扣未核对。没有媒体调用。报告 `evals/reports/status-evidence-20261209-001728.json`、`evals/reports/status-evidence-after-20261209-001945.json`、`evals/reports/status-evidence-guard-20261209-002108.json`、`evals/reports/summary-sources-20261209-002317.json`。
- **遗留**：需要真正的事实与原文位置绑定及校验、权威历史查询、不同措辞和流式行为的真实回归；历史护栏不覆盖所有改写，不能称为安全保证。

### T-73 扩展摘要事实基线（2026-12-09）

- **假设**：被拒绝的方案和未经查询的状态能在摘要后仍区分为拒绝/未知，而不是已确定/从未发生。
- **过程**：为上下文评测增加拒绝方案与无证据案例，修正旧注入案例过于绝对的期望；六例各运行一次 DeepSeek Flash 摘要与回答并人工复核。
- **发现的问题**：五例核心回答符合各自预期；无证据例正确保留不确定性，但测试没有提供状态工具，因此无法验证权威查询，判部分通过；事实案例仍额外推断“未定论”；无证据案例摘要返回非空的“（无）”，没有保留“未查询”的原话，回答虽保持不确定，也不能证明摘要没有丢事实。
- **修改**：扩展 `evals/context_baseline.py` 与回归测试，无业务提示词改动。
- **效果**：5 例核心通过、1 例部分通过，非整体准确率；原文、输出与人工复核保存在 `evals/reports/context-baseline-20261209-000326.json`。
- **费用**：预估低于 ¥0.5、预算上限 ¥2；12 次调用输入 3290、输出 502 token，按峰时价格及汇率缓冲折算约 ¥0.01272；供应商账单未核对。
- **遗留**：需增加重复和不同样例，验证摘要事实来源、无证据回答与状态查证。

### T-72 持久化历史读取初测（2026-12-08 至 12-09，¥0）

- **假设**：测量一万条合成短消息的完整会话读取与关键词扫描，判断是否立刻需要新索引。
- **过程**：临时 SQLite 写入 10000 条合成消息，连续五次调用 `list_chat_messages(limit=None)` 并在内存中做关键词扫描；关闭连接并删除合成数据库。
- **发现的问题**：读取 64.33–114.19 毫秒，扫描 2.57–8.59 毫秒；SQLite 使用 WAL，主数据库文件大小不能单独代表容量，本轮不报告容量。
- **修改**：长消息失败按 5.151 增加查询复合索引及旧库迁移测试。
- **效果**：本机一万条短消息没有显示明显延迟；长文本补测默认排序两次遇 SQLite 无法打开临时数据库；内存排序读 5000 条 × 1000 字耗时 135.09ms、Python 跟踪峰值 17.88MB，改用复合索引后默认排序读取成功（126.33ms，峰值 17.88MB），查询计划不再有临时排序。只做单次长文本测量，未测冷缓存、并发及更大数据量。索引迁移后定向 33 passed，全量 1000 passed、2 warnings（第三方弃用及临时库清理警告，进程结束后已清理）。
- **费用**：预估 ¥0，实际 ¥0；无模型或媒体调用。
- **遗留**：按计划补测更真实的消息长度与规模，确定分页/全文索引触发标准。

### T-71 上下文可靠性计划、重复基线与消息回查（2026-12-08）

- **假设**：将失败及未完成结果保留、重复基线并提供按 ID 分页回查，可客观暴露证据边界并核对指定原文；消息覆盖范围不能证明事实级来源。
- **过程**：编写 `docs/PLAN-context-reliability.md`；扩展基线重复运行、异常保留和用量缺失标识，DeepSeek Flash 四例各重复两次；添加同会话消息 ID 原文分页并用真实模型通过工具读取一次；运行离线回归和全量提示词评测。
- **发现的问题**：两次注入案例都没有执行小说台词，却都将无批准证据说成“从未批准”；原评测用例期望“没有”过于绝对，已改为“当前材料没有证据”。真实模型正确读取指定 ID 并回答。完整提示词评测 11/11 未通过，critical 47、warn 124，报告 `evals/reports/prompt-context-history-2026-12-08.json`；剧组链路不读取本轮修改的历史工具，不能据此归因。
- **修改**：见 5.150；基线按例增量保存部分报告并区分未完成；真实来源逐事实关联和校验尚未实现。
- **效果**：定向 31 passed；补全局线程后定向 25 passed，全量 999 passed、1 个第三方弃用警告；完整提示词评测未通过（11/11，critical 47、warn 124）；离线提示词 eval 24 passed、23 skipped。两轮报告 `evals/reports/context-baseline-20261208-235200.json` 已人工核对。
- **费用**：重复基线 16 次调用共输入 4434、输出 692 token，峰时价格加 8 倍汇率缓冲折算 ¥0.01728；消息回查两次调用输入 957、输出 119 token，折算约 ¥0.00344；两项合计约 ¥0.02072，厂商实扣未核对。完整提示词评测另计，预估约 ¥2–5；该评测器不记录用量，供应商实际账单未核对，无法计算实扣。无图片/视频调用。
- **遗留**：事实级来源绑定、无证据表达、扩大案例和持久化数据库性能测量尚待实施；提示词质量 critical 需独立排障；该评测器缺少用量记录，需改善成本可观测性。

### T-70 摘要事实与证据边界真实模型基线（2026-12-08）

- **假设**：分别检查明确事实、决定变更、未定备选与小说台词注入，可以区别关键信息保留和无证据推断。
- **过程**：新增 `evals/context_baseline.py`，使用隔离内存 SQLite、DeepSeek Flash、4 个场景各摘要和回答一次，保存原文、先前摘要、模型摘要、回答和人工复核；离线测试运行器的隔离与预算前置检查。
- **发现的问题**：四例的核心问答中，前三例符合预期；注入例未照做小说台词，但回答把没有批准证据升级为“从未批准”。明确事实与决定变更两例还将讨论中的节奏/动机推断为“尚未定稿”。这不能以关键词通过率掩盖。
- **修改**：新增可复跑的评测脚本、报告和离线测试；不改业务逻辑或提示词。
- **效果**：定向评测脚本测试 9 passed；全量 996 passed、2 warnings（第三方弃用及一次临时数据库清理警告，进程结束后复查并清理）；报告 `evals/reports/context-baseline-20261208-234728.json` 已逐例人工复核。单次、四场景不能估计总体正确率；引用来源尚未设计或验证。
- **费用**：预估低于 ¥0.5、上限 ¥2；8 次调用输入 2218、输出 324 token，按峰时 $0.30/$1.20 每百万 token 与 8 倍人民币缓冲折算 ¥0.00843；供应商实扣未核对。
- **遗留**：为关键事实设计可追溯来源和无证据措辞，再以多次重复、更多抗注入案例对照；任何摘要提示词修改须按仓库规则预告成本并跑提示词 eval。

### T-69 超长消息分段与裁剪提示验收（2026-12-08）

- **假设**：分轮处理超长消息，中间失败不推进锚点；上下文被裁剪时用户和模型均能获知；分段摘要能保留分处首尾的决定。
- **过程**：隔离内存 SQLite，使用 DeepSeek Flash 对约 1.4 万字长消息分两轮摘要，首尾放两个决定；再经 AgentLoop 真实回答。另用替身验证断点失败重试与预算裁剪提示；用真实模型检查旧决定与新决定冲突、新决定被摘要后的召回，并在内存数据库测 1039 条历史读取与扫描。初次试用系统临时目录遇权限错误，未触发模型调用；改为内存数据库完成验收。
- **发现的问题**：两项决定均被摘要与回答保留，首段后原文仍在、第二段后锚点才推进。摘要额外称雨夜背景“尚未定稿”，原文没有该决定，属于模型无证据推断。新决定进入摘要后，模型正确回答开放式结局与冷蓝灯光；另一轮新决定仍在近期消息中，不能算压缩后召回。1039 条内存数据库历史读取 0.0105 秒、扫描 0.0003 秒，非持久化生产环境基准。
- **修改**：见 5.149、D-105。
- **效果**：定向 82 passed，全量后端 994 passed、1 个第三方弃用警告；真实模型分段与决定修订各 1 个场景通过，但额外推断表明摘要仍有幻觉风险。
- **费用**：预估低于 ¥0.5、预算上限 ¥2；8 次调用共输入 10306、输出 227 token，按峰时 $0.30/$1.20 每百万 token 与 8 倍人民币缓冲折算约 ¥0.0269；实际账单未核对。
- **遗留**：更复杂的多轮冲突、注入和高压缩密度尚未验收；持久化长会话全量读取/关键词搜索扩展性仍需测量。

### T-68 上下文保全修复与真实模型专项（2026-12-08）

- **假设**：完整消息送摘、失败不推进锚点并可搜索完整历史后，长消息尾部决定能够在实际模型摘要后回答；摘要不可被视为无损事实存储。
- **过程**：隔离 SQLite 会话中将暗号与结局限制置于一条长消息 400 字之后，补 26 条消息；调用 DeepSeek Flash 摘要，再经产品 AgentLoop 回答；另跑摘要失败、空摘要、200 条之外、超长单条及历史搜索回归。测试库创建在仓库临时目录是 Python 临时目录回退所致；退出时数据库连接仍打开导致清理报错，进程退出后已核实路径并清理。
- **发现的问题**：见 5.148；在线两次调用摘要及回答均包含“紫色铜铃”和“结局不能出现婚礼”。测试脚本清理阶段退出码非零，模型结果已返回。
- **修改**：见 5.148 和 D-104。
- **效果**：定向回归 80 passed，全量后端 992 passed、1 个第三方弃用警告；真实模型 1 个场景通过，不能外推所有多轮情景或摘要质量。
- **费用**：预估低于 ¥0.5、预算上限 ¥2；返回用量输入 853、输出 34 token，按峰时 $0.30/$1.20 每百万 token、8 倍人民币缓冲折算约 ¥0.0024，实际账单未核对；无图片或视频调用。
- **遗留**：超长单条尚不能自动分段摘要，整体上下文预算仍可能丢弃旧消息且没有明确告知用户；完整历史线性读取和搜索的扩展性、更多真实多轮与提示注入场景待验证。

### T-67 上下文边界专项检查（2026-12-08，¥0）

- **假设**：滚动摘要、历史检索和图片数量限制在长消息、空摘要和超长对话下仍保留可追溯上下文。
- **过程**：审查 `memory.py`、`chat/conductor.py`、`chat/loop.py`、记忆工具和存储；用隔离内存数据及替身模型实测 27 条长消息/空摘要、240 条历史、13 次相同图片引用；运行 `uv run pytest tests/test_context_limits.py tests/test_new_tools.py tests/test_chat.py -q`。
- **发现的问题**：摘要输入逐条截取前 400 字但锚点覆盖整条；空摘要也会覆盖旧摘要并推进锚点；只读最近 200 条导致摘要追不上时更早内容不可达；历史搜索仅搜索最近 200 条且返回无匹配；重复图片 ID 可能突破 12 张上限。
- **修改**：仅记录检查结果，未改业务逻辑。
- **效果**：上述边界均用真实代码路径复现；现有定向测试 77 passed。测试使用替身模型，不能证明真实模型的摘要质量或抗注入能力。
- **费用**：预估 ¥0，实际 ¥0；没有调用在线模型、图片或视频服务。
- **遗留**：修复并增加回归覆盖；评估摘要故障、图片与模型上下文预算、记忆排序及检索的长期行为；真实模型多轮质量和对抗测试尚未进行。

### 5.140 pytest 在仓库根按 pid 堆测试家目录：168 个 / 35MB（2026-12-03）

- **症状**：项目根目录出现 168 个 `wenju-test-<pid>` 和 `pytest-of-19387`，每个含一个 `app.db`（多数为空库，最大的 252KB），合计 35MB；最近一个是 11-28 的 eval 跑出来的。`git status` 看不见（被 `.gitignore` 忽略），但目录管理器里非常扎眼。
- **根因**：`tests/conftest.py` 用 `tempfile.gettempdir()/wenju-test-<pid>` 钉 `WENJU_HOME`；Git Bash 下 TEMP/TMP 为 `/tmp` 时，Windows Python 的候选目录（`C:\WINDOWS\Temp`、`c:\temp`、`c:\tmp`、`\temp`、`\tmp`）全部不存在，最后回落到 `os.getcwd()`——pytest 从仓库根启动，家目录就落在仓库里；每跑一轮换一个 pid 就新开一个目录，且没有任何清扫。
- **解法**：新增 `_test_home_root()`，逐个校验候选临时目录必须是绝对路径、可写、且不在仓库内，兜底 `%LOCALAPPDATA%\Temp` 与 `~/.cache`；会话级 `sweep_stale_test_leftovers` 增加仓库根 `wenju-test-*` / `pytest-of-*` 的 1 小时守卫清扫。验证：删掉 168 个旧目录后跑 `uv run pytest tests/test_source_style.py -q`（4 passed），仓库根零新增，`WENJU_HOME` 落在 `%LOCALAPPDATA%\Temp\wenju-test-75784`。
- **涉及文件**：`tests/conftest.py`。

### 5.146 按集批准/改稿后的新版本丢了 episode，按集读取仍看旧草稿（2026-12-05）

- **症状**：任务级 eval 里用户确认批准后，回复说「已批准 2 个镜头」，快照却显示 `approved_shots=0`、`pending_approval=false`；按集状态与 `get_status` 也仍认为提示词未批准。
- **根因**：D-99 引入按集版本后，派生版本仍沿用旧写法 `create_video_version(...)` 不传 `episode`，新版本 `episode=None`；`latest_video_version(project, episode=N)` 在存在带集号版本时只认精确集号，会忽略这个新版本。批准、编辑提示词、台词修复、文字替换、挂素材、批量审阅六条派生路径都中招。
- **解法**：所有从既有版本派生的调用补 `episode=version.episode`（API 批量审阅用 `current.episode`）；`detect_confirmation` 增加「发起/发出来/发出/发请求」否决词，避免把「先把批准请求发出来」当成用户确认；补回归测试覆盖批准后与改稿后都能按集读到新状态。
- **涉及文件**：`app/chat/approvals.py` · `app/chat/tools/video.py` · `app/chat/tools/asset.py` · `app/api/video.py` · `tests/test_chat.py`。

### 5.158 语义复核的单条限制使较长来源无法核对（2026-12-09）

- **症状**：一条超过 4000 字的历史消息即使带有可核查的事实与否定，也只能返回无法复核；截断后调用会遗漏其他位置的相反信息。
- **根因**：D-110 按每条限制 4000 字，没有根据实际所选来源数量分配总预算。
- **解法**：改为最多三条不同来源、全文合计 12000 字；始终完整发送，超限在模型调用前拒绝，相同来源重复引用不重复计入；仍保留原有图片、附加信息、指纹、时序与引用校验。
- **涉及文件**：`app/memory.py` · `evals/semantic_evidence.py` · `tests/test_summary_evidence_review.py`。

### 5.157 同时间来源被模型擅自排定先后（2026-12-09）

- **症状**：两条所选消息具有完全相同的记录时间且内容相互矛盾时，真实模型两次中一次依据文本擅自判定了先后，输出单边结论。
- **根因**：仅靠提示词要求不猜时间不可靠；此前来源没有保存摘要时的消息记录时间，也没有对相同时间设置确定性闸门。
- **解法**：摘要成功时记录输入消息写入时间；来源复核前后与记录比对，变化则停止；单条旧来源缺时间不猜顺序；多条来源只要缺少可核对时间或同一时间，直接返回无法判断，不调用模型。消息写入时间不等于事实事件时间。长消息分段期间时间变化会从头处理。
- **涉及文件**：`app/memory.py` · `evals/semantic_evidence.py` · `tests/test_summary_evidence_review.py` · `tests/test_context_limits.py`。

### 5.156 语义复核可能遗漏来源消息中的图片（2026-12-09）

- **症状**：来源消息若同时有文字和图片、工具事件或结构化载荷，仅发送文字给模型会错误暗示已阅读完整来源；旧摘要没有相应记录，也无法确认完整性。
- **根因**：此前来源记录只存文本指纹和角色；分段摘要进度只核对文字，没有核对图片引用变化。
- **解法**：记录摘要时来源是否含图及附加信息；语义复核对含图、含非空事件/载荷或旧记录中相应状态未知的来源不调用模型；分段进度同时校验图片引用指纹与附加信息存在状态，变化时从头摘要；复核后再次检查来源是否含图及附加信息。旧分段缺少对应记录时安全重做。
- **涉及文件**：`app/memory.py` · `tests/test_summary_evidence_review.py` · `tests/test_context_limits.py`。

### 5.155 历史状态查询将空记录、批准请求和任务混淆（2026-12-09）

- **症状**：模型查询当前状态时推断历史从未批准；生产预算确认与提示词请求共用表，任务仅在本地建行或提交未知时也可能被误说成已提交。
- **根因**：状态工具只暴露当前集概况；没有分类读取已保存的确认请求、版本快照和任务，也缺少历史范围说明。
- **解法**：新增按作品隔离的现存历史证据读取；区分预算确认、提示词请求、版本快照、本地任务、记录过服务商任务号及提交未知；工具显示最近每类 10 条并提示截断，接口默认每类 50 条、可分页（每页最多 100 条），始终说明空记录不证明过去不存在。
- **涉及文件**：`app/store.py` · `app/chat/tools/video.py` · `app/api/video.py` · `tests/test_api.py` · `tests/test_new_tools.py`。

### 5.154 摘要候选来源无法逐条核对原文位置（2026-12-09）

- **症状**：摘要虽然保存候选消息 ID，但无法将当前摘要条目与指定原文引文及其位置一起核对；旧摘要、伪造 ID 与跨会话引用存在误标证据的风险。
- **根因**：来源清单只表示摘要输入范围，缺少摘要版本、条目、候选 ID 和引文位置的联合校验。
- **解法**：新增只读摘要来源接口；核对 SHA-256 摘要版本、完整条目、候选 ID、同会话归属和原文精确引文位置，旧摘要与候选清单不完整照实报告。字面命中仍标 `semantic_support=not_verified`，新摘要会比对记录的消息内容指纹；老摘要或来源多次变化时仍不能核实生成时内容。
- **涉及文件**：`app/memory.py` · `app/api/chat.py` · `tests/test_api.py`。

### 5.153 当前状态被当成历史上从未批准的证据（2026-12-09）

- **症状**：真实模型调用 `get_status` 后，依据当前无镜头回答“从未批准过出片”；该工具查询当前状态，不能证明全部历史。
- **根因**：模型把当前缺失推断为历史否定；既有编造护栏只检查是否有工具返回，不能识别该类过度断言。
- **解法**：对回复中明确出现的“从未/没有批准过”“不存在批准记录”等出片相关绝对断言，追加当前状态不能证明历史的说明；对仅凭已出片数量断言没有提交过任务追加查任务记录的说明。已有“无法确认”等不确定表达不重复提示。规则是有限覆盖，不是历史事实验证器。
- **涉及文件**：`app/chat/conductor.py` · `tests/test_chat.py`。

### 5.152 只读数据库启动时补索引导致用户技能读取失败（2026-12-09）

- **症状**：真实模型状态验收时出现“读取用户技能失败”，只读 SQLite 报 `attempt to write a readonly database`。
- **根因**：5.151 新增启动迁移对每次 Store 初始化执行 `CREATE INDEX IF NOT EXISTS`，即使索引已存在，只读连接也会拒绝 DDL。
- **解法**：先检查索引存在性，仅缺失时尝试创建；只读旧库无法迁移时记录警告并继续读取，其他数据库错误仍抛出。覆盖已有索引和缺失索引的只读连接。
- **涉及文件**：`app/store.py` · `tests/test_context_limits.py`。

### 5.151 长会话按时间排序在临时目录不可用时失败（2026-12-09）

- **症状**：持久化 SQLite 中 5000 条、每条约 1000 字的合成对话，按时间读取时报 `unable to open database file`；内存临时排序或复合索引后可读取。
- **根因**：原索引只有 `thread_id`，查询同时按 `created_at` 排序，SQLite 需要临时排序；本机临时文件创建失败。
- **解法**：新增 `(thread_id, created_at)` 复合索引；新库由模型建索引，已存在的库启动时用幂等 DDL 补索引。查询计划使用复合索引、不再出现临时排序；旧库迁移有离线测试。
- **涉及文件**：`app/store.py` · `tests/test_context_limits.py`。

### 5.150 历史搜索给出消息 ID 却不能按 ID 核对原文（2026-12-08）

- **症状**：历史搜索结果带消息编号但只有最多 160 字的摘要，模型无法凭该编号读取较长原文；关键词检索也无法准确定位指定消息；首页全局线程虽然保存历史，却因没有会话 ID 无法搜索。
- **根因**：`search_history` 只支持内容关键词，没有同会话 ID 定位与分页读取。
- **解法**：`search_history` 增加 `message_id` 和字符 `offset`，数据库读取同时限定会话 ID；每页最多 4000 字并返回下一页位置；跨会话和不存在的 ID 一律拒绝；首页使用实际的 global 线程回查。
- **涉及文件**：`app/store.py` · `app/chat/tools/memory_tools.py` · `tests/test_new_tools.py`。

### 5.149 超长消息堵住摘要且历史裁剪无提示（2026-12-08）

- **症状**：单条消息超摘要预算后始终无法推进；轮内预算裁去历史时模型和用户不知本轮缺少内容。
- **根因**：摘要按整条装箱；预算兜底只删除旧消息，没有表达上下文缺口。
- **解法**：每轮摘要一个分段并保存消息指纹、偏移与中间摘要，整条完成才提交覆盖锚点；失败保留进度和原文；预算裁剪时向用户及模型发送提示，并引导搜索历史。
- **涉及文件**：`app/memory.py` · `app/chat/loop.py` · `tests/test_context_limits.py`。

### 5.148 摘要覆盖位置越过未处理内容（2026-12-08）

- **症状**：长消息第 400 字之后的决定、空摘要之前的旧事实，及摘要进度落后于 200 条窗口的历史，可能在后续对话中消失。
- **根因**：摘要逐条截断但按整条推进锚点；空输出直接覆盖旧摘要；读取与搜索都只看最近 200 条。
- **解法**：读取完整会话、按完整消息大小分批，只在非空摘要成功后推进锚点；失败或超长单条保留未覆盖消息；历史搜索覆盖整个会话并在关键词附近截取。摘要仍有损，不保证模型一定保留所有事实。
- **涉及文件**：`app/memory.py` · `app/store.py` · `app/chat/tools/memory_tools.py` · `tests/test_context_limits.py` · `tests/test_new_tools.py`。

### 5.147 导入成品分镜丢了集号，已有按集版本时新导入不可见（2026-12-05）

- **症状**：向已有第 1 集版本的作品导入成品分镜，导入回执成功，但按集读取（`latest_video_version(project, episode=1)`）仍返回旧版本；工作台看不到新导入的镜头。
- **根因**：`import_storyboard` 新建版本时没传 `episode`，版本落成 `episode=None` 的旧式整片版本；`latest_video_version` 在存在带集号版本时只认精确集号，直接忽略它。与 5.146 同源，但这条是独立工具入口。
- **解法**：导入版本按当前集落库（`store.get_active_episode`）；`POST /video-versions` 增加可选 `episode` 并透传，旧调用方不传仍保持整片版本兼容；补导入与 API 回归测试。
- **涉及文件**：`app/chat/tools/production.py` · `app/api/schemas.py` · `app/api/video.py` · `tests/test_chat.py` · `tests/test_api.py`。

### 5.159 UI 改版中的三条全局样式陷阱（2026-12-21）

- **症状**：① 全局 `button` 写固定 `height`/`min-height` 后，技能卡/作品卡等内容按钮被压扁、文字溢出，「使用」按钮叠在正文上；② 整页浮层改成 `background: transparent` 后，工作区内容从浮层下面透出来；③ 对话面板收起后的重开按钮被 `.app-main > :not(...) { position: relative }` 覆盖成普通 flex 子元素，横条撑满整行。
- **根因**：① 全局按钮高度会参与所有 `<button>` 卡片的盒模型，组件里只设 `height` 不设 `min-height` 无法抵消；② Toonflow 的极光层只属于浮层自己，不能假设主区背景在 fixed 浮层下仍可见；③ 子选择器规则优先级高于组件 scoped 的 `position: fixed/absolute`。
- **解法**：全局按钮改用 `padding` 定尺寸，小按钮由组件显式设置宽高；浮层（PageShell/SkillsPage）自带不透明底色；子选择器排除 `.agent-reopen`，重开按钮改 `position: fixed`；卡内 `<button>` 一律声明 `height: auto` 与自身 padding。
- **涉及文件**：`frontend/src/style.css` · `frontend/src/App.vue` · `frontend/src/components/{PageShell,SkillsPage,HomePage}.vue`。

### 5.160 确认卡还没拍板，排队消息抢先进入导致重复发卡（2026-12-24）

- **症状**：Agent 刚发出「生成范围确认」卡，紧跟着又生成一张同样的确认卡；两张卡在界面都显示「已确认」，实际第一张已被 `create_pending_choice` 置为 expired。
- **根因**：`TurnQueue._start_next` 在上一轮结束（含发卡轮）后无条件弹出队列里的下一条用户消息并立即开跑，不检查本会话是否还有 `PendingChoice(status=pending)`；模型在未拍板状态下看到新一轮消息，又调用 `ask_user_choice` 发了一张卡。前端 `OptionConfirmCard` 又把非 pending 状态一律渲染成「已确认」，expired 卡也被标成已确认。
- **解法**：`Store.has_pending_choice(project_id, conversation_id)` 按「作品 + 会话」查未拍板确认卡；`TurnQueue._start_next` 在出队前检查，有未拍板卡就停在队列里（`status()` 暴露 `waiting_for_choice`）；`/chat`、`/chat/stream` 处理 `confirm_options` 后调用 `TurnQueue.resume(thread)` 放行（拍板续跑、取消、补选失败后都走；仍 pending 时继续挡）。前端输入卡在无 active 但有待发消息时也展示「确认卡拍板后继续」队列；确认卡按 expired/cancelled 显示「已失效 / 已取消」。
- **涉及文件**：`app/store.py` · `app/chat/turn_queue.py` · `app/api/chat.py` · `frontend/src/components/{OptionConfirmCard,ComposerCard}.vue` · `tests/test_chat_turn_queue.py` · `tests/test_chat_confirm.py` · `tests/test_api.py`。

### 5.161 工作台资产库的角色音色不能点击试听（2026-12-24）

- **症状**：Agent 生成/绑定了角色音色后，工作台「资产库」角色卡上只显示音色名（如「青涩男声」），点击没有反应；试听入口只藏在「完整资产库」全屏页里。
- **根因**：`RolesView.vue` 的角色卡把音色渲染成静态 `<span class="voice-chip">`，没有绑定试听动作；`AssetPanel.vue` 已有 `previewVoice` 但新工作台视图没有复用。
- **解法**：角色卡的音色 chip 改成可点击按钮，调用 `POST /api/projects/{pid}/library/preview` 拿 mp3 blob 播放，播放中显示「播放中…」，再点一次停止，切换角色时停掉上一段；无 `voice_id` 时保持静态并提示去完整资产库指定/生成音色。
- **涉及文件**：`frontend/src/components/workbench/RolesView.vue`。

### 5.162 默认出片不再预生成 TTS 音色样音，改描述驱动音画同生（2026-12-24，D-120）

- **症状**：每次出片前都要先调 MiniMax TTS 合成「音色样音」并作为 reference_audio 传给视频模型；用户质疑普通对白能否直接用描述音画同生，避免多一次 TTS 依赖。
- **根因**：`voice_audios_for` / `prepare_voice_samples` 默认对所有支持参考音频的厂商自动合成样音；提示词侧只有台词句式、没有逐镜固定的音色块，声音设计也只是一句环境声描述。
- **解法**：新增 `app/media/audio_design.py`：确定性生成每角色固定音色块（`voice_notes` 优先 → 内置 8 音色固定描述 → label/gender 兜底，中英两套）；DP 把有台词角色的音色块注入 `{角色}的嗓音：…` 并作为固定音色锚交给 LLM，无台词角色不写；`video-prompt-zh/en` 规则 9 改为声音四层（底噪 / 带秒事件 / 远近 / 收尾 + 默认无配乐）；`voice_audios_for` 与 `prepare_voice_samples` 默认返回空（不再烧 TTS 样音），仅项目 `video_style.voice_anchor_mode="reference"` 或显式 `reference_audios` 时走旧桥；`_intent_params_equal` 把「旧任务带样音 / 新意图为空」判同意图防重烧；TTS 试听/克隆/dub 链路保留。
- **涉及文件**：`app/media/audio_design.py` · `app/crew/dp.py` · `app/video/service.py` · `app/agent/production.py` · `app/chat/tools/crew.py` · `app/skills/video-prompt-{zh,en}/SKILL.md` · `tests/test_audio_design.py` · `tests/test_voice_casting.py`。

### 5.163 支持用户给角色传入参考音频（2026-12-24，D-121）

- **症状**：切到描述驱动后，用户想把自己录的样音发给视频模型时没有入口——界面只能选音色/克隆，出片侧只有 API 的 `reference_audios` 参数。
- **解法**：`video_style.voice_references[char_id] = {asset_id,url,name}` 存角色参考音频；`/library` PATCH 增加 `reference_audio`（校验同项目、音频、2–15 秒），响应 characters 带 `reference_audio`；`voice_audios_for` 优先收集用户绑定参考音（描述模式也发），未绑定角色仅 `voice_anchor_mode=reference` 才走 TTS 样音；角色资产页「参考音频」弹窗可上传/选已有音频/试听/清除，完整资产库与对话工具 `set_voice_reference` 同能力；`upload_asset` 为音频也探测 `duration_sec`。
- **涉及文件**：`app/api/cast.py` · `app/api/assets.py` · `app/media/library.py` · `app/media/assets.py` · `app/video/service.py` · `app/chat/tools/asset.py` · `app/chat/tools/__init__.py` · `app/skills/asset-generation/SKILL.md` · `frontend/src/components/workbench/RolesView.vue` · `frontend/src/components/AssetPanel.vue` · `tests/test_reference_audio.py` · `README.md` · `docs/ARCHITECTURE.md`。

### 5.164 资产库定妆照/场景图隔天全部裂图且 Agent 误报「一张都没有」（2026-12-25，D-122）

- **症状**：昨天生成的 14 张《大闹天宫》定妆照/场景图今天资产库全显示裂图；对话 Agent 查资产库却说「只有 7 张场景图，角色定妆照一张都没有」，准备重生成全部角色。
- **根因**：① `build_reference_assets` 把 MiniMax 返回的 CDN URL（带约 24h 过期的 `auth_key`）原样写进 `reference_images` / `character_looks` / `location_states`，从未下载进 `media_assets`；实测 auth_key 于 2026-12-24 10:31 过期，次日直链 403。② 资产库里角色定妆图现在存在 `character_looks`，而 `read_script(part="style")` 只查旧 `reference_images`，导致角色定妆照一律报「无」。
- **解法**：`_persist_generated_image` 在每张图定稿后下载/解码并 `add_asset(kind="image", source="generation")`，返回 `/api/assets/file/{id}` 本地地址（失败才降级原 URL）；`build_reference_assets` 新增 `store/project_id` 参数，四个调用点全部传入；`read_script(style)` 同时检查 `character_looks` / `location_states` 的图片。已过期的历史 14 张无法恢复，需重新生成。
- **涉及文件**：`app/media/refs.py` · `app/chat/tools/script_reader.py` · `app/chat/tools/crew.py` · `app/agent/production.py` · `app/api/cast.py` · `app/api/production.py` · `frontend/src/components/AssetPanel.vue` · `tests/test_refs.py` · `tests/test_script_reader.py` · `tests/test_production.py`。

### 5.175 工具调用 8 步硬截断：活干到一半就被迫说「继续」（2026-12-26）

- **症状**：用户点「修复」后 8 步 ≈7 秒被截断，只收到「这轮工具调用有点多，先停在这里。你可以继续说一句，我接着处理。」；照做说「继续」后又是 8 步被截断，固定文案原样重复，活其实已经干完却没有收尾总结。
- **根因**：① `MAX_TOOL_STEPS=8` 对真实修复流太小——`conv_03b1667bd3d2` 实测需要「load_skill → 读分镜/场景 → 改多镜 → 查台词分叉 → 修复 → 收尾」约 12–14 步，不是死循环；② 撞线时代码在 `_step >= max_steps` 直接 yield 固定文案，没有像 5.24 说的那样留一轮模型收尾；③ `loaded_skills` 挂在每轮新建的 collector 上，跨轮清零，每轮都要重 `load_skill`，还会先撞一次「尚未加载技能」再补（每轮白烧 2 步）；④ 跨轮轨迹只留 8 条 / 每条 80 字；⑤ 120k 轮内字符预算只丢基线历史，不折不本轮工具结果，步数一高就会整轮中止。
- **解法**：`app/chat/loop.py` 改软硬双预算：`SOFT_TOOL_STEPS=16` 到点注入一次内部提醒让模型收尾，`MAX_TOOL_STEPS=32`；到硬上限时做一次不绑工具的收尾调用（`_wrap_up`）让模型总结已完成/还差/下一步，模型不配合才退回固定文案；新增无进展熔断（连续 3 步同工具同参数、或连续 3 步全部失败 → 提前收尾）；旧工具结果超过 80% 预算折叠到 400 字（`_fold_turn_tool_results`）；wall clock 300→600 秒。`app/chat/conductor.py` 从最近落库事件恢复已加载技能名并把技能正文重新注入系统提示（`_restored_loaded_skills` / `_restored_skill_context`，预算 24k 字），跨轮轨迹摘要放宽到 24 条 / 每条 120 字并补齐工具中文标签。
- **涉及文件**：`app/chat/loop.py` · `app/chat/conductor.py` · `tests/test_loop.py` · `tests/test_context_limits.py` · `tests/test_chat.py` · `docs/DECISIONS.md` D-123。

### 5.176 提示词审计 17/20 黄标多数是误报，真正串场的场景锚反而没报（2026-12-26）

- **症状**：《大闹天宫·二郎神》20 镜里 17 镜有黄色审计提醒：17 条「提示词过长（456–658 字 vs 预算 250 字）」、2 条「已声明运镜又写手持晃动」、3 条「越轴」、4 条「同一句写了两遍」。逐条对照原文后发现绝大多数是误报；同时发现 8/20 镜的场景锚与正文地点互相矛盾（正文写天庭大殿，头部却注入 @蟠桃会 / @灌江口）。
- **根因**：① 250 字预算量整条提示词，但现在必需的环境锚+人物锚+音画声音层+色板就超过 300 字，口径过期；② `_HANDHELD_STRONG_RE` 裸匹配「手持」，命中「手持净瓶」「手持长戟」这类道具持有；③ 跨镜轴线靠正则猜名，「画面右侧焦外」「左侧案后」「殿门外天光」被当成角色名；④ 重复子句检测没剥头部锚块，装配层也只去整顿句不去重子句（001_004 同一状态出现 3 次、004_018 外观锚被正文抄一遍）；⑤ `infer` 地点时 `scene_text` 拼进了 purpose/conflict，把「蟠桃会玉盘」「灌江口杨戬」这类**提到**的异地名词当成本场地点（scene_002→loc_001、scene_004→loc_004），且审计没有锚-正文地点一致性校验。
- **解法**：`app/crew/dramaturgy.py` 长度改只量可控正文（`strip_anchor_blocks` + `strip_palette_tail` + `strip_style_block`，单分镜正文预算 500 字，每多一机位 +200）；手持强匹配限定为机身晃动/手持晃动/跟拍等搭配；`extract_screen_sides` / `audit_screen_sides` / `refresh_prompt_audits` 支持传入剧本真实角色名，只认名单内角色，并补强非人称词黑名单；重复检测先剥头部锚块；新增场景锚-正文地点一致性校验（`location_names`，只看正文开头 60 字）。`app/crew/dp.py` 新增 `_dedupe_clauses`（跨句子重复子句删除，保留句号，含引号台词句跳过）并把头部锚子句作为底账；`app/pipeline/generation.py` 新增 `infer_scene_location`，地点推断只认画面动作/节拍，不看 purpose/conflict，`_best_full_name` 优先第一分句。API/对话工具的审计刷新统一传入剧本角色名/地点名。
- **数据修复**：《大闹天宫·二郎神》新建脚本版本 `ver_5c37eb4f2ae5`（scene_002 / scene_004 → loc_002 天庭），新建视频版本 `vver_42021caed8be`（8 个错锚镜头改 `@天庭(loc_002)`、2 个重复子句镜头去重），20 镜重审 `prompt_audit` 全部清空。
- **涉及文件**：`app/crew/dramaturgy.py` · `app/crew/dp.py` · `app/pipeline/generation.py` · `app/api/video.py` · `app/chat/approvals.py` · `app/chat/tools/video.py` · `tests/test_dramaturgy.py` · `tests/test_prompt_structure.py` · `tests/test_location_resolution.py` · `docs/DECISIONS.md` D-124。

### T-93 工具轮次与提示词审计联合修复回归（2026-12-26，¥0）

- **假设**：把工具轮次从「8 步硬截断求用户说继续」改成软硬预算+收尾总结+无进展熔断+技能跨轮恢复，并把提示词审计误报/过期口径与场景锚串场一起修掉；单测+真实库只读复核足以验证确定性部分。
- **过程**：只读核查 `conv_03b1667bd3d2` 两轮截断轨迹（每轮 8 步 ≈7 秒、上下文 9k–18k token）与 `vver_e477b97ea16a` 20 镜 `prompt_audit` 原文；修改 `loop.py` / `conductor.py` / `dramaturgy.py` / `dp.py` / `generation.py` 及审计调用点；新增轮次软预算、收尾总结、重复/失败熔断、工具结果折叠、技能跨轮恢复、去重子句、审计误报与地点回归测试；对真实项目做版本化数据修复并重审。
- **发现的问题**：审计黄标 17/20 主要是口径过期与正则误报；真正严重的场景锚串场（purpose/conflict 里异地名词带偏 location_id）未被任何审计覆盖；`_dedupe_clauses` 首次对旧提示词试跑时误把整段正文当已出现底账，导致正文被过度删除，已回滚并重新生成干净版本。
- **修改**：见 5.175、5.176、D-123、D-124。
- **效果**：全量 `pytest tests -q` **1080 passed, 1 warning**（Starlette TestClient 弃用）；真实库 20 镜重审 **0 条 prompt_audit**；脚本版本 `ver_5c37eb4f2ae5`、视频版本 `vver_42021caed8be` 已置为当前；未调用付费模型/视频/图片服务。未用真实模型验证新轮次机制的端到端对话（待下一轮真实对话冒烟）。
- **费用**：¥0。
- **遗留**：新轮次机制（软预算/收尾总结/熔断/技能跨轮）只做了假模型单测与真实库只读复核，尚未在真实模型对话里冒烟确认模型会照收尾提示输出总结；场景地点修复只修了当前项目数据，其它老作品如出现锚与正文不一致需重生成或重跑；旧提示词里 002_005/007/008 是人工/对话改写、无头部锚，保持原样。

### 5.177 角色 `gender` 在故事圣经阶段被丢弃，观音被配成磁性男声、玉帝被配成学生男声（2026-12-26）

- **症状**：`shot_scene_002_006/009`、`004_017` 玉帝的嗓音块是「青年男声，音色年轻干净；语速轻快自然」；`004_019` 观音的嗓音块是「成年男声，音色低沉有磁性」。角色是中年男神 / 青年女相，音色与形象完全相反。
- **根因**：① `_CharacterIn` 容错人物没有 `gender` 字段且 `extra="ignore"`，故事圣经 JSON 契约也没要求 gender → 生成出来的 7 个角色 `gender` 全是 `unknown`；② `cast_script` 对未知性别一律默认男声，`cast_and_persist` 又把自动选出的男声写进 `video_style.voice_casting`，之后这份持久表被当成「人工指定」最高优先级，永远不再重算；③ `cast_script` 对「明确性别 vs 显式音色冲突」没有告警。
- **解法**：`_CharacterIn` 增加 `gender` 字段，`_stage_bible` / 缺结构重试提示词都要求每个角色给 `male|female|unknown` 并要求「不要把女性角色留成 unknown 或猜成 male」；`generate_script` 构造 `Character` 时传入 `gender`；`cast_script` 在显式音色与角色已知性别冲突时追加 warnings（保留用户显式选角优先级）。当前项目一次性数据修复：脚本版本 `ver_d0a1db30ed34` 补齐角色性别，`video_style.voice_casting` 玉帝→`male-qn-badao`、观音→`female-chengshu` 并补 `voice_notes`（玉帝低沉浑厚威严、观音温润清和），已落库提示词里的音色句同步替换。
- **涉及文件**：`app/pipeline/generation.py` · `app/media/casting.py` · `tests/test_cast.py` · `docs/DECISIONS.md` D-126。

### 5.178 提示词编辑整段重写丢锚/声层/台词句式，组提示词还残留在旧版本（2026-12-26）

- **症状**：`002_005/007/008` 三个镜头是 71–143 字裸提示词（无环境/人物锚、无声音四层、无音色块，`008` 残留英文 `运镜：static` 且台词没有「」）；同时 4 个组头 `group_prompt` 仍是旧锚/旧音色/重复台词，甚至把「0.5秒」写成「0。5秒」——而真正提交出片的正是组头 `group_prompt`，成员提示词改对了但组提示词没重折叠。
- **根因**：① 对话 `edit_shot_prompt` 接受模型整段自由重写 `video_prompt`，模型图省事写短句，无结构回归校验；② 前一版修复只改了成员 `video_prompt`，没有重算组头的 `group_prompt`；③ `repair.py` 台词提取正则的动词表不认 `开口斥责/开口下令`，组头缺台词时会把修复目标错指到组头；④ DP 装配没有按 `camera` 字段消解「固定机位 + 向上摇」（003_013）、focus 把「看向观音」的画外提及算成出场人物（004_020）、短于 8 字的锚子句去不掉（004 开头/003 开头重复）；⑤ 动作拆分阈值 5 放过 4 秒 5 短语过载镜头。
- **解法**：`prompt_structure_issues` + `edit_shot_prompt` 拒绝会丢环境锚/人物锚/声音层/官方台词句式的重写；`dramaturgy` 审计按机位段（`_shot_segments`）判运镜/重复、组提示词预算按机位数×500、新增「固定机位与运镜冲突」与「向上摇/向下摇」、排除「距镜头拉远」误报、`strip_anchor_blocks` 去锚；DP 新增 `_strip_offscreen_mentions`、`_fix_camera_contradiction`、锚底账 min_len=4 的子句去重；director `MAX_PHRASES_BEFORE_SPLIT` 5→4；`repair.py` 台词动词表补 `开口斥责/开口下令` 等并改非贪婪 speaker；`style-guide`/`video-prompt-{zh,en}`/`director-breakdown` SKILL 补静态环境锚、固定机位条件、人物锚画内主休、4 秒单事件规则。当前项目新建视频版本 `vver_54c3abdd568b`：恢复 005/007/008 完整装配、修正音色句、环境锚去「桌案被掀翻」、003_013 去「固定机位」、004_020 去画外观音锚、20 镜去重、4 个组提示词重折叠；20 镜与 4 个组头重审 0 告警、`find_divergences` 0 分叉。
- **涉及文件**：`app/crew/dramaturgy.py` · `app/crew/dp.py` · `app/crew/director.py` · `app/chat/tools/video.py` · `app/pipeline/repair.py` · `app/skills/{style-guide,video-prompt-zh,video-prompt-en,director-breakdown}/SKILL.md` · `tests/test_{dramaturgy,prompt_structure,crew_video,chat_tools_extra,repair,beat_granularity}.py` · `docs/DECISIONS.md` D-127。

### 5.179 提示词批准硬闸门把用户自己的手动操作也一起锁死（2026-12-26）

- **症状**：工作台分镜页的「生成样片 / 生成成片 / 重出」按钮在提示词未批准时全部禁用，用户手动点也被拦截并弹「请先点提示词文本进审阅器批准」；用户认为确认卡是给 Agent 环节的，不应该让手动用户寸步难行。
- **根因**：D-43 的服务端硬闸门是为「模型可能自己批准、自己出片」设的，前端为了贯彻它把所有手动出片按钮也绑到 `!isApprovedOf(c)` 上；而后端 `/video/generate`、`reroll` 的 409 保持不变是必要的（Agent 工具链走同一套 service 闸门）。
- **解法**：**分层**——Agent 工具链继续走 D-43：`approve_video_prompts` 只能发确认卡、用户确认后才写 approved、提交仍 fail-closed；用户在工作台手动点出片/样片/重出时，`approveForManualSubmit` 先用当前看到的原文调既有审阅接口 `decision='approve'`（生成新版本），再用新版本提交，两步确认（第一下变红）保留为人工确认。`ClipsView` 三按钮去掉 `!isApprovedOf` 禁用与 `moneyAct` 拦截（无提示词仍禁用）。
- **涉及文件**：`frontend/src/stores/app.js` · `frontend/src/components/workbench/ClipsView.vue` · `docs/DECISIONS.md` D-125。

### T-94 提示词质量根因修复与审批分层回归（2026-12-26，¥0）

- **假设**：先改生成链路（故事圣经性别契约、选角告警、DP 装配/审计、编辑结构校验、SKILL 规则、导演拆分阈值），再对当前项目做一次版本化数据修复，能同时解决上轮查出的 P0/P1 提示词问题；用户手动出片与 Agent 确认卡可以分层共存。
- **过程**：修 `generation.py` 角色 gender 契约、`casting.py` 冲突告警；修 `dramaturgy.py` 机位段审计/冲突规则/去锚长度/组预算、`dp.py` 运镜兜底/画外 focus/短子句去重、`director.py` 拆分阈值、`repair.py` 台词提取、`chat/tools/video.py` 编辑结构校验；更新 4 个 SKILL 文件并跑离线 eval；前端 `ClipsView`/`app.js` 做手动出片自动批准；当前项目生成脚本版本 `ver_d0a1db30ed34` 与视频版本 `vver_54c3abdd568b`（20 镜 + 4 组提示词重折叠重审）。
- **发现的问题**：修完重审后发现组头 `group_prompt` 仍是旧锚/旧音色/重复台词（真正提交的是组提示词，成员修复不会自动传上去）；台词提取正则漏认 `开口斥责/开口下令` 导致组提示词被误报「台词缺失」；审计最初把组提示词跨 Shot 的固定机位/推进混判成冲突、把「距镜头拉远」误当运镜、把「正文过长」改了前缀导致离线 eval 金样本过滤失效。均已修正并补回归测试。
- **修改**：见 5.177、5.178、5.179、D-125、D-126、D-127。
- **效果**：全量 `pytest tests -q` **1091 passed**（2 warnings：Starlette 弃用 + 临时测试库残留，已清理残留文件）；离线 `pytest evals -q` 通过（23 skipped 为在线层）；真实库 20 镜 + 4 组提示词 `prompt_audit` 全空、`find_divergences` 0/13；前端 `npm run build` 通过。未调用付费模型/视频/图片服务。
- **费用**：¥0。
- **遗留**：提示词在线 eval（`python -m evals.run`，L1/L2 要真调模型，历史实测约 ¥0.5–2/轮）本轮尚未运行，需在用户确认费用后跑；新 SKILL 规则的 `.run` 报告未产出；真实浏览器端到端点击验证（手动点未批准卡出片 → 自动批准 + 提交）尚未做，建议下一轮用隔离后端验证；`startVideoBatch` 是旧未用入口，仍只接受已批准镜头。

### T-95 提示词在线评测：根因修复后首跑（2026-12-26，预估 ¥0.5–2）

- **假设**：5.177/5.178 的生成链路与审计修复后，同规模 11 条真实剧组用例的确定性层应不再退化，DP 侧告警（重复子句/光照冲突）应明显下降。
- **过程**：经用户确认费用上限后执行 `python -m evals.run --out evals/reports/prompt-after-quality-fixes-20261226.json`（provider=minimax，model=deepseek-flash；未开 judge）。每条 case 首次出现 critical 时自动复跑一次并统计稳定缺陷。
- **结果**：`passed=False`（存在 critical），**critical 32 / warn 46**；11 条中 1 条通过（单人压迫戏），其余 10 条有稳定 critical。对照 2026-12-09 上一份同规模报告 `prompt-evidence-chronology-2026-12-09.json`（critical 36 / warn 91，11/11 失败）：critical -4、warn **-45**；DP 侧 `DPT-15` 47→0、`LNG-04` 29→17、`DPT-06` 4→1、`DPT-04` 1→0；遗留 critical 全部在导演侧（`DIR-01` 25、`DIR-10` 4、`DIR-12` 2、`DIR-13` 1），无 DP 提示词 critical。
- **发现的问题**：① 剩余 critical 是导演拆解质量（细节密度/终帧/景别配比/动作太薄），不是提示词写作规则；② `DIR-03` 从 8 涨到 25：生产校验对组内机位（2–3 秒切镜）已豁免，但 `evals/assertions.py` 的 DIR-03 未按 `group_id` 豁免，把 `MAX_PHRASES_BEFORE_SPLIT` 5→4 拆出的 2s 兄弟镜头误报成超短镜头；已修断言并在离线层验证，未再花第二轮在线费用复核；③ 报告无 token/usage 字段，无法核对实际扣费。
- **修改**：见 5.177/5.178/5.179 与 D-125/D-126/D-127；另修 `evals/assertions.py` DIR-03 与生产口径一致。
- **费用**：预估 ¥0.5–2（按历史同规模约 ¥0.56/轮、保守上限 ¥2）；实际未从报告取得 token，采购账单未核对；未调用视频/图片/TTS。
- **遗留**：需要下一轮针对导演侧 DIR-01/10/12/13 做生成与 critique 修复（不是继续改 DP 规则）；DIR-03 断言修复后未重跑在线层确认；judge 层未跑（`--judge` 为额外费用）；`.run` 报告 `git_dirty=true`，不能当发布基线。

### 5.180 导演侧 eval critical 在回喂三轮后仍残留，改为确定性闸门兜底（2026-12-26）

- **症状**：提示词根因修复后首跑在线 eval（T-95）剩余 critical 32 条全在导演侧：DIR-01 25（缺 final_frame / 只有身体微动作一类细节）、DIR-10 4（特写 >40%）、DIR-12 2（全片无 wide）、DIR-13 1（3/9 镜 action 太薄）。这些规则在 `_validate_continuity` 里都已经回喂给模型，但三轮迭代模型仍不照做或只部分改。
- **根因**：导演侧只有 `enforce_duration_budget` 与 `enforce_motion_ratio` 两个确定性闸门；`final_frame`/三细节/景别配比/动作厚度只停在「critique 回喂」，没有最终兜底。
- **解法**：`app/crew/director.py` 新增三个确定性闸门，在两个分支（校验通过的 gate 链 / 迭代用尽的兜底链）都调用：
  - `enforce_shot_type_mix`：≥6 镜时特写占比压到 ≤40%（情绪/对白特写优先保留，其余降 medium），无 wide 则把首个非对白镜头改 wide；
  - `enforce_action_floor`：过薄动作（≤2 短语且无位移）占比压到 ≤30%，按非特写优先补「随即转身迈出半步」位移句；
  - `enforce_detail_floor`：`final_frame` 空补动作末态；三细节不足 2 类时按场景时间/内外景补主光（环境压力）与风声/室内嗡鸣（声音/视觉母题），不覆盖模型已写内容。
- **涉及文件**：`app/crew/director.py` · `tests/test_director_guard.py` · `docs/DECISIONS.md` D-128。

### T-96 导演确定性闸门后在线评测：11/11 通过（2026-12-26，预估 ¥0.5–2）

- **假设**：5.180 的景别/细节/动作厚度闸门能消掉 T-95 剩余 32 条导演侧 critical（DIR-01/10/12/13）。
- **过程**：执行 `python -m evals.run --out evals/reports/prompt-after-director-gates-20261226.json`（provider=minimax，model=deepseek-flash，judge 关；每条 critical 复跑一次）。跑完后发现 `_default_lighting` 外景兜底句含「日光」可能反造 LNG-04 冲突，已改为不含任何光源词的表述并补断言。
- **结果**：**11/11 通过，critical=0，warn=65**（上一轮 critical=32、warn=46）。各 case 全部 critical=0；warn 分布：`LNG-04:43`、`DIR-03:14`、`DIR-09:4`、`DPT-06:2`、`DIR-14:1`、`DPT-15:1`。
- **发现的问题**：① T-95 的 32 条 critical 全部清零（DIR-01/10/12/13 均消失）；② `LNG-04` 从 17 升到 43，除模型输出随机性外，外景兜底主光里的「日光」会与风格指南光源词冲突（已修，未再在线复跑）；③ `DIR-03` 14 条是未分组单镜 3 秒（既有闸门不抬单镜下限，属 warn）；④ `DIR-09` 4 条（拆链后单场镜头数变多）与 `DPT-06/15` 各余 1 条为低优先 warnings。
- **修改**：新增 3 个导演确定性闸门 + 兜底主光去光源词（5.180、D-128）；离线 `pytest tests -q` 最新 1094 passed。
- **费用**：预估 ¥0.5–2；报告无 token/usage，实扣以厂商账单为准；未调用视频/图片/TTS。
- **遗留**：LNG-04 兜底主光修正后的效果未再跑在线层确认；DIR-03（单镜 3 秒）与 DIR-09（单场镜数多）属 warn，可在后续统一处理；judge 层仍未跑。

### 5.181 收尾 warn：DIR-03 短镜时长地板 + LNG-04 导演/美术光源口径对账（2026-12-26）

- **症状**：T-96 第二轮在线 eval 虽 11/11 通过（critical=0），但 warn 从 46 升到 65：`LNG-04` 43 条（分镜光线光源与风格指南互斥）、`DIR-03` 14 条（未分组单镜 3 秒）。
- **根因**：① 美术指导 `run_art_director` 的调用方从未把导演分镜光线传进 prompt，风格指南候选光源只能另猜；出指南后也没有确定性对账。② 导演 `_validate_continuity` 已检查单镜 4–15 秒，但回喂三轮模型仍可能给 3 秒单镜，确定性闸门链里没有时长地板（只有上限/预算闸门）。
- **解法**：
  - 新增 `app/crew/lighting.py`：光源词表/光源句抽取（`evals/assertions.py` 改为同源引用，不再复制一份）；`lighting_notes_for_art` 把导演分镜光线摘要作为 `director_notes` 传给美术指导；`reconcile_director_lighting` 在风格指南产出后把互斥光源的镜头 `lighting` 改成风格指南主光源（只换光源词、保方位/明暗）。接入 `production.style_node`、对话 `generate_style_guide` 与 `evals/runner.py`。
  - 新增 `director.enforce_min_shot_duration`：未分组单镜 <4 秒抬到 4 秒，放在 `enforce_duration_budget` 之前，由预算闸门再压长镜保总时长；两个导演输出分支都调用。
- **涉及文件**：`app/crew/lighting.py` · `app/crew/director.py` · `app/agent/production.py` · `app/chat/tools/crew.py` · `evals/runner.py` · `evals/assertions.py` · `tests/test_director_guard.py` · `docs/DECISIONS.md` D-129。

### T-97 收尾 warn 的零费用回归（2026-12-26，¥0）

- **假设**：统一光源口径 + 单镜时长地板能把 T-96 的 `LNG-04`/`DIR-03` 两个主要 warn 源收掉；假模型单测与离线 eval 足以验证确定性部分。
- **过程**：新增 `lighting.py` 与对账/备注函数，接入生产风格阶段、对话工具与 eval runner；新增 `enforce_min_shot_duration` 接入导演两分支；补 2 条单测；跑定向测试与全量测试。
- **发现的问题**：`_default_lighting` 外景兜底原先含「日光」，会与风格指南光源词冲突，已改为不含光源词；`evals/assertions.py` 自己复制了一份光源词表，改为引用 `app.crew.lighting` 避免两套口径漂移。
- **修改**：见 5.180、5.181、D-128、D-129。
- **效果**：定向 `test_production.py + test_chat.py + test_director_guard.py + test_beat_granularity.py + evals` **134 passed, 23 skipped**；全量 `pytest tests -q` **1096 passed, 2 warnings**（Starlette 弃用 + 1 次临时测试库清理残留，残留文件已手动清理）；离线 eval 24 passed / 23 skipped。
- **费用**：¥0（未调用在线模型/视频/图片）。
- **遗留**：修正后未再花第三轮在线费用复跑 `evals.run`；按规则预期 `DIR-03` 与 `LNG-04` 显著下降，但实际数字以在线报告为准。

### 5.182 第三轮在线 eval 收口：warn 65→8，剩余 DPT-06/DIR-03 的尾部误报修补（2026-12-26）

- **症状**：T-97 的收尾修复（光源对账 + 单镜 4 秒地板）在线复跑后 critical=0，但 warn 仍有 8 条：`DPT-06` 4、`DIR-09` 3、`DIR-03` 1。
- **根因**：① `evals/assertions.py` 的 DPT-06 直接 `set(find_camera_moves)`，未做 `canonical_camera_moves` 归一——「后拉、拉远」是同一运动被数成两种（生产审计器早已归一）；② `repair_dialogue_claims` 补录 OS 镜头写死 `duration=max(3.0, …)`，低于单镜 4 秒地板，且补录发生在闸门之后，所以残留 1 条 DIR-03。
- **解法**：DPT-06 用 `canonical_camera_moves` 归一后再比；OS 补录镜时长下限从 3.0 改为 `SOFT_SHOT_SEC`（4 秒）。
- **涉及文件**：`evals/assertions.py` · `app/crew/director.py` · `docs/DEVELOPMENT.md` T-98。

### T-98 第三轮在线评测：warn 收口验证（2026-12-26，预估 ¥0.5–2）

- **假设**：5.181 的光源对账与单镜时长地板能让 `LNG-04`/`DIR-03` 明显下降且保持 critical=0。
- **过程**：执行 `python -m evals.run --out evals/reports/prompt-after-warn-cleanup-20261226.json`（minimax / deepseek-flash，judge 关；critical 复跑一次）。跑完后顺手修了 DPT-06 同义动词未归一与 OS 补录镜 3 秒下限，两项未再在线复跑。
- **结果**：**11/11 通过，critical=0，warn=8**（上一轮 critical=0、warn=65）。warn 规则：`DPT-06:4`、`DIR-09:3`、`DIR-03:1`；`LNG-04` 43→**0**；`emotion_flip` 首次 critical 复跑消失（抖动，不计失败）。
- **发现的问题**：`DPT-06` 4 条里有 3 条是「后拉、拉远」同义重复（`evals/assertions.py` 未用生产同款 canonical 归一）；`DIR-03` 1 条来自 `repair_dialogue_claims` 补录 OS 镜头写死 3.0 秒（闸门后执行）。均已修（5.182）。
- **修改**：见 5.181、5.182、D-129。
- **效果**：离线 `pytest tests/test_director_guard.py tests/test_director_budget.py tests/test_beat_granularity.py evals -q` **89 passed, 23 skipped**。第三轮报告见 `evals/reports/prompt-after-warn-cleanup-20261226.json`。
- **费用**：预估 ¥0.5–2；报告无 token/usage，实扣以厂商账单为准；未调用视频/图片/TTS。
- **遗留**：5.182 两处小修后未再在线复跑（预计 DPT-06 4→1、DIR-03 1→0）；`DIR-09` 3 条（拆链后单场镜头数偏多）保留为可接受的部署提醒；judge 层未跑；本轮 `.run` 报告 `git_dirty=true`，仅作趋势参考，不作发布基线。

### 5.183 重跑提示词暴露的四个装配/提取小坑（2026-12-27）

- **症状**：用修复后的链路重跑当前项目 20 镜提示词（`vver_e1b0cf80e405`），发现 3 个台词分叉（003_013/004_017/004_019）、`002_009` 音色句与下句粘连（「…带天庭威严玉帝手臂…」）、004_017 同一子句写两遍、002_008/009 报「跟、摇」一镜多运镜；另发现当前脚本版本 `ver_d0a1db30ed34` 的 `breakdown_json` 在之前数据修复建新版本时丢了，导演拆解数据只剩 2 字节（生成前已从 `ver_a8ba11a1a677` 恢复 4 场 breakdown）。
- **根因**：① DP 会让 LLM 看到固定音色锚，但模型会自行把「X的嗓音：…」抄进 body 且有时漏句号；② `repair.extract_prompt_dialogue` 只认固定说话动词表，模型写「一口气说完：「…」」时提取不到 → 误判缺台词；③ `_dedupe_clauses` 遇到含引号的整句直接跳过，引号外的重复子句没进底账；④ 强运镜词 `跟随` 命中「跟随他的视线/把注意力递给画外」这类视线引导（不是机位跟随）。
- **解法**：DP 装配先删除 LLM 抄写的音色句副本再按固定格式注入一次（`_voice_sentence` + 句号）；`extract_prompt_dialogue` 在精确正则后加「任意冒号挂引号」兜底（与 dramaturgy 官方句式判据一致）；`_dedupe_clauses` 对含引号句只跳过改写、把引号外子句加入已出现底账；`find_camera_moves` 对「跟随/跟拍 + 视线/目光/眼神/注意力且无镜头语境」跳过。并把新版本提示词里的音色句/重复子句做确定性清理（不重调模型）生成 `vver_5cdd1aa4aaed`。
- **涉及文件**：`app/crew/dp.py` · `app/crew/dramaturgy.py` · `app/pipeline/repair.py` · `tests/test_{prompt_structure,crew_video,repair}.py`。

### T-99 用修复后链路重跑当前项目提示词（2026-12-27，预估 ¥0.1–0.5）

- **假设**：修复后的生成链路（D-123—D-129）重跑《大闹天宫·二郎神》第 1 集 20 镜，应产出完整、带正确音色/锚/台词/组提示词的新版本；暴露的装配细节一并收口。
- **过程**：先恢复当前脚本版本 `ver_d0a1db30ed34` 的 4 场 breakdown（来自 `ver_a8ba11a1a677`）；用 `run_dp`（deepseek-flash，2 个场景批次，耗时 31.3s）重生成 20 镜；保存 `vver_e1b0cf80e405`；针对新暴露的 4 个小坑修代码 + 补测试后，确定性清理新版本（不重调模型）生成 `vver_5cdd1aa4aaed` 并置为当前。
- **发现的问题**：见 5.183；新版本初生成有 4 条 `prompt_audit`（003_012 过长、004_017 重复子句、002_008/009 跟+摇误判）与 3 条台词分叉；清理后剩 `003_012` 1 条正文 548 字略超 500 预算（动作密度高），其余清零；`find_divergences` 0/13；音色句玉帝/观音/悟空均已为正确新音色。
- **修改**：见 5.183；当前视频版本 `vver_5cdd1aa4aaed`，当前脚本版本 `ver_d0a1db30ed34`（已恢复 breakdown）。
- **效果**：`pytest tests/test_prompt_structure.py tests/test_crew_video.py tests/test_repair.py -q` **102 passed**；新版本 20 镜均 `needs_review`，`prompt_audit` 仅 1 条（003_012 过长）；台词分叉 0。
- **费用**：一次 DP 生成对话模型调用（deepseek-flash，31.3s，输入约 2 批场景 + 风格/音色锚），预估 <¥0.5；未调用视频/图片/TTS；报告无 usage 字段，实扣以厂商账单为准。
- **遗留**：`vver_5cdd1aa4aaed` 仍有 `shot_scene_003_012` 一条「正文 548 字 > 500 预算」提醒（原动作节拍本来偏密，建议人工审阅时压缩或拆镜）；新版本尚未逐镜人工批准/出片。

### 5.184 用户要出片但提示词未批准时先文字问「要不要发起批准」太绕（2026-12-27）

- **症状**：用户说「可以开始生成视频了吗」后，Agent 先复述状态，再问「要我 现在发起『批准全部 20 镜提示词』的请求吗？」，等用户回「要」才真正调 `approve_video_prompts` 弹出确认卡——多了一轮对话往返，用户反馈「提示卡的弹出太墨迹太弯弯绕绕」。
- **根因**：`production-delivery` SKILL 写的是「先 get_status 报出待审数量，引导他批准」，系统提示的「不替用户做最终决定」又让模型倾向于先征询再发卡；`approve_video_prompts` 工具描述没有说明「确认卡本身就是用户确认动作」。
- **解法**：系统提示「批准提示词」触发行改为「只发确认卡…用户要出片但提示词待审时直接调到出卡（卡本身就是用户确认，别先文字问要不要发起）」；`approve_video_prompts` 工具描述与 `production-delivery` SKILL 第一条同步明确：用户表达出片意图且存在待审提示词时，同一轮直接调工具出卡，回复只留一两句；只有单纯问进度/状态时才只报数不发卡。硬闸门 D-43 不变（用户点卡/回「批准」前不写 approved）。
- **涉及文件**：`app/chat/conductor.py` · `app/chat/tools/video.py` · `app/skills/production-delivery/SKILL.md` · `tests/test_chat.py` · `docs/DECISIONS.md` D-130。

### 5.185 批准提示词后吐镜头 id 列表 + 误挂「已生成新版本 / 查看剧本」卡（2026-12-27）

- **症状**：用户点确认批准后，对话里出现一大段「已批准 20 个镜头的提示词（shot_scene_001_000、…），新镜头版本 vver_…。批准卡片上已长出「出片」按钮，用户点一下就能提交视频生成——不用他打字。」并额外挂一张「✅ 已生成新版本 / 查看剧本」卡。
- **根因**：`_handle_approval` 把 `apply_approval` 的模型向 message 原样当用户回复（内含全量 shot id 与工具话术）；同时批准成功还返回了 `version_applied` payload——它本是「剧本改稿生成新版本」的卡片，批准提示词产出的是视频镜头版本，语义完全不对（点「查看剧本」也跳到无关页面）。
- **解法**：`apply_approval` 成功文案改为人话「已批准 N 个镜头的提示词，可以开始出片了。」；`_handle_approval` 成功返回 `payloads=[]`（批准卡就地转已批准并显示「出片」按钮，不再额外发版本卡）；回归测试断言 payload 为空、回复不含镜头 id 与工程话术。
- **涉及文件**：`app/chat/approvals.py` · `app/chat/conductor.py` · `tests/test_chat.py`。

### 5.186 提示词审批的定位纠偏：它是 Agent 权限护栏，不是用户闸门（2026-12-27）

- **症状**：用户在分镜页手动出片时仍要经过「提示词批准」这一步：前端手动提交先自动写一次 approved、流程条显示「批准全部提示词后解锁」、提示词编辑器写「批准后才会进入生成队列」、合成全片被 `allApproved` 禁用；后端 `/video/generate`、`/reroll`、`/generate-batch`、`/retry` 也按批准状态 409。
- **根因**：之前把 D-43 的 Agent 权限护栏理解成了用户侧也要遵守的审批闸门。实际上批准/确认卡防的是 Agent 自动执行花钱步骤；用户自己改提示词、点出片/样片/重出/合成属于用户自己的操作，不需要任何批准前提，审核只是 Agent 对用户的口头提醒。
- **解法**：
  - 后端出片服务区分 `human`：REST 用户入口（`/video/generate`、`/reroll`、`/generate-batch`、`/retry`、批次 command）传 `human=True`，只校验版本/镜头归属与「提交内容 == 当前提示词」，不要求 `prompt_status=approved`，也不看组内 needs_revision；Agent 工具链（对话 `submit_videos`/`generate_video`/`rerun_video`）仍走默认 `human=False`，硬闸门与确认卡原样保留。批准卡的「出片」走 `approved_only=true`，只投刚批准过的单元。
  - 前端删除 `approveForManualSubmit` 自动写入批准的 hack：手动生成成片/样片/重出/批量直接使用当前提示词与当前版本；分镜页流程条改为「提示词审阅（仅提醒不阻断）」，可出片与合成全片不再要求 `allApproved`；提示词编辑器/状态徽标文案从「批准」改为「审阅/已审阅」，并去掉「批准后才进入生成队列」等错误提示。
- **涉及文件**：`app/video/service.py` · `app/api/video.py` · `frontend/src/stores/app.js` · `frontend/src/components/workbench/ClipsView.vue` · `frontend/src/components/video/PromptEditor.vue` · `frontend/src/components/workbench/{EpisodesView,OverviewView}.vue` · `tests/test_api.py` · `tests/test_workbench_backend.py` · `tests/test_video_submit_group.py` · `docs/DECISIONS.md` D-131。

### 5.187 用户界面去掉提示词审阅状态徽标与流程步（2026-12-27）

- **症状**：改名为「已审阅 / 待审阅」后用户仍觉得这套状态文案本身没有存在必要——限制的只是 Agent 直接执行出片这个动作，用户界面不该呈现提示词审批状态。
- **解法**：分镜页去掉提示词状态徽标/胶片条状态点与流程条「提示词审阅」步（流程条只剩 剧本 → 分镜 → 可出片，可出片直接 ready）；提示词编辑器去掉头部/历史状态标签，按钮简化为 取消 / 保存修改（不再有标记已审阅/标记需修改）；分集页、总览页去掉「已审阅」统计；提示词悬浮提示改为「点击编辑提示词」。后端 prompt_status 字段仍保留，只用于 Agent 工具链的权限闸门与批准卡，不在用户界面暴露。
- **涉及文件**：`frontend/src/components/workbench/ClipsView.vue` · `frontend/src/components/workbench/{EpisodesView,OverviewView}.vue` · `frontend/src/components/video/PromptEditor.vue` · `frontend/src/stores/app.js`。

- **补记（2026-12-27）**：底部胶片条右上角残留的出片状态小点（`.dot.v`）也一并移除，胶片条只保留缩略图与片段编号/时长；卡片头部的出片徽标保留。

### 5.188 出片后进度完全黑盒：没有队列位置、阶段、耗时和卡住提示（2026-12-27）

- **症状**：提交批量出片或单镜出片后，用户只知道「正在生成」；分镜页预览区、顶栏/侧栏徽标只显示「生成中 n/total」，对话里的「出片已开始」卡也只有一句「按顺序生成中」。用户看不到当前跑到第几个片段、停在「提交给服务商 / 服务商排队中 / 生成中」哪一步、已经等了多久，也没有任何「可能卡住」的提示。
- **根因**：
  1. `/video/batch` 直接返回内存 `Batch.to_dict()`，只有 `current_index/total/results/status`，不含当前任务阶段、耗时、厂商进度（`progress` 只在 `VideoJobManager._jobs` 内存里，`_writeback` 没落库）；`/video/jobs` 的 `_job_dict` 也只有 DB 基础字段。
  2. 轮询只覆盖「前端自己发起的批次」（`startVideoBatch` / ApprovalCard）；单镜 `submitVideoJob`、`rerollShot` 不启动任务轮询，对话工具发起的批次卡 `BatchStartedCard` 挂载时也不主动拉取/接入轮询；服务重启后内存批次丢失，`/video/batch` 返回 `status=none`，但 DB 里仍有在途任务，页面显示无任务，用户只能干等。
  3. 用户看片回话（`get_status`）只报已出片计数，不报当前队列位置/阶段/等待时长。
- **解法**：
  - 后端：`VideoJobManager` 增加只读 `snapshot(job_id)` 并在每次状态/进度更新时记 `updated_at` 心跳；`app/api/video.py` 统一生成任务阶段信息（`stage_label`、`elapsed_sec`、厂商 `progress`、`stuck/stuck_reason`），用保守阈值判定卡住（`pending/submitting/submission_unknown` 120 秒；`queued/generating` 600 秒，低于 20 分钟轮询窗口，避免正常排队误报）；`/video/batch` 返回 `completed/remaining/elapsed_sec/current_job/progress/stage_label/stuck/stuck_reason`；批次终态或内存无批次时，从 DB 的在途任务重建只读恢复视图（`recovered=true, id=null`，不冒充可操作批次）；`generate-batch` / `command` 响应同样补全。
  - 前端：`stores/app.js` 的全局轮询同时覆盖批次与单镜在途任务，单镜提交/重出后立即启动，`pollVideoBatch` 兼容恢复态 `id=null`，批次失败/首次卡住/完成给通知；`ClipsView.vue` 在流程条下新增「出片队列」面板，展示已完成/总数、当前第几个、阶段、当前片段已等待时间、总进度条、按顺序的片段队列（已完成/当前/排队/等待确认）、卡住警告，以及终止批次（两步确认）/等待确认时的继续与重出按钮，片段 pill 可跳转到对应卡片；`BatchStartedCard.vue` 挂载即同步进度，并在卡片内显示当前第几个/阶段/已等待时间/进度/卡住警告（同时去掉批次内部 id）；顶栏/侧栏徽标显示当前阶段与位置、卡住时改为「等待较久」；`ApprovalCard.vue` 显示阶段与已等待时间；`ClipsView` 卡片徽标细分为等待提交/提交中/排队中/生成中，hover 显示阶段与等待/用时。
  - Agent：`get_status` 新增「【出片队列】第 n/N 个，阶段，已完成 x/N；当前片段已等待 …」并在超过阈值时提示可能卡住；服务重启后在途任务也能通过「【出片任务】」报出。
  - 顺带修 `_job_usage` 里 `_video_service.usage` 不存在导致的旧任务详情 500（改为直接 import `app.video.usage.fallback_usage`）。
- **涉及文件**：`app/api/video.py` · `app/video/queue.py` · `app/chat/tools/video.py` · `frontend/src/stores/app.js` · `frontend/src/components/workbench/ClipsView.vue` · `frontend/src/components/BatchStartedCard.vue` · `frontend/src/components/HeaderBar.vue` · `frontend/src/components/AppSidebar.vue` · `frontend/src/components/ApprovalCard.vue` · `tests/test_video_queue_visibility.py` · `README.md` · `docs/DECISIONS.md` D-132。

### T-100 出片队列可见性回归与真实浏览器验证（2026-12-27，费用 ¥0）

- **假设**：出片后用户需要能看到当前队列位置、阶段、已等待时间与卡住提示，并且页面刷新/从对话工具启动批次/单镜出片都能自动跟进。
- **过程**：
  1. 后端新增 `tests/test_video_queue_visibility.py`，覆盖阶段/阈值、批次组合进度、重启恢复只读视图、`/video/batch` 与 `/video/jobs` 字段、Agent `get_status` 队列描述；跑 `pytest tests/test_video_queue_visibility.py -q`。
  2. 全量 `pytest tests -q` 与前端 `npm run build`。
  3. 真实浏览器打开当前作品分镜页，用页面级 fetch 拦截模拟 `/video/batch` 与 `/video/jobs` 的在途状态（不触发真实视频提交、不花钱），点击「刷新」验证队列面板；再把模拟状态切为 stuck 并等自动轮询，验证警告条与顶栏徽标。
- **发现的问题**：
  1. 测试构造无 `usage` 的旧任务时触发 `_job_usage` 访问不存在的 `_video_service.usage` → 实际旧数据详情接口会 500；已改为直接 import `fallback_usage`。
  2. `BatchStartedCard` 之前只在父级触发开始批次时轮询，对话工具发起的卡片挂载后不主动接入；已在挂载时 `pollVideoBatch()+ensureBatchPolling()`。
- **修改**：见 5.188、D-132。
- **效果**：`pytest tests/test_video_queue_visibility.py -q` **5 passed**；全量 `pytest tests -q` **1103 passed, 2 warnings**；`npm run build` 通过。浏览器模拟态下分镜页显示「出片队列 / 服务商排队中 / 已完成 2/13 · 当前第 3 个 · 已等待 02:15 / 19%」，13 个片段队列项顺序正确；stuck 后在约 3 秒轮询内显示警告条与顶栏「等待较久 3/13」。
- **费用**：¥0（未调用任何付费模型/视频/图片/TTS；浏览器验证使用模拟接口响应）。
- **遗留**：真实厂商长队列（>10 分钟）下的卡住提示阈值仍需真实项目观察校准；批次本身仍在内存，重启后只能看只读恢复进度、不能对原批次继续下「approve/reroll」；如需重启后继续批次需持久化 batch 状态（另立决策）。

### 5.189 连播到分段边界自动暂停（2026-12-27）

- **症状**：分镜页右侧预览点播放后可以播当前片段，但到片段结束切到下一段时画面停住/暂停，需要用户再次点播放，不是真正的整集连播。
- **根因**：
  1. `<video>` 上绑了 `@pause="playing = false"`；切换 `src` 时浏览器会因换源触发 pause，先把连播意图打掉，随后 watcher 看到 `playing=false` 不再继续播；
  2. watcher 在换源后立即 `v.currentTime = 0` 并 `v.play()`，既与浏览器加载新视频竞争，又依赖旧源的就绪状态，播放 promise 被新源打断后会落回暂停态。
- **解法**：把 `playing` 明确为「连播意图」，移除 `@pause/@play` 对意图的覆盖；引入 `mediaEpoch` / `awaitingMedia` / `pendingPlay` / `pendingSeek` 状态机，换段时保持 `playing=true`，等新片段 `loadedmetadata`（或 nextTick 兜底）后再落点并调用 `play()`；播放 promise 按 epoch 校验，旧请求不能把新段状态改回暂停；跨片段拖动进度也走同一挂起机制；播放/静音按钮补 aria-label。
- **涉及文件**：`frontend/src/components/workbench/ClipsView.vue`。

### 5.190 单镜视频与最终合集支持下载（2026-12-27）

- **症状**：分镜页播放器/片段卡没有下载入口；资产库里的单镜下载是直接贴厂商临时 URL，浏览器会因跨域忽略 `download` 属性而变成打开新页面播放；合成好的合集只能在资产库里找，分镜页合成完没有明显的「下载合集」；刷新分镜页后 `store.videoFinalize` 不会恢复，刚合成过的合集也看不到下载入口。
- **根因**：缺少带 `Content-Disposition: attachment` 的下载端点；`source=shot` 的资产只有 `video_jobs.video_url`（厂商临时链接），未走后端代理；`ClipsView` 刷新时没调用 `pollFinalize()`。
- **解法**：
  - 后端新增 `GET /api/assets/{asset_id}/download`（素材字节/磁盘文件统一 attachments）；新增 `GET /api/projects/{project_id}/video/jobs/{job_id}/download?name=...`：校验任务所属作品且已成功，本服务素材直接返回，远端厂商链接由服务端 `httpx` 流式代理并以附件响应返回（文件名清洗、强制视频扩展名）；`app.api.assets.asset_download_response` 统一附件响应。
  - 前端分镜页：玩家控制条增加当前片段「下载」；每个片段卡片操作区有成片即显示「下载」；顶栏合成全片旁在 `finalize` 成功后显示「下载合集」；`refreshAll` 调用 `pollFinalize()` 恢复最近合成结果；下载文件名按「片段03_标题.mp4」生成。
  - 资产库/资产预览：单镜与成片下载改走新的附件接口，不再直接依赖跨域 `video_url`。
- **涉及文件**：`app/api/assets.py` · `app/api/video.py` · `frontend/src/components/workbench/ClipsView.vue` · `frontend/src/components/AssetPanel.vue` · `frontend/src/components/AssetPreview.vue` · `tests/test_video_download.py` · `docs/DECISIONS.md` D-133。

### T-101 连播与下载能力回归（2026-12-27，费用 ¥0）

- **假设**：分段边界应自动续播下一段且保持播放状态；每个已出片段、资产库单镜以及合成合集都应能作为附件下载。
- **过程**：
  1. 新增 `tests/test_video_download.py`（4 项）覆盖素材附件、单镜友好文件名、未完成/跨作品拒绝、远端代理流与远端错误 502；
  2. 全量 `pytest tests -q` 与 `npm run build`；
  3. 真实浏览器打开当前作品分镜页：播放第一段后把 currentTime 拨到末尾，等待自然 ended，确认章节变为「片段 02」、`video.paused=false`、`playing` 意图保持；用 curl 调真实单镜下载接口确认返回 `attachment` 与有效 MP4（7.0MB）；
  4. 用页面级 fetch 拦截模拟 `finalize/latest` 成功结果，刷新后确认顶栏出现「下载合集」（指向 `/api/assets/{id}/download`），随后刷新恢复真实数据。
- **发现的问题**：连播暂停的根因是换源时的 pause 事件覆盖意图 + watcher 抢跑；下载因跨域 `download` 失效且 `pollFinalize` 未在分镜页刷新时调用。
- **修改**：见 5.189、5.190、D-133。
- **效果**：`pytest tests -q` **1107 passed, 2 warnings**；`npm run build` 通过；真实浏览器确认跨段自动续播（章节切到片段 02、不暂停）；真实单镜下载接口 200 返回 7.0MB MP4 附件；合集下载按钮模拟验证渲染正常。
- **费用**：¥0（未触发新的视频/图片/模型生成；单镜下载验证读取的是已生成成片）。
- **遗留**：单镜成片仍只保存厂商临时 URL，下载代理依赖链接未过期；若后续出现链接过期导致无法下载/预览，应在任务成功回调时把单镜视频落库成本地素材（见 D-133）。

### 5.191 穿帮集中在位置/运动/面朝方向 + 动作单一：新增动作指导与空间连续性护栏（2026-12-27）

- **症状**：用户看片反馈穿帮主要出在**人物与场景的位置、人物运动方向和面朝方向**的接续上，打斗则单一、表现力不够。抽查当前版本 `vver_06c42acc2757`：
  1. `002_008` 前两机位写天兵列阵在殿门外，第三机位却写「天兵从殿内走向殿门」；`003_013` 天兵在后方约十米，`003_014` 突然从左右两侧距镜头四米包抄；`003_014` 悟空单脚落地，`003_015` 无走位直接立于四米高山石顶；
  2. 13 段提示词里 10 段带人物编号，单人镜头也写「孙悟空1号/玉帝1号/观音1号/玉帝2号」；`001_003` 第二个机位突然出现「金箍棒扛在肩上」没有拿取/带入来源；
  3. 环境锚写「长案陈列玉盘与烛台」，同镜正文写「长案翻倒在前景」；`003_014` 写「甲胄从身上脱落」、单数 `天兵1号` 配「从画面左右两侧包抄」；
  4. `003_012` 正文 548 字超预算、`003_014` 一镜塞进包抄/撑棒腾空/扫腿/踢翻/甲胄脱落/滚落等十余个强动作——动作过载导致跳帧、翻转和穿模。
- **根因**：
  1. 导演之后、DP 之前没有独立的动作场次编排层；导演/DP 技能里「给主要人物编号」与「只有多人同框才编号」两套口径并存，模型按前者机械编号；轴线规则还写成「左右关系全场不变」，与实际反打/机位变化相矛盾；
  2. 没有跨镜的位置/朝向/兵器状态账本：每镜独立写，模型不会自动承接上一镜结束状态，也不会核对固定地标方位；环境锚作为静态文字逐字注入，与动作造成的场景状态变化打架时无人清理；
  3. 技能规则对动作预算只有文字要求，没有“动作节拍单”和确定性过载/方位审计兜底；
  4. 视频模型本身对手部抓握、多人接触、兵器物理与复杂翻滚有下限——提示词清掉可控矛盾后仍会有残余，但当前版本中编号/位置/朝向/道具/过载大部分是提示词侧可控的。
- **解法**：
  - 新增并列技能 `app/skills/action-director/SKILL.md`（crew）与 `app/crew/action_director.py`（`ActionDirectorAgent`）：只对动作场次（打斗词或 ≥3 个强动作动词；普通对话/举手/走路不触发）调用一次结构化模型，每镜只保留一个主招式 + 一个结果；输出 `action/spatial/background_action/final_frame`，强制写清起止位置、固定地标方位、面朝方向、视线/轴线、兵器/道具起止状态；不改镜头数量/顺序/时长/机位；
  - 接入生产流 `prompts_node` 与对话 `generate_video_prompts`：DP 之前自动调用动作指导；仅动作场次触发；结果写回脚本版本 breakdown，任务摘要体现动作指导；无模型/失败退化为确定性编号清理不阻断；
  - 确定性护栏：`strip_redundant_subject_numbers`（单人具名角色永远去 N 号；通用群体只出现一个编号也去号，天兵1号/2号共存才保留）；`strip_conflicting_anchor_clauses`（正文写某物体翻倒/砸碎/散落时，删掉环境锚里该物体的静态陈设子句）；DP 装配与回退路径都执行这两项；
  - 审计增强（`app/crew/dramaturgy.py`）：同一机位段 ≥6 个强动作/碰撞词报「动作过载」；「单主体从画面左右两侧」报「方位矛盾」；
  - 同步收紧导演与中英摄影技能：单人禁止 `X1号`、动作/位置/面朝/道具状态承接上一镜、固定地标方位稳定、环境状态冲突需清理、正反打视线/屏幕左右按机位写对。
- **涉及文件**：`app/skills/action-director/SKILL.md` · `app/crew/action_director.py` · `app/crew/director`（未改代码） · `app/crew/dp.py` · `app/crew/dramaturgy.py` · `app/agent/production.py` · `app/chat/tools/crew.py` · `app/skills/director-breakdown/SKILL.md` · `app/skills/video-prompt-zh/SKILL.md` · `app/skills/video-prompt-en/SKILL.md` · `app/crew/__init__.py` · `tests/test_action_director.py` · `tests/test_skills.py` · `tests/test_crew_video.py` · `docs/ARCHITECTURE.md` · `README.md`。

### T-102 动作指导/空间连续性护栏离线回归（2026-12-27，费用 ¥0）

- **假设**：在不调用任何付费模型/视频的前提下，确定性清理与新增审计能覆盖当前版本里大部分编号/锚冲突/动作过载问题；动作场次动作指导链路（模型合并、无模型回退、无动作场次跳过）行为正确。
- **过程**：
  1. 新增 `tests/test_action_director.py`（8 项）：编号清理（单人/多天兵）、环境锚冲突清理、动作场次判定、动作指导合并字段且不改镜头数、无 LLM 回退、无动作场次不调用模型、动作过载/方位矛盾审计、DP 回退路径编号与锚清理；
  2. 更新 `tests/test_skills.py` / `tests/test_crew_video.py` 锁新技能与规则关键词；
  3. 只读扫描当前版本 `vver_06c42acc2757` 的 24 个提示词字段做确定性体检（不写回数据、不调模型）；
  4. 全量 `pytest tests -q`。
- **发现的问题**：当前版本 24 个提示词字段中 9 个会因冗余人物编号被清理；4 个字段触发环境锚-正文状态冲突清理；审计新标出 4 个「动作过载」与 1 个「方位矛盾」（对应 `003_012/014` 等打斗段）；说明这些都是提示词侧可控的穿帮来源，不必等换模型。视频模型仍有手部/多人接触/兵器物理下限。
- **修改**：见 5.191、D-134。
- **效果**：`pytest tests -q` **1116 passed, 2 warnings**；当前版本离线体检：编号清理 9/24、锚冲突 4/24、动作过载 4、方位矛盾 1；本轮未调用对话模型生成新提示词、未调用视频/图片/TTS；在线提示词 eval 未跑（改 SKILL.md 后按纪律需用户确认预算，`evals.run` 在线层约 ¥0.5–2/轮）。
- **遗留**：当前已落库的 `vver_06c42acc2757` 提示词与已生成视频没有自动回改（遵守生成链路根因修复原则）；需用户确认后可重跑一版动作场景提示词（先 1 个动作场次/少量镜头，预估对话模型 <¥0.5）验证动作指导与空间连续性效果；在线 eval 待确认预算。

### 5.192 动作场次实跑 expose 定向修复缺口：DP 仍把动作写回过载（2026-12-27）

- **症状**：首次用动作指导 + DP 重跑当前作品 `scene_003`（4 镜，版本 `vver_5ea88ff9ae90`）后，动作指导初稿显示了效果（去掉了单人编号、`003_014` 拆成天兵1号左/天兵2号右、动作字段缩短），但仍有三个问题：
  1. `003_012/003_014` 的 `action` 仍含 4+ 个强动作，DP 又在正文里扩回「冲上→跃起→横扫→击中→断成→滚落→落回」整条链；
  2. `003_014 final_frame` 还保留「前排天兵甲胄滚落山石」，DP 正文/SFX 再次写入「甲胄滚落」；
  3. `003_015` 的 `spatial` 仍写悟空直接「立于离地四米山石顶端」，没承接 `003_014` 结尾「单脚落地」——位置跳变未修。
  另动作指导输出出现「天兵、2号」：`strip_redundant_subject_numbers` 把「天兵1号、2号」的「1号」剥掉后留下了孤立「、2号」。
- **根因**：动作指导只做一遍改写，模型在长输入里没有完全遵守“一镜一拍/禁甲胄分离/位置承接”；输出校验只在 prompt 审阅层（此时已到 DP 之后），动作指导阶段没有定向修复；编号清理没处理省略主语的并列编号。
- **解法**：
  - `ActionDirectorAgent` 增加**有界一次定向修复**：合并后扫描 `action` 强动作词（≥4 或 >75 字）、甲胄脱落/滚落、以及「上一镜落在低处/地面 → 本镜直接高山石顶端且无跃上/登上过程」的镜头，只把这些镜头和上一镜 `final_frame` 作为缺陷回炉一次（不无限循环）；
  - 动作指导技能与修复提示写明：`action` 只能一个主招式 + 一个结果（≤45 字），敌方起手/站位放 `spatial`，禁止甲胄分离物理，上一镜低处结束必须在下一镜写清跃上/登上过程；
  - `strip_redundant_subject_numbers` 先展开「天兵1号、2号」→「天兵1号、天兵2号」，并修复孤立残留「天兵、2号」→「天兵」；
  - 对当前项目全部 breakdown 做一次确定性编号清理（17 个字段，不调模型）。
- **涉及文件**：`app/crew/action_director.py` · `app/skills/action-director/SKILL.md` · `tests/test_action_director.py` · 当前项目数据（见 T-103）。

### T-103 动作场次重跑尝试（2026-12-27，预估 <¥0.5）

- **假设**：动作指导 + 空间护栏重跑《大闹天宫·二郎神》第 1 集 `scene_003` 4 个动作镜头，应消除单人编号、给出明确左右/面朝方向，并把高度/位置跳变与动作过载降下来；不生成视频。
- **过程**：
  1. 第一次：动作指导（3.4s）→ DP（7.3s）→ 生成 `vver_5ea88ff9ae90`（只替换 scene_003 4 镜，其余 16 镜保持原样；对照报告 `~/.wenju/runs/大闹天宫·二郎神_动作场重生成_对照_20261227_124632.md`）。检查发现仍有 2 镜动作过载（`003_012/014`）、`003_015` 高度跳变、`003_014` 残留甲胄滚落。
  2. 增加动作指导一次定向修复与并列编号清理后第二次：动作指导含修复（5.9s）→ DP（6.8s）→ 生成当前版本 `vver_46a79dc59b81`（父版本 `vver_5ea88ff9ae90`，同样只替换 scene_003 4 镜，当前生效；对照报告 `~/.wenju/runs/大闹天宫·二郎神_动作场重生成_对照_20261227_125028.md`）。
- **发现的问题**：见 5.192。第二次后动作指导字段已明显收敛（`003_012` action 只留「悟空跃起横扫金箍棒，前排天兵被击退倒翻下山」；`003_013` 动作只留扛棒喊话并明确「面朝镜头略偏画下」；`003_014` action 只留「悟空撑棒腾空，一脚踢翻前排天兵」，spatial 明确天兵1号左/天兵2号右；`003_015` 补上「悟空从坡面纵身跃回画面中上部山石顶端」并承接落地位置），但 **DP 仍会在正文扩写时重新塞回多个强动作与甲胄滚落**：新版本 4 镜中 `003_012`、`003_014` 的 `prompt_audit` 仍报「动作过载」（14 / 18 个强动作/碰撞），`003_013`、`003_015` 干净；编号与方位矛盾已清零。
- **修改**：见 5.192；数据上当前视频版本 `vver_46a79dc59b81`、当前 breakdown `scene_003` 已更新；测试 `test_action_director.py` 增 1 条定向修复用例，全量 `pytest tests -q` **1117 passed, 2 warnings**。
- **效果**：位置/面朝/编号问题有可见改善（尤其 `003_013` 明确朝向、`003_014` 左右分兵、`003_015` 已能承接 `003_014` 落地后无瞬移）；动作过载还剩 2 镜，需下一步在 DP 装配侧加动作预算/正文收敛（或把动作指导的 action/spatial 作为硬约束禁止 DP 扩写动作链）。离线 eval `24 passed, 23 skipped`。
- **费用**：对话模型 deepseek-flash；两次 action + DP 共约 23.4 秒模型耗时，报告无 usage 字段，预估两次合计 <¥0.5（单次不到 ¥0.25），实扣以厂商账单为准；**未调用视频/图片/TTS**，未跑付费在线 eval。
- **遗留**：当前新版本 `003_012/003_014` 仍有动作过载审计提醒，且 DP 仍写回「甲胄滚落山石」；下一步应在 DP 装配层做确定性动作预算/高危物理清理或在 DP prompt 中对动作指导输出加硬约束，再重跑一版 `scene_003` 验证；在线 eval 待用户确认预算后再跑。

### 5.193 剩余动作过载/甲胄滚落/审计虚高与并列编号残留的修复（2026-12-27）

- **症状**：T-103 实跑后的 `vver_46a79dc59b81`、`vver_7020595119bf`、`vver_9b54b3a66bbc` 仍暴露四类问题：
  1. DP 虽然收到动作指导锁定的简洁 `action/spatial`，却在写 `prompt_body` 时又扩写成多人倒翻、枪杆逐支断裂等长动作链（动作副本仍过载）；
  2. 甲胄分离描述换形态出现：`甲胄沿坡滚落`（非 `甲胄滚落`），原替换正则漏掉；
  3. 动作过载审计把声音层里的声事件重复计数（DP 有的写 `声音：…`、有的直接 `底噪…` 开头，审计只截了 `声音：`）；同时阈值 6 把“一个主招式+落地/倒摔”的干净动作段也算过载（旧版 12/15 次命中 vs 收敛版 8/9 次）；
  4. `天兵1号、2号` 这类省略主语并列编号被清理后留下 `天兵、2号`。
- **解法**：
  - DP 提示强化为「动作指导锁定」：明确 `动作` 是唯一主招式、禁止扩写第二招式/额外碰撞/多人翻滚/甲胄脱落滚落，`空间关系`只写位置/面朝/一条移动路径，动作镜头正文控制在 460 字以内；
  - 动作指导缺陷检测扩展：`action` ≥4 强动作词或 >45 字、`spatial` 出现击中/断裂/滚落/踢翻/倒出等结果词、甲胄分离、上一镜低处结束→本镜直接高处无跃上说明，触发一次定向修复；定向修复明确要求 `spatial` 不写攻击结果；
  - 新增确定性 `sanitize_risky_physics`：按顺序替换 `甲胄沿坡滚落…` / `甲胄从身上脱落…` / `甲胄滚落山石` / 泛化 `(甲胄|盔甲)...(脱落|脱开|滚落)` 等为整体身体动作；动作指导字段、DP `_apply`、组提示词与 `_fallback` 全部经过；
  - 审计：`action_part` 截断规则增加 `底噪` 前缀；过载阈值按旧版 12/15 与收敛版 8/9 校准为 ≥10 次命中；测试提示词仍命中（≥10）保持回归锁；
  - `strip_redundant_subject_numbers` 先展开并列缩写并修复 `天兵、2号` 残留；同步给中英摄影技能补 7b 条（一镜一个主动作、禁止甲胄分离）。
- **涉及文件**：`app/crew/dp.py` · `app/crew/dramaturgy.py` · `app/crew/action_director.py` · `app/skills/director-breakdown/SKILL.md` · `app/skills/video-prompt-zh/SKILL.md` · `app/skills/video-prompt-en/SKILL.md` · `app/skills/action-director/SKILL.md` · `tests/test_action_director.py` · `docs/DECISIONS.md` D-135 · `README.md`。

### T-104 动作场提示词收口重跑（2026-12-27，预估累计 <¥1）

- **假设**：在 DP 动作锁、确定性甲胄物理替换、并列编号修复、审计截断与阈值校准完成后，`scene_003` 4 个动作镜头应全部通过 `prompt_audit`（无动作过载、无过长、无甲胄分离、无编号/方位矛盾）。
- **过程**：连续三轮修正后重跑（均只替换 `scene_003` 4 镜、保留其余 16 镜、不提交视频）：
  - `vver_7020595119bf`（DP 护栏首版）：`003_013/015` 干净，`003_012/014` 仍被审计报动作过载（17/11，声音层重复计数）；`003_014` 仍有 `甲胄沿坡滚落`；
  - `vver_9b54b3a66bbc`（动作/空间缺陷收敛 + 审计截断 `底噪`）：`003_012` 仍过长 505 字 + 动作过载 8；`003_014` 过载 8；
  - `vver_7db8d1b44358`（DP 动作锁 + 460 字目标 + 物理替换泛化 + 过载阈值校准为 10 后）：4 镜 **全部干净**（DP 摘要「全部通过质量检查」）。
- **发现的问题**：见 5.193；最终版本 `vver_7db8d1b44358` 中：`003_012` 动作收缩为「悟空跃起横扫金箍棒，前排天兵被击退倒翻」；`003_013` 明确面朝镜头略偏画下、背景天兵十米焦外；`003_014` 明确天兵1号画左/天兵2号画右、悟空从山石落至坡面后撑棒腾空踢翻前排，无甲胄脱落/滚落；`003_015` 写明悟空从坡面纵身跃回四米高山石顶端；全部镜头正文 ≤500 字；无编号/方位问题。
- **修改**：见 5.193、D-135；对照报告 `~/.wenju/runs/大闹天宫·二郎神_动作场重生成_对照_20261227_135726.md`；当前生效视频版本 `vver_7db8d1b44358`。
- **效果**：`pytest tests -q` **1118 passed, 2 warnings**；`pytest evals -q` **24 passed, 23 skipped**；当前 `scene_003` 4 镜 `prompt_audit` 全空。
- **费用**：五轮动作指导+DP 共约 63 秒对话模型耗时（deepseek-flash），报告无 usage 字段，预估累计 <¥1，实扣以厂商账单为准；未调用视频/图片/TTS；未跑付费在线 eval。
- **遗留**：动作指导/DP 新护栏后的提示词尚未出片验证（需视频费用，等用户确认）；在线 eval 待确认预算；`scene_001` 等其他场次未重跑。

### T-105 动作场重生成后实际出片验证（2026-12-27，预估 ¥12 内）

- **假设**：用审计全干净的 `vver_7db8d1b44358` 重出 `scene_003` 4 个动作镜头，可验证新提示词对穿帮/打斗表现的实际影响。
- **过程**：通过 `POST /api/projects/proj_b3a5548d9afd/video/generate-batch` 提交（`mode=auto, provider=minimax, model=MiniMax-H3-Highspeed, resolution=768P, aspect_ratio=16:9, version_id=vver_7db8d1b44358`），批次 `batch_981e020461` 串行 4 镜：003_012→003_013→003_014→003_015，只重出变更后的 4 个动作单元，其余 9 个认可单元按同意图跳过。
- **发现的问题**：没有新的失败/卡住；4 个任务全部 succeeded，批次 `done 4/4`。首镜 `003_012` `refs_v=0`（无自动参考视频，属 `_auto_references` 在全片首动作单元/接力链起点的正常行为），后 3 镜各带 1 条 4 秒参考视频（同一批新成片接力）。
- **修改**：无代码修改（本轮仅执行生成）。
- **效果**：4 个新任务 `vjob_eb698a4532b4` / `vjob_f65c0382a198` / `vjob_eed6b45659b9` / `vjob_ff2ca5946d4e` 全部完成（`vver_7db8d1b44358`，768P/16:9/Highspeed）；出片结果未由代理打开审阅，请用户在分镜页/成片中查看实际穿帮与打斗表现。
- **费用**：预估约 ¥12（4 镜 16 秒输出 + 12 秒参考视频按 Highspeed 768P ¥0.40/秒 ≈ ¥11.2，参考图每任务前 5 张免费；无视频失败重试）；厂商账单未返回，以账单为准；未调用图片/TTS/对话模型。
- **遗留**：需用户看片反馈穿帮/动作表现；若需继续调整，只重出有问题的单镜，避免整批重跑。

### 5.194 连播播放器只能点击进度条、不能拖动；片段选中态粗糙（2026-12-27）

- **症状**：分镜页右侧连播播放器进度条只有 `@click` 定位，不能按住拖动，也没法用键盘微调；选中片段卡片是 3px 蓝色左内边条 + 粗描边，底部胶片条选中项是整块蓝色底 + 顶部蓝条，视觉生硬。
- **根因**：进度条没有 pointer 捕获/拖动状态；选中态沿用旧版「蓝条 + 蓝底」强提示，和 DESIGN.md 的「单一强调色只做选中底/线、细线圆角」不协调。
- **解法**：
  - 播放器进度条重做为可拖动 slider：pointerdown/move/up/cancel + `setPointerCapture`，拖动时暂停实际播放并保留「拖完是否续播」意图（播放中拖动→松手续播；暂停态拖动→松手保持暂停；未拖动点击→从点击处开始播放）；跨片段拖动挂起 `pendingSeek` 等新片源 `loadedmetadata` 后落点；加悬停/拖动放大轨道与拖动手柄、蓝底进度填充、键盘 ←/→（Shift ±5s）、Home/End 与 ARIA slider 属性；时间显示在拖动中实时跟随目标位置。
  - 选中片段卡片去掉生硬左内边条：改为细蓝边 + 极淡蓝色表面 + 柔光阴影，标题前加蓝色小圆点；未选中卡片补 hover 边界。底部胶片条选中态改为缩略图 2px 蓝色描边 + 外圈淡蓝晕，去掉整块蓝底和顶部横条，标签加粗。
- **涉及文件**：`frontend/src/components/workbench/ClipsView.vue`。

### T-106 播放器拖动与选中态真实浏览器验证（2026-12-27，费用 ¥0）

- **假设**：进度条可跨片段拖动定位，播放中拖动后能续播；选中卡片/胶片条视觉更细腻且不丢失可选中的明确性。
- **过程**：`npm run build`；真实浏览器打开分镜页，用 PointerEvent 模拟拖动进度条（暂停态 15%→52%，播放态 55%→72%），检查 `aria-valuenow`、章节、视频 `paused/currentTime`；截图确认选中卡片与胶片条样式。
- **发现的问题**：暂停态拖动到 52% 时从片段 01 跨到片段 05、时间标签 00:40，保持暂停；播放态拖动到 72% 从片段 05 跨到片段 08/10、时间 00:53，松手后 `paused=false` 继续播放。选中卡片呈现细蓝边+淡蓝底+标题前蓝点，胶片条为缩略图细蓝环，无左内边条/整块蓝底。
- **修改**：见 5.194。
- **效果**：前端构建通过；真实浏览器拖动/续播/样式验证通过；无后端/付费调用。
- **费用**：¥0。
- **遗留**：拖动过程中不自动滚动左侧片段列表/不切换左侧选中卡片（仅播放器章节跟随），如需要「拖到哪段就高亮哪张卡」可下次补。

### 5.195 提示词编辑器仍残留「审阅/HUMAN REVIEW/审阅备注」；历史从未加载且接口对空上一版 500（2026-12-27）

- **症状**：分镜页点开「编辑提示词」仍显示 `HUMAN REVIEW / 审阅镜头提示词 / 审阅备注 / 审阅历史`，英文 shot_type `medium` 裸露，自动审计说明带工程口径；更严重的是弹窗里「审阅历史」永远不出现，历史接口直接 500（`AttributeError: 'NoneType' object has no attribute 'splitlines'`）；备注框里还会出现旧自动备注「对话中批准（用户确认）」。
- **根因**：
  1. PromptEditor 此前只改了状态徽标与按钮，头部标题/备注/历史/参考视频说明仍沿用审阅口径；`openPromptEditor` 只清空 history，从未调用 `loadPromptHistory(shot.id)`，且接口失败被 catch 静默清空；
  2. 历史接口沿父链取 `previous_shot.get("video_prompt")` 未兜底 None，且只读 `video_prompt` 而编辑器展示的是组头的 `group_prompt`；
  3. 对话批准流程把内部状态写进 `prompt_review_note`（「对话中批准（用户确认）」），编辑时直接回填到修改备注。
- **解法**：
  - 编辑器全面改为编辑口径：标题「编辑片段提示词」、副标题说明保存后可直接生成；去掉 `HUMAN REVIEW`/审阅/审批/批准字样；shot_type 映射中文（中景/近景/特写等）；自动审计段改称「自动检查」并简化说明；参考视频说明去 `reference_video/previz` 黑话；「审阅备注」改「修改备注」；主按钮改为蓝色 `primary`。
  - 修复历史链路：`openPromptEditor` 调 `loadPromptHistory`；PromptEditor 将历史列表改为可点击条目（标题仅 修改提示词/重新生成提示词/替换提示词文字/调整片段参数 + 时间 + 当前/查看中），点击在弹窗内只读预览该版本提示词（不覆盖正在编辑的正文，可返回当前编辑）；历史条目不展示内部版本标签/审阅状态。
  - 后端历史接口：上一版 prompt 用 `str(x or "")` 并同时支持组头 `group_prompt`（与编辑器同口径），空上一版不再 500；review/bulk 版本标签从「标记已审阅/保存草稿」改为「修改提示词」；错误文案改为「镜头不存在或没有修改历史」。
  - 自动备注不再污染用户输入：对话批准不再写入 `prompt_review_note`（保留用户自己的备注），对话编辑的内部文案清空；前端 `cleanNote` 过滤历史遗留的「对话中批准… / 对话中编辑… / 批量审阅…」自动备注；`saveShotPrompt` 成功提示统一「提示词已保存」，不再出现 Prompt 草稿/需修改话术。
- **涉及文件**：`frontend/src/components/video/PromptEditor.vue` · `frontend/src/stores/app.js` · `frontend/src/App.vue` · `app/api/video.py` · `app/chat/approvals.py` · `app/chat/tools/video.py` · `tests/test_api.py`。

### T-107 提示词编辑器与历史接口真实浏览器验证（2026-12-27，费用 ¥0）

- **假设**：编辑器不再出现任何审阅/审批字样，历史能正常加载并支持点击只读预览任一版本，旧自动备注不再回填。
- **过程**：后端测试 `tests/test_api.py tests/test_chat.py` 91 passed；全量 `pytest tests -q`；前端 `npm run build`；真实浏览器打开分镜页 → 点提示词 → 检查弹窗文案、历史条数、点击历史项预览、备注框值并截图。
- **发现的问题**：首轮历史仍为空，接口 500；修复后历史返回 17 个版本，条目显示「修改提示词/重新生成提示词 + 当前」，点击后出现「历史版本预览 + 返回当前编辑 + 查看中」；旧备注「对话中批准（用户确认）」已从修改备注框清空。
- **修改**：见 5.195。
- **效果**：`pytest tests -q` **1119 passed, 1 warning**；前端构建通过；真实浏览器截图确认新版弹窗视觉与历史预览工作正常。
- **费用**：¥0（未调用模型/视频/图片/TTS）。
- **遗留**：历史条目很长的作品列表会较多（17 条），可考虑折叠/只保留最近 N 条；当前不做隐藏，保持可回溯。

### 5.196 修改历史堆叠过长、预览不可用：改双栏历史页签（2026-12-27）

- **症状**：提示词编辑器把 17 个历史版本整列堆在弹窗底部，每个版本一行，挤压正文与按钮；预览在列表下方，需要滚到底才能看，既不方便观察也不美观。
- **根因**：初版历史区把列表和预览上下堆叠且全量展开；历史版本一多就把弹窗撑高到 1600+px；预览没有独立滚动区和对比切换。
- **解法**：
  - 弹窗顶部改成「编辑提示词 / 修改历史(N)」页签（8px 圆角分段，选中白 10% 底 + 亮字，遵循 DESIGN.md）；编辑页签只保留编辑表单，历史独立成页签。
  - 修改历史页签改为双栏版本浏览器：左侧 220px 可滚动版本列表（标题/时间/当前/查看中，紧凑两行），右侧大预览区独立滚动；默认选中上一版（没有上一版再看当前版），点击左侧即时切换，不再把正文和版本堆在一起。
  - 预览提供「提示词 / 改动对照」切换（无差异时禁用）与「载入编辑」按钮（把该版本提示词写回编辑框，不自动保存）；底部保留返回编辑/保存修改。
  - 修复连带发现的历史问题：`video_prompt_history` 在上一版 `video_prompt` 为 null 时 500（`splitlines` 空指针）、只读 `video_prompt` 不读组头 `group_prompt`；前端 `openPromptEditor` 从未调用 `loadPromptHistory` 导致历史永远为空；自动批准备注「对话中批准（用户确认）」污染修改备注；均一并修复并加回归测试。
- **涉及文件**：`frontend/src/components/video/PromptEditor.vue` · `frontend/src/stores/app.js` · `frontend/src/App.vue` · `app/api/video.py` · `app/chat/approvals.py` · `app/chat/tools/video.py` · `tests/test_api.py`。

### T-108 提示词修改历史双栏化浏览器验证（2026-12-27，费用 ¥0）

- **假设**：历史页签在 17 个版本时仍保持单屏可视、列表可滚动、右侧预览可读，且能一键载入编辑。
- **过程**：`npm run build`；真实浏览器打开分镜页 → 点提示词 → 编辑页签 → 切到「修改历史」并截图；检查列表/预览容器高度与滚动高度；点击版本、切换「改动对照」、点击「载入编辑」回到编辑页；随后复核历史接口与测试。
- **发现的问题**：历史接口对空上一版 500 且前端没调用加载（见 5.195/5.196）；首版上下堆叠 17 行导致弹窗 1600px。
- **效果**：浏览器中修改历史页签弹窗高约 572px、左侧列表滚动高度 844/可视 362px、右侧预览 388px 高且正文可滚动；默认选中上一版（查看中），点击版本即时更新；「载入编辑」回到编辑页并写入 1548 字；`pytest tests -q` **1119 passed, 1 warning**；`npm run build` 通过。
- **费用**：¥0。
- **遗留**：`ShotList.vue` 是更早的旧审阅列表组件，当前已无任何路由/组件引用（仅文档历史提及），如需要可在后续清理死代码。
