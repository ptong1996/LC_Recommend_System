"""本地 JSON 产品库 (v0.7 产品库可同步版).

从 data/products.json 读取产品档案, 提供与 MockDataSource 等价的接口.

JSON 结构:
    {
      "_meta":    { version / data_date / product_count / authoritative_fields
                    / catalog_version / last_sync / ... },
      "products": { "<产品子代码>": {...} }
    }

本层额外做三件"读时"的事, 好处是 products.json 保持业务原始口径、
不用在数据文件里塞重复字段:
    1. **派生别名字段** — 把嵌套的 returns.m12 / drawdowns.m12 摊平成
       annualized_return_1y / max_drawdown_1y 等引擎惯用字段;
    2. **风险等级归一化** — risk_level_num 统一按 models.risk_level 计算,
       兼容历史上 R1~R5 的写法;
    3. **在售过滤** — 产品被产品系统下架后 (status=inactive), 默认不再出现在
       推荐/检索结果里; 需要审计时显式传 include_inactive=True.

v0.7 新增
- ``catalog_version``  —— 产品库内容指纹. 产品库一变它就变, 服务端 / 前端据此
  判断"要不要重建向量库与知识图谱 / 要不要刷新页面数据";
- ``change_token()``   —— (mtime, size, 指纹) 三元组, 用于**外部写入探测**:
  不管是谁改了 products.json (定时同步脚本、手工编辑), 服务端下次请求就能发现;
- ``all_products()``   —— 不过滤的原始列表, 供同步/校验/统计使用.
"""
from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from tools.data_source import BaseDataSource
from models.risk_level import risk_num
from tools.product_schema import DERIVED_ENGINE_FIELDS, library_fingerprint

log = logging.getLogger("lc_recommend_system.local_data_source")

# 年化收益的取值优先级 (近 12 月 → 今年以来 → 成立以来 → 本期)
_RETURN_FALLBACK_KEYS = ("m12", "ytd", "since", "m6", "current")
# 回撤的取值优先级
_DRAWDOWN_FALLBACK_KEYS = ("m12", "since", "ytd", "m6")

#: 展示周期 key → 客户看得懂的口径说明
#:
#: 为什么必须有这一层 (v0.11.1 / P1-1): 实测 147 只产品里 **没有一只** 有
#: ``annualized_return_1y`` 这个原始字段, 全部是按 ``_RETURN_FALLBACK_KEYS``
#: 派生的 —— 其中 40 只连 ``m12`` 都没有, 它们那个位置实际是"今年以来"或
#: "成立以来"。若展示时不带口径, 经理会把不同周期的数字并排比较。
DISPLAY_PERIOD_LABEL = {
    "m12": "近1年",
    "ytd": "今年以来",
    "since": "成立以来",
    "m6": "近半年",
    "m1": "近1月",
    "m3": "近3月",
    "current": "本期",
}


def period_label(key) -> str:
    """周期 key → 中文口径; 认不出来时如实返回 ""(调用方据此不写口径词)."""
    return DISPLAY_PERIOD_LABEL.get(str(key or ""), "")


def describe_return(product: Dict) -> Tuple[Optional[float], str]:
    """(数值, 口径文案) —— 缺数据时数值为 ``None``、口径为 "未提供".

    展示层**必须**走这个函数, 不要写 ``value or 0``:
    ``None → 0.00%`` 会让客户看到"不赚不赔", 而真实情况是"该产品没有这个
    周期的数据"(12 只有收益缺口的产品全都会踩到)。前端 ``pct()`` 收到 null
    会渲染成 "—", 这正是我们要的语义。
    """
    ret = (product or {}).get("annualized_return_1y")
    if not isinstance(ret, (int, float)):
        return None, "未提供"
    return float(ret), period_label((product or {}).get("display_period"))

# 内存里补出来的派生字段 —— 落库时要剔除, 避免污染业务数据
DERIVED_FIELDS = {
    "annualized_return_1y", "annualized_return_7d", "max_drawdown_1y",
    "win_rate_1y", "return_1y_display", "display_period", "linked_concepts",
    "_data_source", "_fetched_at", "_external_source",
}


