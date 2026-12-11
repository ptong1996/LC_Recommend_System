# _*_ coding : utf-8 _*_
"""过载保护与成本控制 — 限流 / 并发闸门 / 日预算 / 结果缓存.

解决的是同一类问题的四个层次 (背景见 ``config.RateLimitConfig``):

1. **频率限流** (:class:`RateLimiter`)
   按经理维度 + 全局维度做滑动窗口计数。挡误触与脚本刷量。
2. **并发闸门** (:class:`ConcurrencyGate`)
   长任务 (推荐一次 ~20s, 单请求占 2 个线程) 同时执行数必须封顶。闸门拿不到
   就**快速失败**, 而不是排队等线程 —— 后者会让 Starlette 的 40 线程池被占满,
   连 ``/api/products`` 都转圈 (实测 20 个并发长推荐即整站假死)。
3. **日预算熔断** (:class:`DailyBudget`)
   兜住"前面都没挡住"的极端情况: 一次推荐 = 7 次 LLM 计费调用, 超预算直接拒绝。
4. **结果缓存** (:class:`TTLCache`)
   同客户 + 同问题 + 同画像 + 同产品库版本 → 直接复用, 不重复计费。

全部为**进程内**实现。多实例部署时每个实例各算一份, 相当于总量放大 N 倍 ——
认真上生产应在网关/Redis 做全局限流; 这里是"应用层别再完全不设防"的兜底,
且刻意做成零依赖 (不引 Redis), 与本项目"单机可跑"的定位一致。
"""
from __future__ import annotations

import logging
import threading
import time
from collections import deque
from datetime import date
from typing import Any, Dict, Optional, Tuple

log = logging.getLogger("lc_recommend_system.rate_limit")


