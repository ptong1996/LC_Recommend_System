"""产品数据源 = 本地 JSON 知识库 (+ 可选的外部行情插件).

定位
系统是**理财经理/产品经理展业辅助工具**, 产品数据以本地知识库
(data/products.json) 为唯一权威来源:

    LocalJSONDataSource      →  本地产品档案 (SSoT)
    HybridDataSource         →  本地缓存层 + 用户/行为数据委托
    OnlineDataClient (可选)  →  外部行情插件, 默认不启用

产品库的更新入口是 ``tools/product_sync.py`` (每日从产品系统接口同步) 或
``scripts/build_product_library.py`` (从业务 Excel 建库), 两者都会**原子地**
覆盖同一个 JSON 文件. 服务端通过 ``tools/catalog_manager.py`` 感知变化并重建
向量库/知识图谱 —— 本层只负责"读得到、读得对".

两条必须守住的约定
1. **筛选不能被吞**: ``get_products(filters)`` 必须支持 risk_level /
   product_type / product_id 之外的 keyword / open_type / series / sale_channel,
   否则 ``/api/products?keyword=&open_type=&series=&sale_channel=`` 的筛选会
   **静默失效** (永远返回全库). 统一委托给 ``LocalJSONDataSource._apply_filters``
   —— 只有一份筛选实现.
2. **meta 必须透出**: 路由用 ``getattr(ds, "meta", None)`` 取数据日期,
   Hybrid 层若缺该属性, 前端就一直拿到 data_date=null. 因此补齐 meta /
   catalog_version / loaded_at.
3. **权威字段漂移**: 之前写死 ``DEFAULT_AUTHORITATIVE``, 与产品库 _meta 里
   声明的 authoritative_fields 可能对不上 (同步新增字段后尤其明显). 现在优先
   读产品库自己声明的集合.
"""
from __future__ import annotations

import logging
import time
from typing import Dict, List, Optional, Set

from tools.data_source import BaseDataSource
from tools.local_data_source import LocalJSONDataSource
from tools.online_data import OnlineDataClient, OnlineFundData   # noqa: F401 (插件契约)

log = logging.getLogger("lc_recommend_system.hybrid_data_source")

# 本地永远不被外部行情覆盖的字段 — 兜底集合.
# 正常情况下会用产品库 _meta.authoritative_fields 里自己声明的集合 (见 __init__),
# 这里的常量只在产品库没声明时使用.
DEFAULT_AUTHORITATIVE = {
    "product_id", "parent_code", "name", "series", "tags", "issuer",
    "sale_channels", "inception_date", "risk_level", "risk_level_num",
    "product_type", "product_type_label", "open_type", "min_hold_days",
    "min_hold_label", "next_open_start", "next_open_end", "liquidity",
    "min_investment", "is_principal_guaranteed", "nav_date", "latest_nav",
    "benchmark", "benchmark_range", "returns", "drawdowns", "win_rates",
    "recovery_days", "asset_allocation", "data_date", "status",
    # 由 returns/drawdowns/win_rates 派生的引擎字段 — 同样属于"本地权威",
    # 否则外部行情会绕过 returns 直接改掉摊平后的年化收益/最大回撤.
    "annualized_return_1y", "annualized_return_7d", "max_drawdown_1y",
    "win_rate_1y", "return_1y_display", "display_period",
}

# 数据来源标记 (前端/接口展示用)
SOURCE_LOCAL = "local"


