# _*_ coding : utf-8 _*_
"""
风险评估Agent — 综合"画像 + 意图 + 行为"三方信号输出实时风险评级

State Contract:
    READS  : state["intent"], state["behavior_profile"]
    WRITES : state["risk_assessment"]
    Schema : agents/contracts.py::RiskOutput

风险评估从三个证据源综合:
    1. **base (静态画像)**    —— profile.risk_level (用户上次评估的官方结果)
    2. **intent (本次意图)**   —— 用户口述的 risk_preference
    3. **behavior (实时行为)** —— 近 N 天的浏览/搜索/持仓/投诉
三者用一个简单的"加权投票"汇总, 并给出 reasoning 方便审计.
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional

from .base_agent import BaseAgent, AgentContext, AgentOutput, AgentStatus
from models.risk_level import NUM_LEVEL, risk_num, level_label
from tools.llm_client import BaseLLMClient
from tools.rule_engine import RuleEngine

log = logging.getLogger("lc_recommend_system.risk_agent")

# 数值 ↔ 规范等级名统一使用 models.risk_level.risk_num (RISK_NUM 为重复副本, 已删除)
NUM_RISK = NUM_LEVEL


@dataclass
class _Vote:
    """单一证据源投票"""
    source: str        # "base" / "intent" / "behavior"
    score: float       # 1..5
    weight: float      # 投票权重 (0..1)
    note: str = ""


class RiskAgent(BaseAgent):
    """风险评估智能体.

    看得到的数据越多, 它越自信. 当行为信号缺失 (冷启动/匿名用户) 时,
    自动回退到 base+intent 二段式, 并把 confidence 调低.
    """

    # ---- contract ----
    READS = ["intent", "behavior_profile"]
    WRITES = ["risk_assessment"]

    def __init__(self,
                 llm_client: BaseLLMClient,
                 rule_engine: Optional[RuleEngine] = None,
                 config: Optional[Dict] = None):
        super().__init__(name="RiskAgent", config=config)
        self.llm_client = llm_client
        self.rule_engine = rule_engine

        # 默认权重 (可在 config 中覆盖)
        weights = (config or {}).get("vote_weights", {})
        self.w_base     = weights.get("base",     0.50)
        self.w_intent   = weights.get("intent",   0.30)
        self.w_behavior = weights.get("behavior", 0.20)

    # 主流程                                                              #
    def execute(self, context: AgentContext) -> AgentOutput:
        profile    = context.input_data.get("user_profile", {})
        intent     = context.shared_state.get("intent", {}) or {}
        behavior   = context.shared_state.get("behavior_profile")  # may be None

        # === 1. 各证据源投票 ===
        votes: List[_Vote] = []

        # base (静态画像) — 不显式给 "PR2": 画像缺风险等级时走
        # models.risk_level.DEFAULT_LEVEL (最严档), 不能让"没测评"变成"可投中等风险"
        base_num = risk_num(profile.get("risk_level"))
        votes.append(_Vote(source="base", score=base_num,
                           weight=self.w_base, note=f"画像:{profile.get('risk_level')}"))

        # intent (用户自述)
        pref = intent.get("risk_preference", "moderate")
        intent_score = {"conservative": 1.5, "moderate": 2.5,
                        "aggressive":   4.0}.get(pref, 2.5)
        votes.append(_Vote(source="intent", score=intent_score,
                           weight=self.w_intent, note=f"自述:{pref}"))

        # behavior (若有)
        if behavior:
            b_score, b_note = self._behavior_signal_to_score(behavior)
            votes.append(_Vote(source="behavior", score=b_score,
                               weight=self.w_behavior, note=b_note))
        else:
            log.debug("[RiskAgent] no behavior_profile, 二段式评估")

        # === 2. 加权求和 + 对齐 ===
        final_score = self._aggregate(votes)

        # === 2.5 适当性约束: 官方评估是"可投上限", 客户口述只能向下收紧 ===
        # 旧实现是 `if intent_score - base_num >= 1.5: final_score = max(final_score, 3.0)`,
        # 即"用户说激进 → 至少拉到 R3"。问题在于 final_risk_level 同时被三处当作
        # "客户可承受等级"消费: matching_agent 的语义/规则召回过滤, 以及
        # compliance_agent 的 RISK_MATCH 判定 —— 于是 PR2 客户说一句"要高收益"
        # 就能让召回与合规检查同时放宽, 推荐记录里还显示"合规通过"。
        # 投资者适当性要求: 风险测评结果是硬上限, 客户自述只应让它更严。
        declared_above_assessment = intent_score - base_num >= 1.5
        if declared_above_assessment:
            # 自述比测评更激进: 不放宽上限, 只标记需人工复核 / 重新测评
            final_score = min(final_score, base_num)
        elif base_num - intent_score >= 1.5:
            # user 说保守 → 最高 R2
            final_score = min(final_score, 2.5)
        # 无论哪种情况, 最终分数都不得越过画像评估的档位
        final_score = min(final_score, base_num)

        final_level = self._score_to_level(final_score)

        # === 3. 合规校验: 风险评估自身的健康度 ===
        compliance = self._check_compliance(profile, final_level,
                                            declared_above_assessment)
        confidence = self._confidence_of(votes, behavior, compliance)

        # === 4. 三段式叙述 ===
        # 用 floor + 0.5 替代内置 round, 避免 banker rounding 让 1.5/2.5 都映成 2 偶数
        # (例: 保守档 score=1.5 应记 PR1, 用 round() 会变 PR2 → 误导).
        def _round_half_up(x: float) -> int:
            return int(math.floor(x + 0.5))
        b_score = self._behavior_signal_to_score(behavior)[0] if behavior else 2.0
        user_declared = NUM_RISK.get(_round_half_up(intent_score), "PR3")
        behavior_inferred = NUM_RISK.get(_round_half_up(b_score))

        result: Dict[str, Any] = {
            # 旧字段 (向后兼容)
            "base_risk_level": NUM_RISK.get(_round_half_up(base_num), "PR3"),
            "base_risk_score": base_num,
            "adjustment":      round(final_score - base_num, 2),
            "final_risk_level": final_level,
            "final_risk_score": round(final_score, 2),
            # 评估时**看到**的上下文 — 不是评分输入, 别当成权重读.
            # 分数只由 votes (base/intent/behavior) 加权得出, 见上方 _aggregate;
            # 真实的评分输入请读下面的 "votes" (带 source/score/weight)。
            # 之前这里叫 adjustment_factors 且塞了 market_factor=0.5, 会让人以为
            # 市场因子在改分数 —— 实际它既没接数据源, 也不参与计算。已删除。
            "assessment_context": {
                "intent_preference":  pref,
                "debt_ratio":         profile.get("debt_ratio", 0),
                "liquidity_need":     intent.get("liquidity_need", "medium"),
                "behavior_risk_tilt": behavior.get("risk_tilt", 0.0) if behavior else 0.0,
                "market_factor":      None,   # 未接入: 保留键位以示缺口, 不编数值
            },
            "compliance_passed":   compliance["passed"],
            "compliance_notes":    compliance["notes"],
            "compliance_warnings": compliance["warnings"],
            "assessment_time":     datetime.now().isoformat(),

            # === contract: 新字段 ===
            # 注: final_risk_level 上面已写过一次, 这里不再重复定义 ——
            # 重复键会让静态检查报警(F601), 且两处一旦漂移就变成"读哪个看运气"。
            "risk_type_label":     level_label(final_level),   # 谨慎型/稳健型/…
            # 自述高于测评 → 已按测评档位封顶, 并标记需人工复核 / 重新测评
            "needs_review":             declared_above_assessment,
            "declared_above_assessment": declared_above_assessment,
            "user_declared":       user_declared,
            "behavior_inferred":   behavior_inferred,
            "confidence":          confidence,
            "reasoning": (
                f"[base={base_num:.1f},intent={intent_score:.1f}"
                f"{',behavior=' + str(votes[2].score) if len(votes) > 2 else ''}]"
                f" → {final_level} (conf={confidence:.2f})"
            ),
            "votes": [
                {"source": v.source, "score": v.score,
                 "weight": v.weight, "note": v.note}
                for v in votes
            ],
            "behavior_profile_ref": bool(behavior),
        }

        # contract-aware 写入
        self.record_write(context.shared_state, "risk_assessment", result)

        return AgentOutput(
            agent_name=self.name,
            status=AgentStatus.COMPLETED,
            result=result,
            confidence=confidence,
            reasoning=result["reasoning"],
        )

    # 评估核心                                                            #
    @staticmethod
    def _aggregate(votes: List[_Vote]) -> float:
        total_w = sum(v.weight for v in votes) or 1.0
        return sum(v.score * v.weight for v in votes) / total_w

    @staticmethod
    def _behavior_signal_to_score(behavior: Dict[str, Any]):
        """从 BehaviorProfile 派生一个风险分数 (1..5) + 解释."""
        tilt = behavior.get("risk_tilt", 0.0)            # [-1, 1]
        complaints = behavior.get("complaint_products", [])
        # baseline R2 (2.5), tilt 每 +0.3 加 1 档, 每 -0.3 减 1 档
        score = 2.5 + tilt * (5.0 / 3.0)
        # 投诉一次 -0.5 档
        if complaints:
            score -= 0.5 * min(len(complaints), 3)
        score = max(1.0, min(5.0, score))
        note = f"tilt={tilt:+.2f}, 投诉{len(complaints)}条"
        return score, note

    @staticmethod
    def _score_to_level(score: float) -> str:
        if score <= 1.5: return "PR1"
        if score <= 2.5: return "PR2"
        if score <= 3.5: return "PR3"
        if score <= 4.5: return "PR4"
        return "PR5"

    @staticmethod
    def _confidence_of(votes, behavior, compliance) -> float:
        """综合置信度."""
        # 有行为信号 +1; 合规通过 +0.2; 最大 1
        conf = 0.50
        if behavior:                       conf += 0.20
        if len(votes) >= 3:                conf += 0.10
        if compliance["passed"]:           conf += 0.10
        return min(0.95, conf)

    # 合规校验                                                            #
    def _check_compliance(self, profile: Dict, final_level: str,
                          declared_above_assessment: bool = False) -> Dict:
        notes:    List[str] = []
        warnings: List[str] = []
        passed = True

        # 1) 必填字段
        required = ["user_id", "risk_level"]
        missing = [f for f in required if not profile.get(f)]
        if missing:
            warnings.append(f"用户画像缺少字段: {', '.join(missing)}")
            notes.append("已基于默认值完成评估, 建议补充完整画像")

        # 2) 时效性
        last_assess = profile.get("last_risk_assessment")
        if last_assess:
            try:
                last_dt = datetime.fromisoformat(last_assess)
                days = (datetime.now() - last_dt).days
                if days > 365:
                    warnings.append(
                        f"风险评估已过期 {days} 天 (建议重新评估)"
                    )
            except (ValueError, TypeError):
                warnings.append("风险评估时间格式异常")

        # 3) 极端警告
        if final_level == "PR1" and profile.get("total_assets", 0) > 1_000_000:
            warnings.append("高净值客户被评估为 PR1, 建议人工复核")
            notes.append("高净值客户 = 必须二次审核")

        # 4) 与意图的"反转"提示 (PR1 vs aggressive)
        # 注: 真实场景应由 orchestrator 比对, 这里仅记 note

        # 4. 客户自述高于测评结果 —— 适当性提示
        # 不拦截(客户确实可能是"测评过期/风险偏好变化"), 但必须留痕:
        # 可投上限按测评档位封顶, 由人工决定是否重新测评。
        if declared_above_assessment:
            warnings.append(
                "客户自述风险偏好高于风险测评结果, 可投上限已按测评档位封顶, "
                "建议人工复核或安排重新测评"
            )
            notes.append("自述高于测评: 仅标记需复核, 不放宽可投范围")

        notes.append("风险评估在有效期内")
        return {"passed": passed, "notes": notes, "warnings": warnings}
