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

# ====================================================================== #
# 分桶主轴：流动性（2026-12-09 重构）
#
# **为什么不再用「稳健/均衡/进取」**
# 旧主轴按「风险等级 + 产品类型」切三桶。但本产品库的形状极度偏斜:
#     固定收益类 690 只(89%) / 现金管理 72 / 混合 14 / 权益 1
# 切出来的实际分布是 稳健 82 / 均衡 622 / 进取 73 —— 80% 挤在一个桶里。
# 更致命的是按客户可投范围看:
#     PR1 客户: 稳健 24 / 均衡 0 / 进取 0   ← 只有一桶有货
#     PR2 客户: 稳健 82 / 均衡 622 / 进取 0 ← 进取仓永远空
# 因为进取仓要求 PR3+ 或混合类产品, 而合规不允许 PR2 客户买它们。
# 也就是说「三桶」对 PR1/PR2 客户在**合规上就不可能填满**, 不是挑品挑得不好。
#
# 换流动性做主轴后, PR2~PR5 客户三档全部有货:
#     PR2: 随时可取 82 / 短期锁定 395 / 长期锁定 227
# 且桶间差异是**真实可分散**的 (能否随时用钱), 而不是名义差异;
# 单一发行人也不影响分散效果 —— 久期不同就是不同的风险。
# ====================================================================== #

#: 桶键 → 中文名。桶键保留 t0/t1/t2 这种中性名字, 避免"稳健/进取"误导。
BUCKET_CN = {"t0": "随时可取", "t1": "短期锁定", "t2": "长期锁定"}

#: 桶键 → 一句话解释, 给理财经理看
BUCKET_DESC = {
    "t0": "每日开放或灵活申赎，随时可动用",
    "t1": "最短持有 ≤ 90 天，短期可回笼",
    "t2": "最短持有 > 90 天，资金需长期安置",
}

#: 分档阈值 (天) —— 90 天取自本库 min_hold_days 的中位数
LIQUIDITY_SPLIT_DAYS = 90

# 流动性需求 → 三档目标权重.
# 这是 B+C 方案里 B 的核心: 用「客户多快要用到钱」决定配置结构,
# 而不是用「客户能承受多大波动」。两者都要, 但前者更贴合固收产品库的真实差异。
STRATEGY_TEMPLATE = {
    # 流动性需求高: 大部分钱必须随时能取
    "high":   {"t0": 0.60, "t1": 0.30, "t2": 0.10},
    # 中等: 留出一个应急口, 其余可分短期锁定
    "medium": {"t0": 0.30, "t1": 0.45, "t2": 0.25},
    # 低: 长期不用钱, 可以锁定换收益
    "low":    {"t0": 0.15, "t1": 0.40, "t2": 0.45},
}

# 风险等级 → 最大可承受回撤 (净值型理财口径比公募更严)
MAX_DRAWDOWN_LIMIT = {"PR1": 0.01, "PR2": 0.04, "PR3": 0.10,
                      "PR4": 0.20, "PR5": 0.30}
for _old, _new in (("R1", "PR1"), ("R2", "PR2"), ("R3", "PR3"),
                   ("R4", "PR4"), ("R5", "PR5")):
    MAX_DRAWDOWN_LIMIT[_old] = MAX_DRAWDOWN_LIMIT[_new]

#: 风险等级 → 长期锁定仓(t2)的占比上限。
# 保守客户即使自称"长期不用钱", 也不该把大半资金锁进长期产品 ——
# 一旦急用只能中途赎回, 净值型产品还可能吃到亏损。
# PR1/PR2 各留一档上限; PR3 及以上不设限。None = 不限制。
MAX_LONG_LOCK_BY_RISK = {
    "PR1": 0.00,     # 保守客户不配长锁定
    "PR2": 0.25,
    "PR3": 0.55,
    "PR4": None,
    "PR5": None,
}

