# _*_ coding : utf-8 _*_
"""
组合配置建议 Agent (Portfolio / Allocation)

把推荐系统从"挑出 top-K"变成"按目标函数挑一组, 配比出来".
核心能力:
    - 风险等级 + 期限 + 流动性 决策战略权重
    - 把合规通过的产品按 rating 分桶: stable/balanced/growth
    - 校验: 单一发行人占比 ≤ 30%, 单产品最大权重 ≤ 25%
    - 校验: 预期最大回撤 ≤ 用户能承受 (default_max_drawdown_lookup)
    - 输出: PortfolioOutput (portfolio dict) 给前端可视化 (饼图 + 表格)

State Contract:
    READS : state["intent"], state["risk_assessment"], state["compliance_result"]
    WRITES: state["portfolio"]
    Schema: agents/contracts.py::PortfolioOutput
"""
from __future__ import annotations

import logging
import math
from collections import defaultdict
from typing import Dict, List, Optional, Tuple

from .base_agent import BaseAgent, AgentContext, AgentOutput, AgentStatus
from models.risk_level import risk_num, canon

log = logging.getLogger("lc_recommend_system.portfolio_agent")

# 风险等级 → 桶权重模板 (保守/平衡/进取)
STRATEGY_TEMPLATE = {
    "PR1": {"stable": 1.00, "balanced": 0.00, "growth": 0.00},
    "PR2": {"stable": 0.35, "balanced": 0.55, "growth": 0.10},
    "PR3": {"stable": 0.20, "balanced": 0.55, "growth": 0.25},
    "PR4": {"stable": 0.15, "balanced": 0.35, "growth": 0.50},
    "PR5": {"stable": 0.05, "balanced": 0.25, "growth": 0.70},
}
# 兼容旧 key
for _old, _new in (("R1", "PR1"), ("R2", "PR2"), ("R3", "PR3"),
                   ("R4", "PR4"), ("R5", "PR5")):
    STRATEGY_TEMPLATE[_old] = STRATEGY_TEMPLATE[_new]

# 风险等级 → 最大可承受回撤 (净值型理财口径比公募更严)
MAX_DRAWDOWN_LIMIT = {"PR1": 0.01, "PR2": 0.04, "PR3": 0.10,
                      "PR4": 0.20, "PR5": 0.30}
for _old, _new in (("R1", "PR1"), ("R2", "PR2"), ("R3", "PR3"),
                   ("R4", "PR4"), ("R5", "PR5")):
    MAX_DRAWDOWN_LIMIT[_old] = MAX_DRAWDOWN_LIMIT[_new]