class HybridDataSource(BaseDataSource):
    """本地产品库 + 可选外部行情的合并实现.

    - 本地: LocalJSONDataSource (data/products.json) — SSoT
    - 外部: online_client (默认 None → 纯本地, 不发起任何网络请求)
    - 缓存: 本地缓存 TTL 5 分钟; 外部行情可用时同样 5 分钟内不重拉
    """

    def __init__(self,
                 local: "LocalJSONDataSource",
                 online_client: Optional[OnlineDataClient] = None,
                 authoritative_fields: Optional[Set[str]] = None,
                 user_behavior_source: Optional[BaseDataSource] = None,
                 cash_source: Optional[BaseDataSource] = None):
        """
        :param local:                  本地产品 JSON 知识库.
        :param online_client:          外部行情客户端; None = 纯本地模式 (默认).
        :param authoritative_fields:   不被外部行情覆盖的字段集合; None = 用产品库
                                       自己声明的 _meta.authoritative_fields.
        :param user_behavior_source:   用户档案与行为事件的独立数据源.
        :param cash_source:            现金管理类产品 (MySQL cash_product 表).
                                       与净值型产品**合并进同一个产品池**, 这样
                                       召回 / 合规 / 组合都不必特判来源;
                                       None = 当前部署没有现金类产品.
        """
        self.local = local
        self.online = online_client                     # None → 纯本地
        self.cash_source = cash_source
        if authoritative_fields:
            self.authoritative: Set[str] = set(authoritative_fields)
        else:
            # 优先用产品库自己声明的权威字段集合 —— 同步新增字段后自动生效,
            # 不需要再来改这里的常量 (改库不改代码).
            declared = set(local.authoritative_fields or ())
            self.authoritative = declared or set(DEFAULT_AUTHORITATIVE)
        self.user_behavior = user_behavior_source

        self._enriched_cache: Dict[str, Dict] = {}
        self._by_id: Dict[str, Dict] = {}
        self._enriched_at: float = 0.0
        self._cache_ttl: float = 300.0  # 5 分钟

    # 模式判定                                                            #
    @property
    def is_local_only(self) -> bool:
        return self.online is None

    @property
    def source(self) -> str:
        return SOURCE_LOCAL if self.is_local_only \
            else (self.online.name if hasattr(self.online, "name") else "external")

    # 元信息 (路由 / 前端要用)                                              #
    @property
    def meta(self) -> Dict:
        """产品库 _meta — 数据日期 / 同步时间 / 版本等."""
        return self.local.meta

    @property
    def loaded_at(self) -> float:
        return self.local.loaded_at

    @property
    def catalog_version(self) -> str:
        return self.local.catalog_version

    @property
    def product_path(self):
        return self.local.path

    def is_stale(self) -> bool:
        """磁盘产品库是否比内存新 (外部脚本/定时任务/手工改动)."""
        return self.local.is_stale()

    # 公共 API                                                            #
    def get_user_profile(self, user_id: str) -> Optional[Dict]:
        if self.user_behavior is None:
            return None
        try:
            return self.user_behavior.get_user_profile(user_id)
        except AttributeError:
            return None

    def get_behavior_events(self, user_id: str, strict: bool = False) -> List:
        """转发给客户侧数据源.

        ``strict=True`` 时**不吞**客户源的取数异常 —— 由调用方 (API 层) 决定
        是返回 503 还是照常展示。界面上的客户行为明细不能用"空列表"冒充
        "该客户没有行为记录"。
        """
        if self.user_behavior is None:
            return []
        try:
            return self.user_behavior.get_behavior_events(user_id, strict=strict)
        except TypeError:
            # 还没跟上 strict 签名的实现 (测试替身) —— 退回老调用
            try:
                return self.user_behavior.get_behavior_events(user_id)
            except AttributeError:
                return []
        except AttributeError:
            return []

    def get_all_user_ids(self) -> List[str]:
        if self.user_behavior is None:
            return []
        try:
            return self.user_behavior.get_all_user_ids()
        except AttributeError:
            return []

    def find_customers(self, manager_id: Optional[str] = None,
                       keyword: Optional[str] = None) -> List[Dict]:
        """行级数据权限取数 — 委托给客户侧数据源 (MySQL 或演示源).

        组合数据源本身不含客户, **必须显式转发**: 否则 API 层会退回到
        "遍历全部客户"的老路, 越权问题原样复现 (基类默认实现能跑但没索引,
        对几万客户是灾难)。
        """
        if self.user_behavior is None:
            return []
        try:
            return self.user_behavior.find_customers(manager_id=manager_id,
                                                     keyword=keyword)
        except AttributeError:
            return super().find_customers(manager_id=manager_id, keyword=keyword)

    def get_products(self, filters: Optional[Dict] = None) -> List[Dict]:
        """按条件检索 — 筛选逻辑与本地源**共用同一份实现**.

        未传 status / include_inactive 时, 默认只返回**在售**产品.
        """
        products = self._all_cached_enriched()
        return LocalJSONDataSource._apply_filters(products, filters or {})

    def all_products(self) -> List[Dict]:
        """不受状态过滤的完整列表 (含已下架)."""
        return list(self._enriched_cache.values())

    def get_product_by_id(self, product_id: str) -> Optional[Dict]:
        self._all_cached_enriched()          # 确保缓存可用
        return self._by_id.get(product_id)

    def get_market_context(self) -> Dict:
        return self.local.get_market_context()

    def stats(self) -> Dict:
        return self.local.stats()

    # 构建/刷新缓存                                                        #
    def refresh(self, force: bool = False) -> Dict:
        """重建产品缓存.

        纯本地模式: 以本地档案为准 (含已下架产品, 过滤在查询时做).
        外部行情模式: 拉一次行情并按权威字段保护规则合并.
        """
        # 用 all_products: 缓存里要保留已下架产品, 否则"下架审计"视图会瞎
        local_products = self.local.all_products()

        if self.is_local_only:
            summary = self._rebuild_local_only(local_products)
        else:
            summary = self._rebuild_with_external(local_products)

        self._enriched_at = time.time()
        log.info("产品库刷新: %d 个产品 (数据源=%s, catalog=%s)",
                 summary["products"], summary["backend"].get("active", "?"),
                 self.catalog_version)
        return summary

    # 兼容旧调用名
    def refresh_online(self, force: bool = False) -> Dict:
        return self.refresh(force=force)

    def reload_local(self) -> Dict:
        """强制重新读取本地 JSON (产品库文件被改后用)."""
        self.local.reload()
        self._enriched_cache = {}
        self._by_id = {}
        return self.refresh()

    def _merge_cash_products(self) -> None:
        """把现金管理类产品并入产品池.

        **为什么合并而不是分开展示**
        业务要求这类产品"符合意图、通过合规就可以推荐"，也就是它们要能走
        召回 → 精排 → 合规 → 组合这条完整链路。合并进同一个池子后，
        下游四个环节都不需要知道产品来自 JSON 还是 MySQL。

        两类产品的字段是**超集关系**（现金类多出 yield_7d / fast_redeem_limit /
        features 等），合并时各自保留自己的字段；净值型那边取不到的字段
        （returns / drawdowns / win_rates）在现金类记录里是空字典而非 0 —— 
        造零会被组合估算当成"零波动资产"，反而低估风险。

        现金类只占几款，失败不影响主库：取不到就跳过，主流程照常。
        """
        if self.cash_source is None:
            return
        try:
            cash = self.cash_source.get_products() or []
        except Exception as e:                                    # noqa: BLE001
            log.warning("现金类产品合并失败，本次仅使用净值型产品: %s", e)
            return
        for p in cash:
            pid = p.get("product_id")
            if not pid:
                continue
            # 同 ID 已存在时**不覆盖**净值型记录 —— 净值型数据更完整，
            # 覆盖会把 returns / drawdowns 抹成空。
            if pid in self._enriched_cache:
                log.warning("现金类产品 ID 与净值型产品重复，已跳过: %s", pid)
                continue
            self._enriched_cache[pid] = {**dict(p), "_data_source": SOURCE_LOCAL}

    def _rebuild_local_only(self, local_products: List[Dict]) -> Dict:
        self._enriched_cache = {
            p["product_id"]: {**dict(p), "_data_source": SOURCE_LOCAL}
            for p in local_products
        }
        self._merge_cash_products()
        self._by_id = dict(self._enriched_cache)
        return {
            "mode": SOURCE_LOCAL,
            "products": len(local_products),
            "online_covered": 0,
            "local_only": len(local_products),
            "backend": {"backend": SOURCE_LOCAL, "active": SOURCE_LOCAL,
                        "fallback": None},
            "catalog_version": self.catalog_version,
            "refreshed_at": time.time(),
        }

    def _rebuild_with_external(self, local_products: List[Dict]) -> Dict:
        fund_codes = [p.get("fund_code") for p in local_products if p.get("fund_code")]
        online_data = self.online.fetch_many(fund_codes) if fund_codes else {}

        self._enriched_cache = {}
        online_covered = 0
        for local in local_products:
            fund_code = local.get("fund_code")
            data = online_data.get(fund_code) if fund_code else None
            if data is not None:
                merged = self._merge(local, data)
                online_covered += 1
            else:
                merged = {**dict(local), "_data_source": SOURCE_LOCAL}
            self._enriched_cache[local["product_id"]] = merged
        self._merge_cash_products()
        self._by_id = dict(self._enriched_cache)

        return {
            "mode": "local+external",
            "online_covered": online_covered,
            "local_only": len(local_products) - online_covered,
            "backend": self.online.status() if hasattr(self.online, "status")
                       else {"active": "?"},
            "refreshed_at": time.time(),
            "products": len(local_products),
            "catalog_version": self.catalog_version,
        }

    def _all_cached_enriched(self) -> List[Dict]:
        if not self._enriched_cache or (time.time() - self._enriched_at) > self._cache_ttl:
            # 缓存过期时顺手看看产品库有没有被外部改动过
            if self.local.is_stale():
                self.local.reload()
            self.refresh()
        return list(self._enriched_cache.values())

    def _merge(self, local_product: Dict, online_data: OnlineFundData) -> Dict:
        merged = {**dict(local_product), "_data_source": SOURCE_LOCAL}
        online_dict = online_data.to_dict()
        for k, v in online_dict.items():
            if k == "fund_code":
                continue
            mapped = {
                "annual_return_1y": "annualized_return_1y",
                "annual_return_7d": "annualized_return_7d",
                "max_drawdown_1y":  "max_drawdown_1y",
                "latest_nav":       "latest_nav",
                "scale":            "scale",
                "fetched_at":       "_fetched_at",
                "source":           "_external_source",
            }.get(k, k)
            # 不覆盖权威字段
            if mapped in self.authoritative:
                continue
            merged[mapped] = v
        merged.setdefault("_external_source", online_dict.get("source", "unknown"))
        return merged

    # 状态 / 调试                                                          #
    def status(self) -> Dict:
        backend = None
        if self.online is not None:
            backend = (self.online.status() if hasattr(self.online, "status")
                       else {"active": getattr(self.online, "name", "external"),
                             "backend": getattr(self.online, "name", "external"),
                             "fallback": None})
        return {
            "mode":             self.source,
            "local_products":   len(self._enriched_cache),
            "active_products":  sum(1 for p in self._enriched_cache.values()
                                    if (p.get("status") or "active") == "active"),
            "product_file":     str(self.local.path),
            "online_enabled":   not self.is_local_only,
            "online_backend":   backend,
            "authoritative_fields": sorted(self.authoritative),
            "cache_age":        (time.time() - self._enriched_at) if self._enriched_at else None,
            "local_loaded_at":  self.local.loaded_at,
            "catalog_version":  self.catalog_version,
            "meta":             self.local.meta,
        }
