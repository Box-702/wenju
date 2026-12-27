# =====================================================================
# director.py —— 导演 Agent
#
# 职责：创意总控、场景拆解
# 输入：Script（完整剧本）
# 输出：list[SceneBreakdown]（每个场景的镜头拆解方案）
#
# 导演分析每场戏的戏剧目标、情绪曲线、节奏需求，
# 决定如何用镜头语言讲好这个故事。
# =====================================================================

from __future__ import annotations

import logging
import math
import re
from collections.abc import Callable
from typing import Any

from ..domain import (
    CameraMovement,
    SceneAnchors,
    SceneBreakdown,
    Script,
    Shot,
    assign_dialogue_ranges,
)
from ..llm import LLM
from ..skills import render_skill
from .base import CrewAgent, CrewTaskResult
from .dramaturgy import SHOT_FUNCTIONS, audit_breakdowns, three_details

log = logging.getLogger(__name__)

# 导演的系统提示词外置为技能文件：app/skills/director-breakdown/SKILL.md
# （改规则改 .md 即可，不必动代码；原因见 docs/DECISIONS.md D-12）
def director_system() -> str:
    """导演系统提示词（内容在 app/skills/director-breakdown/SKILL.md）。"""
    return render_skill("director-breakdown")


# 分镜连续性校验失败后的最大重做次数（有界，避免死循环）。
MAX_DESIGN_ITERATIONS = 3

# 每轮回喂给模型的批评条数上限。一次性丢十几条会让它顾此失彼。
MAX_CRITIQUE_SHOWN = 5

# 一次拆几个场景。超过这个数，模型输出的分镜 JSON 会超单次输出上限被截断
# （2026-11-01 实测：7 场整拆时截断在第一个场景中途；3 场也会截断，尤其
# 模型把 director_notes 写长的时候）。2 场是「调用次数」与「截断率」的平衡点。
MAX_SCENES_PER_BATCH = 2

# 台词朗读速度：中文约每秒 4 字（配音层 TTS 的常态语速）。
CHARS_PER_SEC = 4.0


def action_budget(duration_sec: float) -> int:
    """一个分镜能写几个「逗号级动作短语」。

    2026-11-20 起口径变了（对齐即梦分镜粒度）：分镜不再是「一整段戏」，
    而是**一个小事件**（一个主动作 + 两笔细节）。模型写得太长不再打回
    （打回 = 烧一轮导演调用重写），而是**由代码拆成相邻分镜**——
    见 ``split_action_chains``。保留这个函数是为了让校验器与技能文档
    继续有一把共同的尺子。

    旧口径是「时长 ÷ 3、最少 3 段」（分句计数），实测拦不住真正的过载：
    《替身v2》004_017 只有 3 个分句，却含 8 个动作（站起来/走到橱柜前/折锡纸/
    拉开柜门/塞进罐后/抽手/推回/关柜门），人物直接被挤出画外。
    """
    return MAX_PHRASES_PER_BEAT


def count_action_units(action: str) -> int:
    """数一个镜头里写了几段身体动作（按分号/换行切，过短的碎片不计）。"""
    parts = re.split(r"[；;\n]+", action or "")
    return len([p for p in parts if len(p.strip()) >= 4])


def count_action_phrases(action: str) -> int:
    """数一个镜头里写了几句「逗号级动作短语」——拆链与过载判定用同一把尺子。

    分句数（``count_action_units``）与真实动作数不是一回事：模型写一个动作
    习惯补两笔细节（「把碗搁在柜台上；下巴一抬；手指点过去」是同一个动作的
    三步），而《替身v2》004_017 只有 3 个分句却含 8 个动作（逗号级）。
    粒度以逗号级为准。
    """
    return len(_split_phrases(action))


# 位移级大动作词表（动作下限校验用，2026-11-12 v3「83 秒重复一个动作」复盘）：
# 全身或大臂的运动才算——「抿嘴/抬眼/指节发白」这类微动作不在表内。
_MOVEMENT_RE = re.compile(
    r"起身|站起|坐下|坐回|站直|跨|迈步|走|绕过|绕到|挪开|俯身|弯腰|直起身|"
    r"后退|退后|退到|上前|凑近|转身|转开|甩开|抡|挥|推开|拉开|掀开|掀|踢|"
    r"探身|顿|砸|拍|敲|举起|放下|端起|端|递|抓|扑|靠上|倚上|摔"
)


def _default_pacing(adaptation_type: str | None) -> str:
    """导演没给 pacing 时的兜底档位。短剧 = fast（短视频时代不让观众等）。"""
    from ..video.rhythm import default_pacing

    return default_pacing(adaptation_type)


def _runtime_targets(
    script: Script, adaptation_type: str | None,
) -> tuple[float, float, float, int, dict[str, float]]:
    """(下限, 目标, 上限, 集数, 每场目标秒数)。

    有段落决策（D-90）时以 plan.target_sec 与 plan.scene_targets 为准；
    没有时用剧本估算（台词口播 + 动作拍）夹进 55–95/集 的带里。
    """
    from ..pipeline.adaptation import estimate_script_seconds
    from ..video.rhythm import EPISODE_MAX_SEC, EPISODE_MIN_SEC, runtime_band

    plan = getattr(script, "adaptation_plan", None)
    if plan is not None and float(getattr(plan, "target_sec", 0) or 0) > 0:
        episodes = max(1, int(getattr(plan, "episode_count", 1) or 1))
        lo, hi = episodes * EPISODE_MIN_SEC, episodes * EPISODE_MAX_SEC
        target = min(max(float(plan.target_sec), lo), hi)
        raw = {
            sc.id: max(0.0, float((plan.scene_targets or {}).get(sc.id) or 0.0))
            for sc in script.scenes
        }
        total = sum(raw.values())
        if total <= 0:
            weights = scene_content_weights(script)
            tb = sum(weights.values()) or 1.0
            raw = {sc.id: target * weights.get(sc.id, 0.0) / tb for sc in script.scenes}
            total = sum(raw.values())
        if total > 0:
            raw = {sid: v * target / total for sid, v in raw.items()}
        return lo, target, hi, episodes, raw

    est = estimate_script_seconds(script)
    lo, target, hi = runtime_band(est, adaptation_type)
    episodes = max(1, math.ceil(est / EPISODE_MAX_SEC)) if est > 0 else 1
    weights = scene_content_weights(script)
    tb = sum(weights.values()) or 1.0
    raw = {sc.id: max(4.0, target * weights.get(sc.id, 0.0) / tb) for sc in script.scenes}
    total = sum(raw.values())
    if total > 0:
        raw = {sid: v * target / total for sid, v in raw.items()}
    return lo, target, hi, episodes, raw


def _budget_for(
    adaptation_type: str | None, scene_count: int = 0, script: Script | None = None,
) -> float:
    """成片目标时长（秒）。给了 script 就走目标带，否则退回旧的内容预算。"""
    if script is not None:
        return _runtime_targets(script, adaptation_type)[1]
    from ..video.rhythm import content_duration_budget
    return content_duration_budget(adaptation_type, scene_count)


# 确定性闸门用的单镜时长上限：短剧节奏基线（导演技能「不要写 8 秒以上」）。
# ⚠️ 这只是**节奏基线**，不是硬上限：带台词的镜头要念得完就允许更长
# （见 enforce_duration_budget 的封顶逻辑）。2026-11-19 实测：把 8 秒的
# 台词镜硬砍到 6 秒 → 25 字需要 6.5 秒 → 台词被片尾截断（用户看片：
# 「第一镜话说不完」）。
CAP_SHOT_SEC = 6.0

# 软压缩目标：短剧多数镜头 3–4 秒。超预算时先把 4 秒以上的镜头压回 4 秒，
# 压不动了才删镜——先压时长能保住节拍与重点场（2026-11-25 D-90 收口）。
SOFT_SHOT_SEC = 4.0

# 单镜时长硬上限：目标视频模型一次生成的可行区间上界（4–15 秒）。
# 台词再长也不能超过它——超了模型直接拒单。
MAX_GENERATABLE_SEC = 15.0

# 闸门删镜时，每场戏至少保留几个镜头。0 = 不保底（旧行为：整场无台词的戏
# 会被按「无台词优先删」连根拔掉——2026-11-19 实测《替身》：整场《偷偷的甜》
# 6 个镜全被删光，观众看到的是「β 尝到甜味 → 直接和妻子喝咖啡」，故事断裂）。
MIN_SHOTS_PER_SCENE = 2

# 不可逆剧情动作：撞墙、穿墙、变形、掷物化人……删掉这些镜头，观众只看到
# 「准备」和「后果」，事件本身没发生（2026-11-26 v10 实测：冷开场撞墙镜、
# 穿墙成功镜、掷筷化嫦娥镜都被当普通动作删掉）。闸门删镜时保护命中这些
# 动作的镜头；提示词侧同样要求单独成镜（director-breakdown SKILL.md）。
_KEY_ACTION_RE = re.compile(
    r"撞(?:上|在|到|墙|击)?|穿墙|穿了过去|穿过墙|化作|化成|变回|"
    r"掷|剪纸|跃上|跃起|砸|摔|刺|砍|杀|死|流血|夺下|撕|烧|"
    # 入月/移席这类「整段奇观」不是普通走位：删掉就只剩观众反应，
    # 事件本身没发生（2026-11-27 v2 实测：三人抬案入月的三镜全被删）。
    r"入月|没入|移席|抬案|走向[^。；]{0,8}月|走进[^。；]{0,8}月"
)

# 时间跳变/蒙太奇镜：动作本身不炸裂（坐着摊手），但它是「一个多月后」这类
# 剧情节点的唯一画面。闸门按动作重要性删镜时不能只看动词（2026-11-27 v2
# 实测：柴堆厚茧镜被删，山林地点因此没有任何镜头）。
_TIME_JUMP_RE = re.compile(r"一个多月|时间跳[变迁]|数月|半年|一年|多年|次日|几天后|数日后|光阴|此后")

# 静态机位占比上限：超过即「躺平」，与 DIR-11 的批评阈值同源。
MAX_STATIC_RATIO = 0.75


def dialogue_need_sec(lines: list[Any] | None) -> float:
    """一段台词的口播所需秒数（**含 1 秒表演余量**）。

    口径统一到 ``app.video.rhythm.speech_need_seconds``（导演校验、片长闸门、
    摄影指导、导入链四处共用一把尺子）。之前三处各算各的，结果是闸门那把
    尺子总是最松——它把镜头砍到念不完，没人再复检（2026-11-19 实测《替身》：
    25 字台词需要 7.2 秒，被砍到 6 秒，成片第一句就是半句话）。
    """
    from ..video.rhythm import speech_need_seconds

    text = "".join((getattr(l, "line", "") or "") for l in (lines or []))
    return speech_need_seconds(text)

# 兜底指派池：五种动机各配一型（用户口径 2026-11-14：多数镜头只需记录
# 「从哪拍谁」，正常切镜就够；运镜配给有动机的镜头，且相邻镜头不重型）。
_MOTION_ASSIGNMENTS = (
    ("dolly", "in", "向主体缓推，逼近内心的变化"),
    ("dolly", "out", "缓慢拉远，揭示主体所处的完整处境"),
    ("pan", "right", "轻摇跟随视线，把注意力递给画外"),
    ("tilt", "up", "由道具上摇至面孔，让物件先说话"),
    ("tracking", "left", "侧移跟随走位，保持人物在画面同一侧"),
)


def enforce_motion_ratio(
    breakdowns: list[SceneBreakdown],
) -> tuple[list[SceneBreakdown], list[str]]:
    """确定性运镜闸门 v2（2026-11-14 认知修正）：**静止是基底，运镜是配给**。

    v1 的问题（用户看片指出「运镜刻意且重复」）：只按占比补运动、只会交替
    推/拉——把「镜头不动」治成了「每镜都在推」，模板句逐字重演三次。
    视频模型没有「这台相机刚才已经推过了」的记忆，运镜词是套路召唤，
    写越密越复读。所以 v2：
      · 只给**有动机的镜**配运镜（function=emotion/pressure 或带台词转折）——
        答不出「什么变了」的镜保持 static，这是选择不是躺平；
      · 逐镜**换型**（推→拉→摇→摇上→移），且不与前一运动镜同型；
      · 动机镜不够补到阈值就**接受更高静态占比**——宁可静止，不做无动机运动。
    回喂批评管不住才走代码（D-50）；改的是 camera 字段，正文由 DP 兜底拼。
    """
    notes: list[str] = []
    all_shots = [s for bd in breakdowns for s in bd.shots]
    n_all = len(all_shots)
    if n_all < 6:
        return breakdowns, notes
    statics = [s for s in all_shots
               if (s.camera.type or "static") in ("static", "steady", "")]
    if len(statics) / n_all <= MAX_STATIC_RATIO:
        return breakdowns, notes
    need = len(statics) - int(n_all * MAX_STATIC_RATIO)

    def has_motive(s: Shot) -> bool:
        return (str(s.function or "") in ("emotion", "pressure")
                or bool((s.dialogue_ref or "").strip()))

    # 按 order 走一遍：动机静态镜才配，型不与相邻运动镜重复。
    ordered = sorted(all_shots, key=lambda s: s.order)
    pool_idx = 0
    prev_move_key: tuple[str, str] = ("", "")
    converted = 0
    for s in ordered:
        moving = (s.camera.type or "static") not in ("static", "steady", "")
        if moving:
            prev_move_key = (s.camera.type, (s.camera.direction or "").strip())
            continue
        if converted >= need or not has_motive(s):
            continue
        # 选型：跳过与前一运动镜同型的候选
        for _ in range(len(_MOTION_ASSIGNMENTS)):
            cand = _MOTION_ASSIGNMENTS[pool_idx % len(_MOTION_ASSIGNMENTS)]
            pool_idx += 1
            if (cand[0], cand[1]) != prev_move_key:
                break
        mtype, mdir, path = cand
        s.camera.type = mtype
        s.camera.direction = mdir
        s.camera.path = path
        s.camera.speed = "slow"
        prev_move_key = (mtype, mdir)
        converted += 1
    if converted:
        notes.append(
            f"闸门：固定机位占比 {len(statics)}/{n_all} 超标，"
            f"{converted} 个有动机镜头已配运镜（逐镜换型）"
        )
    elif len(statics) / n_all > MAX_STATIC_RATIO:
        notes.append(
            f"闸门：固定机位占比 {len(statics)}/{n_all} 超标，但无动机镜"
            "不补运动（静止是基底）——若观感仍像 PPT，是导演该重找转折点"
        )
    return breakdowns, notes