class PortfolioAgent(BaseAgent):
    """组合配置 Agent — 把"产品列表"变成"配置方案"."""

    READS  = ["intent", "risk_assessment", "compliance_result"]
    WRITES = ["portfolio"]

    def __init__(self,
                 config: Optional[Dict] = None,
                 *,
                 max_issuer_share: float = 0.30,
                 max_single_product_share: float = 0.25):
        super().__init__(name="PortfolioAgent", config=config)
        self.max_issuer_share = max_issuer_share
        self.max_single_product_share = max_single_product_share

    # 主流程                                                                #
    def execute(self, context: AgentContext) -> AgentOutput:
        intent = context.shared_state.get("intent", {})
        risk   = context.shared_state.get("risk_assessment", {})
        compliance = context.shared_state.get("compliance_result", {})

        # 缺 final_risk_level 时不假设 PR2, 走 DEFAULT_LEVEL (最严档)
        risk_level = risk.get("final_risk_level")
        approved = compliance.get("approved_products", [])
        flag_lookup = {
            f.get("product_id"): f for f in compliance.get("flagged_products", [])
        }

        # 没有产品 - 走防御性降级 (100% stable)
        if not approved:
            log.warning("[Portfolio] no approved products — defensive fallback")
            result = self._defensive_fallback(risk_level)
            self.record_write(context.shared_state, "portfolio", result)
            return AgentOutput(
                agent_name=self.name, status=AgentStatus.COMPLETED,
                result=result, confidence=0.30,
                reasoning="无可用产品 - 防御性 100% 现金",
            )

        # === 1. 决定战略权重 ===
        buckets_target = self._target_weights(risk_level, intent)

        # === 2. 把产品分桶 ===
        grouped = self._bucketize(approved)

        # === 3. 在每个桶内分配 + 校验集中度 ===
        holdings, constraints = self._allocate(grouped, buckets_target)

        # === 4. 计算组合期望收益/波动 (并加权估计) ===
        exp_return, exp_vol = self._estimate_portfolio_stats(holdings, risk_level)

        # === 4.1 回撤约束生效: 组合加权波动率不得超过该风险档上限 ===
        # 没有产品 / 缺 final_risk_level 时 canon 回落到最严档 PR1 (0.01), 兜底 0.15。
        dd_limit = MAX_DRAWDOWN_LIMIT.get(canon(risk_level), 0.15)
        if exp_vol > dd_limit:
            constraints.append(
                f"组合预期波动率 {exp_vol:.1%} 超过 {risk_level} 档回撤上限 {dd_limit:.1%}"
            )

        result = {
            "strategy": "dual_blend" if buckets_target.get("stable", 0) > 0 else "growth",
            "weights": self._normalize(buckets_target),
            "expected_return": round(exp_return, 4),
            "expected_volatility": round(exp_vol, 4),
            "suggested_holdings": holdings,
            "constraints": constraints,
            "stats": {
                "n_holdings":      len(holdings),
                "n_buckets_active": len([w for w in buckets_target.values() if w > 0]),
                "issuers":         list({h.get("issuer") for h in holdings}),
                "flagged_holdings": [
                    h["product_id"] for h in holdings if h["product_id"] in flag_lookup
                ],
            },
        }

        self.record_write(context.shared_state, "portfolio", result)
        return AgentOutput(
            agent_name=self.name, status=AgentStatus.COMPLETED,
            result=result, confidence=0.78 if holdings else 0.40,
            reasoning=(
                f"按 {risk_level} 模板分配 → "
                f"{', '.join(f'{k}:{v:.0%}' for k,v in result['weights'].items() if v > 0)}; "
                f"含 {len(holdings)} 个标的"
            ),
        )

    # 决策                                                                  #
    def _target_weights(self, risk_level: str, intent: Dict) -> Dict[str, float]:
        """战略权重 = 风险模板 + 流动性/期限的微调."""
        weights = dict(STRATEGY_TEMPLATE.get(
            f"PR{risk_num(risk_level)}", STRATEGY_TEMPLATE["PR2"]))
        # 流动性需求 high → 偏向 stable
        if intent.get("liquidity_need") == "high":
            weights["stable"]   = min(0.95, weights.get("stable", 0) + 0.15)
            weights["growth"]   = max(0.0,  weights.get("growth", 0) - 0.10)
        # 短期 → 偏向 stable
        if intent.get("time_horizon") == "short":
            weights["stable"]   = min(0.95, weights.get("stable", 0) + 0.10)
            weights["growth"]   = max(0.0,  weights.get("growth", 0) - 0.05)
        # 长期 → 偏向 growth
        if intent.get("time_horizon") == "long":
            weights["stable"]   = max(0.0,  weights.get("stable", 0) - 0.10)
            weights["growth"]   = min(0.85, weights.get("growth", 0) + 0.10)
        return self._normalize(weights)

    @staticmethod
    def _normalize(w: Dict[str, float]) -> Dict[str, float]:
        s = sum(max(0.0, v) for v in w.values())
        if s <= 0:
            return {"stable": 1.0, "balanced": 0.0, "growth": 0.0}
        return {k: round(v / s, 4) for k, v in w.items()}

    @staticmethod
    def _bucketize(products: List[Dict]) -> Dict[str, List[Dict]]:
        """把产品按"风险档位 + 产品分类"分桶.

        v0.6 调整: 产品库以 PR1~PR3 的银行理财为主, 单看风险档位会导致
        growth 桶为空 (PR3 也 ≤ "balanced" 的传统阈值). 所以改为:
            stable   ← 现金管理类 / PR1          (随时可取, 几乎不波动)
            growth   ← 混合类·权益类 / PR3       (有权益敞口)
            balanced ← 其余 (固收为主, PR2)
        """
        buckets: Dict[str, List[Dict]] = defaultdict(list)
        for p in products:
            lvl = risk_num(p.get("risk_level", "PR2"))
            ptype = p.get("product_type")
            if ptype == "cash_management" or lvl <= 1:
                bucket = "stable"
            elif ptype in ("mixed", "equity") or lvl >= 3:
                bucket = "growth"
            else:
                bucket = "balanced"
            buckets[bucket].append(p)
        return dict(buckets)

    def _allocate(self,
                   grouped: Dict[str, List[Dict]],
                   target: Dict[str, float]) -> Tuple[List[Dict], List[str]]:
        """在每个桶内按 (1/single_max_share) 数量平均分,
        然后做"单一发行人占比"约束 - 用 greedy rescale."""
        holdings: List[Dict] = []
        constraints: List[str] = []

        for bucket, products in grouped.items():
            target_w = target.get(bucket, 0.0)
            if target_w <= 0 or not products:
                continue
            n = len(products)
            equal_share = target_w / n
            # 截断: 不超过单产品上限
            if equal_share > self.max_single_product_share:
                equal_share = self.max_single_product_share
                constraints.append(
                    f"bucket={bucket} 单标上限被触发 ({n} 个产品)"
                )
            for p in products:
                holdings.append({
                    "product_id":         p["product_id"],
                    "name":               p.get("name"),
                    "bucket":             bucket,
                    "weight":             round(equal_share, 4),
                    "risk_level":         p.get("risk_level"),
                    "issuer":             p.get("issuer"),
                    "product_type_label": p.get("product_type_label"),
                    "open_type":          p.get("open_type"),
                    "min_hold_label":     p.get("min_hold_label"),
                    "annualized_return_1y": p.get("annualized_return_1y"),
                    "max_drawdown_1y":    p.get("max_drawdown_1y"),
                })

        # === 发行人集中度二次校验 (greedy clip) ===
        issuer_share = defaultdict(float)
        for h in holdings:
            issuer_share[h["issuer"]] += h["weight"]
        for issuer, share in issuer_share.items():
            if share > self.max_issuer_share:
                # 按比例下调超阈的发行人持有的产品
                violated = [h for h in holdings if h["issuer"] == issuer]
                scale = self.max_issuer_share / share
                for h in violated:
                    h["weight"] = round(h["weight"] * scale, 4)
                constraints.append(
                    f"issuer={issuer} 占比超 {self.max_issuer_share:.0%}, 已缩放"
                )

        # === 移除 weight < 0.01 的零碎配比 — 一致性优化 ===
        holdings = [h for h in holdings if h["weight"] >= 0.01]
        # 重新归一化一次, 让 sum == 1
        total = sum(h["weight"] for h in holdings) or 1.0
        for h in holdings:
            h["weight"] = round(h["weight"] / total, 4)

        # === 归一化后再次校验集中度 (避免归一化放大已截断权重, 突破发行人上限) ===
        # 复用上方发行人集中度的 greedy clip: 归一化会把被单产品上限/集中度夹缩过的
        # 权重重新放大, 可能把某发行人占比再次推过 max_issuer_share; 这里再夹一次。
        # clip 后**不再**二次归一化 —— 允许 sum ≤ 1 (防御性缓冲, 不强行凑满 100%)。
        constraints.append("归一化后再次校验集中度")
        issuer_share = defaultdict(float)
        for h in holdings:
            issuer_share[h["issuer"]] += h["weight"]
        for issuer, share in issuer_share.items():
            if share > self.max_issuer_share:
                violated = [h for h in holdings if h["issuer"] == issuer]
                scale = self.max_issuer_share / share
                for h in violated:
                    h["weight"] = round(h["weight"] * scale, 4)
                constraints.append(
                    f"issuer={issuer} 占比超 {self.max_issuer_share:.0%}, 已缩放"
                )
        return holdings, constraints

    def _estimate_portfolio_stats(self,
                                   holdings: List[Dict],
                                   risk_level: str) -> Tuple[float, float]:
        """加权估计组合的预期收益与波动.

        优先用每个标的**自己的近 1 年年化**; 缺数据时才退回按风险档位的经验 proxy:
            expected_return = Σ wᵢ · returnᵢ
            expected_vol    = √( Σ wᵢ² · volᵢ² )   (假设独立)

        真实接入协方差矩阵时直接替换 proxy_vol.
        """
        if not holdings:
            return 0.0, 0.0

        # 银行理财口径的 proxy (比公募低不少)
        proxy_return = {"PR1": 0.016, "PR2": 0.028, "PR3": 0.045,
                        "PR4": 0.075, "PR5": 0.110}
        proxy_vol    = {"PR1": 0.002, "PR2": 0.006, "PR3": 0.025,
                        "PR4": 0.080, "PR5": 0.150}

        weighted_return = 0.0
        weighted_vol_sq = 0.0
        for h in holdings:
            lvl_key = f"PR{risk_num(h.get('risk_level') or risk_level)}"
            w = h.get("weight", 0.0)
            own = h.get("annualized_return_1y")
            r = own if isinstance(own, (int, float)) else proxy_return.get(lvl_key, 0.028)
            # 优先用产品**自己的**近1年最大回撤作为波动估计; 缺数据才退回档位 proxy
            own_dd = h.get("max_drawdown_1y")
            v = abs(own_dd) if isinstance(own_dd, (int, float)) and own_dd else proxy_vol.get(lvl_key, 0.010)
            weighted_return += w * r
            weighted_vol_sq += (w * v) ** 2
        weighted_vol = math.sqrt(weighted_vol_sq)
        return round(weighted_return, 4), round(weighted_vol, 4)

    def _defensive_fallback(self, risk_level: str) -> Dict:
        return {
            "strategy": "defensive_cash",
            "weights": {"stable": 1.0, "balanced": 0.0, "growth": 0.0},
            "expected_return": 0.018,
            "expected_volatility": 0.005,
            "suggested_holdings": [],
            "constraints": ["no_products_available"],
            "stats": {"n_holdings": 0, "n_buckets_active": 0, "issuers": [], "flagged_holdings": []},
            "defensive": True,
        }
