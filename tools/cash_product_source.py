"""现金管理类产品数据源 —— 读取 MySQL ``cash_product`` 表.

**为什么单独一个数据源**

现金类产品与净值型产品是**两种不同的东西**：

* 净值型产品（777 只，``data/products.json``）有完整的时间序列 ——
  最新净值、各周期收益率、回撤、胜率、修复天数。回答的是"这笔钱投什么、能赚多少"。
* 现金类产品（``cash_product`` 表）没有任何时间序列，只有**功能规格** ——
  快赎额度、能否直接支付、是否有理财夜市、预约赎回用途。
  回答的是"这笔钱怎么随时取用"。

硬塞进同一个 JSON 会让 777 只产品各多出一堆永远为 null 的功能字段，
反过来这四款也会因为 `drawdowns` / `win_rates` 全空而在组合估算里
退化到"按风险等级猜波动率"，污染组合的期望收益。

所以分表存、分别读，在 ``HybridDataSource`` 里合并成统一的"可推荐产品池"，
下游（召回 / 合规 / 组合）不需要知道它们来自哪张表。

**收益口径**

只存七日年化，且**不做换算** —— 七日年化不等于任何一档多周期年化，
硬折算成 m1/m3/m12 会得出看起来精确、实际无意义的数字。
需要跨两类产品比较时，由展示层标注口径，而不是在数据层混算。
"""
from __future__ import annotations

import json
import logging
from typing import Dict, List, Optional

from tools.data_source import BaseDataSource

log = logging.getLogger("lc_recommend_system.cash_product")

#: 「工资客户专属」这类倾向客群的展示文案。
#: 注意：这只是**展示提示**，不是准入拦截 —— 开薪宝的定位是"倾向于
#: 固定工资客群"，非代发客户也能买，所以不能拿它做合规过滤。
AUDIENCE_LABEL = {
    "payroll": "倾向于代发工资客户",
}

#: 预约赎回可联动的用途
SCHEDULED_PURPOSE_LABEL = {
    "insurance": "保险验资",
    "mortgage": "房贷计划",
}


