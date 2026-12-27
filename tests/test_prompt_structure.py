# =====================================================================
# test_prompt_structure.py —— 提示词结构改造（2026-11-20，A2）
#
# 《替身v2》实测：平均 772 字/镜的提示词里锚占 500+ 字，台词被拼在末尾——
# 4 个台词镜只有 2 个真出了人声（−33dB 的镜就是「有字幕没声音」）。
# 即梦的写法是台词嵌在动作链中间、每条 ≤200 字。
#
# 三处改：
#   1. DP 台词兜底插进动作链中段（_insert_dialogue，按 dialogue_at 折算句位）；
#   2. 审计加「提示词过长」告警（单分镜 ≤250 字，组按机位数放宽）；
#   3. 审计加「台词贴句尾」告警（人工编辑别把台词挪回末尾）。
# =====================================================================

from __future__ import annotations

from app.crew.dp import _clause_keys, _dedupe_clauses, _insert_dialogue
from app.crew.dramaturgy import audit_video_prompt
from app.domain import CameraMovement, Shot


def _shot(**kw) -> Shot:
    data = {
        "id": "shot_scene_001_000", "scene_id": "scene_001", "order": 0,
        "duration_sec": 4.0, "camera": CameraMovement(type="static"),
    }
    data.update(kw)
    return Shot.model_validate(data)


# ---- 1. 台词插入位置 ----


def test_台词插在第一句动作后():
    body = "同事乙从画面右侧凑过来，一只手搭在打印机顶上。歪头看了看红灯"
    out = _insert_dialogue(body, "同事乙说话：「这台老机器又坏了。」", _shot(), "zh")
    # 台词不在句尾：后面还有动作
    assert out.endswith("歪头看了看红灯")
    assert "这台老机器又坏了" in out
    assert out.index("这台老机器") < out.index("歪头看了看红灯")


def test_dialogue_at_决定插入句位():
    body = "第一句动作。第二句动作。第三句动作。第四句动作"
    s = _shot(duration_sec=4.0, dialogue_at=3.0)   # 第 3 秒开口 → 3/4 处
    out = _insert_dialogue(body, "他说话：「来了。」", s, "zh")
    # 台词在第三句之后、第四句之前
    i = out.index("来了")
    assert out.index("第三句动作") < i < out.index("第四句动作")


def test_单句body退化为追加():
    out = _insert_dialogue("他端起水杯。", "他说话：「谢谢。」", _shot(), "zh")
    assert "谢谢" in out and "端起水杯" in out


def test_空body只留台词():
    assert _insert_dialogue("", "她说话：「辛苦了。」", _shot(), "zh") == "她说话：「辛苦了。」"


# ---- 2. 过长告警 ----


def test_过长提示词被提醒():
    # 2026-12-26 改口径：只量可控正文（去锚/风格/色板），单分镜正文预算 500 字。
    long_prompt = "锚" * 600
    issues = audit_video_prompt({"video_prompt": long_prompt})
    assert any(i.startswith("提示词过长") for i in issues)


def test_预算内提示词不误报():
    ok = "夜晚书房，@林远(char_001)：38岁男性，短发乱。他撑起身抓起衣服丢到地板上。"
    assert not any("过长" in i for i in audit_video_prompt({"video_prompt": ok}))


def test_锚块不占正文预算():
    """环境/人物锚是设计性逐字复用，不算是问题；正文没超就不报过长。"""
    anchor = "@蟠桃会(loc_001)：" + "云台玉阶的仙宴，金盘堆满粉白蟠桃，" * 3
    cast = "人物：@孙悟空(char_001)：" + "青年猴王，金瞳尖耳，颊侧短绒毛，" * 2
    body = "孙悟空从画面上方的梁上翻身落下，脚尖先触地。" * 5  # ~110 字
    prompt = f"{anchor}。{cast}。{body}。主色调 #1b2a4a、#c9a227"
    issues = audit_video_prompt({"video_prompt": prompt})
    assert not any("过长" in i for i in issues), issues


