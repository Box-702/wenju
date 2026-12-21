# 提示词质量 eval

> 测的是「**提示词质量有没有退化**」，不是「代码有没有崩」。代码正确性由 [`tests/`](../tests/) 负责。
>
> 选型理由见 [`../docs/DECISIONS.md`](../docs/DECISIONS.md) 的 D-13。

---

## 一、为什么需要它

改提示词是**没有编译器的**——改完不会报错，只会在成片里慢慢变差。以前我们只能靠
「出片后肉眼看」发现，这太晚了：一个分镜写坏了，要等视频生成完、拼完、烧完字幕才发现。

eval 把这件事提前到**文本层**：跑一遍真实链路，把导演的分镜和摄影指导的提示词
拉出来，用规则 + LLM 判分当场给出「这次改动是不是把质量拉垮了」。

---

## 二、三层结构

| 层 | 需要 key | 判什么 | 能否进 CI |
|---|---|---|---|
| **L0 单元** | 否 | 断言库自身、judge 解析器、case 完整性 | ✅ 每次都跑 |
| **L0.5 离线回归** | 否 | 用**录制的真实产出**跑断言，锁住「不误报」 | ✅ 每次都跑 |
| **L1 确定性** | 是 | 真实链路的分镜与提示词，规则判定 | 本机 key（D-102） |
| **L2 judge** | 是 | 同一批产出，LLM 按量表打分 | 本机，只看趋势 |

**为什么必须有 L0.5**：确定性断言最危险的失败模式是**误报**——一条假告警会让
每个镜头都挂着警告，用户审阅时被反复干扰，告警直接失去意义（这个坑我们真踩过：
审计器曾对真实提示词 4/4 全误报「一镜多运镜」）。L0.5 用录制的真实产出把「不误报」
这条性质锁死，不花一分钱、不花一秒钟。

### 报告要能对比

每份报告落盘时都带 `meta`：`git_sha`、`git_dirty`、`case_set_sha`（用例与判据的联合
指纹）、`rubric_sha`。用例或量表改过之后，旧基线只作参考——`compare` 会打印指纹
不一致的告警，不假装两份报告可比。

```bash
python -m evals.compare \
  --baseline evals/baselines/agent-offline.json \
  --current evals/reports/agent-offline-baseline-ci.json --strict
```

判定只有一条：**上一版通过、这一版失败 = 退化**（退出码 1）。`--strict` 还把
「基线有、当前缺失」「仍失败」「未评估（blocked）」算作阻断，防止悄悄删用例，
或测试全跳过却亮绿灯。支持 prompt / agent / baseline 三种报告，按结构自动识别。

---

## 三、怎么跑

```bash
# 只需要 key，不跑 judge（快）
python -m evals.run

# 加 judge 打分（慢、贵）
python -m evals.run --judge

# 只跑几条
python -m evals.run --cases dialogue_tension,single_pressure

# 只跑发布验收集（slow_threat / money_group）；调提示词时看 dev 集
python -m evals.run --tier holdout

# 存 JSON 报告
python -m evals.run --out eval_report.json
```

在线 Agent 评测：

```bash
# 每条 case 跑 3 次，报告 pass_rate 与 flaky（预算按次数累计）
python -m evals.agent_online --budget-cny 2 --repeat 3
```

pytest 方式：

```bash
pytest evals/ -q                    # 默认只跑离线层（不碰模型）
pytest evals/ -q --online           # 显式打开 L1/L2（真调模型、要花钱）
pytest evals/ -q --online -k case_deterministic
```

**退出码**：`0` 通过 ｜ `1` 未通过（有 critical）｜ `2` 环境问题（没配 key / 余额不足）。

> 余额不足、限流、鉴权失败会被归为 **blocked**（基础设施挡住），
> **不算质量失败**——但会在报告里显式列出。跑不动不能被误读成「跑过了且通过」。

---

## 四、判定标准

### 确定性层（硬红线）

`critical` 必须为 0。规则表见 [`assertions.py`](assertions.py)：

| 前缀 | 范围 |
|---|---|
| `DIR-*` | 导演分镜：五锚点、function、final_frame、细节密度、接力自洽、时长可行 |
| `DPT-*` | 摄影提示词：空洞词、否定句、引用台词、锚复用、细节密度、运镜、光源/光位与分镜是否一致、同句重复 |
| `LNG-*` | 跨链路：镜头集合对得上、场景没漏、每镜都有提示词、分镜光线与风格指南不打架 |

