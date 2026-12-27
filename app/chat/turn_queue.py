"""Server-owned, per-conversation chat turns. Browser connections never own a run."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from threading import Event, RLock, Thread
from typing import Any

from . import conductor


class QueueFull(Exception):
    pass


@dataclass
class Turn:
    id: str
    thread: str
    project_id: str | None
    conversation_id: str | None
    message: str
    images: list[str]
    refs: list[dict[str, Any]]
    guide: bool = False
    state: str = "queued"
    events: list[dict[str, Any]] = field(default_factory=list)
    stop: Event = field(default_factory=Event)
    # 保留最初提交的 guide，普通消息改为引导后重试原请求仍能幂等命中。
    promoted: bool = False


class TurnQueue:
    """One worker per thread; all queue transitions share one process lock."""

    def __init__(self, store: Any, llm: Any, settings: Any, runner: Any = None):
        self.store, self.llm, self.settings, self.runner = store, llm, settings, runner
        self.lock = RLock()
        self.turns: dict[str, Turn] = {}
        self.waiting: dict[str, deque[str]] = {}
        self.active: dict[str, str] = {}
        self.revisions: dict[str, int] = {}

    def _bump(self, thread: str) -> None:
        self.revisions[thread] = self.revisions.get(thread, 0) + 1

    @staticmethod
    def _key(thread: str, turn_id: str) -> str:
        return f"{thread}\x00{turn_id}"

    def _interrupt_for_guide(self, thread: str, active_id: str | None) -> None:
        """在队列锁内核对用户看到的回复，过期点击不能打断下一轮。"""
        key = self.active.get(thread)
        active = self.turns.get(key) if key else None
        if not active or active.state != "running" or (active_id is not None and active.id != active_id):
            raise ValueError("刚才的回复已结束，请确认后再发送")
        if active.stop.is_set():
            raise ValueError("当前回复正在停止，请稍候")
        active.stop.set()

    def promote(self, thread: str, turn_id: str, active_id: str) -> dict[str, Any]:
        """就地调整等待顺序，保留消息的图片、引用和请求编号。"""
        with self.lock:
            key = self._key(thread, turn_id)
            turn = self.turns.get(key)
            if not turn or turn.state != "queued":
                raise ValueError("这条消息已不在等待队列中")
            if not (turn.guide or turn.promoted):
                self._interrupt_for_guide(thread, active_id)
                queue = self.waiting[thread]
                queue.remove(key)
                queue.appendleft(key)
                turn.promoted = True
                self._bump(thread)
            return self._view(turn)

    def submit(self, turn: Turn, *, active_id: str | None = None) -> dict[str, Any]:
        with self.lock:
            key = self._key(turn.thread, turn.id)
            existing = self.turns.get(key)
            if existing:
                if (existing.thread, existing.project_id, existing.message, existing.images,
                    existing.refs, existing.guide) != (turn.thread, turn.project_id, turn.message,
                                                       turn.images, turn.refs, turn.guide):
                    raise ValueError("重复提交编号对应不同内容")
                return self._view(existing)
            q = self.waiting.setdefault(turn.thread, deque())
            if not turn.guide and len(q) >= 5:
                raise QueueFull("等待消息已满，请选择引导当前回复")
            if turn.guide:
                self._interrupt_for_guide(turn.thread, active_id)
            self.turns[key] = turn
            if turn.guide:
                q.appendleft(key)
            else:
                q.append(key)
            self._bump(turn.thread)
            self._start_next(turn.thread)
            return self._view(turn)

    def _pending_choice_for(self, thread: str, turn: Turn) -> bool:
        """这条会话是否挂着未拍板的确认卡——拍板前不放排队消息进下一轮。

        发卡那轮结束时如果队列里还有用户抢先发的消息，直接 `_start_next`
        会让它在确认前又跑一轮，模型看到卡还没拍板会再发一张（重复确认卡）。
        查询失败按放行处理，不能因为兜底查询把整个队列卡死。
        """
        store = self.store
        if store is None or not hasattr(store, "has_pending_choice"):
            return False
        conversation = turn.conversation_id or (
            "" if thread == conductor.GLOBAL_THREAD else thread
        )
        try:
            return bool(store.has_pending_choice(turn.project_id, conversation))
        except Exception:  # noqa: BLE001
            return False

    def _start_next(self, thread: str) -> None:
        if thread in self.active or not self.waiting.get(thread):
            return
        head = self.turns[self.waiting[thread][0]]
        if self._pending_choice_for(thread, head):
            return
        turn_id = self.waiting[thread].popleft()
        turn = self.turns[turn_id]
        turn.state = "running"
        self.active[thread] = turn_id
        self._bump(thread)
        Thread(target=self._run, args=(turn,), daemon=True, name=f"chat-{thread}").start()

    def resume(self, thread: str) -> None:
        """确认卡拍板 / 取消后放行因等待确认而停在队列里的下一条消息。"""
        with self.lock:
            self._start_next(thread)

    def _run(self, turn: Turn) -> None:
        # Legacy /chat callers still share the same conversation lock.
        import time
        while not conductor.acquire_thread(turn.thread):
            time.sleep(.05)
        try:
            interrupted = False
            for event in conductor.chat_stream(
                self.store, self.llm, self.settings,
                conversation_id=turn.conversation_id, project_id=turn.project_id,
                message=turn.message, images=turn.images, refs=turn.refs,
                runner=self.runner, interrupted=turn.stop.is_set,
            ):
                if event.get("event") == "done":
                    interrupted = bool(event.get("data", {}).get("interrupted"))
                with self.lock:
                    turn.events.append(event)
            with self.lock:
                turn.state = "interrupted" if interrupted else "done"
        except Exception as exc:  # keep queue advancing after a failed turn
            with self.lock:
                turn.events.append({"event": "error", "data": {"message": str(exc)}})
                turn.state = "failed"
        finally:
            conductor.release_thread(turn.thread)
            with self.lock:
                self.active.pop(turn.thread, None)
                self._bump(turn.thread)
                self._start_next(turn.thread)

    def cancel(self, thread: str, turn_id: str) -> bool:
        with self.lock:
            key = self._key(thread, turn_id)
            turn = self.turns.get(key)
            if not turn or turn.thread != thread or turn.state != "queued":
                return False
            self.waiting[thread].remove(key)
            turn.state = "cancelled"
            self._bump(thread)
            return True

    def stop_running(self, thread: str, turn_id: str) -> bool:
        """请求运行中的对话在当前模型或工具调用返回后停止。"""
        with self.lock:
            key = self._key(thread, turn_id)
            turn = self.turns.get(key)
            if not turn or self.active.get(thread) != key or turn.state != "running":
                return False
            turn.stop.set()
            self._bump(thread)
            return True

    def _view(self, turn: Turn) -> dict[str, Any]:
        q = self.waiting.get(turn.thread, ())
        key = self._key(turn.thread, turn.id)
        return {"id": turn.id, "message": turn.message, "guide": turn.guide or turn.promoted,
                "image_count": len(turn.images),
                "state": turn.state, "stopping": turn.stop.is_set(),
                "position": list(q).index(key) + 1 if key in q else 0}

    def status(self, thread: str) -> dict[str, Any]:
        with self.lock:
            active_id = self.active.get(thread)
            waiting_ids = list(self.waiting.get(thread, ()))
            waiting = [self._view(self.turns[tid]) for tid in waiting_ids]
            held = bool(waiting) and not active_id and self._pending_choice_for(
                thread, self.turns[waiting_ids[0]]
            )
            return {"active": self._view(self.turns[active_id]) if active_id else None,
                    "waiting": waiting, "waiting_for_choice": held,
                    "capacity": 5, "revision": self.revisions.get(thread, 0)}

    def events(self, thread: str, turn_id: str, after: int = 0) -> dict[str, Any] | None:
        with self.lock:
            turn = self.turns.get(self._key(thread, turn_id))
            if not turn or turn.thread != thread:
                return None
            return {**self._view(turn), "events": turn.events[after:], "next": len(turn.events)}
