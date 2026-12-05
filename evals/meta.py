"""报告元数据：让两次评测结果可以逐条对比。

没有版本号的评测报告只能靠人眼看——「这次 9/10，上次也是 9/10」
说明不了是同一批用例、同一个模型、同一套判据。这里统一记录：

- ``git_sha`` / ``git_dirty``：跑的是哪个提交，是否带着未提交改动；
- ``case_set_sha``：用例文件与判据文件的联合指纹，用例改了就不再和旧基线可比；
- ``rubric_sha``：judge 量表指纹，单独拎出来方便判断分数漂移是不是量表改的。

所有函数都不抛异常：拿不到 git（比如源码包部署）时返回空串，不能让元数据
失败拖垮一次真实评测。
"""

from __future__ import annotations

import hashlib
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parent.parent
EVALS = ROOT / "evals"

#: 定义「评测语料 + 判据」的文件。任何一份变了，旧报告的逐条对比就不再严格成立。
DEFAULT_TRACKED = (
    EVALS / "cases.py",
    EVALS / "rubric.md",
    EVALS / "judge_prompt.md",
    EVALS / "agent_cases.json",
    EVALS / "agent_baseline_cases.json",
)


def _git(*args: str) -> str:
    try:
        done = subprocess.run(
            ["git", *args],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout.strip() if done.returncode == 0 else ""


def git_sha(short: bool = True) -> str:
    return _git("rev-parse", "--short", "HEAD") if short else _git("rev-parse", "HEAD")


def git_dirty() -> bool:
    """工作区是否有未提交改动（含未跟踪文件）。"""
    return bool(_git("status", "--porcelain"))


def file_sha256(path: Path, length: int = 12) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()[:length]
    except OSError:
        return ""


def case_set_sha(paths: Iterable[Path] | None = None, length: int = 12) -> str:
    """用例与判据内容的联合指纹；文件名也进哈希，防止挪文件后碰撞。"""
    hasher = hashlib.sha256()
    for path in paths or DEFAULT_TRACKED:
        hasher.update(path.name.encode("utf-8"))
        try:
            hasher.update(path.read_bytes())
        except OSError:
            hasher.update(b"<missing>")
    return hasher.hexdigest()[:length]


def collect_meta(**extra: Any) -> dict[str, Any]:
    """收集一次评测的版本上下文；``extra`` 可补充 kind/model/label 等字段。"""
    meta: dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "git_sha": git_sha(),
        "git_dirty": git_dirty(),
        "case_set_sha": case_set_sha(),
        "rubric_sha": file_sha256(EVALS / "rubric.md"),
    }
    meta.update(extra)
    return meta
