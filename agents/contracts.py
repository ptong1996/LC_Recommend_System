# _*_ coding : utf-8 _*_
"""
shared_state 契约 — Pipeline 阶段间数据流规范

每个 Agent 都从一个 `AgentContext.shared_state` dict 读写数据。
为了让协作者 / 前端 / 测试能稳定消费, 下面给每一步定义:
    READS:  本步骤期望从 shared_state 读到的 key (若有)
    WRITES: 本步骤写出的 key + 类型契约
    FAILS:  失败时如何回落

设计原则:
    - WRITES 字段使用 TypeDict 给出"应有结构", 实际值可以是 dict
      (不强制 dataclass, 减小跨模块耦合)
    - 任何 agent 都可以新增 key, 但**已有 key 的 schema 不应倒退**
    - 使用 Optional 默认值, 让中间过程对缺失字段有韧性
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, TypedDict


# AgentContext.shared_state 的 schema                                            #
# 每个 key 对应一个 Agent 阶段的产出                                                #
class IntentOutput(TypedDict, total=False):
    """intent_recognition Agent 写入.

    >>> {"investment_goal": "education_fund",
    ...   "time_horizon":   "long",            # short / mid / long
    ...   "risk_preference":"moderate",        # conservative / moderate / aggressive
    ...   "liquidity_need": "medium",          # low / medium / high
    ...   "confidence":     0.85,
    ...   "clarification_questions": [],
    ...   "raw_query":      "..."}
    """
    investment_goal: str
    time_horizon: str
    risk_preference: str
    liquidity_need: str
    confidence: float
    clarification_questions: List[str]
    raw_query: str


class RiskOutput(TypedDict, total=False):
    """risk_assessment Agent 写入.

    >>> {"final_risk_level": "R2",
    ...   "user_declared":   "R3",            # 用户自述
    ...   "behavior_inferred":"R2",           # 行为推断
    ...   "confidence": 0.78,
    ...   "reasoning":   "...",
    ...   "compliance_warnings": [],
    ...   "behavior_profile_ref": None}       # 可选, 引用行为画像
    """
    final_risk_level: str
    user_declared: str
    behavior_inferred: str
    confidence: float
    reasoning: str
    compliance_warnings: List[str]
    behavior_profile_ref: Optional[str]


class MatchingOutput(TypedDict, total=False):
    """product_matching Agent 写入.

    >>> {"candidates_count": 12,
    ...   "ranked_products": [ { product dict ... } * ],
    ...   "recall_sources":   {"semantic":N, "knowledge_graph":M, "rule_based":K, "personalized":P},
    ...   "channel_weights":  {"semantic":.45, "graph":.35, "rule":.20, "personalized":.25},
    ...   "behavior_boosted": ["P005", ...] }
    """
    candidates_count: int
    ranked_products: List[Dict[str, Any]]
    recall_sources: Dict[str, int]
    channel_weights: Dict[str, float]
    behavior_boosted: List[str]


class ComplianceOutput(TypedDict, total=False):
    """compliance_check Agent 写入.

    >>> {"approved_products":  [ ... ],
    ...   "blocked_products":   [{"product_id":..., "reason":..., "rule":"..."}],
    ...   "flagged_products":   [{"product_id":..., "warning":..., "rule":"..."}],
    ...   "compliance_warnings":[ "..." ]
    ... }
    """
    approved_products: List[Dict[str, Any]]
    blocked_products:  List[Dict[str, Any]]
    flagged_products:  List[Dict[str, Any]]
    compliance_warnings: List[str]


class PortfolioOutput(TypedDict, total=False):
    """portfolio_allocation Agent 写入 (新增).

    >>> {"strategy": "dual_blend",           # 策略名
    ...   "weights": { "stable": 0.5, "balanced": 0.3, "growth": 0.2 },
    ...   "expected_return": 0.045,
    ...   "expected_volatility": 0.06,
    ...   "suggested_holdings": [ {"product_id": ..., "bucket":"stable", "weight":0.4}, ... ],
    ...   "constraints": ["no_concentration", "max_issuer_share:0.3"] }
    """
    strategy: str
    weights: Dict[str, float]
    expected_return: float
    expected_volatility: float
    suggested_holdings: List[Dict[str, Any]]
    constraints: List[str]


# 每一步契约                                                                    #
PIPELINE_STEPS: List[Dict[str, Any]] = [
    {
        "step":  "intent_recognition",
        "reads": [],                              # 第一步, 只读 input_data
        "writes": "intent",
        "schema": IntentOutput,
        "fails_if": "intent.investment_goal 缺失且 confidence<0.4",
    },
    {
        "step":  "risk_assessment",
        "reads": ["intent", "behavior_profile"],
        "writes": "risk_assessment",
        "schema": RiskOutput,
        "fails_if": "risk_assessment.final_risk_level 缺失",
    },
    {
        "step":  "product_matching",
        "reads": ["intent", "risk_assessment", "behavior_profile"],
        "writes": ["matched_products", "behavior_boosted"],
        "schema": MatchingOutput,
        "fails_if": "ranked_products 为空且 recall_sources 全部为 0",
    },
    {
        "step":  "compliance_check",
        "reads": ["intent", "risk_assessment", "matched_products"],
        "writes": ["compliance_result", "compliance_blocked", "compliance_flagged"],
        "schema": ComplianceOutput,
        "fails_if": "(不强制 - compliance 失败不阻断, 阻断的是产品)",
    },
    {
        "step":  "portfolio_allocation",
        "reads": ["intent", "risk_assessment", "compliance_result"],
        "writes": "portfolio",
        "schema": PortfolioOutput,
        "fails_if": "weights 不归一 (|Σw - 1| > 1e-3)",
    },
]


# 工具                                                                          #
def required(state: dict, key: str) -> Any:
    """以语义更明确的方式表达"读必须有", key 缺失时抛 KeyError.

    >>> ctx.shared_state["intent"] = required(ctx.shared_state, "intent")
    """
    if key not in state:
        raise KeyError(
            f"[STATE_CONTRACT] required key '{key}' missing in shared_state. "
            f"available={list(state.keys())}"
        )
    return state[key]


def ensure_keys(state: dict, *keys: str):
    """批量校验 required, 用于 agent 入口处的契约自检."""
    missing = [k for k in keys if k not in state]
    if missing:
        raise KeyError(f"[STATE_CONTRACT] missing required keys: {missing}")


def contract_snapshot(state: dict) -> Dict[str, Any]:
    """把 shared_state 渲染成可序列化的摘要 (供前端调试抽屉使用).

    信息脱敏: 不返回产品全量字段, 只保留 size / 第一条作为预览.
    """
    snapshot: Dict[str, Any] = {}
    for k, v in state.items():
        if isinstance(v, dict):
            snapshot[k] = {
                "_type":   "dict",
                "keys":    list(v.keys()),
                "preview": {kk: (vv if not isinstance(vv, (list, dict))
                                  else f"<{type(vv).__name__} len={len(vv)}>")
                            for kk, vv in v.items()},
            }
        elif isinstance(v, list):
            snapshot[k] = {
                "_type":  "list",
                "length": len(v),
                "first":  v[0] if v else None,
            }
        else:
            snapshot[k] = v
    return snapshot