def test_组提示词按机位数放宽():
    # 3 机位组：每个机位一份完整正文，预算 500 × 3 = 1500
    seg = ("镜头1（4秒）：" + "动作描述" * 70 + "。镜头2（4秒）："
           + "动作描述" * 30 + "。镜头3（4秒）：" + "动作描述" * 30)
    assert 500 < len(seg) <= 1500
    issues = audit_video_prompt({"video_prompt": seg})
    assert not any("过长" in i for i in issues), issues


def test_场景锚与正文地点串场被提醒():
    prompt = (
        "@灌江口(loc_004)：江畔石台庙宇，江水拍岸泛起白沫，晨雾贴水流动。"
        "人物：@玉帝(char_002)：中年男神，长脸细目。"
        "天庭白玉高台殿宇，蟠龙金柱，玉帝端坐宝座。"
    )
    issues = audit_video_prompt(
        {"video_prompt": prompt},
        location_names=["蟠桃会", "天庭", "花果山", "灌江口"],
    )
    assert any("场景锚与正文地点不一致" in i for i in issues)


def test_对白提到异地不算场景锚串场():
    prompt = (
        "@天庭(loc_002)：白玉高台殿宇，蟠龙金柱。"
        "人物：@玉帝(char_002)：中年男神。"
        "天庭大殿内，玉帝开口：「灌江口二郎真君可出战。」"
    )
    issues = audit_video_prompt(
        {"video_prompt": prompt},
        location_names=["蟠桃会", "天庭", "花果山", "灌江口"],
    )
    assert not any("地点不一致" in i for i in issues), issues


# ---- 3. 句尾台词告警 ----


def test_台词贴句尾被提醒():
    body = "他慢慢站起来，绕过桌子走到舱前，俯视舱内的自己。" + "细节描写" * 12
    tail = "林远说话：「别紧张。」"
    issues = audit_video_prompt({"video_prompt": body + tail})
    assert any("台词贴在句尾" in i for i in issues)


def test_台词在句中不误报():
    body = "他慢慢站起来。林远说话：「别紧张。」然后绕过桌子走到舱前。" + "细节" * 20
    issues = audit_video_prompt({"video_prompt": body})
    assert not any("台词贴在句尾" in i for i in issues)


# ---- 4. 跨句子重复子句（2026-12-26）----


def test_跨句子重复子句被删掉():
    text = (
        "殿内烛火倾倒，蟠桃与金丹散落一地。"
        "长案翻倒在前景，蟠桃与金丹散落一地。"
        "殿门洞开，殿内烛火倾倒，蟠桃与金丹散落一地。"
    )
    out = _dedupe_clauses(text)
    assert out.count("蟠桃与金丹散落一地") == 1
    assert "长案翻倒在前景。" in out  # 删掉重复子句后仍保留句号
    assert "长案翻倒在前景殿门洞开" not in out
    assert "殿门洞开" in out


def test_与头部锚重复的子句被删掉():
    body = "观音1号高髻披白纱，素白广袖长衣配青玉璎珞，手持净瓶缓步进殿。"
    out = _dedupe_clauses(body, seen=_clause_keys("素白广袖长衣配青玉璎珞"))
    assert "素白广袖长衣配青玉璎珞" not in out
    assert "手持净瓶缓步进殿" in out


def test_含引号台词句不参与子句去重():
    text = "玉帝说话：「我再说一遍，我再说一遍。」然后转身。"
    assert _dedupe_clauses(text) == text


def test_含引号句子的引号外子句也参与去重():
    """带台词的句子不能改，但它的非引号子句要进底账，后续/终帧重复才能删掉。"""
    text = (
        "玉帝把败报往案上一拍，败报边缘在案面上翘起，开口怒喝，一口气说完：「十万天兵！」"
        "玉帝怒喝后嘴唇压成一条线，败报边缘在案面上翘起。"
    )
    out = _dedupe_clauses(text)
    assert "一口气说完：「十万天兵！」" in out
    assert out.count("败报边缘在案面上翘起") == 1