class CashProductSource(BaseDataSource):
    """从 MySQL 读现金类产品，并转成与净值型产品同构的字典."""

    def __init__(self, config, cache_ttl: int = 30):
        super().__init__()
        self._cfg = config
        self._ttl = cache_ttl
        self._cache: Dict[str, Dict] = {}
        self._loaded_at = 0.0
        self._failed = False

    # -- 内部：连接 -------------------------------------------------- #
    def _connect(self):
        """每次查询新建连接 —— 本表只有几行、TTL 内只读一次，不值得做池化。"""
        import pymysql

        return pymysql.connect(
            host=self._cfg.host, port=int(self._cfg.port),
            user=self._cfg.user, password=self._cfg.password or "",
            database=self._cfg.database, charset="utf8mb4",
            cursorclass=pymysql.cursors.DictCursor, autocommit=True,
        )

    # -- 内部：装载 -------------------------------------------------- #
    def _load(self, force: bool = False) -> Dict[str, Dict]:
        import time

        if not force and self._cache and (time.time() - self._loaded_at) < self._ttl:
            return self._cache
        try:
            conn = self._connect()
            try:
                with conn.cursor() as cur:
                    cur.execute("""SELECT product_id, name, short_label, issuer, product_type,
                                          yield_7d_low, yield_7d_high, yield_is_range,
                                          fast_redeem_limit, supports_payment, night_market,
                                          auto_payment, scheduled_redeem, target_audience,
                                          features, risk_level, liquidity, min_investment,
                                          description, data_date, status
                                   FROM cash_product WHERE status = 1""")
                    rows = cur.fetchall()
            finally:
                try:
                    conn.close()
                except Exception:                              # noqa: BLE001
                    pass
            parsed: Dict[str, Dict] = {}
            for r in rows:
                parsed[r["product_id"]] = self._to_product(r)
            self._cache = parsed
            self._loaded_at = time.time()
            if self._failed:
                log.info("现金类产品数据源已恢复 (%d 款)", len(parsed))
            self._failed = False
        except Exception as e:                                    # noqa: BLE001
            # 取数失败不该让整个推荐链路挂掉 —— 现金类只是补充，
            # 保留上一次缓存（若有），首启失败就当作空集。
            if not self._failed:
                log.error("现金类产品读取失败，本次按空集处理: %s", e)
            self._failed = True
            self._loaded_at = time.time()
        return self._cache

    @staticmethod
    def _to_product(r: Dict) -> Dict:
        """DB 行 → 与净值型产品同构的字典.

        下游（召回 / 合规 / 组合）拿到的字段名必须与 ``products.json`` 一致，
        否则合规规则会因为取不到 ``risk_level`` 而误判。净值型没有的字段
        （drawdowns / returns 等）**留空而不是造零** —— 造零会让组合统计
        把它当成"零波动资产"，反而更危险。
        """
        def _json(v):
            if v is None:
                return []
            if isinstance(v, (list, tuple)):
                return list(v)
            try:
                return json.loads(v)
            except (TypeError, ValueError):
                return []

        lo = float(r["yield_7d_low"]) if r["yield_7d_low"] is not None else None
        hi = float(r["yield_7d_high"]) if r["yield_7d_high"] is not None else None
        is_range = bool(r["yield_is_range"])

        purposes = _json(r["scheduled_redeem"])
        return {
            "product_id":   r["product_id"],
            "name":         r["name"],
            "series":       r.get("short_label") or "",
            "issuer":       r.get("issuer") or "中邮理财",
            "product_type": "cash_management",
            "product_type_label": "现金管理类",
            "risk_level":   r.get("risk_level") or "PR1",
            "risk_level_num": int(str(r.get("risk_level") or "PR1").replace("PR", "") or 1),
            "open_type":    "每日开放",
            "min_hold_days": 0,
            "min_hold_label": "当日可取",
            "liquidity":    r.get("liquidity") or "T0",
            "min_investment": float(r["min_investment"]) if r.get("min_investment") else None,
            "is_principal_guaranteed": False,
            "description":  r.get("description") or "",
            "data_date":    str(r["data_date"]) if r.get("data_date") else None,
            "status":       "active",
            # ---- 现金类特有：功能规格 ----
            "is_cash_product": True,
            "short_label":  r.get("short_label") or "",
            "yield_7d_low": lo,
            "yield_7d_high": hi,
            "yield_is_range": is_range,
            "yield_7d_label": (
                f"{lo * 100:.2f}%–{hi * 100:.2f}%" if (is_range and lo is not None and hi is not None)
                else (f"{lo * 100:.2f}%" if lo is not None else "—")
            ),
            "fast_redeem_limit": float(r["fast_redeem_limit"]) if r.get("fast_redeem_limit") else None,
            "supports_payment": bool(r.get("supports_payment")),
            "night_market":     bool(r.get("night_market")),
            "auto_payment":     bool(r.get("auto_payment")),
            "scheduled_redeem": purposes,
            "scheduled_redeem_label": "、".join(
                SCHEDULED_PURPOSE_LABEL.get(p, p) for p in purposes),
            "target_audience":  r.get("target_audience") or "",
            "target_audience_label": AUDIENCE_LABEL.get(r.get("target_audience") or "", ""),
            "features":         _json(r.get("features")),
            # ---- 净值型字段：明确留空，不造零 ----
            "latest_nav":   None,
            "nav_date":     None,
            "returns":      {},
            "drawdowns":    {},
            "win_rates":    {},
            "recovery_days": None,
            "benchmark":    None,
        }

    # -- BaseDataSource 接口 ---------------------------------------- #
    def get_products(self, filters: Optional[Dict] = None) -> List[Dict]:
        return list(self._load().values())

    def all_products(self) -> List[Dict]:
        return list(self._load().values())

    def get_product_by_id(self, product_id: str) -> Optional[Dict]:
        p = self._load().get(product_id)
        return dict(p) if p else None

    def get_user_profile(self, user_id: str) -> Optional[Dict]:
        return None                      # 客户数据不在此域

    def get_behavior_events(self, user_id: str) -> List[Dict]:
        return []

    def get_market_context(self) -> Dict:
        return {}

    def get_all_user_ids(self) -> List[str]:
        return []

    def status(self) -> Dict:
        self._load()
        return {"cash_products": len(self._cache), "degraded": self._failed}


__all__ = ["CashProductSource", "AUDIENCE_LABEL", "SCHEDULED_PURPOSE_LABEL"]
