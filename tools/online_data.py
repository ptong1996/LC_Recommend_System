"""在线产品数据客户端 — 与本地知识库互补的公开数据源.

设计目标:
- 抽象基类 + Mock + Requests 实现, 切换不影响上层.
- 自带 TTL 磁盘缓存, 减少网络抖动.
- 网络异常/接口不存在时, 默认返回缓存或 mock, 不阻塞主流程.

支持的字段: 动态行情类 (年化收益、最新净值、回撤、规模、更新时间).
不强制覆盖的权威字段 (产品号/名称/风险等级/起购/...) 由本地权威.

环境变量:
    LC_ONLINE_BACKEND
        - "mock"      : 始终使用 MockOnlineClient (默认, 保证稳定)
        - "requests"  : 使用 RequestsOnlineClient 真实 HTTP 调用
        - "auto"      : 优先 requests, 失败降级 mock
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Dict, List, Optional

log = logging.getLogger("lc_recommend_system.online_data")


# 数据契约                                                                        #
@dataclass
class OnlineFundData:
    """一只基金的联网实时数据.
    字段集合保持精简, 与本地权威字段不重叠.
    """
    fund_code: str
    name: Optional[str] = None
    annual_return_1y: Optional[float] = None     # 年化收益 (1 年)
    annual_return_3y: Optional[float] = None
    annual_return_7d: Optional[float] = None     # 近 7 日年化
    max_drawdown_1y: Optional[float] = None      # 最大回撤 (1 年)
    latest_nav:       Optional[float] = None     # 最新单位净值
    scale:            Optional[float] = None     # 规模 (亿元)
    source:           str = "unknown"             # 数据来源标识
    fetched_at:       float = 0.0                 # Unix 时间戳

    def to_dict(self) -> Dict:
        return {k: v for k, v in asdict(self).items() if v is not None and v != ""}

    def merge_into(self, product: Dict) -> Dict:
        """把联网数据合并进产品字典 (不动 AUTHORITATIVE 字段)."""
        merged = dict(product)
        for k, v in self.to_dict().items():
            if k == "fund_code":
                continue
            mapped = {
                "annual_return_1y": "annualized_return_1y",
                "annual_return_7d": "annualized_return_7d",
                "max_drawdown_1y":  "max_drawdown_1y",
                "latest_nav":       "latest_nav",
                "scale":            "scale",
                "name":             "name_online",   # 不覆盖本地 name
                "fetched_at":       "_fetched_at",
                "source":           "_online_source",
            }.get(k, k)
            if mapped == "name_online":
                merged.setdefault("name_online", v)
            else:
                merged[mapped] = v
        merged.setdefault("_online_source", self.source)
        merged.setdefault("_fetched_at", self.fetched_at)
        return merged


# 抽象基类                                                                        #
class OnlineDataClient(ABC):
    """在线数据客户端抽象."""

    name: str = "abstract"

    @abstractmethod
    def fetch_one(self, fund_code: str) -> Optional[OnlineFundData]:
        """获取单只基金/产品的实时公开数据. 失败返回 None."""

    def fetch_many(self, fund_codes: List[str]) -> Dict[str, OnlineFundData]:
        """批量获取 — 默认循环 fetch_one."""
        out: Dict[str, OnlineFundData] = {}
        for code in fund_codes:
            try:
                data = self.fetch_one(code)
                if data is not None:
                    out[code] = data
            except Exception as e:  # noqa: BLE001
                log.warning("获取 %s 失败: %s", code, e)
        return out

    # ------ 缓存层 ------ #
    def __init__(self, cache_path: Optional[str] = None, ttl_seconds: int = 1800):
        self._cache: Dict[str, OnlineFundData] = {}
        self._ttl = ttl_seconds
        self._cache_path = Path(cache_path) if cache_path else None
        if self._cache_path and self._cache_path.exists():
            try:
                self._load_cache()
            except Exception as e:  # noqa: BLE001
                log.warning("加载联网缓存失败: %s", e)

    # --- 缓存辅助方法 ---
    def _load_cache(self) -> None:
        with open(self._cache_path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        for code, fields in raw.items():
            self._cache[code] = OnlineFundData(**fields, fund_code=code)

    def _save_cache(self) -> None:
        if not self._cache_path:
            return
        self._cache_path.parent.mkdir(parents=True, exist_ok=True)
        raw = {code: d.to_dict() for code, d in self._cache.items()}
        with open(self._cache_path, "w", encoding="utf-8") as f:
            json.dump(raw, f, ensure_ascii=False, indent=2)

    def _get_cached(self, fund_code: str) -> Optional[OnlineFundData]:
        cached = self._cache.get(fund_code)
        if not cached:
            return None
        if (time.time() - cached.fetched_at) > self._ttl:
            return None  # 过期不算
        return cached

    def _put_cache(self, data: OnlineFundData) -> None:
        self._cache[data.fund_code] = data
        self._save_cache()


# Mock — 确定性, 用于 demo/离线/兜底                                                #
class MockOnlineClient(OnlineDataClient):
    """所有 fund_code 返回固定的合理回放数据.

    优点:
    - 完全离线, 永不失败
    - 同 fund_code 永远返回相同数据 → 测试可复现
    - 接口结构稳定, 即使底层东方财富/天天基金接口全挂也不影响 demo
    """

    name = "mock"

    MOCK_TABLE: Dict[str, Dict] = {
        "000013": {"annual_return_1y": 0.0185, "annual_return_7d": 0.0172,
                    "max_drawdown_1y": 0.001, "latest_nav": 1.0234, "scale": 1250.0,
                    "name": "天弘余额宝货币"},
        "110017": {"annual_return_1y": 0.042, "annual_return_7d": 0.038,
                    "max_drawdown_1y": 0.015, "latest_nav": 1.45, "scale": 130.0,
                    "name": "易方达增强回报债券A"},
        "000001": {"annual_return_1y": 0.085, "annual_return_7d": 0.045,
                    "max_drawdown_1y": 0.12, "latest_nav": 3.21, "scale": 480.0,
                    "name": "华夏成长混合"},
        "161039": {"annual_return_1y": 0.15, "annual_return_7d": 0.082,
                    "max_drawdown_1y": 0.25, "latest_nav": 2.18, "scale": 65.0,
                    "name": "景顺长城内需增长混合"},
    }

    def __init__(self):
        super().__init__()
        self.source_tag = "mock-replay"

    def fetch_one(self, fund_code: str) -> Optional[OnlineFundData]:
        cached = self._get_cached(fund_code)
        if cached:
            return cached
        row = self.MOCK_TABLE.get(fund_code)
        if not row:
            return None
        data = OnlineFundData(
            fund_code=fund_code,
            source=self.source_tag,
            fetched_at=time.time(),
            **row,
        )
        self._put_cache(data)
        return data


# Requests — 真实 HTTP 调用, 失败可降级到缓存/Mock                                   #
class RequestsOnlineClient(OnlineDataClient):
    """基于 requests 的公开数据抓取.

    已知接口 (2025 之前可用, 接口变动请覆盖 _fetch_from_eastmoney):
    - 天天基金历史净值/估值:  fundgz.1234567.com.cn  (已停, 保留示例)
    - 东方财富 fundF10:
        https://fundf10.eastmoney.com/FundArchives/api/pefundbenefit.ashx
        ?type=1, mode=0, code=<fund_code>

    接口可随时挂掉, 我们用 try/except + 缓存兜底.
    """

    name = "requests"

    # 兜底接口 — 便于用户自己替换新接口
    DEFAULT_HEADERS = {
        "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 13_0) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"),
        "Referer": "https://fundf10.eastmoney.com/",
    }

    ENDPOINT_TEMPLATE = (
        "https://fundf10.eastmoney.com/FundArchives/api/pefundbenefit.ashx"
        "?type=1&mode=0&code={code}&rt={ts}"
    )

    def __init__(self,
                 cache_path: Optional[str] = "data/online_cache.json",
                 ttl_seconds: int = 1800,
                 timeout: int = 5):
        super().__init__(cache_path=cache_path, ttl_seconds=ttl_seconds)
        self._timeout = timeout
        self._requests = None  # lazy import

    def _get_requests(self):
        if self._requests is None:
            import requests as _r
            self._requests = _r
        return self._requests

    def fetch_one(self, fund_code: str) -> Optional[OnlineFundData]:
        cached = self._get_cached(fund_code)
        if cached:
            return cached

        try:
            data = self._fetch_from_eastmoney(fund_code)
        except Exception as e:   # noqa: BLE001
            log.warning("HTTP 抓取 %s 失败: %s — 走缓存/null", fund_code, e)
            data = None

        if data is not None:
            self._put_cache(data)
            return data

        # 网络失败时, 返回陈旧缓存 (即使过期也算数, 优于 None)
        stale = self._cache.get(fund_code)
        if stale:
            log.info("返回陈旧缓存: %s (%.1f 分钟前)",
                     fund_code, (time.time() - stale.fetched_at) / 60)
            return stale
        return None

    def _fetch_from_eastmoney(self, fund_code: str) -> Optional[OnlineFundData]:
        """东方财富基金收益接口 — 接口结构变动请覆盖此方法.

        返回 jsonr.DATA 一级数组, 每元素形如:
          [date, value, percent_chg]
        取最近一条 + 一年回望近似计算年化与最大回撤.
        """
        import requests as _r

        url = self.ENDPOINT_TEMPLATE.format(code=fund_code, ts=int(time.time() * 1000))
        resp = _r.get(url, headers=self.DEFAULT_HEADERS,
                      timeout=self._timeout)
        if resp.status_code != 200:
            return None

        text = resp.text
        if not text:
            return None

        # 接口有时返回 var X=... JSONP — 去掉外层
        m = re.search(r"\{.*\}", text, re.DOTALL)
        if not m:
            return None
        try:
            payload = json.loads(m.group(0))
        except json.JSONDecodeError:
            return None

        rows = (payload.get("Data", {}) or {}).get("DATA") or []
        if not rows or len(rows) < 2:
            return None

        # rows[-1] 最新, rows[0] 一年前
        latest_nav = float(rows[-1][1])
        oldest_nav = float(rows[0][1])

        annual_return_1y = (latest_nav - oldest_nav) / oldest_nav if oldest_nav else None
        # 简单 7 日年化 = 最近 7 天的累积 * (365/7)
        if len(rows) >= 8:
            nav_7d_ago = float(rows[-8][1])
            ret_7d = (latest_nav - nav_7d_ago) / nav_7d_ago
            annual_return_7d = ret_7d * (365 / 7) if nav_7d_ago else None
        else:
            annual_return_7d = None

        # 最大回撤 (1 年窗口)
        max_dd = 0.0
        peak = rows[0][1]
        for _, nav_, *_ in rows:
            v = float(nav_)
            peak = max(peak, v)
            dd = (peak - v) / peak if peak else 0
            max_dd = max(max_dd, dd)

        return OnlineFundData(
            fund_code=fund_code,
            annual_return_1y=annual_return_1y,
            annual_return_7d=annual_return_7d,
            max_drawdown_1y=max_dd,
            latest_nav=latest_nav,
            source="eastmoney-fundF10",
            fetched_at=time.time(),
        )


# Router — 运行时根据环境变量/可用性选择后端                                          #
class OnlineDataRouter:
    """Router 提供一个统一入口, 内部按 LC_ONLINE_BACKEND 选择后端.

    后端可降级: requests 失败 → 自动回 Mock.
    """

    def __init__(self,
                 backend: Optional[str] = None,
                 cache_path: str = "data/online_cache.json"):
        backend = backend or os.environ.get("LC_ONLINE_BACKEND", "mock")
        self.backend = backend
        self.primary = self._make(backend, cache_path)
        self.fallback: Optional[OnlineDataClient] = None
        if self.primary.name != "mock":
            self.fallback = MockOnlineClient()

    @staticmethod
    def _make(backend: str, cache_path: str) -> OnlineDataClient:
        b = (backend or "mock").lower()
        if b == "requests":
            return RequestsOnlineClient(cache_path=cache_path)
        if b == "auto":
            # 默认优先 requests, 出错时由 router 切 mock
            return RequestsOnlineClient(cache_path=cache_path)
        return MockOnlineClient()

    @property
    def name(self) -> str:
        return self.primary.name

    def fetch_one(self, fund_code: str) -> Optional[OnlineFundData]:
        data = self.primary.fetch_one(fund_code)
        if data is not None:
            return data
        if self.fallback is not None:
            log.info("主客户端 (%s) 失败, 降级到 %s",
                     self.primary.name, self.fallback.name)
            return self.fallback.fetch_one(fund_code)
        return None

    def fetch_many(self, fund_codes: List[str]) -> Dict[str, OnlineFundData]:
        data = self.primary.fetch_many(fund_codes) if hasattr(self.primary, "fetch_many") else {}
        if self.fallback and len(data) < len(fund_codes):
            missing = [c for c in fund_codes if c not in data]
            if missing:
                fb_data = self.fallback.fetch_many(missing)
                data.update(fb_data)
        return data

    def status(self) -> Dict:
        return {
            "backend": self.backend,
            "active": self.primary.name,
            "fallback": self.fallback.name if self.fallback else None,
        }
