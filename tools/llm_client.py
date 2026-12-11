# _*_ coding : utf-8 _*_
"""
LLM客户端封装 - 统一接口, 支持多 Provider 切换

支持的实现:
    - MockLLMClient   测试 / Demo 用 (默认, 永远可用)
    - OpenAIClient    真调用 OpenAI 或任何 OpenAI-兼容 API (DeepSeek, Moonshot, Doubao 等)
"""
import json
import math
import os
import re
import threading
import time
import zlib
import logging
from abc import ABC, abstractmethod
from typing import List, Dict, Optional, Any, Iterator
from dataclasses import dataclass

from models.taxonomy import PRODUCT_TYPE_CN

log = logging.getLogger("lc_recommend_system.llm_client")


@dataclass
class LLMMessage:
    """LLM消息"""
    role: str      # "system", "user", "assistant"
    content: str


class EmbeddingUnavailableError(RuntimeError):
    """嵌入服务不可用, 且**没有已知维度**可以安全兜底.

    为什么抛错而不是返回一个"猜维度"的向量:
    本地哈希词袋向量默认 1536 维, 而真实嵌入模型 (通义千问 text-embedding-v4)
    是 1024 维。首批嵌入就失败时, "真实维度"还没被观测到 —— 此时兜底等于猜。
    猜错的后果不是"召回差一点", 而是向量库里同时存在两种维度的向量, 之后每一次
    检索的 ``np.dot(query_vec, item_vec)`` 都因形状不匹配抛 ValueError ——
    **降级反而把整个推荐接口打挂**。让上游明确失败, 比产出坏数据好。
    """


class OperationCancelled(RuntimeError):
    """本次推荐已被放弃 (端到端超时) —— 不再发起新的模型调用.

    推荐超时后返回 504, 但 worker 线程还在跑、还在
    烧模型调用, 也还在占着并发闸门。`recommend_timeout` 与单次任务实际耗时
    不匹配时 (真实 qwen-plus 常撞 30s 超时, 一次完整推荐可达数分钟), 8 个闸门位
    会被"已超时但仍在跑"的任务占满 → 后续所有推荐返回 429 "当前忙",
    而用户看到的永远是超时 —— **表现为整站推荐不可用, 但服务"健康"**。
    """


#: 取消事件按**线程局部**存放: 只有 worker 线程自己看得到 (别的线程不受影响,
#: 也不会串号 —— 与 last_chat_degraded 用的是同一套思路)。
_cancel_ctx = threading.local()


def set_cancel_event(event) -> None:
    """在当前线程挂上/摘掉取消事件 (None = 摘掉)."""
    _cancel_ctx.event = event


def is_cancelled() -> bool:
    """当前线程是否已被要求放弃."""
    ev = getattr(_cancel_ctx, "event", None)
    return bool(ev is not None and ev.is_set())


def check_cancelled() -> None:
    """在**发起新的模型调用前**调用 —— 已被放弃就立刻抛, 不再消耗额度.

    这是"可中断点": 一次推荐有 7~8 次模型调用, 超时后下一个调用点就会退出,
    而不是把剩下几次全部烧完。
    """
    if is_cancelled():
        raise OperationCancelled("本次推荐已被放弃 (端到端超时), 不再发起新的模型调用")


class BaseLLMClient(ABC):
    """LLM 客户端抽象基类"""

    #: 该客户端是否真的在调外部模型. MockLLMClient 恒为 False.
    #: 上层靠它区分"模型写的"和"模板套的" —— 缺 key 时整层都是 mock,
    #: 若不给结果打标, 假话术和真话术在界面上长得一模一样.
    is_live: bool = False

    #: **最近一次** chat() 是否走了降级兜底. 每次 chat 开头会重置.
    #: 做成状态而不是改返回值签名: 后者要动 3 个业务调用点 + 全部测试桩.
    #: ⚠️ OpenAIClient 把它实现为**线程局部**存储 —— generator.generate_batch
    #: 现在是并发调 chat 的, 用普通实例属性会让并发请求互相覆盖标记.
    last_chat_degraded: bool = False

    #: 最近一次降级的原因 (已截断, 给界面 tooltip 用)
    last_chat_error: str = ""

    #: **最近一次** embed() 是否走了降级兜底 (退回本地哈希词袋向量).
    #:
    #: 为什么必须有它: 真实模式下库里存的是真语义
    #: 向量, 而某次 query 嵌入失败会**静默**退回哈希词袋 —— 那不是语义可比量,
    #: 与真向量算余弦相似度得到的是**无意义排序**, 却仍以 semantic 权重 0.40 混进
    #: 最终推荐。经理看到的 5 只产品, 召回依据其实已经失效, 而界面上没有任何提示。
    #: 同款处理见 last_chat_degraded (线程局部, 并发下不串号)。
    last_embed_degraded: bool = False

    #: 最近一次 embed 降级 / 失败的原因
    last_embed_error: str = ""

    @abstractmethod
    def chat(self, messages: List[LLMMessage],
             temperature: float = 0.3,
             response_format: Optional[str] = None) -> str:
        pass

    def chat_fast(self, messages: List[LLMMessage],
                  temperature: float = 0.3,
                  response_format: Optional[str] = None) -> str:
        """轻量任务的快通道 — 意图识别等简单分类走这里.

        配了 fast_model (LC_LLM_FAST_MODEL) 时用小模型 (如 qwen-turbo),
        没配时退回 chat (主模型), 行为不变. 默认实现就是调 chat ——
        子类 (OpenAIClient) 覆写它来真正切模型.
        """
        return self.chat(messages, temperature, response_format)

    @abstractmethod
    def embed(self, texts: List[str]) -> List[List[float]]:
        pass

    def chat_stream(self, messages: List[LLMMessage],
                    temperature: float = 0.3) -> Iterator[str]:
        """流式对话 — 逐块 yield 文本增量 (仅新增接口, 不影响 chat/chat_fast).

        为什么单独开一个方法而不是给 chat 加 stream 参数:
        chat() 的返回类型是 str, 被意图识别 / 精排 / 话术三处按"完整字符串"
        消费 (其中两处还要 ``response_format="json"`` 交给 SDK 解析)。把返回
        类型改成生成器会让这三处全部失效, 收益远小于风险。所以流式单独走一条
        方法, chat() 语义一字不动。

        默认实现退回「非流式 + 一次性吐出」: 保证子类不覆写也能用 —— 只是退化成
        假流式。OpenAIClient 覆写它来真正逐块转发。
        """
        yield self.chat(messages, temperature)