def enforce_shot_type_mix(
    breakdowns: list[SceneBreakdown],
) -> tuple[list[SceneBreakdown], list[str]]:
    """确定性景别闸门：特写占比 ≤40%，且全片至少有一个 wide。

    回喂三轮模型仍会躺在「特写安全区」（2026-12-26 eval 实测 DIR-10 4 条、
    DIR-12 2 条）；与 enforce_motion_ratio 同款纪律——批评不听就代码兜底：
      · 超出的特写按「情绪镜头优先保留，其余改 medium」降档；
      · 全片没有 wide 时，把首个非对白镜头改成 wide 交代空间。
    """
    notes: list[str] = []
    all_shots = [s for bd in breakdowns for s in bd.shots]
    n_all = len(all_shots)
    if n_all < 6:
        return breakdowns, notes
    closes = [s for s in all_shots if s.shot_type in ("close_up", "extreme_close_up")]
    allowed = int(n_all * 0.4)
    if len(closes) > allowed:
        # 情绪顶点/有台词的特写优先保留，其余先降 medium
        ranked = sorted(
            closes,
            key=lambda s: (str(s.function or "") == "emotion",
                           bool((s.dialogue_ref or "").strip()), -int(s.order or 0)),
            reverse=True,
        )
        keep = {id(s) for s in ranked[:allowed]}
        converted = 0
        for s in closes:
            if id(s) not in keep:
                s.shot_type = "medium"
                converted += 1
        if converted:
            notes.append(
                f"闸门：特写占比 {len(closes)}/{n_all} 超标，{converted} 个非情绪特写已降为 medium")
    has_wide = any(s.shot_type in ("wide", "extreme_wide") for s in all_shots)
    if not has_wide:
        ordered = sorted(all_shots, key=lambda s: int(s.order or 0))
        target = next((s for s in ordered if not (s.dialogue_ref or "").strip()), ordered[0])
        target.shot_type = "wide"
        notes.append(f"闸门：全片无 wide，已将 {target.id} 改为 wide 交代空间")
    return breakdowns, notes


def _default_lighting(scene: Any) -> str:
    """细节闸门的环境压力兜底句：按场景时间/内外景给一条可渲染的主光。

    句子里**不写具体光源词**（日光/灯光/窗/烛…）——分镜 lighting 与风格指南
    的光源词由 LNG-04 比对，兜底句写死「日光」会在风格指南是台灯/天光时
    反造出新的冲突告警（2026-12-26 第二轮 eval 实测）。
    """
    time_text = str(getattr(scene, "time", "") or "")
    ie_text = f"{getattr(scene, 'interior_exterior', '') or ''} {getattr(scene, 'title', '') or ''}"
    if any(k in time_text for k in ("夜", "晚", "黄昏", "傍晚")):
        return "低照度冷色环境光从侧上方照下，人物一侧脸沉在阴影里，暗部保留微弱反光"
    if "外" in ie_text:
        return "主光从侧上方照下，人物受光面与阴影面分明，地面有清晰投影"
    return "主光从侧上方斜打下来，人物一侧脸在阴影里，背景暗部保留轮廓光"


def _default_motif(scene: Any) -> str:
    ie_text = f"{getattr(scene, 'interior_exterior', '') or ''} {getattr(scene, 'title', '') or ''}"
    if "外" in ie_text:
        return "远处风声掠过，衣角与尘烟微微颤动"
    return "室内低频嗡鸣，烛火与衣料轻响"


def enforce_detail_floor(
    breakdowns: list[SceneBreakdown], script: Script | None = None,
) -> tuple[list[SceneBreakdown], list[str]]:
    """确定性细节闸门：保证每镜至少两类物理细节 + 非空 final_frame。

    2026-12-26 eval 实测剩余 critical 里 25 条是 DIR-01（缺终帧 / 只有身体微
    动作一类细节）——模型回喂三轮仍不补。这里按三细节口径兜底：缺环境压
    力补一条按场景时间/内外景推导的主光；缺声音/视觉母题补一条环境声锚；
    final_frame 为空用动作末态兜底。不覆盖模型已写的内容。
    """
    notes: list[str] = []
    scene_of = {sc.id: sc for sc in (script.scenes if script else [])}
    filled_final = filled_light = filled_motif = 0
    for bd in breakdowns:
        scene = scene_of.get(bd.scene_id)
        for s in bd.shots:
            if not str(s.final_frame or "").strip():
                s.final_frame = str(s.action or s.subject or "画面定格在主要动作结束时").strip()
                filled_final += 1
            count, missing = three_details(
                action=s.action, lighting=s.lighting or "",
                background_action=s.background_action or "",
            )
            if count >= 2:
                continue
            if "环境压力" in missing:
                if not str(s.lighting or "").strip():
                    s.lighting = _default_lighting(scene)
                    filled_light += 1
            if "声音锚点/视觉母题" in missing:
                motif = _default_motif(scene)
                existing = str(s.background_action or "").strip().rstrip("。；; ")
                s.background_action = f"{existing}；{motif}" if existing else motif
                filled_motif += 1
    if filled_final:
        notes.append(f"闸门：{filled_final} 个镜头补写 final_frame 兜底")
    if filled_light or filled_motif:
        notes.append(
            f"闸门：{filled_light} 个镜头补环境压力（主光）、{filled_motif} 个镜头补声音/视觉母题")
    return breakdowns, notes


def enforce_action_floor(
    breakdowns: list[SceneBreakdown],
) -> tuple[list[SceneBreakdown], list[str]]:
    """确定性动作厚度闸门：过薄动作镜头（≤2 短语且无位移）不超过 30%。

    2026-12-26 eval DIR-13：3/9 镜是只写微动作的空转镜。超出阈值的按「非
    特写优先」补一句位移级动作，让镜头有起有落（不让静态机位循环微动作）。
    """
    notes: list[str] = []
    all_shots = [s for bd in breakdowns for s in bd.shots]
    n_all = len(all_shots)
    if n_all < 6:
        return breakdowns, notes
    thin = [
        s for s in all_shots
        if count_action_phrases(s.action) <= 2 and not _MOVEMENT_RE.search(s.action or "")
    ]
    need = len(thin) - int(n_all * 0.3)
    if need <= 0:
        return breakdowns, notes
    thin.sort(key=lambda s: (s.shot_type in ("close_up", "extreme_close_up"), int(s.order or 0)))
    for s in thin[:need]:
        base = str(s.action or "").strip().rstrip("。")
        s.action = f"{base}，随即转身迈出半步" if base else "转身迈出半步，停住"
    notes.append(f"闸门：{need} 个过薄动作镜头已补位移动作（转身迈步）")
    return breakdowns, notes


def enforce_min_shot_duration(breakdowns: list[SceneBreakdown]) -> tuple[list[SceneBreakdown], list[str]]:
    """确定性时长地板：未分组单镜至少 SOFT_SHOT_SEC（4 秒）。

    2026-12-26 在线 eval 第二轮 DIR-03 14 条：模型反复给出 3 秒单镜，
    `_validate_continuity` 回喂三轮仍不抬；组内机位有组总时长兜底，单镜
    低于厂商 4 秒下限会被忽略/失败。与 enforce_duration_budget 的前置步骤，
    抬完后再由预算闸门按全片目标压长镜，保证总时长仍收敛。
    """
    notes: list[str] = []
    raised = 0
    for bd in breakdowns:
        for s in bd.shots:
            if s.group_id:
                continue
            if s.duration_sec < SOFT_SHOT_SEC:
                s.duration_sec = SOFT_SHOT_SEC
                raised += 1
    if raised:
        notes.append(f"闸门：{raised} 个未分组短镜头已抬到 {SOFT_SHOT_SEC:.0f} 秒")
    return breakdowns, notes


def dialogue_map_for(script: Any, breakdowns: list[SceneBreakdown]) -> dict[str, list]:
    """全局「镜头 → 它该念的台词」映射。

    口径与校验层完全一致（``assign_dialogue_ranges``）：闸门要用它判断
    「这一镜念得完吗」，校验层要用它判断「这一镜是不是念不完」——
    两处必须同一把尺子，否则永远是闸门赢。
    """
    scene_of = {sc.id: sc for sc in (script.scenes if script else [])}
    out: dict[str, list] = {}
    for bd in breakdowns:
        scene = scene_of.get(bd.scene_id)
        shots = sorted(bd.shots, key=lambda s: s.order)
        out.update(assign_dialogue_ranges(shots, scene.beats if scene else []))
    return out


def repair_dialogue_claims(script: Any, breakdowns: list[SceneBreakdown]) -> int:
    """把无效/悬空的 dialogue_ref 修到本场未认领的对白节拍上。返回修了几处。

    为什么放在闸门前：模型常把 dialogue_ref 指向 action beat，或干脆不认领。
    校验层能发现，但回喂三轮它也可能不改；进闸门后 `dialogue_map_for` 认不到
    这句台词，`_stretch_dialogue_shots` 就不会把镜头拉长——成片里就是半句话。
    这里做确定性兜底：
      1. ref 不在本场对白 beat 里 → 清空；
      2. 本场还没被认领的对白 beat → 优先挂到「主体/动作里出现说话人名字」的
         空闲镜头，没有就挂第一个空闲镜头。
    只修无效/漏认领，不改模型已经挂对的镜头。
    """
    scene_of = {sc.id: sc for sc in (script.scenes if script else [])}
    char_name = {c.id: c.name for c in (script.characters if script else [])}
    fixed = 0
    for bd in breakdowns:
        scene = scene_of.get(bd.scene_id)
        if scene is None:
            continue
        lines = [b for b in scene.beats
                 if b.type in ("dialogue", "os") and (b.line or "").strip()]
        line_ids = {b.id for b in lines}
        shots = sorted(bd.shots, key=lambda s: s.order)
        for s in shots:
            if s.dialogue_ref and s.dialogue_ref not in line_ids:
                s.dialogue_ref = None
                fixed += 1
        claimed = {s.dialogue_ref for s in shots if s.dialogue_ref in line_ids}
        free = [s for s in shots if s.dialogue_ref not in line_ids]
        for beat in [b for b in lines if b.id not in claimed]:
            if not free:
                break
            name = char_name.get(beat.speaker or "", "")
            pick = next(
                (s for s in free
                 if name and name in f"{s.subject or ''}{s.action or ''}"),
                None,
            ) or free[0]
            pick.dialogue_ref = beat.id
            free.remove(pick)
            fixed += 1

    # 3) 仍然没有空闲镜头可挂的台词 → 补录镜（每个 beat 至少一镜）。
    #    2026-11-26 v2 实测：第 4 场 6 句台词只拆 4 镜，长请求和「我早说你
    #    吃不了苦」整句消失。不能只靠模型重拆——多台词场它经常少拆。
    scene_index = {bd.scene_id: i for i, bd in enumerate(breakdowns)}
    next_order = max((s.order for bd in breakdowns for s in bd.shots), default=-1) + 1
    added = 0
    for bd in breakdowns:
        scene = scene_of.get(bd.scene_id)
        if scene is None or not bd.shots:
            continue
        lines = [b for b in scene.beats
                 if b.type in ("dialogue", "os") and (b.line or "").strip()]
        claimed_now = {s.dialogue_ref for s in bd.shots if s.dialogue_ref}
        for beat in [b for b in lines if b.id not in claimed_now]:
            name = char_name.get(beat.speaker or "", "")
            if beat.type == "os":
                # 本场每个镜头都有对白、没有空闲镜头时，OS 只能补一个承载镜：
                # 不新增这张镜，内心独白就会整句消失（2026-11-27 v2 实测：
                # scene_009 三镜全是对白，第 7 条 OS 无处安放）。画面写人物
                # 沉默，声音走画外——不写成「开口」，避免模型配口型。
                subject = f"{name or '角色'}内心独白"
                action = f"{name or '角色'}沉默着，目光落在远处，嘴唇闭合"
                duration = max(SOFT_SHOT_SEC, min(MAX_GENERATABLE_SEC, dialogue_need_sec([beat])))
                cut_reason = "补录内心独白：原分镜没有空闲镜头"
                function, shot_type = "emotion", "close_up"
            else:
                subject = f"{name or '角色'}说话"
                action = f"{name or '角色'}抬头开口，说完停住"
                duration = max(4.0, min(MAX_GENERATABLE_SEC, dialogue_need_sec([beat])))
                cut_reason = "补录台词：原分镜未认领"
                function, shot_type = "action", "medium"
            # 用全新 Shot，不 copy 模板镜头：模板的光线/空间/情绪是**另一个主体**的，
            # 复制过来会出现「王生的脸配道士的烛光」（2026-11-27 v2 实测）；而且
            # model_copy 不跑校验，final_frame=None 会让落库后的 breakdown 再也
            # validate 不回来。补录镜只保留中性空间关系，光线/情绪交给摄影。
            new = Shot(
                id=f"shot_{bd.scene_id}_{next_order:03d}",
                scene_id=bd.scene_id,
                order=next_order,
                shot_type=shot_type,
                camera=CameraMovement(type="static"),
                subject=subject,
                action=action,
                dialogue_ref=beat.id,
                dialogue_at=0.5,
                duration_sec=duration,
                cut_reason=cut_reason,
                function=function,
                spatial=f"{name or '角色'}位于画面中央，距镜头约1.5米",
                final_frame=action,
            )
            bd.shots.append(new)
            next_order += 1
            added += 1
            log.info("台词补录：%s 为 %s 补 1 镜", beat.id, bd.scene_id)

    if not added:
        return fixed

    # 补录后全局重排 order/id，保证场序与接力引用仍然正确。
    all_shots = [s for bd in breakdowns for s in bd.shots]
    all_shots.sort(key=lambda s: (scene_index.get(s.scene_id, 0), s.order))
    old_to_new: dict[int, int] = {}
    for new_order, s in enumerate(all_shots):
        old_to_new.setdefault(s.order, new_order)
    for new_order, s in enumerate(all_shots):
        old_chain = s.chain_from
        s.order = new_order
        s.id = f"shot_{s.scene_id}_{new_order:03d}"
        if old_chain is not None:
            s.chain_from = old_to_new.get(old_chain)
    return fixed


def scene_content_weights(script: Any) -> dict[str, float]:
    """每场戏的「内容量」权重 = 台本里该场的节拍数。

    闸门按场分配预算时用它：内容多的场（对白多、动作多）该多给时长，
    内容少的场该少给。**按镜头数平摊会把叙事重心摊平**——那正是
    「故事不连贯」的另一种来源。
    """
    return {sc.id: float(len(sc.beats or [])) for sc in (script.scenes if script else [])}


