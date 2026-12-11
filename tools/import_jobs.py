"""产品库导入的异步任务登记簿.

**为什么需要它**

导入落库的耗时随产品数线性增长: 每只产品都要调一次嵌入 API 拿向量,
实测 777 只约 40 秒, 3000 只约 150 秒, 1 万只超过 8 分钟。原先走
"一次 HTTP 请求等到底"的方式, 无论把超时设成 30s 还是 180s, 只要数据量
上去就必然踩线, 而且踩线时后端仍在跑、前端已判定失败 —— 用户再点一次
就重复落库。

改成"提交即返回 task_id, 前端轮询进度"后:

* 请求本身在毫秒级返回, 不受任何超时约束;
* 用户能看到 ``正在嵌入向量 320/3000`` 这样的真实进度;
* 页面刷新、网络抖动都不影响任务本身 (任务跑在服务端线程里)。

**约束**

基于 ``threading`` + 进程内字典, 仅单进程有效 —— 与 ``ConcurrencyGate``
同一前提, 本项目默认阻断多 worker 部署, 当前安全。若将来上多 worker,
这里要换成 Redis 之类的共享存储。

内存占用上, 任务完成 30 分钟后自动过期清理; 同时最多保留 50 条历史,
避免长期运行后字典无限膨胀。
"""
from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

# 任务状态机: queued → running → done / failed
STATE_QUEUED = "queued"
STATE_RUNNING = "running"
STATE_DONE = "done"
STATE_FAILED = "failed"

#: 已完成任务的保留时长 (秒) —— 够前端取到结果, 又不至于长期占内存
_RETAIN_SECONDS = 30 * 60

#: 最多保留的历史任务条数
_MAX_JOBS = 50


@dataclass
class ImportJob:
    """一次导入任务的全部可观测状态."""

    task_id: str
    filename: str
    dry_run: bool
    missing_policy: str
    state: str = STATE_QUEUED
    #: 0-100; None 表示当前阶段无法给出百分比
    percent: Optional[float] = 0.0
    #: 给用户看的一句话 (如 "正在重建向量索引 320/3000")
    message: str = "排队中"
    #: 已完成步数 / 总步数 (仅嵌入阶段有意义)
    done_units: int = 0
    total_units: int = 0
    result: Optional[Dict[str, Any]] = None
    error: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    def to_dict(self, *, include_result: bool = True) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "task_id": self.task_id,
            "filename": self.filename,
            "dry_run": self.dry_run,
            "missing_policy": self.missing_policy,
            "state": self.state,
            "finished": self.state in (STATE_DONE, STATE_FAILED),
            "percent": None if self.percent is None else round(float(self.percent), 1),
            "message": self.message,
            "done_units": self.done_units,
            "total_units": self.total_units,
            "error": self.error,
            "elapsed_ms": round((self.updated_at - self.created_at) * 1000),
        }
        if include_result:
            out["result"] = self.result
        return out


class ImportJobRegistry:
    """线程安全的任务登记簿."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: Dict[str, ImportJob] = {}

    # -- 生命周期 ---------------------------------------------------- #
    def create(self, *, filename: str, dry_run: bool, missing_policy: str) -> ImportJob:
        job = ImportJob(
            task_id=uuid.uuid4().hex[:16],
            filename=filename,
            dry_run=dry_run,
            missing_policy=missing_policy,
        )
        with self._lock:
            self._evict_locked()
            self._jobs[job.task_id] = job
        return job

    def get(self, task_id: str) -> Optional[ImportJob]:
        with self._lock:
            return self._jobs.get(task_id)

    def _evict_locked(self) -> None:
        """清理过期与超额任务 —— 调用方必须已持有锁."""
        now = time.time()
        stale = [
            tid for tid, j in self._jobs.items()
            if j.state in (STATE_DONE, STATE_FAILED)
            and now - j.updated_at > _RETAIN_SECONDS
        ]
        for tid in stale:
            self._jobs.pop(tid, None)

        # 仍然超额就按创建时间淘汰最旧的已完成任务
        if len(self._jobs) >= _MAX_JOBS:
            finished = sorted(
                (j for j in self._jobs.values()
                 if j.state in (STATE_DONE, STATE_FAILED)),
                key=lambda j: j.created_at,
            )
            for j in finished[: max(1, len(self._jobs) - _MAX_JOBS + 1)]:
                self._jobs.pop(j.task_id, None)

    # -- 状态更新 ---------------------------------------------------- #
    def mark_running(self, task_id: str, message: str = "正在处理") -> None:
        with self._lock:
            job = self._jobs.get(task_id)
            if job is None:
                return
            job.state = STATE_RUNNING
            job.message = message
            job.updated_at = time.time()

    def update_progress(self, task_id: str, *, done: int, total: int,
                        message: str = "") -> None:
        """更新嵌入类子任务的进度.

        百分比刻意**封顶在 95%** —— 嵌入完成之后还要重建知识图谱、写盘、
        刷新运行时, 那些没有细粒度进度。若这里直接冲到 100%, 用户会以为
        已经结束但界面还停在"处理中", 反而更焦虑。
        """
        with self._lock:
            job = self._jobs.get(task_id)
            if job is None:
                return
            job.done_units = int(done)
            job.total_units = int(total)
            if total > 0:
                job.percent = min(95.0, done / total * 95.0)
            job.message = message or f"正在重建向量索引 {done}/{total}"
            job.updated_at = time.time()

    def mark_phase(self, task_id: str, message: str, percent: Optional[float] = None) -> None:
        """推进到某个不可细分的阶段 (如"正在写库")."""
        with self._lock:
            job = self._jobs.get(task_id)
            if job is None:
                return
            job.message = message
            if percent is not None:
                job.percent = percent
            job.updated_at = time.time()

    def mark_done(self, task_id: str, result: Dict[str, Any]) -> None:
        with self._lock:
            job = self._jobs.get(task_id)
            if job is None:
                return
            job.state = STATE_DONE
            job.percent = 100.0
            job.message = "已完成"
            job.result = result
            job.updated_at = time.time()

    def mark_failed(self, task_id: str, error: str) -> None:
        with self._lock:
            job = self._jobs.get(task_id)
            if job is None:
                return
            job.state = STATE_FAILED
            job.message = "失败"
            job.error = error
            job.updated_at = time.time()

    # -- 查询 -------------------------------------------------------- #
    def running_count(self) -> int:
        with self._lock:
            return sum(1 for j in self._jobs.values()
                       if j.state in (STATE_QUEUED, STATE_RUNNING))

    def list_recent(self, limit: int = 10) -> List[Dict[str, Any]]:
        with self._lock:
            jobs = sorted(self._jobs.values(),
                          key=lambda j: j.created_at, reverse=True)[:limit]
            return [j.to_dict(include_result=False) for j in jobs]


#: 全局单例 —— 与 api/routes.py 里的 _PRODUCTS_WRITE_GATE 同一用法
IMPORT_JOBS = ImportJobRegistry()