def _first_env(*names: str, default: str = "") -> str:
    """按顺序返回第一个非空环境变量 (同一语义存在多个别名时用)."""
    for n in names:
        v = os.environ.get(n)
        if v:
            return v
    return default


class OpenAIClient(BaseLLMClient):
    """OpenAI 兼容客户端 (兼容 deepseek / moonshot / doubao / 通义千问 等).

    协议就是 OpenAI 的那套, 所以换服务商只改 base_url + 模型名, 代码不动.

    api_key 优先级:
        1) api_key 参数
        2) LC_LLM_API_KEY / DASHSCOPE_API_KEY / OPENAI_API_KEY 环境变量
        3) 都没有 → 打 ERROR 并自动降级到 MockLLMClient (系统仍能跑)
    """

    def __init__(self,
                 api_key: Optional[str] = None,
                 base_url: str = "",
                 chat_model: str = "",
                 embed_model: str = "",
                 embed_dim: int = 0,
                 embed_batch: int = 10,
                 timeout: float = 30.0,
                 max_retries: int = 2,
                 fast_model: str = ""):
        self.api_key = api_key or _first_env(
            "LC_LLM_API_KEY", "DASHSCOPE_API_KEY", "OPENAI_API_KEY")
        self.base_url = (base_url
                         or _first_env("LC_LLM_BASE_URL", "OPENAI_BASE_URL",
                                       default="https://api.openai.com/v1"))
        self.chat_model = (chat_model
                           or _first_env("LC_LLM_MODEL", "OPENAI_CHAT_MODEL",
                                         default="gpt-4o-mini"))
        # fast_model: 轻量任务 (意图识别) 用的小模型, 配了 LC_LLM_FAST_MODEL 才生效,
        # 否则 chat_fast 退回 chat_model — 零破坏.
        self.fast_model = (fast_model
                           or _first_env("LC_LLM_FAST_MODEL", ""))
        self.embed_model = (embed_model
                            or _first_env("LC_LLM_EMBED_MODEL", "OPENAI_EMBED_MODEL",
                                          default="text-embedding-3-small"))
        # embed_dim=0 表示"用服务商默认维度"
        self.embed_dim = int(embed_dim or os.environ.get("LC_LLM_EMBED_DIM") or 0)
        # 单次 embed 的条数上限: 通义千问 text-embedding-v3/v4 是 10, 别超
        self.embed_batch = max(1, int(
            embed_batch or os.environ.get("LC_LLM_EMBED_BATCH") or 10))
        self.timeout = timeout
        self.max_retries = max_retries
        self._client = None

        # 降级标记的存放处 —— 见下面 last_chat_degraded 的 property 说明.
        # 必须在任何 chat() 之前建好, 所以放在 __init__ 里.
        self._tls = threading.local()
        # stats 是跨线程共享的计数器, "+=" 不是原子操作, 并发时会丢计数.
        # 计数准不准直接决定界面上"降级了几次"是否可信, 所以加锁.
        self._stats_lock = threading.Lock()

        # 运行期**真实**状况 — 给 /api/runtime_mode 看.
        # 存在的理由: 配了真 key 但某类调用一直在静默降级时, 光看 "llm": "xxx-live"
        # 根本发现不了, 必须把降级次数摊开.
        self.stats: Dict[str, Any] = {
            "chat_live": 0, "chat_fallback": 0,
            "embed_live": 0, "embed_fallback": 0,
            "embed_dim": None, "last_error": "",
        }

        self._use_real = bool(self.api_key)
        # is_live 是给上层看的"这份内容到底是不是模型写的"标志位.
        # 注意它会在下面 openai 包缺失时被改回 False —— 那种情况下虽然配了 key,
        # 实际仍全程 mock, 若不改会让界面谎报 "live".
        self.is_live = self._use_real
        # 兜底 mock **必须无条件创建**: 曾经只在"没 key"分支里建, 于是真 key 模式下
        # chat() 重试耗尽后那行 `self._mock.chat(...)` 直接 AttributeError ——
        # 等于"降级兜底"本身是坏的, 外部服务一抖动就把 500 抛给前端.
        self._mock = MockLLMClient()
        self._mock_by_dim: Dict[int, MockLLMClient] = {}

        if not self._use_real:
            log.warning(
                "[OpenAIClient] 未提供 API Key — 降级到 mock. "
                "在 .env 里配 LC_LLM_API_KEY 即可启用真实模型."
            )
        else:
            try:
                import openai                 # type: ignore
                self._client = openai.OpenAI(
                    api_key=self.api_key, base_url=self.base_url,
                    timeout=self.timeout, max_retries=self.max_retries,
                )
                log.info("[OpenAIClient] live mode (base_url=%s, chat=%s, embed=%s%s)",
                         self.base_url, self.chat_model, self.embed_model,
                         f", dim={self.embed_dim}" if self.embed_dim else "")
            except ImportError:
                log.error("[OpenAIClient] `openai` 包未安装 — 退化到 mock")
                self._use_real = False
                self.is_live = False

    # 降级标记走**线程局部**存储.
    #
    # 背景: engine/generator.generate_batch 改成并发跑多条话术后, 多个 chat()
    # 会同时进行. 若标记还是普通实例属性, 线程 A 在 chat 开头那次复位
    # (self.last_chat_degraded = False) 会把线程 B 刚刚置上的"已降级"冲掉 ——
    # 结果就是"真降级了却标成正常", 恰好是这条标记要防的事.
    # 线程局部后: 每个线程只看到自己那次调用的结果; 串行场景行为完全不变.
    @property
    def last_chat_degraded(self) -> bool:
        return bool(getattr(self._tls, "degraded", False))

    @last_chat_degraded.setter
    def last_chat_degraded(self, value: bool) -> None:
        self._tls.degraded = bool(value)

    @property
    def last_chat_error(self) -> str:
        return getattr(self._tls, "error", "") or ""

    @last_chat_error.setter
    def last_chat_error(self, value: str) -> None:
        self._tls.error = value or ""

    # 嵌入的降级标记同样走线程局部 (理由与 chat 完全一致)
    @property
    def last_embed_degraded(self) -> bool:
        return bool(getattr(self._tls, "embed_degraded", False))

    @last_embed_degraded.setter
    def last_embed_degraded(self, value: bool) -> None:
        self._tls.embed_degraded = bool(value)

    @property
    def last_embed_error(self) -> str:
        return getattr(self._tls, "embed_error", "") or ""

    @last_embed_error.setter
    def last_embed_error(self, value: str) -> None:
        self._tls.embed_error = value or ""

    def describe(self) -> Dict[str, Any]:
        """安全摘要 — **不回显 api_key**."""
        return {
            "live":              self._use_real,
            "base_url":          self.base_url,
            "chat_model":        self.chat_model,
            "embed_model":       self.embed_model,
            "embed_dim_config":  self.embed_dim or None,
            "embed_dim_actual":  self.stats["embed_dim"],
            "embed_batch":       self.embed_batch,
            "calls": {
                "chat_live":      self.stats["chat_live"],
                "chat_fallback":  self.stats["chat_fallback"],
                "embed_live":     self.stats["embed_live"],
                "embed_fallback": self.stats["embed_fallback"],
            },
            "last_error":        self.stats["last_error"] or None,
        }


    # chat                                                                #
    def chat(self, messages: List[LLMMessage],
             temperature: float = 0.3,
             response_format: Optional[str] = None) -> str:
        return self._do_chat(messages, temperature, response_format,
                             self.chat_model)

    def chat_fast(self, messages: List[LLMMessage],
                  temperature: float = 0.3,
                  response_format: Optional[str] = None) -> str:
        """轻量任务快通道 — 用 fast_model (没配 LC_LLM_FAST_MODEL 时退回 chat_model).

        意图识别这种简单分类任务用小模型 (如 qwen-turbo) 足够, 且快 2-3 倍.
        重试 / 降级 / 统计 逻辑与 chat 完全一致, 只换模型名.
        """
        return self._do_chat(messages, temperature, response_format,
                             self.fast_model or self.chat_model)

    def _do_chat(self, messages: List[LLMMessage],
                 temperature: float, response_format: Optional[str],
                 model_name: str) -> str:
        # 已被放弃就别再烧额度 (可中断点)
        check_cancelled()
        # 先复位 —— 否则上一次的降级状态会"粘"到这一次, 把正常结果误标成降级
        self.last_chat_degraded = False
        self.last_chat_error = ""

        if not self._use_real:
            return self._mock.chat(messages, temperature, response_format)

        # 重试 + 简单指数退避
        last_error: Optional[Exception] = None
        for attempt in range(self.max_retries + 1):
            try:
                kwargs: Dict[str, Any] = {
                    "model": model_name,
                    "messages": [{"role": m.role, "content": m.content}
                                 for m in messages],
                    "temperature": temperature,
                }
                if response_format == "json":
                    kwargs["response_format"] = {"type": "json_object"}
                response = self._client.chat.completions.create(**kwargs)
                with self._stats_lock:
                    self.stats["chat_live"] += 1
                return response.choices[0].message.content or ""
            except Exception as e:
                last_error = e
                with self._stats_lock:
                    self.stats["last_error"] = str(e)[:200]
                wait = 0.6 * (2 ** attempt)
                log.warning("[OpenAIClient] chat attempt %d failed: %s (retry in %.1fs)",
                            attempt + 1, e, wait)
                if attempt < self.max_retries:
                    time.sleep(wait)
        # 全部失败 — 降级. 同时置位 last_chat_degraded: 调用方据此给结果打
        # "降级生成"标记, 否则这段 mock 话术与真模型写的完全无法区分.
        with self._stats_lock:
            self.stats["chat_fallback"] += 1
        self.last_chat_degraded = True
        self.last_chat_error = str(last_error)[:200] if last_error else ""
        log.error("[OpenAIClient] chat 全 %d 次失败, 退回 mock: %s",
                  self.max_retries + 1, last_error)
        return self._mock.chat(messages, temperature, response_format)

    # chat_stream                                                          #
    def chat_stream(self, messages: List[LLMMessage],
                    temperature: float = 0.3) -> Iterator[str]:
        """流式对话 — 逐块 yield 文本增量.

        **只在真的能流式时才走流式**: 未接真模型 (无 key / 单测) 时直接走 mock
        的整段文本一次吐出, 避免让 mock 假装逐字。

        失败语义与 chat() 对齐, 但**必须小心一个差异**: chat() 是「全部重试失败 →
        整体退回 mock」。流式做不到这一点 —— 一旦已经把前半段吐给浏览器, 就不能
        再"退回 mock 重新说一遍", 否则用户会看到两段拼接的回答。

        所以这里采取「**首块之前可重试, 首块之后不重试**」:
          · 还没吐出任何内容 → 与 chat() 一样重试, 全部失败则降级为 mock 文本
          · 已经吐出内容     → 只记日志并把异常抛给上层 (由 SSE 层发 error 事件),
                               绝不凭空续写

        ``last_chat_degraded`` 同样在开始时复位, 结束/降级时置位, 供调用方判断。
        """
        check_cancelled()
        self.last_chat_degraded = False
        self.last_chat_error = ""

        if not self._use_real:
            text = self._mock.chat(messages, temperature, None)
            if text:
                yield text
            return

        last_error: Optional[Exception] = None
        for attempt in range(self.max_retries + 1):
            emitted = False          # 本轮是否已向调用方吐出过内容
            try:
                kwargs: Dict[str, Any] = {
                    "model": self.chat_model,
                    "messages": [{"role": m.role, "content": m.content}
                                 for m in messages],
                    "temperature": temperature,
                    "stream": True,
                }
                stream = self._client.chat.completions.create(**kwargs)
                for chunk in stream:
                    choices = getattr(chunk, "choices", None) or []
                    if not choices:
                        continue
                    delta = getattr(choices[0], "delta", None)
                    piece = getattr(delta, "content", None) if delta else None
                    if piece:
                        emitted = True
                        yield piece
                with self._stats_lock:
                    self.stats["chat_live"] += 1
                return
            except Exception as e:                                # noqa: BLE001
                last_error = e
                with self._stats_lock:
                    self.stats["last_error"] = str(e)[:200]
                log.warning("[OpenAIClient] stream attempt %d failed: %s",
                            attempt + 1, e)
                # 已经吐过内容 → 不能重试也不能降级, 直接把异常交给上层
                if emitted:
                    self.last_chat_degraded = True
                    self.last_chat_error = str(last_error)[:200]
                    raise
                if attempt < self.max_retries:
                    time.sleep(0.6 * (2 ** attempt))

        # 全程未吐出任何内容才降级 —— 此时浏览器侧还是空的, 换成 mock 不会串话
        with self._stats_lock:
            self.stats["chat_fallback"] += 1
        self.last_chat_degraded = True
        self.last_chat_error = str(last_error)[:200] if last_error else ""
        log.error("[OpenAIClient] stream 全 %d 次失败, 退回 mock: %s",
                  self.max_retries + 1, last_error)
        text = self._mock.chat(messages, temperature, None)
        if text:
            yield text

    # embed                                                                #
    def embed(self, texts: List[str]) -> List[List[float]]:
        """批量嵌入 — 自动按 embed_batch 切块.

        为什么要切: 服务商对单次请求的条数有硬上限 (通义千问 text-embedding-v3/v4
        是 10 条), 一次塞 147 个产品会直接 400.
        """
        check_cancelled()
        if not self._use_real:
            return self._mock.embed(texts)
        if not texts:
            return []

        out: List[List[float]] = []
        size = max(1, self.embed_batch)
        for start in range(0, len(texts), size):
            out.extend(self._embed_chunk(texts[start:start + size]))
        return out

    def _embed_chunk(self, chunk: List[str]) -> List[List[float]]:
        """单批嵌入.

        先带 ``dimensions`` 参数试 —— 通义千问 v3/v4 与 OpenAI text-embedding-3-*
        都支持, 指定维度能省存储; 若服务商不认这个参数会回 400, 那就去掉它再试一次.

        失败时的行为分两种:
          · **已知真实维度** → 用同维度的哈希词袋兜底 (不会混维), 并把
            ``last_embed_degraded`` 置位 —— 本次语义召回不可信, 必须让上层看见;
          · **维度未知** → **抛** ``EmbeddingUnavailableError``, 绝不拿一个猜出来的
            维度去凑数。猜错的代价是把库里的向量混成两种维度, 检索时 np.dot 形状
            不匹配 → 推荐接口直接 500。
        """
        self.last_embed_degraded = False
        self.last_embed_error = ""
        attempts: List[Dict[str, Any]] = []
        if self.embed_dim:
            attempts.append({"dimensions": self.embed_dim})
        attempts.append({})                       # 不带 dimensions 的兜底尝试

        last_err: Optional[Exception] = None
        for kwargs in attempts:
            try:
                response = self._client.embeddings.create(
                    input=chunk, model=self.embed_model, **kwargs,
                )
                # 按 index 回填 — 服务商不保证返回顺序, 顺序错了向量就和产品错配了
                vecs: List[Optional[List[float]]] = [None] * len(chunk)
                for item in response.data:
                    idx = getattr(item, "index", None)
                    if idx is None:
                        idx = sum(1 for v in vecs if v is not None)
                    if 0 <= idx < len(vecs):
                        vecs[idx] = item.embedding
                filled = [v for v in vecs if v is not None]
                if len(filled) != len(chunk):
                    raise ValueError(
                        f"embeddings 返回条数不符: {len(filled)}/{len(chunk)}")
                self.stats["embed_live"] += 1
                self.stats["embed_dim"] = len(filled[0])
                return filled                     # type: ignore[return-value]
            except Exception as e:                # noqa: BLE001 — 要兜底
                last_err = e
                self.stats["last_error"] = str(e)[:200]
                log.warning("[OpenAIClient] embed 失败 (参数=%s, %d 条): %s",
                            list(kwargs) or "默认", len(chunk), e)

        self.stats["embed_fallback"] += 1
        self.last_embed_degraded = True
        self.last_embed_error = str(last_err)[:200] if last_err else ""

        known_dim = int(self.stats.get("embed_dim") or 0) or int(self.embed_dim or 0)
        if not known_dim:
            # 真实向量维度**完全未知** (首批就失败, 且没显式配 LC_LLM_EMBED_DIM)。
            # 此时任何兜底维度都是猜的: mock 默认 1536 / 真实多半 1024 —— 一旦
            # 猜错就写进库里, 之后每次检索都在 np.dot 上形状不匹配。
            # 宁可整体失败 (上游会看到明确的错), 也不要产出"看起来能用"的坏向量。
            log.error("[OpenAIClient] embed 连续失败, 且**真实向量维度未知** —— "
                      "拒绝用哈希词袋兜底 (会与库内向量混维, 检索直接报错)。"
                      "原因: %s", last_err)
            raise EmbeddingUnavailableError(
                f"嵌入服务不可用且维度未知: {last_err}") from last_err

        log.error("[OpenAIClient] embed 连续失败, 该批 %d 条退回 %d 维 mock 向量 "
                  "(与真实维度一致 → 不会混维, 但**本次语义召回不可信**, "
                  "结果里会带 embed_degraded 标记)", len(chunk), known_dim)
        return self._mock_for_embedding().embed(chunk)

    def _mock_for_embedding(self) -> "MockLLMClient":
        """取一个**维度与真实嵌入一致**的兜底 mock.

        为什么不能直接用 self._mock: 它默认 1536 维, 而真实模型可能是 1024 维.
        一旦某批真实嵌入失败、兜底返回 1536 维向量, 向量库里就混了两种维度,
        检索时 np.dot 会因形状不匹配直接抛 ValueError —— 降级反而把服务打挂.
        """
        dim = self.stats["embed_dim"] or self.embed_dim or self._mock.embedding_dim
        if dim == self._mock.embedding_dim:
            return self._mock
        if dim not in self._mock_by_dim:
            self._mock_by_dim[dim] = MockLLMClient(embedding_dim=dim)
        return self._mock_by_dim[dim]