class SlidingWindow:
    """滑动窗口计数 — 每个 key 一个时间戳队列, 超过窗口就丢.

    用队列而不是"固定窗口计数器": 固定窗口在跨窗口边界时能放过 2 倍流量,
    对"每分钟 6 次推荐"这种低阈值场景影响很明显。
    """

    def __init__(self, limit: int, window_seconds: float = 60.0, max_keys: int = 10000):
        self.limit = max(1, int(limit))
        self.window = float(window_seconds)
        self.max_keys = max_keys
        self._lock = threading.Lock()
        self._hits: Dict[str, deque] = {}

    def check(self, key: str) -> Tuple[bool, int]:
        """记一次并判断是否放行 → ``(allowed, retry_after_seconds)``."""
        now = time.time()
        cutoff = now - self.window
        with self._lock:
            q = self._hits.get(key)
            if q is None:
                if len(self._hits) >= self.max_keys:
                    self._evict_locked(now)
                q = self._hits[key] = deque()
            while q and q[0] <= cutoff:
                q.popleft()
            if len(q) >= self.limit:
                # 最早那次滑出窗口时就能再来 —— 直接告诉调用方等多久
                return False, max(1, int(q[0] + self.window - now) + 1)
            q.append(now)
            return True, 0

    def _evict_locked(self, now: float) -> None:
        """键太多时清掉整窗已空/已过期的 key —— 否则字典只增不减 (长跑内存只涨)."""
        cutoff = now - self.window
        dead = [k for k, q in self._hits.items() if not q or q[-1] <= cutoff]
        for k in dead:
            self._hits.pop(k, None)
        if len(self._hits) >= self.max_keys:      # 还是满的 → 丢掉最早写入的一批
            for k in list(self._hits.keys())[: self.max_keys // 4]:
                self._hits.pop(k, None)
            log.warning("限流器键数量达上限, 已强制清理一批 (窗口 %.0fs)", self.window)

    @property
    def key_count(self) -> int:
        with self._lock:
            return len(self._hits)


class RateLimiter:
    """按经理 + 全局的两级限流.

    ⚠️ 基于 threading.Lock, 仅单进程内有效. 本项目 _warn_if_multi_worker 默认
    阻断多 worker 部署 (见 server.py), 当前安全. 若未来上多 worker 需换 Redis 后端.

    ``enabled=False`` 时 :meth:`check` 一律放行 (用于单测/排障), 但**仍记账**,
    这样打开开关后能看到真实用量。
    """

    def __init__(self, cfg):
        self.enabled = bool(getattr(cfg, "enabled", True))
        self.api_user = SlidingWindow(
            max(1, int(getattr(cfg, "per_user_per_minute", 120))), 60.0)
        self.rec_user = SlidingWindow(
            max(1, int(getattr(cfg, "recommend_per_user_per_minute", 6))), 60.0)
        self.rec_global = SlidingWindow(
            max(1, int(getattr(cfg, "recommend_global_per_minute", 60))), 60.0)

    @staticmethod
    def _key(prefix: str, ident: str) -> str:
        return f"{prefix}:{(ident or 'anonymous').strip().lower()}"

    def check_api(self, manager_id: str) -> Tuple[bool, int]:
        """通用 API 限流 — 只按经理维度 (客户查询/产品检索这类读接口)."""
        allowed, wait = self.api_user.check(self._key("api", manager_id))
        return (allowed or not self.enabled), wait

    def check_recommend(self, manager_id: str) -> Tuple[bool, int, str]:
        """推荐限流 → ``(allowed, retry_after, scope)``; scope 说明撞的是哪一层.

        先查全局再查个人: 全局被打满时不该先扣个人的配额 (否则全局恢复后
        个人配额已经被误伤)。
        """
        allowed_g, wait_g = self.rec_global.check("__global__")
        if not allowed_g:
            return (not self.enabled), wait_g, "global"
        allowed_u, wait_u = self.rec_user.check(self._key("rec", manager_id))
        return (allowed_u or not self.enabled), wait_u, "user"

    def stats(self) -> Dict:
        with self.rec_global._lock:                       # noqa: SLF001 — 只读快照
            g = len(self.rec_global._hits.get("__global__", ()))
        return {
            "enabled": self.enabled,
            "api_keys": self.api_user.key_count,
            "recommend_keys": self.rec_user.key_count,
            "recommend_global_used": g,
            "recommend_global_limit": self.rec_global.limit,
            "recommend_user_limit": self.rec_user.limit,
            "api_user_limit": self.api_user.limit,
        }


class ConcurrencyGate:
    """长任务并发闸门 —— 拿不到就快速失败, 不排队.

    ⚠️ 基于 threading.Lock, 仅单进程内有效. 本项目 _warn_if_multi_worker 默认
    阻断多 worker 部署 (见 server.py), 当前安全. 若未来上多 worker 需换 Redis 后端.

    与 ``Semaphore.acquire(timeout=...)`` 的差别只在语义: 这里把"拿不到"转成
    一个明确的"当前忙"结论, 让上层返回 429/503 并提示重试, 而不是把请求压在
    线程池里。实测: 不设闸门时 20 个并发长推荐即可占满 40 线程池 → 整站假死。
    """

    def __init__(self, limit: int = 8, name: str = "long_task"):
        self.limit = max(1, int(limit))
        self.name = name
        self._sem = threading.BoundedSemaphore(self.limit)
        self._lock = threading.Lock()
        self._in_flight = 0
        self._rejected = 0
        self._peak = 0

    def acquire(self, timeout: float = 5.0) -> bool:
        got = self._sem.acquire(timeout=max(0.0, float(timeout)))
        with self._lock:
            if got:
                self._in_flight += 1
                self._peak = max(self._peak, self._in_flight)
            else:
                self._rejected += 1
        if not got:
            log.warning("并发闸门已满 (%d/%d) — 本次请求被拒 (累计拒绝 %d 次)",
                        self._in_flight, self.limit, self._rejected)
        return got

    def release(self) -> None:
        with self._lock:
            if self._in_flight > 0:
                self._in_flight -= 1
        try:
            self._sem.release()
        except ValueError:                                   # pragma: no cover
            log.error("并发闸门 release 次数多于 acquire — 已忽略")

    def stats(self) -> Dict:
        with self._lock:
            return {"limit": self.limit, "in_flight": self._in_flight,
                    "peak": self._peak, "rejected": self._rejected}


class DailyBudget:
    """按自然日计数的预算熔断 (用于 LLM 调用次数).

    ``limit<=0`` = 不限。日切按**本机时区**, 因为"每天几点算新的一天"是
    业务口径 (工作日的账不该在 UTC 零点翻篇)。计数只增不减, 日切时归零。
    """

    def __init__(self, limit: int = 0, name: str = "llm_chat"):
        self.limit = max(0, int(limit or 0))
        self.name = name
        self._lock = threading.Lock()
        self._day: date = date.today()
        self._used = 0
        self._blocked = 0

    def _roll(self) -> None:
        today = date.today()
        if today != self._day:
            log.info("%s 日预算已跨日重置 (昨日用掉 %d 次)", self.name, self._used)
            self._day, self._used = today, 0

    def allow(self, cost: int = 1) -> bool:
        """是否还允许再花 ``cost`` 次. 不限量时恒为 True."""
        if self.limit <= 0:
            return True
        with self._lock:
            self._roll()
            if self._used + cost > self.limit:
                self._blocked += 1
                return False
            return True

    def spend(self, n: int = 1) -> None:
        if self.limit <= 0 or n <= 0:
            return
        with self._lock:
            self._roll()
            self._used += n

    def consume(self, cost: int = 1) -> bool:
        """原子地"检查余量并扣减一次" → True 表示放行.

        等价于 ``allow()`` 后 ``spend()``, 但两步在**同一把锁内**完成, 消除
        TOCTOU: 否则 allow 通过、spend 之前, 另一线程也能 allow 通过, 预算被
        超额放行.
        """
        if self.limit <= 0:
            return True
        with self._lock:
            self._roll()
            if self._used + cost > self.limit:
                self._blocked += 1
                return False
            self._used += cost
            return True

    def stats(self) -> Dict:
        with self._lock:
            self._roll()
            return {"limit": self.limit or None, "used": self._used,
                    "remaining": (self.limit - self._used) if self.limit else None,
                    "blocked": self._blocked}


class TTLCache:
    """带 TTL 与条数上限的进程内缓存 (推荐结果复用).

    为什么必须有: 同一客户同一个问题, 经理很可能会**再点一次**(网络卡了、看漏了),
    没有缓存就是全额重复计费 (7 次 LLM 调用)。有了它, TTL 内的重复点击零成本。

    key 里必须带**产品库版本**与**画像指纹** —— 产品库更新或客户画像变了之后,
    同一个问题本就该给出不同答案, 不能命中老结果。
    """

    def __init__(self, ttl: float = 300.0, max_items: int = 200):
        self.ttl = float(ttl)
        self.max_items = max(1, int(max_items))
        self._lock = threading.Lock()
        self._data: Dict[str, Tuple[float, Any]] = {}
        self.hits = 0
        self.misses = 0

    def get(self, key: str) -> Optional[Any]:
        now = time.time()
        with self._lock:
            item = self._data.get(key)
            if not item:
                self.misses += 1
                return None
            expires_at, value = item
            if expires_at <= now:
                self._data.pop(key, None)
                self.misses += 1
                return None
            self.hits += 1
            return value

    def set(self, key: str, value: Any) -> None:
        with self._lock:
            if len(self._data) >= self.max_items:
                # 先清过期; 还满就丢最早到期的 —— 简单 LRU 近似, 够用
                now = time.time()
                for k in [k for k, (exp, _) in self._data.items() if exp <= now]:
                    self._data.pop(k, None)
                while len(self._data) >= self.max_items:
                    oldest = min(self._data, key=lambda k: self._data[k][0])
                    self._data.pop(oldest, None)
            self._data[key] = (time.time() + self.ttl, value)

    def clear(self) -> int:
        with self._lock:
            n = len(self._data)
            self._data.clear()
            return n

    def stats(self) -> Dict:
        with self._lock:
            total = self.hits + self.misses
            return {
                "items": len(self._data),
                "ttl": self.ttl,
                "hits": self.hits,
                "misses": self.misses,
                "hit_rate": round(self.hits / total, 4) if total else None,
            }


class ProviderCallBudget:
    """包在 LLM 客户端外面, 统计/限制真实调用次数.

    为什么不改 ``llm_client`` 内部: 那会把"配额"这个横切关注点塞进通信层,
    且 Mock 客户端也得跟着改。这里用代理式包装, 只关心 ``chat`` 被调了几次。

    代理规则 (不透明的属性访问最容易埋坑, 所以写清楚):
        · ``_`` 开头的属性留在包装器自己身上 (内部状态);
        · 其余属性**读写都转发给被包装的客户端** —— ``last_chat_degraded``
          这类线程局部的降级标记必须由原客户端持有, 否则并发时会串台。
    """

    def __init__(self, client, budget: DailyBudget,
                 counter: Optional[DailyBudget] = None):
        object.__setattr__(self, "_client", client)
        object.__setattr__(self, "_budget", budget)
        object.__setattr__(self, "_counter", counter)
        object.__setattr__(self, "_counter_lock", threading.Lock())
        object.__setattr__(self, "_blocked_calls", 0)

    def __getattr__(self, item):
        return getattr(object.__getattribute__(self, "_client"), item)

    def __setattr__(self, key, value):
        if key.startswith("_"):
            object.__setattr__(self, key, value)
        else:
            setattr(object.__getattribute__(self, "_client"), key, value)

    @property
    def blocked_calls(self) -> int:
        return object.__getattribute__(self, "_blocked_calls")

    def _is_billable(self) -> bool:
        """真实调用才计入预算 —— mock 客户端离线且不计费, 不该占额度.

        判定走 ``describe()["live"]`` (两个客户端实现都有这个字段), 拿不到就
        **按可计费处理** (保守: 宁可多限也不放任)。
        """
        client = object.__getattribute__(self, "_client")
        describe = getattr(client, "describe", None)
        if callable(describe):
            try:
                return bool(describe().get("live"))
            except Exception:                                # noqa: BLE001
                return True
        return True

    def chat(self, *args, **kwargs):
        budget = object.__getattribute__(self, "_budget")
        billable = self._is_billable()
        if billable and not budget.consume(1):
            object.__setattr__(self, "_blocked_calls",
                               object.__getattribute__(self, "_blocked_calls") + 1)
            log.error("LLM 日调用预算已用完 (%s) — 拒绝新的模型调用", budget.stats())
            raise RuntimeError(
                "今日模型调用预算已用完, 已暂停新的推荐请求 "
                "(如需继续请调整 LC_LLM_DAILY_BUDGET 或次日再试)")
        out = object.__getattribute__(self, "_client").chat(*args, **kwargs)
        if billable:
            counter = object.__getattribute__(self, "_counter")
            if counter is not None:
                counter.spend(1)
        return out

    def chat_stream(self, *args, **kwargs):
        """流式对话 — 预算口径与 chat() 一致, 但**检查时机特殊**.

        为什么不能像 chat() 那样"调完再计数":
        chat_stream 返回的是生成器, 方法体在**第一次 next() 时才开始执行**。
        若沿用 chat() 的写法, 预算检查和计数都会推迟到生成器被迭代 ——
        而 SSE 路由是在生成器外部包了一层线程去迭代的, 拿不到这个时机。
        更要紧的是: 一旦预算耗尽, 调用方必须**在开始流式之前**就收到异常,
        否则前端会先收到一个 meta 事件, 然后流到一半才失败。

        所以这里在**拿到生成器的这一刻**就做预算检查和扣减, 再把真正的生成器
        原样返回。代价是: 极少数情况下生成器可能根本没被迭代 (调用方拿到后
        就丢弃), 这一次会被多记一笔 —— 相比"跑满整个回答却不计费", 这个偏差
        是安全的方向。
        """
        budget = object.__getattribute__(self, "_budget")
        billable = self._is_billable()
        if billable and not budget.consume(1):
            object.__setattr__(self, "_blocked_calls",
                               object.__getattribute__(self, "_blocked_calls") + 1)
            log.error("LLM 日调用预算已用完 (%s) — 拒绝新的流式对话", budget.stats())
            raise RuntimeError(
                "今日模型调用预算已用完, 已暂停新的对话请求 "
                "(如需继续请调整 LC_LLM_DAILY_BUDGET 或次日再试)")
        out = object.__getattribute__(self, "_client").chat_stream(*args, **kwargs)
        if billable:
            counter = object.__getattribute__(self, "_counter")
            if counter is not None:
                counter.spend(1)
        return out

    def stats(self) -> Dict:
        budget = object.__getattribute__(self, "_budget")
        return {**budget.stats(),
                "blocked_calls": object.__getattribute__(self, "_blocked_calls")}