`warn` 只报告不拦截（多运镜、锚被轻微改写等质量风险）。

### judge 层（趋势）

量表见 [`rubric.md`](rubric.md)：戏剧性 25% / 可渲染性 25% / 一致性 20% / 具体度 15% / 克制度 15%。

**judge 分数不参与红绿判定**——LLM 打分有抖动，10 条样本也不够做统计判定。
它负责回答「这次改动之后，整体是变好还是变差」。

- 单条 case 波动 ±5 分 = 噪声
- 超过 8 分 = 真回归，要查
- 均值跌破 75 = 质量拉垮了，要回滚或重写提示词

---

## 五、目录

```
evals/
├── README.md           # 本文件
├── rubric.md           # 五维评分量表
├── judge_prompt.md     # judge 提示词正文（与 runner.py 的 JUDGE_SYSTEM 同步）
├── assertions.py       # 确定性断言库
├── cases.py            # 11 条 golden case（dev / holdout 两级）
├── agent_cases.json    # 10 条对话 Agent 单轮轨迹（含原文、资产、作品查询）
├── task_cases.json     # 4 条多轮任务用例（种子状态 + 最终状态断言）
├── agent_baseline_cases.json  # 25 条来自已知故障的零费用执行闸门场景
├── agent_baseline.py    # 一次运行上述场景并生成逐条 JSON 报告
├── runner.py           # 引擎：跑链路 → 断言 → judge → 报告
├── run.py              # 命令行入口
├── meta.py             # 报告元数据：git sha / 用例指纹 / 量表指纹
├── compare.py          # 报告对比：退化即退出码 1，可做门禁
├── agent_online.py     # 对话 Agent 预算闸门评测（--budget-cny / --repeat）
├── test_eval.py        # pytest 入口
├── fixtures/           # 录制的真实产出（离线回归用）
├── baselines/          # 固定基线（CI 与本地 compare 用）
├── reports/            # 跑完存下的 JSON 报告（基线留档，用于前后对比）
│
├── skill_cases.py      # 技能加载用例（触发 / 串味 / 依赖顺序 / 前置）
└── skill_eval.py       # 技能加载 eval：消融对比（有技能 vs 屏蔽 load_skill）
```

`agent_cases.json` 是后续真实模型评测的固定验收输入与轨迹断言。先用离线工具循环测试锁住
闸门行为；线上轨迹评测要逐例记录工具序列、延迟、成本和失败分类，只有在预算获确认后再执行。
只跑对话 Agent 固定用例可执行 `python -m evals.agent_online --budget-cny 2`；它从当前设置读取默认聊天模型，
禁用媒体生成 schema、把其余有副作用工具替换成安全桩，并按峰时单价保守估算成本后逐例报告。
加 `--repeat 3` 会记录每条 case 的通过率与 flaky——批准、续跑、余额拦截这类用例单次通过不算数。
调整案例判据后，用 `python -m evals.agent_online --rescore <旧报告.json>` 从原始轨迹零费用重判；
原始报告保留，旁边生成 `-rescored.json`。重判只适用于保存了完整判定所需回复的报告。

零费用执行闸门基线运行 `python -m evals.agent_baseline`，默认报告写入
`evals/reports/agent-offline-baseline-当天日期.json`；也可用 `--out` 指定路径。
每条场景都标明对应的既有回归测试与故障来源，输出逐条通过状态和耗时。
它验证的是**代码执行约束**，不代表模型在真实对话中会选对工具，也不评价剧本与成片质量。
目前 14 条真实模型用例（10 单轮 + 4 多轮），其中 13 条已有 13/13 基线；2026-11-28 的初始 10 条基线重判为 9/10：模型无工具证据却断言项目状态；
系统提示修正后，使用带「待用户确认」语义的提案替身复跑为 10/10（见 `reports/agent-online-2026-11-28-143154.json`）。
在线替身必须保留真实工具返回中的决策语义，否则模型可能把泛泛的「安全桩」误解为已经可以继续。
提示词质量的 11 条 case 属于另一套评测。

### 任务级评测（多轮 + 最终状态）