class MockLLMClient(BaseLLMClient):
    """纯Mock客户端 - 用于单元测试 / Demo.

    行为:
        1) 优先匹配 caller 传的 responses 字典 (向后兼容)
        2) 没匹配时, 从 user message 抽取 user_query, 按关键词分桶
           生成差异化响应 — 模拟"query 影响结果"
        3) embed 用确定性伪随机 (可复现)

    embedding_dim 应与 vector_store.dimension 保持一致.
    """

    # query 关键词 → 意图分桶
    # 注: goal 名字必须跟以下三处保持一致:
    #     1) agents/intent_agent.py SYSTEM_PROMPT 合法 investment_goal
    #     2) tools/kg_builder.py 主概念节点 (concept_<goal>)
    #     3) models/behavior.py _extract_concept 映射
    #     三处分裂的后果: 真实 LLM 按 prompt 输出 *_fund, 而 KG 用无后缀 →
    #     graph 召回全空. 改这里时三处要一起改.
    #
    # 不存每个桶的"偏好产品 ID"列表 — 产品库一换就全断, 改为在精排时
    #       按候选产品的真实属性 (分类/风险/期限/流动性/收益) 与 intent 匹配打分.
    _INTENT_BUCKETS = [
        # (关键词集合, 投资目标, 时间, 风险偏好, 流动性需求)
        ({"教育", "孩子", "学费", "教育金", "升学"},
         "education_fund", "long", "moderate", "low"),
        ({"养老", "退休", "养老规划", "社保", "添颐"},
         "retirement_fund", "long", "moderate", "low"),
        ({"应急", "备用金", "流动性", "活期", "短期", "周转"},
         "emergency_fund", "short", "conservative", "high"),
        ({"高收益", "翻倍", "激进", "成长", "权益", "股票"},
         "capital_growth", "long", "aggressive", "low"),
        ({"保本", "安全", "不能亏", "保守", "本金"},
         "wealth_preservation", "medium", "conservative", "medium"),
        ({"收入", "现金流", "分红", "利息", "债", "稳健", "稳定", "固收"},
         "steady_income", "medium", "moderate", "medium"),
    ]

    # ---- 意图 → 精排打分的属性偏移表 ------------------------------------ #
    # 每个投资目标关心的产品属性, 值 = 该属性上的加分权重
    _GOAL_PREFERENCE = {
        "emergency_fund": {
            "product_type":  {"cash_management": 1.0, "non_cash": 0.80,
                              "regular_open_type": 0.90,
                              "period_type": 0.35, "fixed_income": 0.55},
            "open_type":     {"每日开放": 1.0, "最短持有期": 0.55, "投资周期": 0.35,
                              "定期开放": 0.15},
            "max_hold_days": 30,
            "max_drawdown":  0.0005,
            "min_return":    0.008,
        },
        "wealth_preservation": {
            "product_type":  {"cash_management": 0.90, "non_cash": 0.80,
                              "regular_open_type": 0.85,
                              "period_type": 0.70, "fixed_income": 1.0},
            "risk_max":      2,
            "max_drawdown":  0.004,
            "min_return":    0.012,
        },
        "steady_income": {
            "product_type":  {"cash_management": 0.70, "non_cash": 0.65,
                              "regular_open_type": 0.70,
                              "period_type": 0.75, "fixed_income": 1.0,
                              "mixed": 0.25},
            "max_drawdown":  0.010,
            "min_return":    0.018,
        },
        "education_fund": {
            "product_type":  {"fixed_income": 1.0, "non_cash": 0.80,
                              "regular_open_type": 0.75,
                              "period_type": 0.60, "cash_management": 0.45,
                              "mixed": 0.50},
            "hold_range":    (180, 1200),
            "risk_max":      2,
            "max_drawdown":  0.010,
            "min_return":    0.020,
        },
        "retirement_fund": {
            "hold_min":      365,
            "product_type":  {"fixed_income": 1.0, "non_cash": 0.70,
                              "regular_open_type": 0.60,
                              "period_type": 0.55, "cash_management": 0.35,
                              "mixed": 0.70},
            "theme":         ("养老", "添颐", "安享", "心益"),
            "min_return":    0.022,
        },
        "capital_growth": {
            "product_type":  {"mixed": 1.0, "equity": 1.0, "non_cash": 0.35,
                              "fixed_income": 0.30,
                              "regular_open_type": 0.10, "period_type": 0.25,
                              "cash_management": 0.05},
            "max_drawdown":  0.060,      # 只做"别太极端"的软约束
            "min_return":    0.030,
            "prefer_high_return": True,
        },
    }

    # 候选行里的"分类"给 LLM 看的是中文标签 (见 matching_agent._llm_rerank),
    # 打分前必须还原成机器键, 否则 product_type 维度永远吃兜底分.
    _TYPE_KEY_BY_LABEL = {v: k for k, v in PRODUCT_TYPE_CN.items()}

    # 风险偏好 → 期望档位 (与属性表配合, 越接近越加分)
    _RISK_PREF_TARGET = {"conservative": 1, "moderate": 2, "aggressive": 3}
    # 流动性需求 → 期望最短持有天数上限
    _LIQUIDITY_TARGET = {"high": 30, "medium": 180, "low": 1095}
    # 期限 → 期望最短持有天数下限
    _HORIZON_TARGET = {"short": (0, 40), "medium": (30, 400), "long": (200, 2000)}

    def __init__(self, responses: Optional[Dict[str, str]] = None,
                 embedding_dim: int = 1536, seed: Optional[int] = None):
        self.responses = responses or {}
        self.embedding_dim = embedding_dim
        self._rng_base = seed
        self.call_history: List[Dict] = []

    def describe(self) -> Dict[str, Any]:
        """与 OpenAIClient.describe() 同构 — 让上层不必区分客户端类型."""
        return {
            "live":             False,
            "base_url":         None,
            "chat_model":       "mock",
            "embed_model":      f"hash-bag-{self.embedding_dim}",
            "embed_dim_config": self.embedding_dim,
            "embed_dim_actual": self.embedding_dim,
            "embed_batch":      None,
            "calls": {
                "chat_live": 0, "chat_fallback": 0,
                "embed_live": 0, "embed_fallback": 0,
            },
            "last_error": None,
        }

    @staticmethod
    def _extract_user_query(content: str) -> str:
        """从 LLM prompt 抽取用户的原始 query.
        如果没有"用户表述:"模式, 试从 intent JSON/dict 反查 goal."""
        import re
        # 1) "用户表述: \"...\"" (intent prompt)
        m = re.search(r'用户表述:\s*"([^"]+)"', content)
        if m:
            return m.group(1)
        # 2) intent JSON 的 investment_goal — 单引号 (Python dict) 或双引号 (JSON)
        m = re.search(r"""['"]investment_goal['"]\s*:\s*['"]([^'"]+)['"]""", content)
        if m:
            goal = m.group(1)
            for kws, g, *_ in MockLLMClient._INTENT_BUCKETS:
                if g == goal and kws:
                    return " ".join(kws)
        return content  # 兜底

    @classmethod
    def _classify_intent(cls, query: str) -> Dict:
        """根据 query 关键词分桶 → 结构化 intent."""
        matched = []
        for keywords, goal, horizon, risk, liq in cls._INTENT_BUCKETS:
            for kw in keywords:
                if kw in query:
                    matched.append((len(kw), goal, horizon, risk, liq))
                    break
        # 按关键词长度排 — 更长的关键词(更具体)优先
        matched.sort(key=lambda x: -x[0])
        if matched:
            _, goal, horizon, risk, liq = matched[0]
        else:
            goal, horizon, risk, liq = "steady_income", "medium", "moderate", "medium"
        return {
            "investment_goal": goal,
            "time_horizon": horizon,
            "risk_preference": risk,
            "liquidity_need": liq,
            "amount_range": "10万-50万",
            "confidence": 0.78,
            "clarification_questions": [],
        }

    # 精排: 按候选产品的真实属性打分                                        #
    @classmethod
    def _score_candidate(cls, feat: Dict, intent: Dict) -> float:
        """候选产品属性 vs 意图 → 0~1 匹配分.

        feat 来自 matching agent 拼进 prompt 的候选行 (见 _llm_rerank).
        """
        goal = intent.get("investment_goal") or "steady_income"
        pref = cls._GOAL_PREFERENCE.get(goal, cls._GOAL_PREFERENCE["steady_income"])
        score = 0.0
        weight_sum = 0.0

        # 1) 产品分类匹配
        tmap = pref.get("product_type")
        if tmap:
            raw_type = (feat.get("product_type") or "").strip()
            ptype = cls._TYPE_KEY_BY_LABEL.get(raw_type, raw_type)
            weight_sum += 0.42
            score += 0.42 * tmap.get(ptype, 0.10)

        # 2) 开放方式匹配
        omap = pref.get("open_type")
        if omap:
            weight_sum += 0.18
            score += 0.18 * omap.get(feat.get("open_type") or "", 0.20)

        # 3) 期限匹配 (最短持有天数)
        days = feat.get("min_hold_days") or 0
        weight_sum += 0.16
        lo, hi = cls._HORIZON_TARGET.get(intent.get("time_horizon") or "medium",
                                        (30, 400))
        if lo <= days <= hi:
            score += 0.16
        elif days < lo:
            score += 0.16 * max(0.0, 1 - (lo - days) / 400.0)
        else:
            score += 0.16 * max(0.0, 1 - (days - hi) / 1200.0)
        # 流动性要求叠加覆盖
        liq_cap = cls._LIQUIDITY_TARGET.get(intent.get("liquidity_need") or "medium", 180)
        if days <= liq_cap:
            score += 0.06
        weight_sum += 0.06
        if feat.get("hold_cap") and days > feat["hold_cap"]:
            score -= 0.10

        # 4) 风险贴合度 (用户风险偏好 ≠ 越低越好, 而是越贴近越合适)
        target = cls._RISK_PREF_TARGET.get(intent.get("risk_preference") or "moderate", 2)
        lvl = feat.get("risk_level_num") or 2
        weight_sum += 0.12
        if lvl <= target:
            score += 0.12 * (1.0 - 0.25 * (target - lvl))
        else:
            score += 0.12 * max(0.0, 1 - 0.6 * (lvl - target))
        hard_max = pref.get("risk_max")
        if hard_max and lvl > hard_max:
            score -= 0.18

        # 5) 收益水平
        ret = feat.get("return_1y")
        weight_sum += 0.14
        if ret is None:
            score += 0.14 * 0.5
        else:
            floor = pref.get("min_return", 0.015)
            score += 0.14 * min(1.0, max(0.0, (ret - floor * 0.3) / (floor * 1.6)))
            if pref.get("prefer_high_return"):
                score += 0.08 * min(1.0, ret / 0.10)

        # 6) 回撤控制
        dd = feat.get("drawdown_1y")
        dd_cap = pref.get("max_drawdown")
        weight_sum += 0.10
        if dd is None:
            score += 0.10 * 0.5
        elif dd_cap is None:
            score += 0.10 * max(0.0, 1 - dd / 0.10)
        elif dd <= dd_cap:
            score += 0.10
        else:
            score += 0.10 * max(0.0, 1 - (dd - dd_cap) / 0.05)

        # 7) 主题命中 (与产品名/标签比对)
        themes = pref.get("theme")
        if themes:
            txt = feat.get("text") or ""
            weight_sum += 0.10
            if any(t in txt for t in themes):
                score += 0.10

        return round(score / (weight_sum or 1.0), 4)

    @staticmethod
    def _parse_candidates(content: str) -> List[Dict]:
        """解析 matching agent 拼出的候选行.

        行格式 (matching_agent._llm_rerank 生成):
            - <pid> | <分类> | <风险档位> | <开放方式> | <最短持有天数> | <近1年年化> | <近1年回撤> | 名称
        """
        out: List[Dict] = []
        for line in content.splitlines():
            line = line.strip()
            if not line.startswith("- "):
                continue
            cells = [c.strip() for c in line[2:].split("|")]
            if len(cells) < 3:
                continue
            pid = cells[0].split()[0] if cells[0] else ""
            if not re.match(r"^[A-Za-z0-9_\-]+$", pid):
                continue

            def _f(idx):
                if idx >= len(cells):
                    return None
                m = re.search(r"-?\d+(?:\.\d+)?", cells[idx])
                return float(m.group(0)) if m else None

            feat = {
                "product_id":     pid,
                "product_type":   cells[1] if len(cells) > 1 else "",
                "open_type":      cells[3] if len(cells) > 3 else "",
                "min_hold_days":  _f(4) or 0,
                "return_1y":      _f(5),
                "drawdown_1y":    _f(6),
                "text":           cells[7] if len(cells) > 7 else "",
                "channels":       cells[8] if len(cells) > 8 else "",
            }
            m = re.search(r"PR(\d)", cells[2] if len(cells) > 2 else "")
            feat["risk_level_num"] = int(m.group(1)) if m else 2
            out.append(feat)
        return out

    def chat(self, messages: List[LLMMessage],
             temperature: float = 0.3,
             response_format: Optional[str] = None) -> str:
        self.call_history.append({
            "messages": messages,
            "temperature": temperature,
            "response_format": response_format,
        })
        content = messages[-1].content if messages else ""
        # 1) caller 自定义 response 优先
        for key, resp in self.responses.items():
            if key in content:
                return resp
        # 2) 精排 prompt — 按候选产品的真实属性打分排序
        #    注意: 必须先于 intent 分支判断, 因为精排 prompt 里也含 investment_goal
        is_ranking = ("排序" in content or "ranked_ids" in content.lower()
                      or "候选产品" in content)
        if is_ranking:
            user_query = self._extract_user_query(content)
            intent = self._classify_intent(user_query)
            # 若 prompt 里直接给了 intent JSON, 优先用它
            m = re.search(r'"investment_goal"\s*:\s*"([^"]+)"', content)
            if m:
                intent = dict(intent)
                intent["investment_goal"] = m.group(1)
                for k, pat in (("risk_preference", r'"risk_preference"\s*:\s*"([^"]+)"'),
                               ("time_horizon",    r'"time_horizon"\s*:\s*"([^"]+)"'),
                               ("liquidity_need",  r'"liquidity_need"\s*:\s*"([^"]+)"')):
                    mm = re.search(pat, content)
                    if mm:
                        intent[k] = mm.group(1)

            cands = self._parse_candidates(content)
            if not cands:
                return json.dumps({"ranked_ids": [], "reasons": {}})
            scored = sorted(
                cands,
                key=lambda f: self._score_candidate(f, intent),
                reverse=True,
            )
            reasons = {
                f["product_id"]: f"匹配『{intent['investment_goal']}』"
                                 f"（分类/期限/风险/收益综合得分 "
                                 f"{self._score_candidate(f, intent):.2f}）"
                for f in scored
            }
            return json.dumps({
                "ranked_ids": [f["product_id"] for f in scored],
                "reasons": reasons,
            }, ensure_ascii=False)
        if "投资意图" in content or "investment_goal" in content.lower():
            user_query = self._extract_user_query(content)
            return json.dumps(self._classify_intent(user_query), ensure_ascii=False)
        return json.dumps({"result": "default"})

    # embed: 确定性哈希词袋向量                                             #
    def _tokenize(self, text: str) -> List[str]:
        """切词: 中文按 unigram + bigram, 英文/数字按连续段."""
        tokens: List[str] = []
        for chunk in re.findall(r"[\u4e00-\u9fff]+|[A-Za-z0-9_.%\-]+", text or ""):
            if re.match(r"^[\u4e00-\u9fff]+$", chunk):
                tokens.extend(chunk)                              # unigram
                tokens.extend(chunk[i:i + 2] for i in range(len(chunk) - 1))
            else:
                tokens.append(chunk.lower())
        return tokens

    def embed(self, texts: List[str]) -> List[List[float]]:
        """确定性哈希词袋向量 (hashing trick + L2 归一化).

        为什么不用零向量: 产品库扩到 100+ 之后, 零向量会让"语义召回"退化成
        "按字典序取前 N 个", 语义通道名存实亡. 这里的词袋虽然粗糙, 但它是
        **真实**的文本重合度 — 产品文档里写了"固定收益类 / 最短持有期 / 低波动"
        等中文标签, query 侧也带上同样的中文概念词, 两边就能对上.
        同一文本永远得到同一向量 → 单测可复现; 真实 LLM 会 override 本方法.
        """
        out: List[List[float]] = []
        dim = self.embedding_dim
        for text in texts:
            vec = [0.0] * dim
            for tok in self._tokenize(text):
                h = zlib.crc32(tok.encode("utf-8"))
                idx = h % dim
                sign = 1.0 if (h >> 16) & 1 else -1.0
                vec[idx] += sign
            norm = math.sqrt(sum(v * v for v in vec))
            if norm > 0:
                vec = [v / norm for v in vec]
            out.append(vec)
        return out


