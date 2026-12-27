# =====================================================================
# audio_design.py —— 描述驱动的原生声音设计（Toonflow 式音画同生）
#
# 新架构（2026-12-24，D-120）：
#   - 默认不再在提交视频前用 TTS 预生成「音色样音」塞 reference_audio；
#   - 每个角色生成一条**固定音色块**（声音身份描述），逐镜原样注入提示词；
#   - 视频模型按「台词句式 + 音色块 + 声音四层描述」在生成画面时同遍出声；
#   - 参考音频退为可选（显式 reference_audios，或项目 style 设
#     voice_anchor_mode="reference" 走旧的 TTS 样音桥）。
#
# 音色块必须逐字稳定：同一角色在不同镜头的措辞有任何改动，模型就会
# 当成换了一个人（和视觉锚逐字复用同一条纪律）。所以这里只做确定性
# 映射，不调 LLM；用户写过的声音描述（voice_note）优先原样采用。
# =====================================================================

from __future__ import annotations

from typing import Any

from ..domain import Script
from .casting import (
    VOICE_FEMALE_MATURE,
    VOICE_FEMALE_SOFT,
    VOICE_FEMALE_SWEET,
    VOICE_FEMALE_YOUNG,
    VOICE_MALE_ELITE,
    VOICE_MALE_MATURE,
    VOICE_MALE_STUDENT,
    VOICE_MALE_YOUNG,
    Casting,
    cast_script,
)

# 内置音色的固定音色块（中文）。顺序与 casting.VOICE_LABELS 对齐，
# 覆盖内置 8 个；发现/克隆音色不在表内时走 label/gender 兜底。
VOICE_BLOCKS_ZH: dict[str, str] = {
    VOICE_MALE_MATURE: "成年男声，音色低沉有磁性；语速沉稳，句尾收得住",
    VOICE_MALE_YOUNG: "青年男声，音色清亮偏青涩；语速自然偏快",
    VOICE_MALE_ELITE: "青年男声，音色清亮沉稳；吐字利落，语速从容",
    VOICE_MALE_STUDENT: "青年男声，音色年轻干净；语速轻快自然",
    VOICE_FEMALE_MATURE: "成年女声，音色偏低有力度；语速沉稳从容",
    VOICE_FEMALE_YOUNG: "青年女声，音色清亮偏甜；语速轻快",
    VOICE_FEMALE_SOFT: "成年女声，音色温厚沉稳；语速平缓",
    VOICE_FEMALE_SWEET: "青年女声，音色甜美柔和；语速轻缓",
}

# 英文版音色块（英文提示词走 video-prompt-en 时用，与中文同义）。
VOICE_BLOCKS_EN: dict[str, str] = {
    VOICE_MALE_MATURE: "Adult male voice, low and resonant; steady pace with clean sentence endings.",
    VOICE_MALE_YOUNG: "Young male voice, bright and slightly boyish; natural, slightly quick pace.",
    VOICE_MALE_ELITE: "Young male voice, clear and composed; crisp articulation, measured pace.",
    VOICE_MALE_STUDENT: "Young male voice, clean and youthful; light, natural pace.",
    VOICE_FEMALE_MATURE: "Adult female voice, low and assertive; calm, steady pace.",
    VOICE_FEMALE_YOUNG: "Young female voice, bright and sweet; light, quick pace.",
    VOICE_FEMALE_SOFT: "Adult female voice, warm and steady; gentle, even pace.",
    VOICE_FEMALE_SWEET: "Young female voice, sweet and soft; gentle, unhurried pace.",
}

_GENDER_ZH = {"male": "男", "female": "女"}
_GENDER_EN = {"male": "male", "female": "female"}


def _clean(text: Any) -> str:
    return str(text or "").strip().strip("。，；;,. ").strip()


def voice_block(
    voice_id: str,
    *,
    label: str = "",
    gender: str = "",
    note: str = "",
    language: str = "zh",
) -> str:
    """生成一条确定性的音色块（同一组输入永远得到同一句话）。

    优先级：用户写的声音描述（note，原样采用）→ 内置音色固定块 →
    发现/克隆音色按显示名 + 性别兜底。label 是原始 voice_id 时不展示
    （模型读不懂 ``male-qn-badao`` 这类内部编号）。
    """
    lang = "en" if str(language or "").lower().startswith("en") else "zh"
    cleaned_note = _clean(note)
    if cleaned_note:
        return cleaned_note
    table = VOICE_BLOCKS_EN if lang == "en" else VOICE_BLOCKS_ZH
    if voice_id in table:
        return table[voice_id]
    cleaned_label = _clean(label)
    if cleaned_label == _clean(voice_id):
        cleaned_label = ""
    g = str(gender or "").strip().lower()
    if lang == "en":
        if cleaned_label:
            return f"{cleaned_label} voice; natural timbre, steady pace."
        gender_word = _GENDER_EN.get(g, "natural")
        return f"{gender_word} voice; natural timbre, steady pace."
    if cleaned_label:
        return f"{cleaned_label}，音色自然；语速平稳"
    gender_word = _GENDER_ZH.get(g, "")
    if gender_word:
        return f"{gender_word}声，音色自然；语速平稳"
    return "音色自然的人声；语速平稳"


def build_voice_blocks(
    script: Script,
    style: dict[str, Any] | None = None,
    *,
    cast: Casting | None = None,
    language: str = "zh",
) -> dict[str, str]:
    """为整部剧产出 {char_id: 音色块}；无剧本角色时返回空。

    style 取项目 video_style（voice_casting / voice_labels / voice_notes /
    visual_style）；cast 可由调用方传入 resolve_casting 的结果，避免重复算。
    结果按角色 id 键控（名字会改，id 不会），供 DP 装配提示词时逐字复用。
    """
    style = style or {}
    if cast is None:
        cast = cast_script(
            script,
            casting=style.get("voice_casting") or None,
            genders=style.get("character_genders") or None,
            appearances=style.get("character_appearances") or None,
            images=style.get("reference_images") or None,
            visual_style=style.get("visual_style"),
        )
    notes = style.get("voice_notes") or {}
    labels = style.get("voice_labels") or {}
    name_by_id = {c.id: c.name for c in script.characters}
    blocks: dict[str, str] = {}
    for m in cast.members:
        if not m.char_id:
            continue
        name = m.name or name_by_id.get(m.char_id, "")
        note = notes.get(m.char_id) or notes.get(name) or ""
        label = labels.get(m.char_id) or labels.get(name) or m.voice_label
        blocks[m.char_id] = voice_block(
            m.voice_id, label=label, gender=m.gender, note=note, language=language,
        )
    return blocks