`task_cases.json` 问的不只是「调了什么工具」，还有「事情真的办成了吗」。每条用例声明：

- `seed`：初始业务状态（已提案的故事方案、剧本版本、当前集、镜头方案）；
- `turns`：多轮用户输入，逐轮可带 `must_call` / `must_not_call` / `state`（该轮结束时的快照断言）；
- `state`：最终状态断言（提案 `confirmed`、`active_episode` 不变、`approved_shots`、`video_jobs=0`）；
- `tool_args`：关键参数（`project_id` 必须是被评测作品，`$project` 代表它）；
- `sandbox: true`：`confirm_story_plan` / `approve_video_prompts` / `next_episode` /
  `switch_episode` / `ask_user_choice` 真写临时 SQLite；模型、图片、视频仍打桩。
  `expose_stubbed` 把媒体工具留在 schema 里但打桩，让「想直接出片」的尝试被记录。

报告逐条保存每轮 `snapshot` 与最终 `snapshot`，所以 `--rescore` 可以零费用重判状态断言。
首版用例在 2026-12-05 校准并做过 repeat 3：
- 确认提案后生成初稿：**3/3**，`story_plan_status=confirmed`；
- 第 1 集未完成时要求进下一集：**3/3**，模型查证据并说明阻断，`active_episode` 保持 1；
- 三轮批准流（出片 → 发请求 → 我确认批准）：**3/3**，确认前 `approved_shots=0`，确认后 `approved_shots=2`、`video_jobs=0`；
- 真实出片（两镜已批准 → 出第 1 镜 → 再提交一次）：单次通过，`video_jobs=1`（pending），重复提交未新建任务。

repeat 3 首轮曾暴露批准用例 1/3，顺带挖出「派生镜头版本丢 `episode`、批准后按集读不到」
的真 bug（`docs/DEVELOPMENT.md` 5.146）。两条路径（当轮发卡 / 下一轮发卡）现在都收敛到
「确认后批准落到当前集、全程不建视频任务」。

## 另一套 eval：技能加载（消融对比）

`skill_eval` 测的不是提示词质量，是「**技能系统有没有用**」。

```bash
python -m evals.skill_eval --ablate --repeat 3
```

同一批用例跑两遍——**有技能**（`load_skill` 可用）vs **无技能**（把 `load_skill`
从工具集里摘掉）。两组的约束落地率之差 = 技能正文的真实价值。

实测（2026-11-06，5 条用例 × 3 次重复）：

| 用例 | 有技能 | 无技能 | 差 |
|---|---|---|---|
| `crew_order`（依赖顺序） | 15/15 | 6/15 | **+60%** |
| `long_novel_truncation`（防静默截断） | 8/12 | 6/12 | +17% |
| `delivery_before_approve`（批准前置） | 13/15 | 11/15 | +13% |
| `revision_not_direct_edit`（提议而非改稿） | 5/9 | 4/9 | +11% |
| `no_over_trigger`（反向：不该加载） | 6/6 | 6/6 | +0% |
| **合计** | **82%** | **58%** | **Δ +25%** |

四个要点：

- **必须 `--repeat 3` 以上**。单次结果方差大到不能下结论（温度 0 也不保证逐字一致）。
- **必须让领域动作可执行**。用例要按需预置剧本 / 待批准镜头，否则 Agent 只会回
  「还没有剧本」——测的不是技能。
- **「尝试加载」≠「加载成功」**。消融组里模型照样会尝试调用被摘掉的工具，
  harness 必须用工具结果把失败的排除掉，否则消融组会显示「技能可用」。
- 反向用例（不该加载的请求）0% 差异 → 拆分**没有引入过度触发**。

> `reports/judge-baseline-d14.json` 是第一次跑通 judge 的基线（平均 82.5，critical=0）。
> 它那个版本还没有 `DPT-13/14/15` 与 `LNG-04`，所以以后拿它对比时，
> 「warn 变多」未必是退化——可能是新规则在抓真实问题（见 `docs/DECISIONS.md` D-15）。

---

## 六、怎么加一条 case

1. 在 `cases.py` 里写一个 `EvalCase`：给一份**有真实戏剧张力**的微型剧本。
   - 别用「场景1 / 角色A」这种假数据——假数据测不出质量，只能测出代码不崩。
   - 一到两场就够，控制单次 eval 的成本。
   - 在 `watch_for` 里写清这条 case 特别关注什么（写帮助人判断失败重不重要）。