def _stretch_dialogue_shots(shots: list[Shot], dlg: dict[str, list]) -> int:
    """把念不完台词的镜头抬到「念得完」（≤15 秒硬上限），返回改了几个。"""
    stretched = 0
    for s in shots:
        need = dialogue_need_sec(dlg.get(s.id))
        if need and s.duration_sec < need:
            target = min(need, MAX_GENERATABLE_SEC)
            if target > s.duration_sec:
                s.duration_sec = target
                stretched += 1
    return stretched


def stretch_dialogue_after_gate(script: Any, breakdowns: list[SceneBreakdown]) -> tuple[int, float]:
    """删镜后重算台词范围再抬一次，返回 (改了几镜, 增加秒数)。

    为什么需要：`assign_dialogue_ranges` 用「有 ref 的镜头」切段；被删掉的
    镜头不再切段，后面一个镜头可能突然要念两句。闸门在删镜前算的台词映射
    已经过期，不重算就会留下「4 秒念两句」的残局（2026-11-25 实测）。
    """
    shots = [s for bd in breakdowns for s in bd.shots]
    dlg = dialogue_map_for(script, breakdowns)
    before = sum(s.duration_sec for s in shots)
    n = _stretch_dialogue_shots(shots, dlg)
    return n, round(sum(s.duration_sec for s in shots) - before, 2)


def enforce_duration_budget(
    breakdowns: list[SceneBreakdown], budget_sec: float,
    *,
    shots_dialogue: dict[str, list] | None = None,
    scene_weights: dict[str, float] | None = None,
    max_sec: float | None = None,
) -> tuple[list[SceneBreakdown], list[str]]:
    """确定性片长闸门：导演回喂多轮仍超预算时，代码直接砍。

    为什么必须有这一道：预算在提示词里写了、校验里也报了，但那些都只是「回喂批评」——
    模型可以不理，迭代用完照样放行（2026-11-12 孔乙己三次实测：45 / 39 / 53 镜，
    全部超 120 秒预算一倍以上）。超预算不只是节奏问题：每一镜都是一次真金白银的
    视频生成，53 镜意味着近三倍的算力与账户余额。批评管不住的数，代码来管。

    砍法（先便宜后疼）：
      1. 单镜时长封顶 CAP_SHOT_SEC——长镜头先瘦身；
         **但台词镜让路**：台词念不完的镜，砍到「念得完」为止（台词时长优先于
         节奏基线——2026-11-19 实测：25 字台词需要 6.5 秒，被砍到 6 秒就截断了，
         用户看片第一句就是「第一镜话说不完」）；
      2. 还超就删镜头。**按场分配预算删**（场权重 = 台本里该场的节拍数），
         优先删「壁纸镜头」（function 不在三工作里），同条件删时长最长的；
         每场至少留 MIN_SHOTS_PER_SCENE 镜，**「无台词」不再是删除理由**——
         没有台词不等于不重要（2026-11-19 实测《替身》：整场《偷偷的甜》6 个
         无台词动作镜被连根拔掉，观众看到的是「尝到甜味 → 直接和妻子喝咖啡」，
         故事断裂）；
      3. 删完修复 chain_from 悬空引用：指向被删 order 的改指向最近的保留前镜，
         没有前镜可指就断开接力（None）。
    返回 (压缩后的分镜, 人话说明列表)。调用方负责把说明拼进 summary。
    """
    notes: list[str] = []
    all_shots = [s for bd in breakdowns for s in bd.shots]
    if not all_shots:
        return breakdowns, notes
    dlg = shots_dialogue or {}
    weights = scene_weights or {}

    total = sum(max(0.0, s.duration_sec) for s in all_shots)

    # 1) 时长封顶（台词镜让路：封到「念得完」为止）
    #    注意：**片长没超预算时这一步也要做**——总时长 120 秒不等于每句台词
    #    都念得完（2026-11-19 实测：6 秒的镜念 25 字，片长没超，台词被截断）。
    capped = 0
    kept_long = 0
    for s in all_shots:
        if s.duration_sec <= CAP_SHOT_SEC:
            continue
        need = dialogue_need_sec(dlg.get(s.id))
        floor = min(max(CAP_SHOT_SEC, need), MAX_GENERATABLE_SEC)
        if s.duration_sec > floor:
            s.duration_sec = floor
            capped += 1
        else:
            kept_long += 1
    total = sum(max(0.0, s.duration_sec) for s in all_shots)
    if capped:
        notes.append(f"闸门：{capped} 个超长镜头已封顶 {CAP_SHOT_SEC:.0f} 秒")
    if kept_long:
        notes.append(
            f"闸门：{kept_long} 个带台词的镜头保留超过 {CAP_SHOT_SEC:.0f} 秒"
            "（台词念得完优先于节奏基线）"
        )

    # 1b) 台词镜即使没超 6 秒，也可能压根念不完（模型给得就短）→ 抬到念得完。
    #     这一步在封顶之后做，因为封顶可能又把长台词镜压回去了。
    stretched = _stretch_dialogue_shots(all_shots, dlg)
    if stretched:
        notes.append(f"闸门：{stretched} 个台词镜的时长已抬到「念得完」的下限")

    # 1c) 仍超预算：先把 4 秒以上的镜头压回节奏基线，再考虑删。
    #     2026-11-25 真实项目实测：预检 97 秒 / 23 镜，闸门直接按组删 9 镜
    #     压到 60.6 秒（过冲 16 秒），仙术奇观从 28 秒被削到 16.4 秒。
    #     先压时长能保住节拍与重点场；压完还不进预算才动删镜。
    trimmed = 0
    total = sum(max(0.0, s.duration_sec) for s in all_shots)
    if total > budget_sec:
        for s in all_shots:
            if s.duration_sec <= SOFT_SHOT_SEC:
                continue
            need = dialogue_need_sec(dlg.get(s.id))
            floor = max(SOFT_SHOT_SEC, min(need, MAX_GENERATABLE_SEC)) if need else SOFT_SHOT_SEC
            if s.duration_sec > floor:
                s.duration_sec = floor
                trimmed += 1
        if trimmed:
            total = sum(max(0.0, s.duration_sec) for s in all_shots)
            notes.append(
                f"闸门：{trimmed} 个 {SOFT_SHOT_SEC:.0f} 秒以上镜头先压到 "
                f"{SOFT_SHOT_SEC:.0f} 秒（保节拍，不删事件）"
            )

    total = sum(max(0.0, s.duration_sec) for s in all_shots)
    if total <= budget_sec:
        kept_all = list(all_shots)
        kept_orders_all = sorted({s.order for s in kept_all})
        kept_set_all = set(kept_orders_all)
        out_all: list[SceneBreakdown] = []
        for bd in breakdowns:
            bd.shots = sorted([s for s in bd.shots if s.order in kept_set_all],
                              key=lambda s: s.order)
            out_all.append(bd)
        return out_all, notes

    # 2) 删镜头直到进预算。**以生成单元为单位删**：同组机位是一段戏的多个视点，
    #    删半个组 = 毁整段戏（2026-11-12 PLAN-shot-group S1）。
    def unit_of(s: Shot) -> str:
        return s.group_id or f"__solo_{s.id}"

    def drop_priority(s: Shot) -> tuple:
        # 壁纸镜先删；同条件下时长长的先删（省得多）。**不再按「有无台词」排序**——
        # 无台词 ≠ 不重要（默片式动作戏全靠画面讲），按有无台词删会连根拔掉整场。
        wallpaper = 0 if s.function not in SHOT_FUNCTIONS else 1
        return (wallpaper, -s.duration_sec, s.order)

    def unit_priority(unit: list[Shot]) -> tuple:
        # 组内取最"可删"成员的分作为整组分
        return min(drop_priority(s) for s in unit)

    units: dict[str, list[Shot]] = {}
    for s in all_shots:
        units.setdefault(unit_of(s), []).append(s)
    kept_units: list[list[Shot]] = list(units.values())

    # 2-0) 保护镜：台词镜（对白的唯一载体）+ 每场最后一镜（场尾动作/收束）+
    #      第一场第一镜（钩子）。删镜不能先把这些删掉——2026-11-25 实测：
    #      冷开场两句台词和「穿墙成功/归宜洁持」都被按组删了，成片只剩画面。
    protected: set[str] = set()
    for bi, bd in enumerate(breakdowns):
        ordered = sorted(bd.shots, key=lambda s: s.order)
        if not ordered:
            continue
        protected.add(ordered[-1].id)
        if bi == 0:
            protected.add(ordered[0].id)
        for s in ordered:
            # 台词镜 + 不可逆动作镜都不能被当「可删动作」清掉：前者是台词的
            # 唯一载体，后者是剧情事件本身（撞墙/穿墙/变形/掷物化人）。
            if (s.dialogue_ref
                    or _KEY_ACTION_RE.search(f"{s.subject or ''} {s.action or ''}")
                    or _TIME_JUMP_RE.search(s.cut_reason or "")):
                protected.add(s.id)

    # 2a) 按场分配预算：场权重 = 台本里该场的节拍数（内容多的场多给时长）。
    #     没有权重就退回按镜头数平摊。
    scene_of_unit = {id(u): u[0].scene_id for u in kept_units}
    scene_ids = [bd.scene_id for bd in breakdowns]
    w = {sc: float(weights.get(sc, 0) or 0) for sc in scene_ids}
    if not any(v > 0 for v in w.values()):
        for u in kept_units:
            w[u[0].scene_id] = w.get(u[0].scene_id, 0) + 1
    w_total = sum(w.values()) or 1.0
    quota = {sc: budget_sec * w.get(sc, 0.0) / w_total for sc in scene_ids}

    def scene_duration(sc: str) -> float:
        return sum(s.duration_sec for u in kept_units for s in u if s.scene_id == sc)

    def total_duration() -> float:
        return sum(s.duration_sec for u in kept_units for s in u)

    def scene_shot_count(sc: str) -> int:
        # ⚠️ 别写成 sum(len(u) ... for s in u if ...)——那会给组内每个成员
        # 都计一次整组长度（2 镜的组被算成 4），保底检查全部失真
        # （2026-11-19 实测：《囚禁》2 镜一场被算成 4，remaining=2 通过保底，
        # 一刀整场删空）。
        return sum(1 for u in kept_units for s in u if s.scene_id == sc)

    dropped: list[Shot] = []
    # 删除单位是「生成单元」（组）：一个组可能含 2–4 个机位，一刀下去
    # shot_count 直减 2+，**必须按「删完之后剩几镜」判断保底**，而不是按
    # 「现在有几镜」——2026-11-19 重拆实测：《囚禁》2 镜恰是一个组，
    # 「2 > 保底 2」为假本不该动，2c 的「> 1」却放行了一刀两镜，整场删空。
    def remaining_after(sc: str, victim: list[Shot]) -> int:
        return scene_shot_count(sc) - len(victim)

    # 2b) 逐场削到配额：先削「配额最紧的场」（相对超得最多的），每场保底留
    #     MIN_SHOTS_PER_SCENE 镜，绝不把整场戏删空。
    #
    #     **别削过冲**：一刀删 8–12 秒，可能把 80 秒的片子直接砍到 60 秒。
    #     如果删掉这一组会跌破总时长地板（max(55, 目标×0.85)），就不删它，
    #     换更小的组；除非现在远超目标（>1.2×），那还是得先保总时长。
    from ..video.rhythm import EPISODE_MIN_SEC

    floor_total = max(EPISODE_MIN_SEC, budget_sec * 0.85)

    def floor_ok(unit: list[Shot]) -> bool:
        now = total_duration()
        return (now - sum(s.duration_sec for s in unit) >= floor_total
                or now > budget_sec * 1.2)

    def abs_floor_ok(unit: list[Shot]) -> bool:
        now = total_duration()
        return (now - sum(s.duration_sec for s in unit) >= EPISODE_MIN_SEC
                or now > budget_sec * 1.2)

    def has_protected(unit: list[Shot]) -> bool:
        return any(s.id in protected for s in unit)

    # 单场地板：任何一场都不许被削到目标的 75% 以下（至少 8 秒）。
    # 2026-11-25 实测：保护台词镜后，闸门转去削仙术场，28 秒的奇观只剩 13.9 秒。
    scene_floor = {sc: max(8.0, quota[sc] * 0.75) for sc in scene_ids}

    order_scenes = sorted(scene_ids, key=lambda sc: -(scene_duration(sc) - quota[sc]))
    for sc in order_scenes:
        while scene_duration(sc) > quota[sc]:
            cands = [u for u in kept_units if u[0].scene_id == sc]
            if not cands:
                break
            safe = [
                u for u in cands
                if floor_ok(u) and not has_protected(u)
                and scene_duration(sc) - sum(s.duration_sec for s in u) >= scene_floor[sc]
            ]
            if not safe:
                # 只剩台词/场尾等保护镜，或再删本场就跌破 75% 目标：
                # 总量还在单集上限内就停；超过上限才允许动保护镜/场地板。
                if max_sec is None or total_duration() <= max_sec:
                    break
                safe = [u for u in cands if floor_ok(u)]
            if not safe:
                break  # 再删就过冲到地板以下：这场到此为止
            victim = min(safe, key=unit_priority)
            if remaining_after(sc, victim) < MIN_SHOTS_PER_SCENE:
                break  # 再删就跌破保底：这场到此为止
            kept_units.remove(victim)
            dropped.extend(victim)

    # 2c) 还超预算：这次允许跌破保底，但**每场至少留 1 镜**（整场删空 =
    #     故事断裂，2026-11-19 实测），并在 notes 里如实说明「保底也保不住」。
    over_again = sum(
        max(0.0, s.duration_sec) for u in kept_units for s in u) > budget_sec
    if over_again:
        for sc in order_scenes:
            while total_duration() > budget_sec:
                cands = [u for u in kept_units if u[0].scene_id == sc]
                if not cands:
                    break
                safe = [u for u in cands if abs_floor_ok(u) and not has_protected(u)]
                if not safe:
                    if max_sec is not None and total_duration() > max_sec:
                        safe = [u for u in cands if abs_floor_ok(u)]
                    else:
                        break
                if not safe:
                    break  # 再删就跌破单集下限 55 秒：宁可超时，不把片子删没
                victim = min(safe, key=unit_priority)
                if remaining_after(sc, victim) < 1:
                    break
                kept_units.remove(victim)
                dropped.extend(victim)
    kept = [s for u in kept_units for s in u]

    if dropped:
        notes.append(
            f"闸门：仍超预算，删掉 {len(dropped)} 个镜头"
            f"（壁纸 {sum(1 for d in dropped if d.function not in SHOT_FUNCTIONS)} 个；"
            f"每场保底 {MIN_SHOTS_PER_SCENE} 镜，整场不删空），"
            f"压到 {sum(s.duration_sec for s in kept):.0f} 秒"
        )
    final_total = sum(s.duration_sec for s in kept)
    if final_total > budget_sec:
        notes.append(
            f"闸门：台词镜/场尾镜不删，各场到保底仍超预算"
            f"（{final_total:.0f} 秒 > {budget_sec:.0f} 秒）"
            "——宁可超目标，也不丢对白与收尾"
        )

    kept_orders = sorted({s.order for s in kept})
    kept_set = set(kept_orders)

    # 3) 重建各场的 shots 列表并修复悬空 chain_from
    kept_by_scene: dict[str, list[Shot]] = {}
    for s in kept:
        kept_by_scene.setdefault(s.scene_id, []).append(s)
    out: list[SceneBreakdown] = []
    repaired = 0
    for bd in breakdowns:
        shots = sorted(kept_by_scene.get(bd.scene_id, []), key=lambda s: s.order)
        for s in shots:
            if s.chain_from is not None and s.chain_from not in kept_set:
                earlier = [o for o in kept_orders if o < s.order]
                s.chain_from = earlier[-1] if earlier else None
                repaired += 1
        if not shots and bd.shots:
            continue  # 整场被删空的 breakdown 不再输出
        bd.shots = shots
        out.append(bd)
    if repaired:
        notes.append(f"闸门：修复 {repaired} 处悬空的接力引用")
    return out, notes