class LocalJSONDataSource(BaseDataSource):
    """从单个 JSON 文件读取所有产品."""

    def __init__(self, json_path: str = "data/products.json"):
        self.path = Path(json_path)
        if not self.path.exists():
            raise FileNotFoundError(f"本地产品库不存在: {json_path}")
        self._loaded_at: float = 0.0
        self._products: Dict[str, Dict] = {}
        self._meta: Dict = {}
        self._authoritative_fields: List[str] = []
        self._catalog_version: str = ""
        self._change_token: Tuple[float, int, str] = (0.0, 0, "")
        self.reload()

    # IO                                                                  #
    def reload(self) -> None:
        with open(self.path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        self._meta = raw.get("_meta", {}) or {}
        declared = self._meta.get("authoritative_fields") or [
            "product_id", "name", "product_type", "risk_level",
            "min_investment", "liquidity", "is_principal_guaranteed", "issuer",
        ]
        # 兜底并上派生引擎字段: 老产品库的 _meta 里没有它们, 但不加就会出现
        # "外部行情绕过 returns 直接改 annualized_return_1y" 的漏洞.
        self._authoritative_fields = sorted(
            set(declared) | set(DERIVED_ENGINE_FIELDS)
        )
        self._products = {
            pid: self._normalize(p)
            for pid, p in (raw.get("products", {}) or {}).items()
        }
        self._catalog_version = (self._meta.get("catalog_version")
                                 or library_fingerprint(self._products))
        self._loaded_at = time.time()
        self._change_token = self.change_token()
        meta = self._meta
        log.info("本地产品库加载: %d 个产品 (在售 %d, 数据日期=%s, catalog=%s)",
                 len(self._products), self.active_count,
                 meta.get("data_date", "?"), self._catalog_version)

    def change_token(self) -> Tuple[float, int, str]:
        """(文件 mtime, 文件大小, catalog 指纹) — 变了说明产品库被改过."""
        try:
            st = self.path.stat()
            return (st.st_mtime, st.st_size, self._catalog_version)
        except OSError:
            return (0.0, 0, self._catalog_version)

    def is_stale(self) -> bool:
        """磁盘上的产品库是否已经比内存里的新 (外部脚本/手工改动)."""
        try:
            st = self.path.stat()
        except OSError:
            return False
        cur_mtime, cur_size, _ = self._change_token
        return (st.st_mtime, st.st_size) != (cur_mtime, cur_size)

    # 读时归一化                                                           #
    @staticmethod
    def _first_num(d: Dict, keys) -> Optional[float]:
        for k in keys:
            v = (d or {}).get(k)
            if isinstance(v, (int, float)):
                return float(v)
        return None

    def _normalize(self, p: Dict) -> Dict:
        """补齐引擎依赖的派生字段 — 不改动原 JSON, 只在内存里摊平."""
        out = dict(p)
        returns = p.get("returns") or {}
        drawdowns = p.get("drawdowns") or {}
        wins = p.get("win_rates") or {}

        # 风险等级: 统一数值口径
        out["risk_level"] = p.get("risk_level") or "PR2"
        out["risk_level_num"] = risk_num(p.get("risk_level"))
        # 产品状态: 缺省视为在售 (老库没有该字段)
        out["status"] = p.get("status") or "active"
        out["is_active"] = out["status"] == "active"

        # 年化收益 / 最大回撤 — 引擎 (排序/向量库/合规/组合) 的惯用字段
        ret_1y = self._first_num(returns, _RETURN_FALLBACK_KEYS)
        dd_1y = self._first_num(drawdowns, _DRAWDOWN_FALLBACK_KEYS)
        out["annualized_return_1y"] = ret_1y
        out["max_drawdown_1y"] = dd_1y
        out["win_rate_1y"] = self._first_num(wins, ("m12", "since", "ytd"))
        # 现金管理类看近 1 月年化更贴近现实 (对应基金 7 日年化)
        out["annualized_return_7d"] = (
            returns.get("m1") if p.get("product_type") == "cash_management" else None
        )
        # 前端列表排序 / 展示用的展示口径
        out["return_1y_display"] = ret_1y
        out["display_period"] = (
            "m12" if isinstance(returns.get("m12"), (int, float))
            else next((k for k in _RETURN_FALLBACK_KEYS
                       if isinstance(returns.get(k), (int, float))), None)
        )
        out.setdefault("linked_concepts", [])
        return out

    # 属性                                                                 #
    @property
    def authoritative_fields(self) -> List[str]:
        return list(self._authoritative_fields)

    @property
    def loaded_at(self) -> float:
        return self._loaded_at

    @property
    def meta(self) -> Dict:
        return dict(self._meta)

    @property
    def catalog_version(self) -> str:
        return self._catalog_version

    @property
    def active_count(self) -> int:
        return sum(1 for p in self._products.values()
                   if (p.get("status") or "active") == "active")

    # BaseDataSource 接口                                                  #
    def get_user_profile(self, user_id: str) -> Optional[Dict]:
        # 客户档案由 MockDataSource 维护, 这里留空
        log.warning("LocalJSONDataSource 不提供客户档案 — 应配合其他实现")
        return None

    def get_products(self, filters: Optional[Dict] = None) -> List[Dict]:
        """按条件检索. 无筛选条件时**默认只返回在售产品**."""
        products = [dict(p) for p in self._products.values()]
        return self._apply_filters(products, filters or {})

    def all_products(self) -> List[Dict]:
        """不过滤的原始档案列表 (含已下架) — 同步/校验/统计用."""
        return [dict(p) for p in self._products.values()]

    def get_product_by_id(self, product_id: str) -> Optional[Dict]:
        p = self._products.get(product_id)
        return dict(p) if p else None

    def get_market_context(self) -> Dict:
        """市场环境 — 能用真实指数就用, 取不到退回静态口径.

        为什么这里**没有** ``lpr_rate`` / ``cpi``:
            这两个是宏观参数, 本系统没有接任何宏观数据源, 历史上却硬编码了
            ``3.45 / 2.1`` 发出去 —— 那是过期且对不上任何口径的假数据
            (2026-08 实际: 1Y LPR 3.0% / 5Y+ 3.5%, CPI 同比 0.8%)。
            与其继续编一个数字, 不如如实不返回: 前端本来就没渲染它们, LLM 提示词
            也只取 ``trend`` (见 engine/generator._build_prompt)。
            要恢复这两个字段, 请先接一个**可缓存**的宏观源 (LPR 每月 20 日公布、
            CPI 每月 9 日左右), 再在此处按真实值填 —— 不要重新写死常量。
        """
        # 市场环境优先用真实指数行情, 取不到再退回静态口径
        try:
            from tools import market_index
            idx = market_index.get_indices(with_series=False)
            hs300 = next((i for i in idx if i["code"] == market_index.BENCHMARK_EQUITY), None)
            if hs300 and hs300.get("change_pct") is not None:
                chg = hs300["change_pct"]
                trend = "up" if chg > 0.005 else ("down" if chg < -0.005 else "neutral")
                # 指数当日涨幅 → 粗糙的风险偏好指数 (0~1), 仅供 dashboard 展示
                return {
                    "trend": trend,
                    "risk_appetite_index": round(min(1.0, max(0.0, 0.5 + chg * 8)), 3),
                    "recent_events": [],
                    "index_snapshot": [
                        {"code": i["code"], "name": i["name"],
                         "close": i["close"], "change_pct": i["change_pct"]}
                        for i in idx[:6]
                    ],
                    "source": hs300.get("source"),
                    "updated_at": datetime.now().isoformat(timespec="seconds"),
                }
        except Exception as e:                          # noqa: BLE001
            log.warning("真实指数读取失败, 回退静态市场环境: %s", e)
        return {
            "trend": "neutral",
            "risk_appetite_index": 0.55,
            "recent_events": [],
            "source": "static",
            "updated_at": datetime.now().isoformat(),
        }

    # 检索 (产品经理用)                                                     #
    @staticmethod
    def _apply_filters(products: List[Dict], f: Dict) -> List[Dict]:
        """支持: product_id / keyword / risk_level / max_risk_num /
        product_type / open_type / issuer / series / parent_code /
        sale_channel / min_return_1y / status / include_inactive.

        默认 (未指定 status) **只返回在售产品** —— 已下架产品不该进推荐结果;
        需要审计时传 ``include_inactive=True`` 或 ``status="inactive"``。

        注意: 在售过滤必须**无条件**生效 (不能塞在 ``if f:`` 里), 否则
        ``get_products()`` 这种"不带任何筛选"的调用反而会把已下架产品一起
        返回 —— KG / 向量库正是走这条路径, 结果就是下架产品仍被建成节点.
        """
        f = f or {}
        status = f.get("status")
        if status:
            products = [p for p in products
                        if (p.get("status") or "active") == status]
        elif not f.get("include_inactive"):
            products = [p for p in products
                        if (p.get("status") or "active") == "active"]

        if not f:
            return products

        if f.get("product_id"):
            products = [p for p in products if p.get("product_id") == f["product_id"]]

        if f.get("risk_level"):
            wanted = str(f["risk_level"]).upper()
            products = [p for p in products
                        if str(p.get("risk_level", "")).upper() == wanted]

        if f.get("max_risk_num"):
            lim = int(f["max_risk_num"])
            products = [p for p in products if p.get("risk_level_num", 5) <= lim]

        for key in ("product_type", "open_type", "issuer", "series", "parent_code"):
            if f.get(key):
                products = [p for p in products if p.get(key) == f[key]]

        if f.get("sale_channel"):
            ch = f["sale_channel"]
            products = [p for p in products if ch in (p.get("sale_channels") or [])]

        if f.get("min_return_1y") is not None:
            thr = float(f["min_return_1y"])
            products = [p for p in products
                        if (p.get("annualized_return_1y") or -9) >= thr]

        if f.get("keyword"):
            kw = str(f["keyword"]).strip().lower()
            if kw:
                def hit(p: Dict) -> bool:
                    hay = [
                        str(p.get("product_id", "")), str(p.get("parent_code", "")),
                        str(p.get("name", "")), str(p.get("series", "")),
                        str(p.get("risk_level", "")), str(p.get("open_type", "")),
                        str(p.get("product_type_label", "")),
                        str(p.get("min_hold_label", "")),
                        str(p.get("benchmark", "")),
                        *(p.get("tags") or []), *(p.get("sale_channels") or []),
                    ]
                    return any(kw in h.lower() for h in hay)
                products = [p for p in products if hit(p)]

        return products

    # 统计                                                                #
    def stats(self) -> Dict:
        """产品库概况 — 供 /api/products/status 与前端头部展示."""
        from collections import Counter
        ps = list(self._products.values())
        active = [p for p in ps if (p.get("status") or "active") == "active"]
        return {
            "product_count": len(ps),
            "active_count": len(active),
            "inactive_count": len(ps) - len(active),
            "by_risk": dict(Counter(p.get("risk_level") for p in active)),
            "by_type": dict(Counter(p.get("product_type_label") for p in active)),
            "by_open_type": dict(Counter(p.get("open_type") for p in active)),
            "data_date": self._meta.get("data_date"),
            "catalog_version": self._catalog_version,
            "loaded_at": datetime.fromtimestamp(self._loaded_at)
                         .isoformat(timespec="seconds") if self._loaded_at else None,
            "last_sync": self._meta.get("last_sync"),
            "source": self._meta.get("source"),
        }

    # 写入 (CLI / 同步脚本用)                                               #
    def upsert_product(self, product: Dict) -> None:
        pid = product["product_id"]
        self._products[pid] = {**self._products.get(pid, {}), **product}
        self._flush()

    def remove_product(self, product_id: str) -> bool:
        if product_id in self._products:
            del self._products[product_id]
            self._flush()
            return True
        return False

    def _flush(self) -> None:
        """写回 JSON 文件 — 原子替换, 保持 _meta 头, 剔除内存里补的派生字段."""
        with open(self.path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        raw["products"] = {
            pid: {k: v for k, v in p.items() if k not in DERIVED_FIELDS}
            for pid, p in self._products.items()
        }
        # 同步刷新 _meta 与指纹
        raw.setdefault("_meta", {})
        raw["_meta"]["product_count"] = len(self._products)
        raw["_meta"]["active_count"] = self.active_count
        raw["_meta"]["catalog_version"] = library_fingerprint(raw["products"])
        raw["_meta"]["updated_at"] = datetime.now().isoformat(timespec="seconds")

        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(raw, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)          # 原子替换, 读端不会看到半截文件
        self._loaded_at = time.time()
        self._meta = raw["_meta"]
        self._catalog_version = raw["_meta"]["catalog_version"]
        self._change_token = self.change_token()