# ====================================================================== #
# 各风险档的档位区间（自适应约束）
#
# **为什么需要这张表**
# 目标权重由「流动性需求」决定, 但同一个流动性需求落到不同风险档的客户身上,
# 合理区间是不一样的:
#   * PR1 谨慎型: 必须留足活钱。哪怕客户说"我这钱三年不用", 也不该只剩 15% 随时可取。
#   * PR5 进取型: 反过来, 不该把大比例压在活期上浪费收益。
# 所以每档给一个 [下限, 上限] 区间, 模板算出来的值超界就压回区间内,
# 被压掉的权重按比例挪给不受限的档 —— 保证最终仍为 100%。
#
# **区间从哪来**
# 不是拍脑袋: 下限按"该档客户能承受多少资金被锁住"定, 上限按"不该浪费多少收益"定;
# 且与产品库现状校验过 —— 例如 PR1 客户可投池里 t2 为 0 只,
# 所以 PR1 的 t2 上下限都是 0, 与合规过滤的结果一致, 不会互相打架。
#
# 值为 (min, max); None 表示该侧不限。
# ====================================================================== #
BUCKET_BOUNDS_BY_RISK = {
    #        随时可取 t0        短期锁定 t1         长期锁定 t2
    "PR1": {"t0": (0.50, None), "t1": (None, 0.50), "t2": (0.00, 0.00)},
    "PR2": {"t0": (0.20, None), "t1": (None, None), "t2": (0.00, 0.25)},
    "PR3": {"t0": (0.10, None), "t1": (None, None), "t2": (0.00, 0.55)},
    "PR4": {"t0": (0.05, None), "t1": (None, None), "t2": (None, None)},
    "PR5": {"t0": (0.05, None), "t1": (None, None), "t2": (None, None)},
}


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

        # === 4.2 目标仓位 vs 实际仓位 ===
        # 二者会不一致: 模板给出目标(如随时可取 30%),
        # 但若该桶没有合适产品, _allocate 会跳过它, 权重被其他桶吃掉。
        # 旧实现把**目标**当成 weights 返回, 前端饼图照着画 ——
        # 于是界面上显示"随时可取 30%", 实际持仓里一分钱都没有。
        # 这里把两者分开给出, 让界面能同时展示"想配成什么样"和"实际配成什么样"。
        actual = {b: 0.0 for b in BUCKET_CN}
        for h in holdings:
            b = h.get("bucket")
            if b in actual:
                actual[b] += h["weight"]
        actual = {k: round(v, 4) for k, v in actual.items()}
        target_norm = self._normalize(buckets_target)

        result = {
            # strategy 现在按"实际填了几档"命名, 比旧的双桶/单桶更贴切
            "strategy": f"liquidity_{len([w for w in actual.values() if w > 0])}tier",
            # weights 保留原来的语义(目标权重) —— 已有调用方/测试依赖它, 不能悄悄改义
            "weights": target_norm,
            "weights_target": target_norm,     # 显式别名, 供新界面使用
            "weights_actual": actual,          # 真实持仓分布(按 suggested_holdings 汇总)
            "rationale": self._build_rationale(
                risk_level=risk_level, intent=intent,
                target=target_norm, actual=actual,
                holdings=holdings, grouped=grouped,
            ),
            "expected_return": round(exp_return, 4),
            "expected_volatility": round(exp_vol, 4),
            "suggested_holdings": holdings,
            "constraints": constraints,
            "stats": {
                "n_holdings":      len(holdings),
                "n_buckets_active": len([w for w in buckets_target.values() if w > 0]),
                "n_buckets_filled": len([w for w in actual.values() if w > 0]),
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
        """战略权重 = 流动性需求模板 + 期限微调 → 按风险档区间收口.

        三层，顺序不能乱：
          ① 流动性需求决定基准（客户多快可能要用钱）
          ② 期限做同向修正（短期更偏 t0，长期更偏 t2）
          ③ 风险档区间收口（见 BUCKET_BOUNDS_BY_RISK）

        第 ③ 层是"安全网"：同一个 liquidity_need 落到 PR1 和 PR5 身上，
        合理比例并不相同。例如客户说"长期不用钱"、流动性需求低，
        模板会给 t2 45%；对 PR5 合理，对 PR1 则不可接受 ——
        后者的钱本就该以灵活为主，收口到 0% 并挪给短期锁定。
        """
        liq = str(intent.get("liquidity_need") or "medium").lower()
        if liq not in STRATEGY_TEMPLATE:
            liq = "medium"
        weights = dict(STRATEGY_TEMPLATE[liq])

        horizon = str(intent.get("time_horizon") or "").lower()
        if horizon == "short":
            weights["t0"] = min(0.95, weights["t0"] + 0.10)
            weights["t2"] = max(0.0,  weights["t2"] - 0.10)
        elif horizon == "long":
            weights["t0"] = max(0.0,  weights["t0"] - 0.10)
            weights["t2"] = min(0.90, weights["t2"] + 0.10)

        weights = self._normalize(weights)
        return self._clamp_by_risk(weights, risk_level)

    @staticmethod
    def _clamp_by_risk(weights: Dict[str, float], risk_level: str) -> Dict[str, float]:
        """把各档权重压进该风险等级允许的区间, 并把差额补到未触界的档.

        做法（两轮，足够收敛，不必迭代到最优）：
          1. 先压上下限，记下每一档被削掉/补足的差额；
          2. 把总差额按**剩余空间**的比例分配给"还有余地"的档。
        若某些档之间互相挤不下（如 PR1 的 t0 下限 50%、t1 上限 50%，
        模板却给出 t0=15%/t1=85%），第 2 轮会把 t1 多出来的部分全推到 t0。

        最终一定归一化到 1.0 —— 宁可略微越过区间，也不能让总仓位不等于 100%
        （总仓位不对会被财务一眼看出"配置没配满"，比轻微越界更严重）。
        """
        bounds = BUCKET_BOUNDS_BY_RISK.get(canon(risk_level))
        if not bounds:
            return dict(weights)

        w = {b: float(weights.get(b, 0.0)) for b in BUCKET_CN}

        # ---- 第 1 轮：压界 ----
        for b in BUCKET_CN:
            lo, hi = bounds.get(b, (None, None))
            if lo is not None and w[b] < lo:
                w[b] = lo
            if hi is not None and w[b] > hi:
                w[b] = hi

        # ---- 第 2 轮：把超出 100% 的部分挤出去，不足的补进来 ----
        total = sum(w.values())
        if abs(total - 1.0) > 1e-9:
            if total > 1.0:
                # 超了：从"还能往下压"的档里按比例削
                need = total - 1.0
                room = {}
                for b in BUCKET_CN:
                    lo, _ = bounds.get(b, (None, None))
                    floor = lo if lo is not None else 0.0
                    room[b] = max(0.0, w[b] - floor)
                avail = sum(room.values())
                if avail > 1e-9:
                    for b in BUCKET_CN:
                        w[b] -= need * (room[b] / avail)
            else:
                # 不足：往"还有上升空间"的档里按比例补
                short = 1.0 - total
                room = {}
                for b in BUCKET_CN:
                    _, hi = bounds.get(b, (None, None))
                    ceil = hi if hi is not None else 1.0
                    room[b] = max(0.0, ceil - w[b])
                avail = sum(room.values())
                if avail > 1e-9:
                    for b in BUCKET_CN:
                        w[b] += short * (room[b] / avail)

        w = {b: max(0.0, round(v, 4)) for b, v in w.items()}
        # 收口误差：归一化保证 sum == 1，即使上一轮因区间互相挤兑而没配平
        return PortfolioAgent._normalize(w)
        return self._normalize(weights)

    @staticmethod
    def _normalize(w: Dict[str, float]) -> Dict[str, float]:
        s = sum(max(0.0, v) for v in w.values())
        if s <= 0:
            return {"t0": 1.0, "t1": 0.0, "t2": 0.0}
        return {k: round(v / s, 4) for k, v in w.items()}

    @staticmethod
    def _bucketize(products: List[Dict]) -> Dict[str, List[Dict]]:
        """把产品按**流动性**分桶 —— t0 随时可取 / t1 短期锁定 / t2 长期锁定.

        判据的优先级:
          1. 每日开放 / 灵活申赎 → t0（随时能取，不看持有期字段）
          2. 其余看 min_hold_days: ≤90 天 → t1，>90 天 → t2
          3. min_hold_days 缺失时退化为「看 open_type」：
             定开/周期类默认长期（t2），其余给短期（t1）——
             宁可保守地当成长期，也不要让客户以为随时能取。

        为什么不按风险等级分: 见文件头部注释（80% 产品同档，桶间无差异）。
        """
        buckets: Dict[str, List[Dict]] = defaultdict(list)
        for p in products:
            ot = str(p.get("open_type") or "")
            days = p.get("min_hold_days")

            if ot in ("每日开放", "灵活申赎"):
                bucket = "t0"
            elif isinstance(days, (int, float)) and days > 0:
                bucket = "t1" if days <= LIQUIDITY_SPLIT_DAYS else "t2"
            elif ot in ("定期开放", "投资周期"):
                bucket = "t2"
            else:
                bucket = "t1"
            buckets[bucket].append(p)
        return dict(buckets)

    def _allocate(self,
                   grouped: Dict[str, List[Dict]],
                   target: Dict[str, float]) -> Tuple[List[Dict], List[str]]:
        """桶内平分 → 单产品截断 → 发行人集中度 → 归一化.

        **发行人约束的适用性判断 (2026-12-09 修正)**

        原实现有个致命缺陷: 产品库只有 1 家发行人时 (本项目 777 只全部来自
        "中邮理财"), "单一发行人 ≤ 30%" 在数学上**永远无法满足** ——
        只要仓位配满 100%, 该发行人必然占 100%。旧代码的处理是
        "整体缩放 → 再归一化", 这两步正好互相抵消, 于是:

        * 界面上写着"已缩放", 实际约束没生效;
        * 实测出现总仓位只剩 30% 的结果, 另外 70% 凭空消失。

        正确做法: 先判断约束在当前产品池里**是否可满足**。只有 1 家发行人
        时跳过该约束并明确告知 —— 硬套一个无解的约束, 比不检查更糟。
        """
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
                    f"{BUCKET_CN.get(bucket, bucket)}单标上限被触发"
                    f"（{n} 只产品，每只按 {self.max_single_product_share:.0%} 封顶）"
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

        # === 发行人集中度 ===
        issuers = {h.get("issuer") or "未标注" for h in holdings}
        if len(issuers) <= 1:
            # 只有一家发行人: 约束不可满足, 跳过而不是硬套
            only = next(iter(issuers)) if issuers else "未标注"
            constraints.append(
                f"全部产品均由「{only}」发行，单一发行人集中度约束不适用"
                f"（无法通过分散降低集中度）"
            )
        else:
            holdings = self._apply_issuer_cap(holdings, constraints)

        # === 归一化到 100% ===
        # 归一化会把各发行人占比整体放大, 可能重新突破上限。
        # 所以这里再卡一次 —— 但只用 _apply_issuer_cap 的"缩"不开"放",
        # 避免出现"缩了又放、放了又缩"的来回震荡与重复提示。
        total = sum(h["weight"] for h in holdings) or 1.0
        if abs(total - 1.0) > 1e-6:
            for h in holdings:
                h["weight"] = round(h["weight"] / total, 4)
            if len(issuers) > 1:
                self._final_issuer_check(holdings, constraints)

        # === 移除 weight < 1% 的零碎配比 ===
        dropped = [h for h in holdings if h["weight"] < 0.01]
        if dropped:
            holdings = [h for h in holdings if h["weight"] >= 0.01]
            constraints.append(f"已剔除 {len(dropped)} 个占比不足 1% 的零碎配比")
            total = sum(h["weight"] for h in holdings) or 1.0
            for h in holdings:
                h["weight"] = round(h["weight"] / total, 4)

        return holdings, constraints

    def _apply_issuer_cap(self, holdings: List[Dict], constraints: List[str]) -> List[Dict]:
        """把超阈的发行人按比例缩到上限, 并把**省下的仓位**分给其他发行人.

        关键点: 缩放之后不能让总仓位凭空变小 —— 旧实现只缩不放, 再叠加一次
        归一化就把"上限没生效"掩盖成了"看起来生效"。这里显式把余量
        按现有权重再分配回去, 尽量保证 sum(weight) 仍为 100%。

        注意: 若所有发行人**同时**超限 (例如 2 家各占 50%), 上限 30% 意味着
        合计最多只能配到 60%, 数学上无法达到 100%。此时保留缩限结果,
        并在提示里说明"仓位未配满" —— 编一个假数字凑到 100% 更糟。
        """
        issuer_share: Dict[str, float] = defaultdict(float)
        for h in holdings:
            issuer_share[h.get("issuer") or "未标注"] += h["weight"]

        over = {k: v for k, v in issuer_share.items() if v > self.max_issuer_share + 1e-9}
        if not over:
            return holdings

        for issuer, share in over.items():
            scale = self.max_issuer_share / share
            for h in holdings:
                if (h.get("issuer") or "未标注") == issuer:
                    h["weight"] = round(h["weight"] * scale, 4)
            constraints.append(
                f"「{issuer}」占比 {share:.0%} 超过 {self.max_issuer_share:.0%} 上限，"
                f"已缩减至 {self.max_issuer_share:.0%}"
            )

        # 把缩出来的余量补给未超限的发行人的产品
        spare = 1.0 - sum(h["weight"] for h in holdings)
        if spare > 1e-6:
            eligible = [h for h in holdings
                        if (h.get("issuer") or "未标注") not in over]
            if eligible:
                base = sum(h["weight"] for h in eligible) or 1.0
                for h in eligible:
                    h["weight"] = round(h["weight"] + spare * (h["weight"] / base), 4)

        # 余量无处可去时明确告知总仓位不足 —— 不能让用户以为能配满
        total = sum(h["weight"] for h in holdings)
        if total < 0.995:
            constraints.append(
                f"{len(over)} 家发行人同时触及 {self.max_issuer_share:.0%} 上限，"
                f"组合总仓位最高只能到 {total:.0%}，请增配其他发行人的产品"
            )
        return holdings

    def _final_issuer_check(self, holdings: List[Dict], constraints: List[str]) -> None:
        """归一化之后的收口校验 —— 只缩不放, 不重复记录已经报过的约束.

        归一化会把占比整体放大, 可能让原本刚好 30% 的发行人重新超线。
        这里再压一次; 但**不再追加提示**, 因为 `_apply_issuer_cap` 已经
        把超限事实告诉过用户了, 重复说一遍只会让人以为出了两个问题。
        """
        issuer_share: Dict[str, float] = defaultdict(float)
        for h in holdings:
            issuer_share[h.get("issuer") or "未标注"] += h["weight"]

        for issuer, share in issuer_share.items():
            if share <= self.max_issuer_share + 5e-3:      # 容忍舍入误差
                continue
            scale = self.max_issuer_share / share
            for h in holdings:
                if (h.get("issuer") or "未标注") == issuer:
                    h["weight"] = round(h["weight"] * scale, 4)

    def _build_rationale(self, *, risk_level: str, intent: Dict,
                         target: Dict[str, float], actual: Dict[str, float],
                         holdings: List[Dict], grouped: Dict[str, List[Dict]]) -> Dict:
        """生成"为什么这样配"的结构化说明.

        **面向理财经理**, 不是面向客户 —— 所以用词直白 (可以说"库内无 PR1 产品"), 
        不需要委婉。理财经理需要的是"这个组合是怎么来的、哪里跟目标不一样、
        为什么不一样", 以便自己判断能不能拿去见客户。

        返回结构由界面直接渲染, 不调 LLM: 这类确定性结论让模型重写一遍,
        只会引入"它可能编"的风险, 而没有任何信息增量。
        """
        HORIZON_CN = {"short": "短期(1年内)", "medium": "中期(1-3年)", "long": "长期(3年以上)"}
        LIQ_CN = {"high": "高", "medium": "中", "low": "低"}

        lines: List[str] = []
        gaps: List[Dict] = []

        horizon = intent.get("time_horizon")
        liquidity = intent.get("liquidity_need")
        ln = canon(risk_level)

        # --- ① 目标从哪来 ---
        tune = []
        liq_base = STRATEGY_TEMPLATE.get(str(liquidity or "medium").lower())
        if liq_base:
            tune.append(f"流动性需求{LIQ_CN.get(str(liquidity).lower(), '中')}"
                        f" → 基准 {liq_base['t0']:.0%}/{liq_base['t1']:.0%}/{liq_base['t2']:.0%}")
        if horizon == "short":
            tune.append("期限偏短 → 随时可取 +10%、长期锁定 -10%")
        elif horizon == "long":
            tune.append("期限偏长 → 随时可取 -10%、长期锁定 +10%")
        cap = MAX_LONG_LOCK_BY_RISK.get(ln)
        if cap is not None and cap < 1.0:
            tune.append(f"{ln} 客户长期锁定不超过 {cap:.0%}")

        tgt_txt = " / ".join(f"{BUCKET_CN[b]} {target.get(b, 0):.0%}" for b in BUCKET_CN)
        cond = f"流动性需求「{LIQ_CN.get(str(liquidity).lower(), '中')}」"
        if horizon:
            cond += f"、{HORIZON_CN.get(horizon, horizon)}"
        if tune:
            cond += f"（{'、'.join(tune)}）"
        lines.append(f"配置依据：{cond} → 目标配置 {tgt_txt}")

        # --- ② 产品怎么归桶的 ---
        parts = []
        for b in BUCKET_CN:
            ps_ = grouped.get(b) or []
            if ps_:
                parts.append(f"{BUCKET_CN[b]} {len(ps_)} 只")
        lines.append(
            "本次推荐产品按「开放方式 + 最短持有期」归入流动性三档："
            + ("、".join(parts) if parts else "无产品")
        )

        # --- ③ 目标与实际不一致的地方 ---
        # 阈值 5%: 低于这个数的差异多是四舍五入, 不值得惊动理财经理
        for b in BUCKET_CN:
            t, a = target.get(b, 0.0), actual.get(b, 0.0)
            if abs(t - a) <= 0.05:
                continue
            n = len(grouped.get(b) or [])
            if t > a and n == 0:
                reason = self._empty_bucket_reason(b)
            elif t > a:
                reason = f"该桶产品数偏少（{n} 只），单只配比受上限约束未能用满"
            else:
                reason = "其他桶无合适产品，其目标权重被并入本桶"
            gaps.append({
                "bucket": b, "bucket_cn": BUCKET_CN[b],
                "target": round(t, 4), "actual": round(a, 4),
                "delta": round(a - t, 4), "reason": reason,
            })
        if gaps:
            detail = "；".join(
                f"{g['bucket_cn']}目标 {g['target']:.0%}、实际 {g['actual']:.0%}（{g['reason']}）"
                for g in gaps
            )
            lines.append(f"目标与实际存在偏差：{detail}")

        # --- ④ 集中度 ---
        issuers = {h.get("issuer") or "未标注" for h in holdings}
        if len(issuers) == 1 and holdings:
            lines.append(
                f"全部 {len(holdings)} 只产品均由「{next(iter(issuers))}」发行 —— "
                f"分桶只能分散风险等级，无法分散发行主体，实际风险集中度高于分桶表面的分散度"
            )
        elif len(issuers) > 1:
            lines.append(f"涉及 {len(issuers)} 家发行人：{'、'.join(sorted(issuers))}")

        # --- ⑤ 期限/流动性提示 ---
        if liquidity == "high":
            locked = [h["product_id"] for h in holdings
                      if str(h.get("open_type") or "") not in ("每日开放", "")]
            if locked:
                lines.append(
                    f"客户流动性需求高，但 {len(locked)} 只产品非每日开放，"
                    f"需确认锁定期与用款时间是否冲突"
                )

        return {
            "risk_level": ln,
            "time_horizon": horizon,
            "liquidity_need": liquidity,
            "target": target,
            "actual": actual,
            "bucket_gap": gaps,
            "issuers": sorted(issuers),
            "lines": lines,
        }

    @staticmethod
    def _empty_bucket_reason(bucket: str) -> str:
        """解释某个流动性档为什么没有产品 —— 按归桶规则反推缺失的开放方式."""
        if bucket == "t0":
            return "本次推荐产品中没有每日开放/灵活申赎的产品，无产品可入「随时可取」档"
        if bucket == "t2":
            return (f"本次推荐产品中没有最短持有超过 {LIQUIDITY_SPLIT_DAYS} 天"
                    f"（或定开/周期型）的产品，无产品可入「长期锁定」档")
        return (f"本次推荐产品中没有最短持有 {LIQUIDITY_SPLIT_DAYS} 天以内"
                f"且非每日开放的产品，无产品可入「短期锁定」档")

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
        """没有任何可投产品时的兜底 —— 全部放「随时可取」, 不给任何锁定期建议."""
        cash_only = {"t0": 1.0, "t1": 0.0, "t2": 0.0}
        return {
            "strategy": "defensive_cash",
            "weights": cash_only,
            "weights_target": dict(cash_only),
            "weights_actual": {"t0": 0.0, "t1": 0.0, "t2": 0.0},
            "rationale": {
                "risk_level": canon(risk_level),
                "target": cash_only,
                "actual": {"t0": 0.0, "t1": 0.0, "t2": 0.0},
                "bucket_gap": [],
                "issuers": [],
                "lines": ["没有合规可投的产品，本方案不做配置；建议先补充产品资料或放宽条件"],
            },
            "expected_return": 0.018,
            "expected_volatility": 0.005,
            "suggested_holdings": [],
            "constraints": ["no_products_available"],
            "stats": {"n_holdings": 0, "n_buckets_active": 0,
                      "n_buckets_filled": 0, "issuers": [], "flagged_holdings": []},
            "defensive": True,
        }