def _format_constraints(
    adaptation_type: str | None,
    visual_style: str | None,
    *,
    batch_scenes: int = 1,
    total_scenes: int = 1,
    script: Script | None = None,
    scene_ids: list[str] | None = None,
) -> list[str]:
    """把「类型节奏」与「画风」写成给导演的硬约束（拼在 user prompt 里）。

    2026-11-25（D-90）口径：短剧按「本集目标 55–95 秒 + 每场目标」写，
    不再用「每场 24 秒保底、宁多勿删」——后者会让 4 场的短片必然 96 秒起步。
    """
    from ..pipeline.visual_styles import get_visual_style
    from ..video.rhythm import normalize_format, rhythm_table

    fmt = normalize_format(adaptation_type)
    table = rhythm_table(fmt)
    spec = get_visual_style(visual_style)

    lines = [""]
    if fmt == "short_drama":
        if script is not None:
            _lo, target, _hi, episodes, targets = _runtime_targets(script, adaptation_type)
            ids = scene_ids or [sc.id for sc in script.scenes]
            batch_target = sum(targets.get(sid, 0.0) for sid in ids)
            beats = {sc.id: len(sc.beats) for sc in script.scenes}
            per_scene = "；".join(
                f"{sid} 约 {targets.get(sid, 0.0):.0f} 秒（{beats.get(sid, 0)} 拍）"
                for sid in ids
            )
            shot_lo = max(1, int(round(batch_target / table["medium"])))
            shot_hi = max(shot_lo, math.ceil(batch_target / table["fast"]))
            lines += [
                "【类型约束】短剧：横屏 16:9（默认，工作台可切竖屏）、每集 55–95 秒、前 3 秒必须抓住注意力。",
                f"【本集目标】{target:.0f} 秒 / {episodes} 集。"
                f"本批 {len(ids)} 场合计约 {batch_target:.0f} 秒：{per_scene}。",
                f"【镜头数】本批约 {shot_lo}–{shot_hi} 个镜头；单场不超过 ceil(本场目标÷3)+1。"
                "**目标不是下限**：把节拍拍完即可，不要为同一动作加第二个机位，不要用反应空镜凑时长。",
                "【覆盖律】每个节拍都要有镜头承载：动作给画面，对白给说话人。"
                "省时长靠合并重复机位/跳过过场，**不靠删 must_keep 事件**——删事件会把"
                "两个事件挤进一个镜头，视频模型做不完就会人物出画、动作不发生。",
                f"【节奏基线】短剧单镜 {table['fast']:.0f}–{table['slow']:.0f} 秒；多数 3–4 秒，"
                f"只有情绪转折或台词才给 {table['slow']:.0f} 秒。不要写 8 秒以上的镜头。",
                "【pacing 取值】没有明确理由一律写 fast；只有整场需要压抑或沉淀时才用 medium/slow。",
            ]
        else:
            share = max(batch_scenes, 1) * 18.0
            lines += [
                "【类型约束】短剧：横屏 16:9（默认，工作台可切竖屏）、每集 55–95 秒、前 3 秒必须抓住注意力。",
                f"【本批目标】这次要拆 {batch_scenes} 场，合计约 {share:.0f} 秒、"
                f"{max(1, int(share / 4))}–{max(1, int(share / 3))} 个镜头（全片 {total_scenes} 场）。",
                "【覆盖律】每个节拍都要有镜头承载；同一事件的重复机位要合并。",
                f"【节奏基线】短剧单镜 {table['fast']:.0f}–{table['slow']:.0f} 秒；多数 3–4 秒。",
            ]
    else:
        lines.append(f"【节奏基线】单镜建议 {table['fast']:.0f}–{table['slow']:.0f} 秒。")

    lines.append(f"【画风】{spec['label']}：{spec['render_note']}。")
    if spec["voice_pool"] == "anime":
        lines.append(
            "【画风对镜头的影响】二维/动画画面在大幅运镜时结构容易崩：优先固定机位、小幅推近、"
            "角色局部动作（走位、转身、抬手）；少用环绕、快速摇移与大幅度跟拍。"
        )
    lines.append(f"【画面里不要出现】{spec['negative']}。")
    return lines


def _coerce_float(v: Any) -> float | None:
    """宽松解析模型给的秒数：非数字/负数一律当「没给」。"""
    if v is None or v == "":
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f >= 0 else None

# 枚举容错：模型常给出非标准值（如 "push_in" / "close-up" / "OTS"）。
_SHOT_TYPES = {"extreme_wide", "wide", "medium", "close_up", "extreme_close_up", "over_shoulder", "pov"}
_CAMERA_TYPES = {"static", "pan", "tilt", "dolly", "tracking", "crane", "handheld", "zoom", "steady", "orbit"}
# 有实际位移/旋转的运镜（这些必须有 camera_path，否则模型只会瞎动）
_MOVING_CAMERA_TYPES = _CAMERA_TYPES - {"static"}
_CAMERA_SPEEDS = {"slow", "medium", "fast"}
_PACINGS = {"slow", "medium", "fast", "variable"}
_SHOT_ALIASES = {
    "wide_shot": "wide", "full": "wide", "full_shot": "wide", "wide_angle": "wide",
    "establishing": "wide", "establishing_shot": "wide", "long_shot": "wide",
    "medium_shot": "medium", "mid": "medium", "mid_shot": "medium",
    "closeup": "close_up", "close": "close_up", "reaction": "close_up", "insert": "close_up",
    "extreme_closeup": "extreme_close_up", "ecu": "extreme_close_up",
    "ots": "over_shoulder", "over_the_shoulder": "over_shoulder",
    "pov_shot": "pov", "first_person": "pov",
}
_CAMERA_ALIASES = {
    "push": "dolly", "push_in": "dolly", "pull": "dolly", "pull_out": "dolly",
    "dolly_in": "dolly", "dolly_out": "dolly", "track": "tracking", "follow": "tracking",
    "zoom_in": "zoom", "zoom_out": "zoom", "fixed": "static", "stable": "steady",
    "hand_held": "handheld", "handheld_camera": "handheld", "crane_up": "crane",
    "orbit_shot": "orbit", "arc": "orbit", "revolve": "orbit", "rotate_around": "orbit",
}


def _pick_enum(value: Any, allowed: set[str], aliases: dict[str, str], default: str) -> str:
    """把模型给的值规整到枚举内；不认识就用默认值兜底。"""
    v = str(value or "").strip().lower().replace(" ", "_").replace("-", "_")
    if v in allowed:
        return v
    return aliases.get(v, default)



def _critique_for(batch: list, critique: list[str]) -> list[str]:
    """挑出跟这批场景相关的批评条目。

    分批拆解时整片校验仍然做（跨场景的接力、重复构图要整体看），但回喂时
    只喂本批的——否则模型会去改自己这一批里根本没有的场景，越改越乱。
    """
    if not critique:
        return []
    ids = [sc.id for sc in batch]
    return [c for c in critique if any(i in c for i in ids)]


# 镜头组上限（一次生成 = 一个片段；MiniMax H3 单次生成 4-15s，见 D-46 / PLAN-shot-group）
# 2026-11-20：成员数 4 → 3（对齐即梦「一个片段 2–3 个分镜」：分镜多了，
# 单次生成的动作复杂度与时长都会失控；模型 2-3 个分镜一段时刚好）。
GROUP_MAX_SEC = 15.0
GROUP_MIN_SEC = 4.0
GROUP_MAX_MEMBERS = 3

# 硬切/转场断点：cut_reason 里出现这些词说明这是镜头语言的段落边界。
# cut_reason 描述的是「为什么切到本镜」——边界镜可以开新组（它之后的
# 同段镜头跟它是一段），但绝不并入前面那段。
_HARD_CUT_RE = re.compile(r"硬切|转场|闪回|插叙|hard\s*cut|flashback|match\s*cut", re.IGNORECASE)

# ---- 分镜粒度（2026-11-20 对齐即梦：一个小事件 = 一个分镜）----
#
# 分镜不再是「一整段戏」，而是**一个小事件**：一个主动作 + 两笔细节，
# 写成 2–3 个逗号级短语。相邻分镜成组打包成一次生成（= 片段）。
#
# 这条换掉的是旧口径「一镜演一整段戏、段数下限 3 段、上限 时长÷3」：
# 《替身v2》实测每镜平均 7.4 个逗号短语（≈8 个动作）挤在 4–6 秒里，
# 人物被挤出画外、动作根本没发生（004_017 只剩半张脸）。
MAX_PHRASES_PER_BEAT = 3
# 超过这个短语数就是「动作链过长」，由代码拆成相邻分镜（打回重写太贵）。
# 2026-12-26 从 5 收紧到 4：实测 4 秒 5 短语（冲→跃→扫→断→倒）仍被放过，
# 模型演不完；5 短语起直接拆成 2 段同组兄弟（各 2s，片长与花费不变）。
MAX_PHRASES_BEFORE_SPLIT = 4
# 拆出来的每个分镜的时长地板（秒，2026-11-20 真实数据回测定标）：
# 4-5 秒镜切 3 段 = 1.3-1.67 秒分镜，既演不成一件事、合计又 <4 秒
# 凑不成一次生成（auto_group 拒组 → 碎成撞厂商下限的孤儿单镜）。
# 2 秒地板让 4 秒镜最多切 2 段（合计恰 4 秒能成组）；撑不起的短镜不拆。
MIN_BEAT_SEC = 2.0
# 台词落点：分镜的动作里出现这些词，说明这一段就是「开口说话」的那段
_SPEECH_PHRASE_RE = re.compile(
    r"开口|说话|低声|轻声|开口问|应声|回答|念|喊|叫|问道|答道|开口道|轻声说"
)


def _split_phrases(action: str) -> list[str]:
    """把一段动作描述拆成逗号级短语（保留原文措辞，只切分界）。"""
    parts = [p.strip() for p in re.split(r"[；;，,。\n]+", action or "") if p.strip()]
    return [p for p in parts if len(p) >= 3]


def _renumber_shots(breakdowns: list[SceneBreakdown], start_order: int) -> int:
    """拆分之后重排 order / id / chain_from，返回下一个可用 order。

    拆出来的兄弟分镜共用同一个旧 order（order 是 id 的一部分
    ``shot_{scene}_{order:03d}``），不重排会出现重复 id；chain_from 指着
    「更早的 order」，也要跟着重映射（指向被拆镜的第一段）。
    """
    flat = [s for bd in breakdowns for s in bd.shots]
    ordered = sorted(flat, key=lambda s: (s.order, s.beat_index))
    old_orders = [s.order for s in ordered]
    old_to_new: dict[int, int] = {}
    for s, old in zip(ordered, old_orders, strict=True):
        if old not in old_to_new:
            old_to_new[old] = start_order      # 该旧 order 的第一段承接旧号
        s.order = start_order
        s.id = f"shot_{s.scene_id or 'scene_000'}_{start_order:03d}"
        start_order += 1
    for s, _old in zip(ordered, old_orders, strict=True):
        if s.chain_from is not None and s.chain_from in old_to_new:
            s.chain_from = old_to_new[s.chain_from]
    return start_order