# 统一构造入口 — CLI (main.py) 与 Web (api/server.py) 共用, 避免两边判定漂移       #
# MockLLMClient 的静态"推荐理由"模板 (两个入口共用).
#
# ⚠️ **只放 "推荐理由" 这一个 key**。一旦给 "投资意图" / "排序" 也塞死响应,
# MockLLMClient 就会用硬编码绕开关键词分桶, 于是 query 不再影响推荐结果 ——
# 那等于把 mock 变成了"结果与输入无关"的假系统, 别加回来。
_MOCK_REASON_TEMPLATE = (
    '{"summary": "符合您的需求和风险偏好", '
    '"detail": "稳健可控的理财选择", '
    '"risk_disclosure": "理财有风险，投资需谨慎", '
    '"data_source": "基于产品公开披露数据"}'
)


def build_llm_client(config=None) -> tuple:
    """按配置造 LLM 客户端 — CLI 与 Web 共用同一套判定.

    放在这里而不是各自入口里各写一份, 是为了避免"两边慢慢漂移". 项目已经吃过
    一次这个亏: indexer 曾经在 main/server 各写一遍, server 侧按 risk_level_num
    正确落库, main 侧用旧映射表查 "PR2" 查不到 → 147 个产品风险档全兜底成 3,
    PR2 客户召回为空.

    Args:
        config: ``config.LLMConfig``; 不传则从环境变量解析.

    Returns:
        ``(client, mode_label)`` — mode_label 直接可放 /api/runtime_mode, 形如
        ``"dashscope-live"`` / ``"mock"`` / ``"mock (缺少 API Key)"``.
    """
    if config is None:
        from config import LLMConfig                  # 局部导入: 避免模块级环依赖
        config = LLMConfig.from_env()

    if config.enabled and config.api_key:
        client = OpenAIClient(
            api_key=config.api_key,
            base_url=config.base_url,
            chat_model=config.model,
            embed_model=config.embed_model,
            embed_dim=config.embed_dim,
            embed_batch=config.embed_batch,
            timeout=config.timeout,
            max_retries=config.max_retries,
            fast_model=config.fast_model,
        )
        # 配了 api_key 但 openai 包缺失 (或初始化失败) 时, OpenAIClient 会**内部**
        # 退化到 mock (is_live=False). 这种情况下 mode 标签必须如实标成
        # <provider>-mock, 否则 /api/runtime_mode 会向运维谎报"在用真模型".
        if getattr(client, "is_live", True):
            return client, f"{config.provider}-live"
        log.error("已配置 API Key, 但 LLM 客户端实际未启用真模型 (is_live=False) "
                  "— mode 标签标为 %s-mock", config.provider)
        return client, f"{config.provider}-mock"

    if config.enabled:
        # "半配置": 开了开关却没配 key. 必须显式报错 —— 否则会一直以为在用真模型,
        # 实际全程 mock, 排查成本很高.
        log.error("LC_LLM_ENABLED=1 但没读到 API Key (LC_LLM_API_KEY / "
                  "DASHSCOPE_API_KEY / OPENAI_API_KEY 都没有) — 回落 mock")
        label = "mock (缺少 API Key)"
    else:
        label = "mock"

    # 缺 key 时让 mock 的维度跟 LC_LLM_EMBED_DIM 对齐, 免得向量库宣称的维度
    # 与实际写入的不一致 (Chroma 会因此 raise).
    mock = MockLLMClient(
        responses={"推荐理由": _MOCK_REASON_TEMPLATE},
        embedding_dim=config.embed_dim or 256,
        seed=42,
    )
    return mock, label
