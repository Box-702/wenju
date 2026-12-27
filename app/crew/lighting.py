# =====================================================================
# lighting.py —— 光源词表与导演/美术指导光线口径对齐
#
# 2026-12-26：在线评测 LNG-04 显示「导演分镜 lighting」与「美术指导风格指南」
# 各自定了一套互斥光源（分镜写窗/日光，风格指南写台灯/钨丝）。美术指导的
# SKILL 本来就要求「光源类型沿用导演分镜」，但它的调用方从未把分镜光线传进
# prompt；风格指南生成后也没有确定性对账。
#
# 这里提供：
#   - 光源词表 + 光源句抽取（与 evals/assertions.py 同源，避免两套口径）；
#   - lighting_notes_for_art()：把导演分镜光线摘要写进美术指导的 director_notes；
#   - reconcile_director_lighting()：风格指南产出后把互斥光源的镜头 lighting
#     统一成风格指南的主光源（保方向/明暗描述，只换光源词）。
# =====================================================================

from __future__ import annotations

import re
from typing import Any

#: 能一眼看出「换了个光源」的词。只收物理上互斥的几类。
LIGHT_SOURCES: tuple[str, ...] = (
    "窗", "斜阳", "夕阳", "阳光", "日光", "天光", "月光", "霓虹", "街灯", "路灯",
    "台灯", "夜灯", "灯泡", "吊灯", "荧光灯", "灯管", "钨丝", "白炽", "烛", "火光",
    "屏幕", "手机屏", "闪光灯",
)


def light_clauses(text: str) -> list[str]:
    """切出真正在讲光的子句（排除「左手腕」这类身体部位误命中）。"""
    out: list[str] = []
    for part in re.split(r"[，。；;、]", str(text or "")):
        if not re.search(r"光|灯|阳|烛|霓虹|月", part):
            continue
        if re.search(r"手|腕|指|脚|肩|耳|眼|眉", part):
            continue
        out.append(part)
    return out


def light_profile(text: str) -> tuple[set[str], set[str]]:
    """从一段描述里抽 (光源集合, 方位集合)；抽不到就空集。"""
    clauses = light_clauses(text)
    blob = "，".join(clauses)
    sources = {s for s in LIGHT_SOURCES if s in blob}
    sides: set[str] = set()
    if re.search(r"左", blob):
        sides.add("left")
    if re.search(r"右", blob):
        sides.add("right")
    return sources, sides


def primary_light_source(text: str) -> str:
    """取风格指南里最早出现的光源词（没有就空串）。"""
    clauses = "，".join(light_clauses(text))
    if not clauses:
        return ""
    hits = [(clauses.find(w), w) for w in LIGHT_SOURCES if w in clauses]
    return min(hits)[1] if hits else ""


def lighting_notes_for_art(breakdowns: Any, *, limit: int = 8) -> str:
    """把导演分镜已经写好的光线摘要成一段导演意图，传给美术指导。

    只列前 limit 条，避免把风格指南 prompt 顶长；没有光线返回空串。
    """
    shots: list[Any] = []
    for bd in breakdowns or []:
        if hasattr(bd, "shots"):
            shots.extend(bd.shots)
        elif isinstance(bd, dict):
            shots.extend(bd.get("shots") or [])
    lines: list[str] = []
    for s in shots:
        lighting = str(
            getattr(s, "lighting", "") if not isinstance(s, dict) else s.get("lighting") or ""
        ).strip()
        if not lighting:
            continue
        sid = str(
            getattr(s, "id", "") if not isinstance(s, dict) else s.get("id") or ""
        )
        lines.append(f"{sid}：{lighting[:60]}")
        if len(lines) >= limit:
            break
    if not lines:
        return ""
    return (
        "导演分镜已经写了各镜光线，请风格指南的环境锚沿用同一种光源类型"
        "（不要另起互斥的光源）：" + "；".join(lines)
    )


def _guide_text(guide: Any) -> str:
    lighting_style = (
        guide.get("lighting_style", "") if isinstance(guide, dict)
        else getattr(guide, "lighting_style", "") or ""
    )
    envs = (
        guide.get("environment_descriptions") or {} if isinstance(guide, dict)
        else getattr(guide, "environment_descriptions", {}) or {}
    )
    return "；".join([str(lighting_style)] + [str(v) for v in envs.values()])


def reconcile_director_lighting(breakdowns: Any, guide: Any) -> int:
    """风格指南生成后，把互斥光源的镜头 lighting 统一成风格指南主光源。

    只替换光源词（日光→台灯 / 窗→天光），保留方位与明暗描述；返回改了几镜。
    """
    text = _guide_text(guide)
    guide_src, _ = light_profile(text)
    primary = primary_light_source(text) or (sorted(guide_src)[0] if guide_src else "")
    if not primary:
        return 0
    changed = 0
    for bd in breakdowns or []:
        shots = bd.shots if hasattr(bd, "shots") else (bd.get("shots") or [])
        for s in shots:
            get = (lambda k: s.get(k) if isinstance(s, dict) else getattr(s, k, None))
            put = (lambda k, v: s.__setitem__(k, v) if isinstance(s, dict) else setattr(s, k, v))
            lighting = str(get("lighting") or "")
            if not lighting:
                continue
            shot_src, _ = light_profile(lighting)
            if not shot_src or (shot_src & guide_src):
                continue
            new = lighting
            for word in sorted(shot_src, key=len, reverse=True):
                new = new.replace(word, primary)
            put("lighting", new)
            changed += 1
    return changed