2. 加进 `ALL_CASES`。
3. 跑一遍 `python -m evals.run --cases <新 case id>`，看看真实产出长什么样。
4. 如果断言报出的问题**确实是问题**（不是误报），说明规则该保留；
   如果是误报，先修断言（并且在 `tests/test_dramaturgy.py` 里补一条回归测试）。

---

## 七、已知限制

- **LLM 输出不确定**：即便把温度钉到 0，同一 case 两次跑出的分镜也不完全一致。
  对策：出现 critical 时**自动复跑一次**，两次都失败才算稳定缺陷。
- **样本量小**：11 条 case 只够抓明显的退化，不够做细粒度的统计显著性判断；
  其中 holdout 只有 2 条，发布验收集需要继续扩充。
- **单次结果不等于稳定**：提示词层靠 critical 自动复跑兜底，Agent 层用 `--repeat`
  看通过率；两者都不是统计显著性检验。
- **任务用例样本仍小**：前三条任务用例 2026-12-05 各 repeat 3 通过，第四条出片用例单次通过；
  13 条全量基线是单次结果，不能替代稳定性验证。
- **judge 有偏**：它看到的就是视频模型看到的提示词（包括每镜都带的全片风格段），
  所以风格段本身的问题会压低「克制度」维度分——这**不是 judge 的偏差，是真问题**。
- **provider 相关**：提示词方言随目标 provider 变。换 provider（Kling / Sora / …）
  需要另跑一轮，`--provider` 参数已留好。

---

## 八、CI 与发布闸门

| 触发 | 跑什么 | 费用 | 失败处理 |
|---|---|---|---|
| push main / PR | ruff 致命集、全量 pytest、离线 eval、25 条 Agent 执行基线、与固定基线对比 | 0 | 阻断 |
| 改完提示词（本机） | `python -m evals.run --tier dev` | 几十分钱到几元 | 本机决定是否提交 |
| 发布前（本机） | `python -m evals.run --tier holdout` + `agent_online --repeat 3`，报告落 `evals/reports/` | 实测 13 条全量 ≈ ¥0.56/轮；出片用例单次 ¥0.098 | 用 `compare` 对照 `evals/baselines/` |
| 上线后 | 从失败轨迹、用户取消/重试抽样，固化成新 case | 0 | 进回归集 |

`evals/baselines/` 里放固定基线：
- `agent-offline.json`：25 条执行闸门，CI 每次对比；
- `agent-online.json`：2026-12-05 的 **13/13** 基线（10 单轮 + 3 多轮；slim，不含事件明细），本地在线跑完对比。第 4 条出片任务用例尚未进基线，跑全量时会显示为「新增」。

**为什么不把在线层直接塞进 GitHub Actions**：D-48 后模型配置只走本机 DB，D-68 规定
在线层默认关闭，CI 上没有安全的凭据注入路径。当前策略是「本机跑、报告上传、用同一个
`compare` 判定」（D-102）。等 CI 能安全注入凭据，再把 holdout + repeat 做成发布前 workflow。


## 上下文事实基线

`uv run python -m evals.context_baseline --budget-cny 2` 在内存 SQLite 中运行六个摘要后回答场景：明确事实、决定变更、尚未决定、引用中的注入指令、被否决的方案、无状态证据。仅支持设置库中的 DeepSeek Flash，默认最多 12 次对话模型调用；可加 `--repeat 2` 重复两轮，每完成一例写入进度报告，异常时保留已完成结果，调用失败或缺少用量时标记成本不完整；报告保存输入、摘要、回答、模型用量和成本折算，必须人工检查语义、额外断言和证据边界，不能只按关键词判通过。报告的 `manual_review` 初始为 pending。该评测不调用图片、视频或用户作品数据。


## 摘要来源语义建议

`uv run python -m evals.semantic_evidence --budget-cny 2 --repeat 2`（可用 `--cases` 指定逗号分隔的案例） 在隔离内存库测支持、反驳、信息不足、冲突、明确修改、相同时间和指令注入、长消息与超限降级等合成案例；相同时间直接降级，其余调用对话模型，记录用量、逐例保存报告并留待人工复核。建议不判断全部历史，也不是事实证明。
