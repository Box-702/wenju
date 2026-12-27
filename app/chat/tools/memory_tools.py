# =====================================================================
# memory_tools.py —— 轻件域：长期记忆 + 技能加载
#
# remember / recall 是「AI 只提议，人做决定」在偏好层的延伸：用户明说才记。
# load_skill 是渐进披露的第二级：系统提示里只有目录（每技能几行），
# 正文要靠它拉——技能再多，提示词也只长目录那几行。
# =====================================================================

from __future__ import annotations

from langchain_core.tools import tool

from .context import ToolContext, main_skill_names

# 记忆类型 -> 中文名（recall 的展示与 remember 的确认共用）。
MEMORY_KIND_LABELS = {"preference": "用户偏好", "decision": "项目决定", "feedback": "对话反馈"}


def build(ctx: ToolContext) -> list:
    """装配记忆与技能工具。"""
    store = ctx.store

    @tool
    def remember(content: str, kind: str = "preference") -> str:
        """记住用户的长期偏好或本项目的决定，之后每轮对话都会自动遵循。kind=preference（用户偏好，跨项目生效）/ decision（项目决定，只在本项目生效）/ feedback（对话内反馈，只在本对话生效）。用户说「记住我喜欢… / 以后都… / 这个项目定下来…」时主动调用。参数：content=要记住的内容（一句话）；kind=记忆类型。"""
        text = (content or "").strip()
        if not text:
            return "要记住的内容不能为空。"
        # 非法 kind 直接报错、不静默降级（2026-11-11 审计）：把 feedback 悄悄存成
        # preference 会让「只在本对话生效」变成「跨项目永久生效」——作用域是语义，
        # 猜错比拒绝危险（与技能加载器「非法值必须吵」同一哲学）。
        if kind not in MEMORY_KIND_LABELS:
            return f"kind 只能是 {' / '.join(MEMORY_KIND_LABELS)}，收到的是「{kind}」。"
        pid = ctx.collector.get("project_id")
        tid = ctx.collector.get("conversation_id")
        scope = {"preference": "global", "decision": "project", "feedback": "conversation"}[kind]
        if kind == "decision" and not pid:
            return "项目级决定需要先有项目上下文，请改用 preference 或先创建项目。"
        store.add_memory(
            kind=kind, scope=scope, content=text,
            project_id=pid if scope in ("project", "conversation") else None,
            conversation_id=tid if scope == "conversation" else None,
        )
        return f"已记住（{MEMORY_KIND_LABELS[kind]}）：{text}"

    @tool
    def recall() -> str:
        """列出当前生效的全部记忆（全局偏好 + 本项目决定 + 本对话反馈），用于回答「你记得什么 / 我之前说过什么」。用户说「忘掉那条记忆」时，用这里给出的 id 调 forget。无需参数。"""
        rows = store.list_memories(
            project_id=ctx.collector.get("project_id"),
            conversation_id=ctx.collector.get("conversation_id"),
        )
        if not rows:
            return "还没有任何记忆。用户明确说「记住…」时可以用 remember 保存。"
        visible = [m for m in rows if m.content.strip()]
        lines = [
            f"- [{m.id}]（{MEMORY_KIND_LABELS.get(m.kind, m.kind)}）{m.content.strip()}"
            for m in visible[:20]
        ]
        if len(visible) > 20:
            lines.append(f"……共 {len(visible)} 条，这里只列前 20 条；其余请用 search_memory 按关键词查找。")
        return "当前生效的记忆：\n" + "\n".join(lines)

    @tool
    def read_memory(memory_id: str) -> str:
        """按记忆目录中的 id 读取一条记忆正文；只能读取当前作品/对话可见的记忆。"""
        rows = store.list_memories(project_id=ctx.collector.get("project_id"),
                                   conversation_id=ctx.collector.get("conversation_id"))
        row = next((m for m in rows if m.id == memory_id), None)
        return f"[{row.id}] {row.content}" if row else "这条记忆不存在或当前不可见。"

    @tool
    def search_memory(query: str, limit: int = 5) -> str:
        """按关键词在当前可见的长期记忆中检索；返回少量相关条目和 id，必要时再用 read_memory 读全文。"""
        q = (query or "").strip().lower()
        if not q:
            return "请给出要找的关键词。"
        rows = store.list_memories(project_id=ctx.collector.get("project_id"),
                                   conversation_id=ctx.collector.get("conversation_id"))
        hits = [m for m in rows if q in m.content.lower()]
        if not hits:
            return "没有匹配的记忆。"
        return "\n".join(f"- [{m.id}] {m.content[:180]}" for m in hits[:max(1, min(limit, 10))])

    @tool
    def forget(memory_id: str) -> str:
        """删除一条记忆（用户说「忘掉 / 删掉那条「…」的记忆」时调用）。先用 recall 拿到 id 再删，不要凭记忆猜 id。参数：memory_id=recall 列出的方括号 id。"""
        # store.delete_memory 早就有，此前没暴露成工具——remember 单向（审计缺口）。
        mid = (memory_id or "").strip()
        if not mid:
            return "要删除的记忆 id 不能为空，先用 recall 查 id。"
        visible = store.list_memories(project_id=ctx.collector.get("project_id"),
                                      conversation_id=ctx.collector.get("conversation_id"))
        if not any(m.id == mid for m in visible):
            return "没有找到记忆，或这条记忆在当前作品/对话中不可见，不能删除。"
        if store.delete_memory(mid):
            return f"已删除记忆 {mid}。"
        return f"没有找到记忆 {mid}——先用 recall 确认可见的 id（已删的或不属于当前范围的去不掉）。"

    @tool
    def load_skill(name: str, file: str = "") -> str:
        """加载某个工作流的执行细则（步骤顺序、硬门槛、失败处理）。只能加载系统提示「可用技能」里列出的名字；动手前先调一次，同一轮不重复。参数：name=技能名；file=附属文件名（可选，留空只要正文）。"""
        from ...skills import load_skill as _load_skill_body
        from ...skills import skill_file as _read_skill_file

        key = (name or "").strip()
        allowed = main_skill_names()
        if key not in allowed:
            # 不抛异常：工具报错会污染这一轮的消息流，返回可读提示让模型自己改口。
            return f"没有这个技能：{key or '（空）'}。可加载：{'、'.join(sorted(allowed)) or '无'}。"
        want_file = (file or "").strip()
        if want_file:
            # 附属文件（第三级披露）：正文里提到「还有附件 X」时，用它把附件读回来。
            try:
                content = _read_skill_file(key, want_file)
                ctx.collector.setdefault("loaded_skills", []).append(key)
                return content
            except Exception as e:  # noqa: BLE001
                return f"技能 {key} 的附属文件 {want_file} 读取失败：{e}"
        try:
            skill = _load_skill_body(key)
        except Exception as e:  # noqa: BLE001
            return f"技能 {key} 读取失败：{e}"
        loaded = ctx.collector.setdefault("loaded_skills", [])
        if key not in loaded:
            loaded.append(key)
        extra = (
            f"\n\n（该技能还有附属文件：{'、'.join(skill.files)}；"
            "要读某个附件就再调一次 load_skill 并带上 file 参数）"
            if skill.files else ""
        )
        return skill.body + extra

    @tool
    def search_history(keyword: str = "", limit: int = 8, message_id: str = "", offset: int = 0) -> str:
        """在本次对话的历史里找东西（用户说「刚才那条」「上次说的」时用）。

        返回带 message_id 的条目——引用历史时用这个 id，不要凭记忆转述
        （转述会走样）。参数：keyword=要找的关键词（留空=最近几条）；limit=最多几条；
        message_id=读取当前对话中该条原文；offset=从第几个字符起读，每次最多 4000 字。
        """
        # 首页无 conversation_id 时，历史实际保存在全局线程中。
        conv = ctx.collector.get("conversation_id") or "global"
        if message_id:
            row = store.get_chat_message(conv, message_id.strip())
            if row is None:
                return "这条消息不存在或不属于当前对话。"
            content = row.content or ""
            start = max(0, offset)
            if start >= len(content):
                return f"[{row.id}] 已到消息末尾（全文 {len(content)} 字）。"
            end = min(len(content), start + 4000)
            suffix = f"；下一段 offset={end}" if end < len(content) else "；已到末尾"
            return f"[{row.id}] {row.role}（{start}–{end}/{len(content)}{suffix}）：\n{content[start:end]}"
        try:
            rows = store.list_chat_messages(conv, limit=None)
        except Exception as e:  # noqa: BLE001
            return f"读历史失败：{e}"
        key = (keyword or "").strip()
        picked = []
        for m in rows:
            content = (m.content or "").strip()
            if not content:
                continue
            if key and key not in content:
                continue
            picked.append((m.id, m.role, content))
        if not picked:
            return f"历史里没有匹配「{key}」的内容。" if key else "历史还是空的。"
        picked = picked[-max(1, int(limit or 8)):]
        lines = ["【历史条目】"]
        for mid, role, content in picked:
            excerpt = content.replace("\n", " ")
            if key and key in excerpt:
                start = max(0, excerpt.index(key) - 60)
                excerpt = ("…" if start else "") + excerpt[start:]
            if len(excerpt) > 160:
                excerpt = excerpt[:160] + "…"
            lines.append(f"- [{mid}] {role}：{excerpt}")
        return "\n".join(lines)

    return [load_skill, remember, recall, read_memory, search_memory, forget, search_history]