def split_action_chains(breakdowns: list[SceneBreakdown]) -> int:
    """把动作链过长的分镜拆成相邻分镜（一个分镜 = 一个小事件）。

    2026-11-20《替身v2》实测：模型给的一镜平均 7.4 个逗号短语（≈8 个动作），
    挤在 4–6 秒里——视频模型做不完，人物直接被挤出画外（004_017 只剩半张脸），
    动作也没发生。旧的解法是「打回让模型重写」，那要烧一整轮导演调用，
    而且模型往往照旧写长（教了不做）。

    现在改成**确定性拆分**：
      · 短语数 ≤ MAX_PHRASES_BEFORE_SPLIT 的不动（正常分镜）；
      · 超了的按短语数切成若干段，每段一个分镜（一个主动作 + 两笔细节）；
      · **总时长守恒**：拆出来的分镜时长之和 ≈ 原时长（出片单位是「片段」，
        片段总时长不变 → 片长预算与花费都不变）；
      · 台词落在「含开口/说话字样」的那一段；没有就落在最后一段（此时
        片段开头就是台词，不会被片尾截断）；
      · 运镜只留给第一段（整段动作的运镜轨迹不可复制到每一段），
        后续段切成静态机位（片段内切镜）。

    返回拆出来的分镜数。
    """
    split_total = 0
    for bd in breakdowns:
        new_shots: list[Shot] = []
        for s in bd.shots:
            phrases = _split_phrases(s.action)
            if len(phrases) <= MAX_PHRASES_BEFORE_SPLIT:
                new_shots.append(s)
                continue
            # 切成若干段：每段最多 MAX_PHRASES_PER_BEAT 个短语
            chunks = [
                phrases[i:i + MAX_PHRASES_PER_BEAT]
                for i in range(0, len(phrases), MAX_PHRASES_PER_BEAT)
            ]
            # 段数受时长约束（2026-11-20 真实数据回测抓到的核心 bug）：
            # 一个 4-5 秒的镜切 3 段 = 每段 1.3-1.67 秒，既演不成一件事，
            # 三段合计又 <4 秒凑不成一次生成（auto_group 拒绝成组 → 碎成
            # 单镜孤儿，撞厂商单次生成 4 秒下限）。所以每段至少 MIN_BEAT_SEC
            # 秒；装不下就**按允许的段数重新均分短语**（尾合并会造出
            # [3,5] 的不均衡段，回测抓到）。
            max_chunks = max(1, int(s.duration_sec // MIN_BEAT_SEC))
            if len(chunks) > max_chunks:
                per_p = -(-len(phrases) // max_chunks)      # ceil 均分
                chunks = [phrases[i:i + per_p] for i in range(0, len(phrases), per_p)]
            n = len(chunks)
            if n <= 1:
                # 时长撑不起拆分（太短的镜）：不拆，整镜保留（哪怕动作略挤），
                # 强拆只会造出演不成的碎片——原样交给导演/闸门处理更诚实。
                new_shots.append(s)
                continue
            # 时长守恒：精确均分，最后一段吃余数（片段合计 = 原时长，
            # 拆链兄弟同组 → 片段 ≥4 秒能成组，花费与片长都不变）。
            per = s.duration_sec / n
            tail_sec = s.duration_sec - per * (n - 1)
            # 台词落点：含「开口/说话」的那一段，否则最后一段
            dlg_idx = n - 1
            for i, ch in enumerate(chunks):
                if any(_SPEECH_PHRASE_RE.search(p) for p in ch):
                    dlg_idx = i
                    break
            for i, ch in enumerate(chunks):
                clone = s.model_copy(deep=True)
                clone.action = "，".join(ch)
                clone.duration_sec = round(tail_sec if i == n - 1 else per, 2)
                clone.beat_index = i
                clone.beat_total = n
                # 运镜只给第一段：整段动作的运镜轨迹不能复制到每一段
                if i > 0:
                    clone.camera = clone.camera.model_copy(
                        update={"type": "static", "path": ""}
                    )
                # 末帧只对最后一段有意义（动作链的结束态）
                clone.final_frame = s.final_frame if i == n - 1 else ""
                # 台词只落在一段上（domain 侧同 ref 只认第一个，这里显式化）
                clone.dialogue_ref = s.dialogue_ref if i == dlg_idx else None
                # 接力只给第一段（后续是同一次生成内的切镜，不是接力）
                clone.chain_from = s.chain_from if i == 0 else None
                # 切点理由：第一段沿用原由，后面的说明是同一动作链的下一步
                clone.cut_reason = (
                    s.cut_reason if i == 0
                    else "同一动作链的下一步：动作单元切换"
                )
                new_shots.append(clone)
            split_total += n - 1
        bd.shots = new_shots
    return split_total


def _normalize_groups(breakdowns: list[SceneBreakdown]) -> None:
    """归一化导演给的 group_id：非法的组**降级为单镜**（拆键），而不是打回。

    规则（就地修改）：
      · 组键按 **(scene_id, group_id)** 认——两个场景复用同名组键时绝不
        合并（组=一次生成，跨场合并等于把两段不相邻的戏塞进同一次调用）；
      · 同组镜头必须在全局 order 上连续——被隔开的拆成两组；
      · 组总时长必须落在 [GROUP_MIN_SEC, GROUP_MAX_SEC]——超了从尾部拆
        新组，不足最小体量整组拆回单镜（旧行为只在校验器里报告：模型
        拿不到批评就没人管，短组照样混出片）；
      · 组成员 ≤ GROUP_MAX_MEMBERS；
      · group_index 按组内顺序重排 0..n-1；
      · 单成员组清空 group_id（等价单镜，下游按单镜走）。
    校验器随后只查「组是否自洽」，不再因为分组问题回喂重拆——分组是
    锦上添花，不值得烧一整轮导演调用来修格式。"""
    flat: list[Shot] = sorted((s for bd in breakdowns for s in bd.shots),
                              key=lambda s: s.order)
    # 按 (场景, group_id) 分桶（保序）：组键只在场景内唯一
    buckets: dict[tuple[str, str], list[Shot]] = {}
    for s in flat:
        if s.group_id:
            buckets.setdefault((s.scene_id, s.group_id), []).append(s)

    for (_scene_id, gid), members in list(buckets.items()):
        if len(members) < 2:
            for s in members:
                s.group_id = ""
                s.group_index = 0
            continue
        # 连续性检查 + 时长/人数上限：切成若干合法子组
        parts: list[list[Shot]] = [[members[0]]]
        for prev, cur in zip(members, members[1:], strict=False):
            same_run = cur.order == prev.order + 1
            fits = (sum(x.duration_sec for x in parts[-1]) + cur.duration_sec <= GROUP_MAX_SEC
                    and len(parts[-1]) < GROUP_MAX_MEMBERS)
            if same_run and fits:
                parts[-1].append(cur)
            else:
                parts.append([cur])
        for pi, part in enumerate(parts):
            total = sum(x.duration_sec for x in part)
            if len(part) < 2 or total < GROUP_MIN_SEC:
                sub_gid = ""  # 单成员 / 达不到一次生成的最小体量 → 拆回单镜
            elif pi == 0:
                sub_gid = gid
            else:
                sub_gid = f"{gid}-{pi}"
            for si, s in enumerate(part):
                s.group_id = sub_gid
                s.group_index = si if sub_gid else 0
    # 单成员子组清键
    for s in flat:
        if s.group_id:
            n = sum(1 for x in flat if x.group_id == s.group_id)
            if n < 2:
                s.group_id = ""
                s.group_index = 0


def auto_group_scene(breakdowns: list[SceneBreakdown]) -> tuple[int, int]:
    """确定性成组兜底（2026-11-13 默认值翻转）：同一场内相邻的孤立单镜，
    只要塞得进一次生成的预算（[4,15]s、≤4 员），就自动打包成组。

    为什么不能只靠 SKILL 教：实测 deepseek 拿到「连续戏默认成组」的新规则
    后仍几乎不标 group（一场只标过一组）——和运镜、台词同一个病：教了不做。
    同场相邻镜头本来就是同一时空，成组只会更好不会更坏：组内锚只写一遍、
    不漂移、声音跨切镜；唯一代价是组太大时单次生成的动作复杂度，人数/秒数
    上限已经卡死。跨场绝不合并（地点/时间必然跳变）。

    语义边界（2026-11-14 收紧，防止「同场相邻」吞掉不该拼的）——
      · chain_from 显式接力：组内机位无法各自带接力锚，必须独立成单镜；
      · reference_group 变化：环境锚不同（硬切到新地点），不跨锚打包；
      · subject 变化：主体切换/交替对白各自成单镜（DP 折叠的人物锚按镜
        走，但自动成组保守起见不跨主体）；
      · cut_reason 是硬切/转场/闪回类断点：边界镜开新段，不并入前段。
    返回 (新成组的格数, 组数)。
    """
    grouped = 0
    n_groups = 0
    for bd in breakdowns:
        got, groups = _auto_group_one_scene(bd)
        grouped += got
        n_groups += groups
    return grouped, n_groups


def _auto_group_one_scene(bd: SceneBreakdown) -> tuple[int, int]:
    """单场内的自动成组（auto_group_scene 的逐场实现，见其函数头注释）。"""
    grouped = 0
    n_groups = 0
    shots = sorted(bd.shots, key=lambda s: s.order)
    run: list[Shot] = []

    def _flush() -> None:
        # 达不到一次生成的最小体量就不成组（保持单镜，不硬凑短组）
        nonlocal grouped, n_groups, run
        if len(run) >= 2 and sum(x.duration_sec for x in run) >= GROUP_MIN_SEC:
            gid = f"g_auto_{bd.scene_id}_{run[0].order:03d}"
            for si, x in enumerate(run):
                x.group_id = gid
                x.group_index = si
            grouped += len(run)
            n_groups += 1
        run = []

    for s in shots + [None]:  # 哨兵收尾
        if s is None:
            _flush()
            continue
        # 硬边界：已属模型给的组——本镜必须独立，不开新 run
        if s.group_id:
            _flush()
            continue
        # 拆链头开新段（2026-11-20 真实数据回测抓到）：一个原分镜拆出的
        # 兄弟必须同段——但拆链头**继承了原镜的 chain_from**（接力锚锚定的
        # 正是这段的开头），旧判定把它当「显式接力必须独立成镜」拦成单镜，
        # 兄弟段没了头就各自碎成 1.3 秒的孤儿片段。接力硬边界只适用于
        # 非拆链的独立镜。
        if s.beat_total > 1 and s.beat_index == 0:
            _flush()
            run = [s]
            continue
        # 硬边界：显式接力锚——本镜必须独立，不开新 run
        if s.chain_from is not None:
            _flush()
            continue
        # 软边界：不并入当前 run，但可以自己开新段（它之后的同段镜头跟它）
        soft_break = (
            bool(_HARD_CUT_RE.search(str(s.cut_reason or "")))
            or (run and s.reference_group != run[0].reference_group)
            or (run and str(s.subject or "").strip()
                != str(run[0].subject or "").strip())
        )
        if soft_break:
            _flush()
            run = [s]
            continue
        fits = (sum(x.duration_sec for x in run) + s.duration_sec <= GROUP_MAX_SEC
                and len(run) < GROUP_MAX_MEMBERS)
        if fits:
            run.append(s)
            continue
        _flush()
        run = [s]
    return grouped, n_groups



class DirectorAgent(CrewAgent):
    """导演 Agent：将剧本拆解为镜头方案。"""

    name = "director"
    label = "导演"
    emoji = "🎬"
    # 最近一次拆解的底层死因（网络/欠费等），随 summary 带出给 evals 分类用。
    _last_error: str | None = None

    def run(
        self,
        script: Script,
        *,
        scene_ids: list[str] | None = None,
        adaptation_type: str | None = None,
        visual_style: str | None = None,
        on_progress: Callable[[str], None] | None = None,
        **kwargs: Any,
    ) -> CrewTaskResult:
        """执行场景拆解。

        Args:
            script: 完整剧本。
            scene_ids: 指定要拆解的场景 ID 列表；None = 全部。
            adaptation_type: 改编类型。短剧的默认 pacing 是 fast——短视频时代
                的注意力只给开头三秒，不能用电影的 medium 起步。
            visual_style: 画风（realistic/anime/3d/ink）。它不改节奏，只改镜头
                语法：二维画面的结构在大幅运镜时容易崩，提示词里要收着写。

        Returns:
            CrewTaskResult.data = list[SceneBreakdown]
        """
        if not self.llm.available:
            return self._fallback(script, scene_ids)

        # 筛选目标场景
        targets = script.scenes
        if scene_ids:
            targets = [sc for sc in script.scenes if sc.id in scene_ids]

        if not targets:
            return CrewTaskResult(success=False, summary="没有找到目标场景")

        def report(message: str) -> None:
            if on_progress:
                try:
                    on_progress(message)
                except Exception:  # noqa: BLE001  进度上报失败不能拖垮拆解
                    log.debug("导演进度上报失败", exc_info=True)

        report(f"准备拆解 {len(targets)} 个场景")
        default_pacing = _default_pacing(adaptation_type)
        # D-90：目标带与每场目标一次算清；校验/闸门/分集都用同一把尺子。
        band_lo, band_target, band_hi, episodes, scene_targets = _runtime_targets(
            script, adaptation_type)

        # 分批拆解：一次输出整部戏的分镜 JSON 会超模型单次输出上限，被截断后
        # JSON 不闭合、解析必失败（2026-11-01 实测：7 场戏整拆时截断在 scene_001
        # 中途）。按场分批后每批只输出 2–3 场，长度可控；校验与回喂仍按全片做。
        batches = [targets[i:i + MAX_SCENES_PER_BATCH]
                   for i in range(0, len(targets), MAX_SCENES_PER_BATCH)]

        critique: list[str] = []
        last: list[SceneBreakdown] = []
        for _ in range(MAX_DESIGN_ITERATIONS):
            breakdowns: list[SceneBreakdown] = []
            order = 0
            for batch in batches:
                report("设计镜头：" + "、".join(sc.title for sc in batch))
                bds, order = self._design_batch(
                    script, batch, adaptation_type, visual_style,
                    default_pacing, order,
                    # 只把与本批相关的批评回喂：跨批的批评会让模型分心去改别的场。
                    critique=_critique_for(batch, critique),
                )
                if bds is None:
                    why = f"（{self._last_error}）" if self._last_error else ""
                    return CrewTaskResult(
                        success=False,
                        summary=f"导演工作失败：{'、'.join(sc.id for sc in batch)} 拆解失败{why}",
                        errors=critique,
                    )
                breakdowns.extend(bds)
            last = breakdowns
            # 台词认领先做确定性兜底：无效 ref 指向 action beat / 没认领的台词，
            # 校验层回喂三轮也可能不改；不修的话闸门认不到这句，镜头就不会被拉长。
            fixed = repair_dialogue_claims(script, breakdowns)
            if fixed:
                log.info("导演拆解：闸门前修复 %d 处台词认领", fixed)
            report("连续性校验")
            critique = self._validate_continuity(
                breakdowns, script,
                budget_sec=band_target, min_sec=band_lo, max_sec=band_hi,
                scene_targets=scene_targets,
            )
            if critique:
                report(f"校验发现 {len(critique)} 处问题，准备修正重拆")
            if not critique:
                # 校验通过也要过确定性闸门：闸门按「目标」而不是「上限」收——
                # 多出来的秒数就是多出来的成本与拖沓。
                report("时长与运镜校准")
                _, min_notes = enforce_min_shot_duration(breakdowns)
                gated, notes = enforce_duration_budget(
                    breakdowns, band_target,
                    shots_dialogue=dialogue_map_for(script, breakdowns),
                    scene_weights=scene_targets, max_sec=band_hi,
                )
                notes = min_notes + notes
                gated, motion_notes = enforce_motion_ratio(gated)
                notes.extend(motion_notes)
                gated, type_notes = enforce_shot_type_mix(gated)
                notes.extend(type_notes)
                gated, action_notes = enforce_action_floor(gated)
                notes.extend(action_notes)
                gated, detail_notes = enforce_detail_floor(gated, script)
                notes.extend(detail_notes)
                # 闸门可能把漏认领的台词镜删掉；删完再补一次，保证每句都有镜头。
                patched = repair_dialogue_claims(script, gated)
                if patched:
                    notes.append(f"闸门后补录/修复 {patched} 处台词认领")
                restretched, added = stretch_dialogue_after_gate(script, gated)
                if restretched:
                    notes.append(
                        f"闸门：删镜后 {restretched} 个台词镜再抬到念得完（+{added:.1f} 秒）")
                summary = (
                    f"导演完成 {len(gated)} 个场景的镜头拆解，"
                    f"共 {sum(len(b.shots) for b in gated)} 个镜头"
                )
                if notes:
                    summary += "；" + "；".join(notes)
                loc_fixed = refine_shot_locations(script, gated)
                if loc_fixed:
                    summary += f"；地点细化 {loc_fixed} 镜"
                assign_episodes(gated, script)
                return CrewTaskResult(data=gated, summary=summary)

        # 迭代用完仍不合格：批评可以不理，预算不能不理——钱是硬约束。
        report("连续性校验仍有遗留，做预算与运镜兜底")
        _, min_notes = enforce_min_shot_duration(last)
        gated, notes = enforce_duration_budget(
            last, band_target,
            shots_dialogue=dialogue_map_for(script, last),
            scene_weights=scene_targets, max_sec=band_hi,
        )
        notes = min_notes + notes
        # 运镜是导演语言不是可选项：批评回喂不理的，代码兜底（5.44 同款纪律）。
        gated, motion_notes = enforce_motion_ratio(gated)
        notes.extend(motion_notes)
        gated, type_notes = enforce_shot_type_mix(gated)
        notes.extend(type_notes)
        gated, action_notes = enforce_action_floor(gated)
        notes.extend(action_notes)
        gated, detail_notes = enforce_detail_floor(gated, script)
        notes.extend(detail_notes)
        patched = repair_dialogue_claims(script, gated)
        if patched:
            notes.append(f"闸门后补录/修复 {patched} 处台词认领")
        restretched, added = stretch_dialogue_after_gate(script, gated)
        if restretched:
            notes.append(
                f"闸门：删镜后 {restretched} 个台词镜再抬到念得完（+{added:.1f} 秒）")
        total = sum(len(b.shots) for b in gated) if gated else 0
        summary = f"导演完成拆解（共 {total} 镜）"
        if notes:
            summary += "；" + "；".join(notes)
        if critique:
            summary += f"，但连续性校验仍待完善：{critique[0]}"
        loc_fixed = refine_shot_locations(script, gated)
        if loc_fixed:
            summary += f"；地点细化 {loc_fixed} 镜"
        assign_episodes(gated, script)
        return CrewTaskResult(data=gated, summary=summary, errors=critique)

    def _design_batch(
        self,
        script: Script,
        targets: list,
        adaptation_type: str | None,
        visual_style: str | None,
        default_pacing: str,
        start_order: int,
        *,
        critique: list[str] | None = None,
    ) -> tuple[list[SceneBreakdown] | None, int]:
        """拆一批场景，返回 (分镜列表, 下一个可用全局 order)。失败返回 (None, start_order)。"""
        user_prompt = self._build_prompt(script, targets, adaptation_type, visual_style)
        if critique:
            # 一次只回喂最要紧的几条：把十几条批评一起丢回去，模型会顾此失彼、
            # 越改越散（2026-10-31 实测：11 条全给时，问题从 2 个涨到 7 个）。
            shown = critique[:MAX_CRITIQUE_SHOWN]
            more = "" if len(critique) <= len(shown) else f"（另有 {len(critique) - len(shown)} 条次要问题，下一轮再说）"
            user_prompt += (
                f"\n\n上一版分镜的连续性校验发现 {len(critique)} 个问题{more}。"
                "先只改下面这几条，其余部分保持不动，改完重新输出完整 JSON：\n"
                + "\n".join(f"- {c}" for c in shown)
            )
        try:
            raw = self._invoke_json(director_system(), user_prompt)
            breakdowns = self._parse_breakdowns(
                raw, default_pacing=default_pacing, start_order=start_order,
            )
        except Exception as e:  # noqa: BLE001
            # 死因必须带出去（2026-11-13 eval 误判复盘）：402 欠费被吞成
            # 「拆解失败」后，evals 把基础设施故障判成规则稳定缺陷——
            # 排查方向整个被带偏。上层 summary 拼这条原文，_classify_block
            # 的 marker（402/insufficient balance）才够得着。
            log.warning("导演拆解失败（%s）：%s", "、".join(sc.id for sc in targets), e)
            self._last_error = f"{type(e).__name__}: {e}"[:200]
            return None, start_order

        # 截断救援后可能少几个场景：把没拆出来的单独补拆（一次一场，输出够短），
        # 别让「差一场」把整批判成失败。0 镜的场景同样算没拆出来。
        got = {b.scene_id for b in breakdowns if b.shots}
        missing = [sc for sc in targets if sc.id not in got]
        if missing and len(targets) > 1:
            for sc in missing:
                more, start_order = self._design_batch(
                    script, [sc], adaptation_type, visual_style, default_pacing, start_order,
                )
                if more:
                    breakdowns.extend(more)
                else:
                    log.warning("场景 %s 单独补拆仍失败", sc.id)
                    return None, start_order

        return breakdowns, start_order + sum(len(b.shots) for b in breakdowns)

    def _validate_continuity(
        self, breakdowns: list[SceneBreakdown], script: Script | None = None,
        *, budget_sec: float | None = None, min_sec: float | None = None,
        max_sec: float | None = None, scene_targets: dict[str, float] | None = None,
    ) -> list[str]:
        """确定性校验分镜（不靠固定镜头数，只查结构自洽、生成器可行性与戏剧结构）。

        检查项：
          1. 同场景多镜必须指定 reference_group，才能共享环境参考图；
          2. chain_from 只能接力到更早的镜头（不悬空、不自指、不向后指）；
          3. 单镜时长必须落在目标模型单次生成的可行区间（默认 4–15 秒）；
          4. 非首镜必须填写 cut_reason（写不出切镜理由就该合并）；
          5. 相邻镜头不应是同一个人的重复面部特写（AI 视频里最伤的重复切镜）；
          6. 运动镜头必须写 camera_path——写不出轨迹，模型就会自己乱动；
          6b.动作密度：一镜塞不下超过「时长 ÷ 3（最少 3 段）」个身体动作（action_budget 实测算法）；
          6c.一镜一说话人：同镜挤进多个对白角色，观众分不清是谁在说；
          6d.对白要有归处：每段对话都必须被某个镜头用 dialogue_ref 认领；
          7-10. 戏剧结构审计（先戏剧，后语法）：三工作 function、最终画面 final_frame、
             细节律三细节、场景五锚点——由 dramaturgy.audit_breakdowns 提供。
        """
        issues: list[str] = []
        all_orders = {s.order for bd in breakdowns for s in bd.shots}
        scene_of = {sc.id: sc for sc in (script.scenes if script else [])}
        char_of = {c.id: c.name for c in (script.characters if script else [])}

        # 0) 目标带（D-90）：短剧 55–95 秒/集，目标不是「上限 ×1.5」。
        #    旧口径只拦 1.5 倍，337 字 / 108.5 秒这种拖沓方案会直接放行；
        #    现在超目标就要求压回：合并重复机位、跳过过场、把反应空镜并进动作镜，
        #    但**不删 must_keep 事件**。
        total = sum(max(0.0, s.duration_sec) for bd in breakdowns for s in bd.shots)
        n_all_shots = sum(len(bd.shots) for bd in breakdowns)
        if max_sec is not None and total > max_sec:
            issues.append(
                f"整片总时长 {total:.0f} 秒、共 {n_all_shots} 个镜头，超出本集上限 {max_sec:.0f} 秒"
                f"（目标 {budget_sec or max_sec:.0f} 秒）。**不要删 must_keep 事件**："
                "合并同一事件的重复机位、跳过纯过场、把反应空镜并进动作镜，"
                "多数分镜压到 3–4 秒；每个节拍仍要有镜头承载。"
            )
        elif min_sec is not None and total < min_sec and total > 0:
            issues.append(
                f"整片总时长只有 {total:.0f} 秒，低于本集下限 {min_sec:.0f} 秒："
                "可能漏拍了节拍或把事件挤进了一个镜头。给关键转折/人物反应补足镜头。"
            )

        # 0a) 每场目标：与段落决策/内容权重算出的目标比，±25% 以内。
        if scene_targets:
            for bd in breakdowns:
                target = scene_targets.get(bd.scene_id)
                if not target or target <= 0:
                    continue
                actual = sum(max(0.0, s.duration_sec) for s in bd.shots)
                if not (target * 0.75 <= actual <= target * 1.25):
                    issues.append(
                        f"{bd.scene_id} 实际 {actual:.0f} 秒，偏离本场目标 {target:.0f} 秒超过 25%："
                        "按「目标秒数 × 每拍一镜」重排，不要靠加反应镜头凑时长。"
                    )
                max_shots = math.ceil(target / 3) + 1
                if len(bd.shots) > max_shots:
                    issues.append(
                        f"{bd.scene_id} 拆了 {len(bd.shots)} 镜，超过本场目标 {target:.0f} 秒的"
                        f"镜头上限 {max_shots}：先合并同一事件的重复机位与纯反应空镜。"
                    )

        # 首镜钩子不做硬校验：一个静止的强画面（额头大包/一墙之隔）也可以是钩子，
        # 用「必须有位移」去卡会把合法的冷开场打回。钩子由剧本层的
        # _check_hook + 段落决策的 hook 字段负责，导演侧只在 probe 里观察。

        # 0b) 镜头语言多样性：模型会躺在「特写+固定机位」的安全区里——
        #     2026-11-12 孔乙己 v2 实测：25 镜里 11 个 close_up、0 个运动镜头
        #     （25/25 static），用户观感「全部正脸怼脸拍、运镜怪」。
        #     景别与运镜是导演的语言，不是防错成本——这里用确定性阈值逼一把。
        all_shots = [s for bd in breakdowns for s in bd.shots]
        n_all = len(all_shots)
        if n_all >= 6:
            n_close = sum(1 for s in all_shots
                          if s.shot_type in ("close_up", "extreme_close_up"))
            n_static = sum(1 for s in all_shots
                           if (s.camera.type or "static") in ("static", "steady", ""))
            n_wide = sum(1 for s in all_shots
                         if s.shot_type in ("extreme_wide", "wide"))
            if n_close / n_all > 0.4:
                issues.append(
                    f"特写占比 {n_close}/{n_all}（>40%）：面部特写是 AI 畸变最高发景别，"
                    "而且全片怼脸会看疲劳。把没有情绪转折的对话特写改成 medium 或 "
                    "over_shoulder（过肩镜头天然带空间关系），"
                    "close_up/extreme_close_up 只留给情绪顶点与关键道具。"
                )
            if n_static / n_all > 0.75:
                issues.append(
                    f"固定机位占比 {n_static}/{n_all}（>75%）：镜头不动=摄影机不存在。"
                    "逐镜重想一遍：这一镜在讲什么？逼近内心用缓推、揭示处境用拉远、"
                    "交代空间用平移/轻摇——对峙与凝固可以留静态，但全片静态不是选择是躺平。"
                    "改的每镜写 camera_path 起止，一镜只一种运镜。"
                )
            if n_wide == 0:
                issues.append(
                    "全片没有一个 wide/extreme_wide：场景空间从未交代，观众不知道人在哪。"
                    "每场的第一镜优先用 wide 或 medium 建立空间，再进近景。"
                )
        # 0c) 镜头组自洽（normalize 已保证，这里是第二只眼：防外部数据绕过归一化）
        # 组键按 (scene_id, group_id) 认，与归一化/生成单元折叠同口径。
        by_gid: dict[tuple[str, str], list[Shot]] = {}
        for s in all_shots:
            if s.group_id:
                by_gid.setdefault((s.scene_id, s.group_id), []).append(s)
        for (_scene_id, gid), members in by_gid.items():
            members.sort(key=lambda x: x.order)
            g_total = sum(x.duration_sec for x in members)
            if len(members) < 2:
                issues.append(f"镜头组 {gid} 只有一个成员（应拆回单镜）")
            elif any(b.order != a.order + 1
                     for a, b in zip(members, members[1:], strict=False)):
                issues.append(f"镜头组 {gid} 的成员 order 不连续（组=一次生成，必须相邻）")
            elif not (GROUP_MIN_SEC <= g_total <= GROUP_MAX_SEC):
                issues.append(
                    f"镜头组 {gid} 总时长 {g_total:.0f}s 超出一次生成区间 "
                    f"[{GROUP_MIN_SEC:.0f}, {GROUP_MAX_SEC:.0f}]s")
            elif [x.group_index for x in members] != list(range(len(members))):
                issues.append(f"镜头组 {gid} 的 group_index 不是 0..n-1 连续序号")

        for bd in breakdowns:
            scene_shots = sorted(bd.shots, key=lambda s: s.order)
            scene = scene_of.get(bd.scene_id)
            scene_beats = scene.beats if scene else []
            # 按 dialogue_ref 的分界点把台词切到各镜（不是按「整段对话」分，
            # 否则一段甲乙对话会把两个人的台词都算进每一镜）
            shots_dialogue = assign_dialogue_ranges(scene_shots, scene_beats)
            groups = {s.reference_group for s in scene_shots if s.reference_group}
            if len(scene_shots) > 1 and not groups:
                issues.append(
                    f"场景 {bd.scene_id} 有 {len(scene_shots)} 个镜头但都没有 reference_group，"
                    "请给同场景镜头统一分组（硬切新地点可另起分组）以共享环境参考图"
                )
            # 6d) 每句台词（含内心 OS）都必须落在某个镜头的范围里，否则配音时无处安放
            dialogue_lines = [b for b in scene_beats
                              if b.type in ("dialogue", "os") and (b.line or "").strip()]
            assigned = {b.id for beats in shots_dialogue.values() for b in beats}
            missing = [b for b in dialogue_lines if b.id not in assigned]
            if missing:
                preview = "、".join(f"「{(b.line or '').strip()[:10]}」" for b in missing[:2])
                issues.append(
                    f"场景 {bd.scene_id} 里有 {len(missing)} 句台词没有任何镜头认领"
                    f"（{preview} 等）：每句台词都要落在某个镜头的 dialogue_ref 范围里，"
                    "否则配音时它无处安放，会落到画面完全不相关的镜头上，观众听到声音却看不到人在说"
                )
            # 6e) dialogue_ref 必须指向本场真实存在的对白节拍
            # 这一条过去只查正向（台词有没有镜头认领），没查反向（镜头标的 ref 是不是真的），
            # 所以模型能一路绿灯地编 id。配音按 ref 找台词找不到 → 那句台词凭空消失，
            # 或者落到别的镜头上——观众听到声音却看不到人在说。
            dialogue_ids = {b.id for b in dialogue_lines}
            beat_type = {b.id: b.type for b in scene_beats}
            for s in scene_shots:
                ref = str(s.dialogue_ref or "").strip()
                if not ref or ref in dialogue_ids:
                    continue
                if ref in beat_type:
                    issues.append(
                        f"镜头 {s.id} 的 dialogue_ref={ref} 指向的是「{beat_type[ref]}」节拍，"
                        "不是对白节拍：dialogue_ref 只能填本场 [对白 beat_xxx] 里的 id"
                    )
                else:
                    issues.append(
                        f"镜头 {s.id} 的 dialogue_ref={ref} 在剧本里不存在：只能照抄本场"
                        "「节拍」清单里 [对白 beat_xxx] 的 id，不要自己拼新 id"
                        "（拼出来的 id 找不到台词，配音会静默跳过）"
                    )
            prev = None
            for s in scene_shots:
                # 3) 时长：生成单位是「片段」（组），不是单个分镜
                #    2026-11-20 起分镜可以短到 2 秒（一个小事件的一个机位），
                #    但**独立成片段的分镜**仍必须落在 4–15 秒（厂商下限 4 秒）。
                if not s.group_id and (s.duration_sec < 4.0 or s.duration_sec > 15.0):
                    issues.append(
                        f"镜头 {s.id} 的时长 {s.duration_sec}s 超出生成器可行区间（4–15 秒），请调整"
                    )
                # 6b) 动作密度：过载不再打回，由代码拆分（2026-11-20）
                #     旧口径是「段数 > 时长÷3 → 打回让模型重写」。实测那是治标：
                #     模型照旧写长（教了不做），而打回要烧一整轮导演调用。
                #     现在过载的分镜由 split_action_chains 就地拆成相邻分镜，
                #     所以这里不再报问题（报了也是白烧一轮）。
                # 6b-) 动作下限：只拦「短 + 全是微动作」这一种——
                #     静态机位 + 一个微动作 = 模型把它循环播放（2026-11-12 v3
                #     实测「83 秒重复一个动作」）。新粒度下一个分镜本就可以
                #     只写一件事，所以不再要求「≥3 段」，只要求「有一段位移级
                #     大动作」——除非它短到只有一两句。
                phrases = count_action_phrases(s.action)
                if phrases <= 2 and not _MOVEMENT_RE.search(s.action or ""):
                    issues.append(
                        f"镜头 {s.id} 的 action 只有 {phrases} 句且全是面部/手指微动："
                        "视频模型会把它循环播放，观众看到的就是 PPT。给这一镜一条"
                        "动作弧线：起（位移级动作，如起身/绕过柜台/俯身去拿）→"
                        "过（接触或反应）→ 落（final_frame 的结束态）。"
                        "情绪要翻译成位移：不是「他在生气」，是「他把碗顿在柜台上，半碗酒溅出来」。"
                    )
                # 6c) 一镜一说话人 + 台词要念得完
                seg = shots_dialogue.get(s.id) or []
                if seg:
                    speakers: list[str] = []
                    for b in seg:
                        name = char_of.get(b.speaker or "", b.speaker or "")
                        if (b.line or "").strip() and name and name not in speakers:
                            speakers.append(name)
                    if len(speakers) > 1:
                        issues.append(
                            f"镜头 {s.id} 里挤了 {len(speakers)} 个说话人（{'、'.join(speakers)}）："
                            "AI 生成没有口型同步，多人同镜说话，观众根本分不清是谁在说。"
                            "请按说话人拆镜（一人一镜），或让旁人只做身体反应、不说话"
                        )
                    chars = sum(len((b.line or "").strip()) for b in seg)
                    need = dialogue_need_sec(seg)
                    if chars and s.duration_sec < need:
                        issues.append(
                            f"镜头 {s.id} 有 {chars} 字台词，按每秒 {CHARS_PER_SEC:.0f} 字至少要 "
                            f"{need:.1f} 秒才念得完，当前只有 {s.duration_sec:.0f} 秒："
                            "请延长时长或把这句台词移到别的镜头"
                        )
                # 6) 运动镜头必须有运镜轨迹（固定机位不需要）
                if s.camera.type in _MOVING_CAMERA_TYPES and not s.camera.path.strip():
                    issues.append(
                        f"镜头 {s.id} 用了 {s.camera.type} 运镜却没有写 camera_path："
                        "请写清镜头从哪出发、到哪停下、相对主体的距离与机位高度怎么变，"
                        "写不出来就改成 static"
                    )
                # 4) 非首镜要说明为什么必须切
                if prev is not None and not str(s.cut_reason or "").strip():
                    issues.append(
                        f"镜头 {s.id} 没有填写 cut_reason：只有时间跳变/地点切换/无可回避的戏剧切口才允许切镜，"
                        "否则请合并进上一个镜头"
                    )
                # 5) 相邻重复镜：同主体 + 同动作 + 同机位 = 没有新信息的一刀
                if prev is not None and s.subject.strip() and s.subject.strip() == str(prev.subject).strip():
                    same_action = (s.action or "").strip() == (prev.action or "").strip() and bool(s.action)
                    same_cam = (s.camera.type or "") == (prev.camera.type or "")
                    if same_action and same_cam:
                        issues.append(
                            f"镜头 {s.id} 与上一镜同主体、同动作、同机位（{s.subject}）："
                            "这一刀没有新信息，必须合并；要换视角就换景别或机位，别重复同一画面"
                        )
                    else:
                        issues.append(
                            f"镜头 {s.id} 与上一镜是同一主体（{s.subject}）的重复特写，"
                            "除非有强戏剧理由，否则合并成一个镜头"
                        )
                # 2) 接力只能指向更早的镜头
                if s.chain_from is not None:
                    if s.chain_from not in all_orders:
                        issues.append(f"镜头 {s.id} 的 chain_from={s.chain_from} 指向不存在的镜头")
                    elif s.chain_from >= s.order:
                        issues.append(f"镜头 {s.id} 的 chain_from={s.chain_from} 不是前序镜头，首帧无法接力（只能链到更早的镜头）")
                prev = s
        # 7-10) 戏剧结构审计：三工作 / 最终画面 / 三细节 / 五锚点（先戏剧，后语法）
        issues.extend(audit_breakdowns(breakdowns))
        return issues

    def _build_prompt(
        self,
        script: Script,
        targets: list,
        adaptation_type: str | None = None,
        visual_style: str | None = None,
    ) -> str:
        char_map = {c.id: c.name for c in script.characters}
        loc_map = {loc.id: loc.name for loc in script.locations}

        parts = [
            f"剧本：《{script.title}》",
            f"梗概：{script.logline}",
            f"主题：{'、'.join(script.themes)}",
            f"人物：{'、'.join(c.name + '(' + (c.role or '未定') + ')' for c in script.characters)}",
        ]
        parts.extend(_format_constraints(
            adaptation_type, visual_style,
            batch_scenes=len(targets), total_scenes=max(1, len(script.scenes)),
            script=script, scene_ids=[sc.id for sc in targets],
        ))
        parts.extend(["", "请为以下场景设计镜头方案："])

        for sc in targets:
            loc_name = loc_map.get(sc.location_id, sc.location_id)
            char_names = "、".join(char_map.get(cid, cid) for cid in sc.characters)
            parts.append(f"\n--- {sc.id} {sc.title} ---")
            parts.append(f"地点：{loc_name}　时间：{sc.time or '未定'}")
            parts.append(f"人物：{char_names}")
            parts.append(f"目的：{sc.purpose}")
            parts.append(f"冲突：{sc.conflict}")

            if sc.entry_state:
                parts.append(f"入口状态：{sc.entry_state}")
            if sc.exit_state:
                parts.append(f"出口状态：{sc.exit_state}")

            parts.append("节拍：")
            for b in sc.beats:
                # **必须带 beat id**：dialogue_ref 要引用它。不带 id 时模型只能自己拼一个
                # （实测 35 个引用里 28 个是编的，如 beat_003_dlg_001），配音照常配、
                # 画面照常生成，两条线永不交汇——「台词硬塞」的根源就在这里。
                if b.type == "action":
                    parts.append(f"  [动作 {b.id}] {b.text}")
                elif b.type == "dialogue":
                    name = char_map.get(b.speaker, b.speaker) if b.speaker else "?"
                    emo = f"（{b.emotion}）" if b.emotion else ""
                    parts.append(f"  [对白 {b.id}] {name}{emo}：{b.line}")
                elif b.type == "os":
                    # 内心独白也要能认领：不写出来，导演就永远不给它镜头（2026-11-26
                    # 复查：6 条 OS 全丢）。画面可以是任意承载人物的镜头，声音走画外。
                    name = char_map.get(b.speaker, b.speaker) if b.speaker else "?"
                    parts.append(f"  [内心OS {b.id}] {name}：{b.line}")
                elif b.type == "cue":
                    parts.append(f"  [提示 {b.id}] {b.text}")

        return "\n".join(parts)

    def _parse_breakdowns(
        self, raw: Any, *, default_pacing: str = "medium", start_order: int = 0,
    ) -> list[SceneBreakdown]:
        """将 LLM JSON 输出解析为 SceneBreakdown 列表。

        模型给的是「场景内局部 order」（每场都从 0 开始），而接力/参考逻辑需要
        全片唯一的全局 order。这里统一重编号，并把 chain_from 从局部编号映射到全局。

        ``start_order``：分批拆解时，这一批镜头在整部片里的起始编号——否则每批
        都从 0 开始，合并后会出现大量重复 order。
        """
        if isinstance(raw, dict):
            raw = [raw]
        if not isinstance(raw, list):
            raise ValueError(f"期望数组，得到 {type(raw)}")

        breakdowns: list[SceneBreakdown] = []
        next_order = start_order
        for item in raw:
            scene_id = item.get("scene_id", "")
            shots_in = sorted(item.get("shots", []), key=lambda x: x.get("order", 0))

            # 第一遍：局部 order -> 全局 order
            local_to_global: dict[Any, int] = {}
            for idx, s in enumerate(shots_in):
                local_to_global[s.get("order", idx)] = next_order
                next_order += 1

            # 第二遍：构造 Shot，chain_from 映射到全局编号
            shots: list[Shot] = []
            for idx, s in enumerate(shots_in):
                direction = str(s.get("camera_direction") or "").strip() or None
                cam = CameraMovement(
                    type=_pick_enum(s.get("camera_type"), _CAMERA_TYPES, _CAMERA_ALIASES, "static"),
                    direction=direction,
                    speed=_pick_enum(s.get("camera_speed"), _CAMERA_SPEEDS, {}, "medium"),
                    path=str(s.get("camera_path") or "").strip(),
                    height=str(s.get("camera_height") or "").strip(),
                )
                g_order = local_to_global[s.get("order", idx)]
                chain = self._coerce_chain(s.get("chain_from"))
                if chain is not None:
                    # 模型在场景内用局部 order 接力：映射到全局；映射不到则丢弃。
                    chain = local_to_global.get(chain)
                shot = Shot(
                    id=f"shot_{scene_id or 'scene_000'}_{g_order:03d}",
                    scene_id=scene_id,
                    order=g_order,
                    shot_type=_pick_enum(s.get("shot_type"), _SHOT_TYPES, _SHOT_ALIASES, "medium"),
                    camera=cam,
                    subject=s.get("subject", ""),
                    action=s.get("action", ""),
                    dialogue_ref=s.get("dialogue_ref"),
                    # 台词在镜头内第几秒开口：让配音跟画面上正在发生的动作对齐。
                    dialogue_at=_coerce_float(s.get("dialogue_at")),
                    # 模型偶尔给出 0.8 这类非法时长，钳制到 Shot 允许区间。
                    duration_sec=min(30.0, max(1.0, float(s.get("duration_sec") or 5.0))),
                    lighting=s.get("lighting"),
                    mood=s.get("mood"),
                    spatial=str(s.get("spatial") or "").strip(),
                    background_action=str(s.get("background_action") or "").strip(),
                    cut_reason=str(s.get("cut_reason") or ""),
                    # 三工作规则：非法值一律置空，交给校验环节批评重拆。
                    function=str(s.get("function") or "").strip() if str(s.get("function") or "").strip() in SHOT_FUNCTIONS else "",
                    final_frame=str(s.get("final_frame") or "").strip(),
                    reference_group=str(s.get("reference_group") or ""),
                    chain_from=chain,
                    # 镜头组（D-46）：模型给同一戏剧高点的相邻机位标同一个
                    # group 键；此处只宽松收字符串，合法性（连续/时长/序号）
                    # 由 _normalize_groups 归一化 + 校验器把关。
                    group_id=str(s.get("group") or "").strip(),
                    # 占位序号：_normalize_groups 会按组重排 0..n-1，这里钳到合法区间
                    group_index=min(idx, 5) if str(s.get("group") or "").strip() else 0,
                )
                shots.append(shot)

            anchors_raw = item.get("anchors")
            if isinstance(anchors_raw, SceneAnchors):
                anchors = anchors_raw
            elif isinstance(anchors_raw, dict):
                # 模型可能多给键/给错类型：只收五锚点字段，宽松收场。
                anchors = SceneAnchors(
                    **{k: str(v or "") for k, v in anchors_raw.items() if k in SceneAnchors.model_fields}
                )
            else:
                anchors = SceneAnchors()
            breakdown = SceneBreakdown(
                scene_id=scene_id,
                director_notes=item.get("director_notes", ""),
                visual_approach=item.get("visual_approach", ""),
                pacing=_pick_enum(item.get("pacing"), _PACINGS, {}, default_pacing),
                key_moments=item.get("key_moments", []),
                anchors=anchors,
                shots=shots,
            )
            breakdowns.append(breakdown)

        # 动作链过长的分镜拆成相邻分镜（一个分镜 = 一个小事件）。
        # 拆完要重排 order / id / chain_from：拆出来的兄弟分镜共用同一个旧
        # order，order 是 id 的一部分，不重排会出现重复 id。
        split_action_chains(breakdowns)
        next_order = _renumber_shots(breakdowns, start_order)

        _normalize_groups(breakdowns)
        # 导演不标组时由代码兜底成组（同场相邻孤立单镜，≤15s/≤4 员）。
        auto_group_scene(breakdowns)
        return breakdowns


    @staticmethod
    def _coerce_chain(value: Any) -> int | None:
        """把模型给的 chain_from 规整为 int 或 None。"""
        if value is None or value == "" or str(value).strip().lower() in {"null", "none"}:
            return None
        try:
            return int(value)
        except (ValueError, TypeError):
            return None

    def _fallback(self, script: Script, scene_ids: list[str] | None) -> CrewTaskResult:
        """无模型时的回退：为每个场景生成最少 1 个镜头。"""
        targets = script.scenes
        if scene_ids:
            targets = [sc for sc in script.scenes if sc.id in scene_ids]

        breakdowns: list[SceneBreakdown] = []
        for sc in targets:
            shot = Shot(
                id=f"shot_{sc.id}_001",
                scene_id=sc.id,
                order=0,
                shot_type="medium",
                camera=CameraMovement(type="static"),
                subject=sc.title,
                action=sc.purpose,
                duration_sec=5.0,
                reference_group=sc.id,  # 单镜场景也挂一个分组，便于后续扩展
            )
            breakdown = SceneBreakdown(
                scene_id=sc.id,
                director_notes="（无模型回退：默认中景固定镜头）",
                pacing="medium",
                shots=[shot],
            )
            breakdowns.append(breakdown)

        assign_episodes(breakdowns, script)
        return CrewTaskResult(
            data=breakdowns,
            summary=f"（无模型）为 {len(breakdowns)} 个场景生成默认镜头方案",
        )


# ---- 镜头级地点细化（2026-11-27）----
#
# 为什么需要：剧本按「场」只挂一个地点，但一场戏经常跨空间——山道攀登
# 走到殿前、大殿里说着说着移到院墙、庭院夜宴移席进月宫。逐集生成又会
# 产出「月中 / 王生砍柴的山林 / 传术的庭院墙前」这类具体地点，却没有任何
# 场使用：白出定妆图，且这些镜头的环境锚与画面内容对不上。
#
# 做法只做**高置信度**的镜头级改写：只对「没有任何场使用的具体地点」，
# 用地点名/描述里的词去命中本镜动作；命中弱、或本镜明显在现地点（案桌/
# 酒烛/廊下/殿内），一律不动。宁可漏挂，不把大殿戏挂到山里去。
_LOC_TERM_STOP = set("的了在是有和与及或之其这那一个我你他她它们为以到从对把就都也还很更最又再才只不没")
_LOC_GENERIC_TERMS = {
    "月光", "月亮", "月色", "柴捆", "斧头", "案桌", "案几", "酒杯", "酒壶",
    "烛火", "灯笼", "蒲团", "香炉", "门人", "道士", "妻子", "庭院", "观宇",
    "道观", "山中", "山上", "院子", "院中", "院墙",
}
_LOC_TEMPLE_WORDS = ("观", "殿", "院", "庭")
_LOC_SPACE_CHARS = set("月墙柴山林宫家船桥街店铺")
# 同一空间的口语别称（镜头动作里常写成墙面/柴堆，地点名里不一定有）。
_LOC_SYNONYMS = {
    "墙": ("墙面", "墙体", "墙壁"),
    "柴": ("柴堆", "柴捆"),
    "林": ("树林", "林子"),
}


def _loc_norm(text: Any) -> str:
    return re.sub(r"[，。！？!?…；;：:、（）()\s\"'“”「」『』]+", "", str(text or ""))


def _loc_terms(loc: Any, char_names: set[str]) -> dict[str, int]:
    """地点名/描述 → 可匹配词表（词 → 权重）。名字里的词权重最高。"""
    name = str(getattr(loc, "name", "") or "")
    desc = str(getattr(loc, "description", "") or "")
    terms: dict[str, int] = {}

    def add(term: str, weight: int) -> None:
        if (len(term) < 2 or term in _LOC_GENERIC_TERMS or term in char_names
                or any(ch in _LOC_TERM_STOP for ch in term)):
            return
        terms[term] = max(terms.get(term, 0), weight)

    for seg in re.split(r"[的之、，,（）()\s]+", name):
        if len(seg) >= 2:
            add(seg, 4)
    name_norm = _loc_norm(name)
    for src, weight in ((name, 3), (desc, 2)):
        src_norm = _loc_norm(src)
        for i in range(len(src_norm) - 1):
            gram = src_norm[i:i + 2]
            if src is desc and not any(ch in name_norm for ch in gram):
                continue
            add(gram, weight)
    for ch in set(name_norm):
        if ch in _LOC_SPACE_CHARS:
            terms[ch] = max(terms.get(ch, 0), 1)
        for syn in _LOC_SYNONYMS.get(ch, ()):
            terms[syn] = max(terms.get(syn, 0), 2)
    return terms


def _loc_score(text: str, terms: dict[str, int]) -> tuple[int, list[str]]:
    hits = [term for term in terms if term in text]
    return sum(terms[t] for t in hits), hits


def refine_shot_locations(script: Script, breakdowns: list[SceneBreakdown]) -> int:
    """给跨空间的镜头补一个更具体的地点（就地写 ``Shot.location_id``）。

    只考虑「没有任何场使用」的地点，且只从庙宇通用空间（含 观/殿/院/庭）
    往具体子空间改；命中词必须来自地点名/描述，命中太弱、或本镜明显在
    现地点（案桌/酒烛/廊下/殿内）就保持原样。返回改了几镜。
    """
    used_by_scenes = {sc.location_id for sc in script.scenes}
    loc_by_id = {loc.id: loc for loc in script.locations}
    char_names = {c.name for c in script.characters}
    targets = [
        (loc, _loc_terms(loc, char_names))
        for loc in script.locations
        if loc.id not in used_by_scenes
    ]
    if not targets:
        return 0
    scene_by_id = {sc.id: sc for sc in script.scenes}
    changed = 0
    for bd in breakdowns:
        scene = scene_by_id.get(bd.scene_id)
        if scene is None:
            continue
        current = loc_by_id.get(scene.location_id)
        if current is None or not any(w in current.name for w in _LOC_TEMPLE_WORDS):
            continue
        cur_terms = _loc_terms(current, char_names)
        purpose = f"{scene.title or ''}{scene.purpose or ''}{scene.conflict or ''}"
        for shot in bd.shots:
            if shot.location_id:
                continue
            # 只看画面字段：cut_reason 是剪辑理由（「王生点名穿墙术」），
            # 把它算进去会把大殿里的对话镜误挂到院墙。
            text = " ".join(str(x or "") for x in
                            (shot.subject, shot.action, shot.final_frame))
            if not text.strip():
                continue
            cur_score, _ = _loc_score(text, cur_terms)
            best: tuple[int, Any] | None = None
            for loc, terms in targets:
                name = loc.name or ""
                # 场景目的必须真的在讲这个空间：庭院里看纸月的光，不算「传术墙前」；
                # 大殿里说穿墙术，也不算已经站在院墙下。
                if "墙" in name and not any(w in purpose for w in ("墙", "穿墙", "撞墙", "面墙")):
                    continue
                if "月" in name and not any(w in purpose for w in ("月", "入月", "月宫")):
                    continue
                if any(c in name for c in "山柴林") and not any(
                        w in purpose for w in ("砍柴", "樵", "山林", "山")):
                    continue
                # 月光墙上的「墙面」不能当成传术的院墙；家里的院墙也不能。
                if "墙" in name and any(w in text for w in
                                        ("纸月", "月光", "月亮", "灯笼", "家", "妻", "堂屋", "屋内")):
                    continue
                if "月" in name and any(w in text for w in ("白墙", "墙前", "家", "妻", "堂屋", "屋内")):
                    continue
                if any(c in name for c in "山柴林") and any(w in text for w in
                        ("案桌", "案几", "酒", "烛", "灯", "廊下", "院门", "殿内", "香炉")):
                    continue
                score, hits = _loc_score(text, terms)
                if not any(len(h) >= 2 for h in hits):
                    # 单字「柴」只有在场景目的明确讲砍柴/樵采时才敢用。
                    if not ("柴" in hits and any(w in purpose for w in ("砍柴", "樵", "山林"))):
                        continue
                    score = max(score, 3)
                if score < 2:
                    continue
                # 具体地点 +1 优先；必须压过现地点，避免大殿戏被挂走。
                score += 1
                if score <= cur_score:
                    continue
                if best is None or score > best[0]:
                    best = (score, loc)
            if best is not None:
                shot.location_id = best[1].id
                changed += 1

    # 同场多数镜已落到同一具体空间时，其余镜头跟随：院墙戏不会一半锚大殿、
    # 一半锚院墙。只在同场已有 ≥2 镜、且场景目的讲了该空间时生效。
    from collections import Counter
    for bd in breakdowns:
        scene = scene_by_id.get(bd.scene_id)
        if scene is None:
            continue
        current = loc_by_id.get(scene.location_id)
        purpose = f"{scene.title or ''}{scene.purpose or ''}{scene.conflict or ''}"
        counts = Counter(str(s.location_id) for s in bd.shots if s.location_id)
        for loc_id, n in counts.items():
            if n < 2:
                continue
            loc = loc_by_id.get(loc_id)
            if loc is None:
                continue
            name = loc.name or ""
            if "墙" in name and not any(w in purpose for w in ("墙", "穿墙", "撞墙", "面墙")):
                continue
            if "月" in name and not any(w in purpose for w in ("月", "入月", "月宫")):
                continue
            if any(c in name for c in "山柴林") and not any(
                    w in purpose for w in ("砍柴", "樵", "山林", "山")):
                continue
            # 现地点明确在场的道具/空间词：石阶、大殿、案桌……有这些就别
            # 跟着同场多数镜改（斧头落地那两镜仍在殿前石阶，不在山里）。
            cur_name = current.name if current is not None else ""
            if "观" in cur_name or "殿" in cur_name:
                cur_words = ("石阶", "殿", "廊", "门", "蒲团", "案", "香炉")
            elif "院" in cur_name or "庭" in cur_name:
                cur_words = ("案桌", "酒", "烛", "灯", "院门", "廊", "阶")
            elif "家" in cur_name or "屋" in cur_name:
                cur_words = ("床", "屋", "桌", "妻", "门")
            else:
                cur_words = ()
            for shot in bd.shots:
                if shot.location_id:
                    continue
                text = " ".join(str(x or "") for x in
                                (shot.subject, shot.action, shot.final_frame))
                if any(w in text for w in cur_words):
                    continue
                shot.location_id = loc_id
                changed += 1
    return changed


def assign_episodes(breakdowns: list[SceneBreakdown], script: Script) -> None:
    """给每个镜头标上「它属于第几集」（D-63 集-镜两级结构）。

    集 = 小说的一章：场景本来就带着 chapter_refs（来自原著章节），
    那一章就是它所属的集。连载改编时一章一集。

    **一章装不下一集时按时长拆集**（2026-11-20《替身v2》复盘新增）：
    短剧单集 55–95 秒（D-90），一章的场次总时长超过 95 秒就贪心拆集
    （10 场 × 18 秒 ≈ 180 秒 = 两集；旧口径 24 秒保底会得到 240 秒）。
    旧版全塞一集，观众看到的就是 4 分钟「一集」——即梦对同一篇原文
    拆 5 集 × 60–95 秒才是短剧的集形态。
    拆法：章内按场次顺序贪心装箱，每集合计 ≤ EPISODE_MAX_SEC；
    单场超一集时长的不硬拆（场是戏剧单元），它自己占一集。
    集 id 加 `#n` 后缀（`ch_001#2`），episode_index 全局连续。

    就地写（与 group 归一同样的做法）：不新增一张表，不改镜头方案的结构，
    只在镜头上多两个字段。
    """
    from ..video.rhythm import EPISODE_MAX_SEC

    order: dict[str, int] = {}
    for i, ch in enumerate(script.source.chapter_ids or []):
        order.setdefault(ch, i)
    scene_ch: dict[str, str] = {}
    for sc in script.scenes:
        ch = sc.chapter_refs[0] if sc.chapter_refs else sc.id
        if ch not in order:
            order[ch] = len(order)
        scene_ch[sc.id] = ch

    # 每场的实际分镜时长（闸门后），供贪心装箱
    scene_dur: dict[str, float] = {}
    for bd in breakdowns:
        scene_dur[bd.scene_id] = sum(
            max(0.0, s.duration_sec) for s in bd.shots)

    # 分集提案（D-95）优先：场头已经写明第几集时，按提案分组，不再按 95 秒
    # 二次装箱。2026-11-26 实测：4 集提案的实际时长 103.6/106 秒，被 95 秒
    # 上限各拆成两集，用户看到 6 集、与确认过的大纲对不上。只有某集超过
    # 上限 1.25 倍（导演失控）才退回按时长装箱。
    plan = getattr(script, "adaptation_plan", None)
    explicit: dict[int, list[str]] = {}
    for sc in script.scenes:
        idx = int(getattr(sc, "episode", 0) or 0)
        if idx > 0:
            explicit.setdefault(idx, []).append(sc.id)
    if plan is not None and len(explicit) >= 2:
        leftover = [sc.id for sc in script.scenes
                    if int(getattr(sc, "episode", 0) or 0) <= 0]
        if leftover:
            explicit[max(explicit)].extend(leftover)
        if all(
            sum(scene_dur.get(sid, 0.0) for sid in ids)
            <= EPISODE_MAX_SEC * 1.25
            for ids in explicit.values()
        ):
            ep_of_scene: dict[str, tuple[str, int]] = {}
            for ep_idx, (ep, ids) in enumerate(sorted(explicit.items())):
                ep_id = scene_ch.get(ids[0], f"ep_{ep:03d}")
                for sid in ids:
                    ep_of_scene[sid] = (ep_id, ep_idx)
            for bd in breakdowns:
                ep_id, ep_idx = ep_of_scene.get(bd.scene_id, (bd.scene_id, 0))
                for s in bd.shots:
                    s.episode_id = ep_id
                    s.episode_index = ep_idx
            return

    # 按章分组（保持场次顺序），超一集的章拆成多集
    by_chapter: dict[str, list[str]] = {}
    for bd in breakdowns:
        ch = scene_ch.get(bd.scene_id, bd.scene_id)
        by_chapter.setdefault(ch, []).append(bd.scene_id)

    ep_of_scene: dict[str, tuple[str, int]] = {}
    ep_counter = 0
    for ch in sorted(by_chapter, key=lambda c: order.get(c, 0)):
        scenes_in_ch = by_chapter[ch]
        # 贪心装箱：累计 ≤ EPISODE_TARGET_SEC 就并进当前集
        parts: list[list[str]] = []
        run: list[str] = []
        run_sec = 0.0
        for sid in scenes_in_ch:
            d = scene_dur.get(sid, 0.0)
            if run and run_sec + d > EPISODE_MAX_SEC:
                parts.append(run)
                run, run_sec = [], 0.0
            run.append(sid)
            run_sec += d
        if run:
            parts.append(run)
        for pi, part in enumerate(parts):
            ep_id = ch if len(parts) == 1 else f"{ch}#{pi + 1}"
            for sid in part:
                ep_of_scene[sid] = (ep_id, ep_counter)
            ep_counter += 1

    for bd in breakdowns:
        ep_id, ep_idx = ep_of_scene.get(bd.scene_id, (bd.scene_id, 0))
        for s in bd.shots:
            s.episode_id = ep_id
            s.episode_index = ep_idx


def run_director(
    llm: LLM,
    script: Script,
    *,
    scene_ids: list[str] | None = None,
    adaptation_type: str | None = None,
    visual_style: str | None = None,
    on_progress: Callable[[str], None] | None = None,
) -> CrewTaskResult:
    """快捷入口：执行导演场景拆解。"""
    agent = DirectorAgent(llm)
    return agent.run(
        script, scene_ids=scene_ids,
        adaptation_type=adaptation_type, visual_style=visual_style,
        on_progress=on_progress,
    )
