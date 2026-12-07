# _*_ coding : utf-8 _*_
"""
主流程编排器 - 协调各 Agent 和引擎组件
采用 Pipeline 模式, 支持:
    - 条件分支与错误处理
    - behavior 注入 (BehaviorProfile)
    - 用户图谱节点在 recommend 前的动态注入
    - shared_state 契约兼容检查
"""
import logging
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, Any, List, Optional
from dataclasses import dataclass, field

from agents.base_agent import AgentContext, AgentOutput, AgentStatus
from agents.intent_agent import IntentAgent
from agents.risk_agent import RiskAgent
from agents.matching_agent import MatchingAgent
from agents.compliance_agent import ComplianceAgent
from agents.portfolio_agent import PortfolioAgent
from engine.generator import RecommendationGenerator
from tools.vector_store import BaseVectorStore
from tools.data_source import BaseDataSource
from models.knowledge_graph import KnowledgeGraph
from models.behavior import BehaviorTracker, BehaviorProfile

log = logging.getLogger("lc_recommend_system.orchestrator")


@dataclass
class PipelineStep:
    """流水线步骤"""
    name: str
    agent: Any
    required: bool = True
    skip_condition: Optional[str] = None


@dataclass
class RecommendationResult:
    """最终推荐结果."""
    session_id: str
    user_id: str
    recommendations: List[Dict] = field(default_factory=list)
    intent_summary:    Dict = field(default_factory=dict)
    risk_assessment:   Dict = field(default_factory=dict)
    compliance_report: Dict = field(default_factory=dict)
    portfolio:         Dict = field(default_factory=dict)
    behavior_boosted:  List[str] = field(default_factory=list)
    execution_log:     List[Dict] = field(default_factory=list)
    total_time_ms:     float = 0.0
    success:           bool = False
    #: 语义召回通道的来源 —— "real" (真实嵌入) / "degraded" (该次 query 嵌入失败,
    #: 退回本地哈希词袋向量)。降级时召回排序**不可信**, 界面必须显式提示
    #: 降级时召回排序**不可信**, 界面必须显式提示。
    semantic_source:   str = "real"
    semantic_error:    str = ""
    #: 流水线失败时的定位信息 —— 哪个步骤挂了、为什么。
    #: 为空表示没有失败。调用方 (API 层) 据此把"系统故障"与"确实没有合适的
    #: 产品"区分开: 前者必须报错, 不能返回一个空的推荐列表了事。
    failed_step:       str = ""
    failure_reason:    str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "session_id":      self.session_id,
            "user_id":         self.user_id,
            "success":         self.success,
            "total_time_ms":   self.total_time_ms,
            "recommendations": self.recommendations,
            "intent":          self.intent_summary,
            "risk":            self.risk_assessment,
            "compliance":      self.compliance_report,
            "portfolio":       self.portfolio,
            "behavior_boosted": self.behavior_boosted,
            "execution_log":   self.execution_log,
            "semantic_source": self.semantic_source,
            "semantic_error":  self.semantic_error or None,
            "failed_step":     self.failed_step or None,
            "failure_reason":  self.failure_reason or None,
        }


class RecommendationOrchestrator:
    """推荐系统编排器.

    推荐流程:
        intent_recognition → risk_assessment → product_matching
        → compliance_check → portfolio_allocation
        (optional: knowledge_graph augmentation / behavior profile injection)
    """

    def __init__(self,
                 intent_agent: IntentAgent,
                 risk_agent: RiskAgent,
                 matching_agent: MatchingAgent,
                 compliance_agent: ComplianceAgent,
                 generator: RecommendationGenerator,
                 data_source: BaseDataSource,
                 portfolio_agent: Optional[PortfolioAgent] = None,
                 knowledge_graph: Optional[KnowledgeGraph] = None,
                 behavior_tracker: Optional[BehaviorTracker] = None,
                 vector_store: Optional[BaseVectorStore] = None):
        self.intent_agent     = intent_agent
        self.risk_agent       = risk_agent
        self.matching_agent   = matching_agent
        self.compliance_agent = compliance_agent
        self.portfolio_agent  = portfolio_agent
        self.generator        = generator
        self.data_source      = data_source
        self.knowledge_graph  = knowledge_graph
        self.behavior_tracker = behavior_tracker
        self.vector_store     = vector_store

        self.pipeline: List[PipelineStep] = [
            PipelineStep("intent_recognition",    self.intent_agent,     required=True),
            PipelineStep("risk_assessment",       self.risk_agent,       required=True),
            PipelineStep("product_matching",      self.matching_agent,   required=True),
            PipelineStep("compliance_check",      self.compliance_agent, required=True),
        ]
        if self.portfolio_agent is not None:
            self.pipeline.append(
                PipelineStep("portfolio_allocation", self.portfolio_agent, required=False),
            )

    # 推荐主入口                                                            #
    def recommend(self, user_id: str, user_query: str,
                  extra_context: Optional[Dict] = None) -> RecommendationResult:
        start_time = time.time()
        session_id = str(uuid.uuid4())[:8]

        # === 0. 预处理: 加载画像/市场 + 计算 behavior_profile (三路并发) ===
        # 三者数据源独立 (user_profile=MySQL, market_context=行情接口,
        # behavior_profile=行为追踪), 串行会叠加各自 IO 延迟 (~3.9s),
        # 并发后回落到最慢那条 (~1.5s). _attach_kg_user 依赖 behavior_profile,
        # 保留在后面串行. 异常通过 .result() 传播, 保持原语义.
        with ThreadPoolExecutor(max_workers=3, thread_name_prefix="pre") as _pool:
            _fut_profile = _pool.submit(self.data_source.get_user_profile, user_id)
            _fut_market = _pool.submit(self.data_source.get_market_context)
            _fut_behav = _pool.submit(self._load_behavior_profile, user_id)
            user_profile = _fut_profile.result() or {}
            market_context = _fut_market.result()
            behavior_profile = _fut_behav.result()

        # === 0.b 把用户节点挂到 KG 并把行为关系注入图谱 ===
        # 让 user_kg 和 共享的 kg 隔离, 不污染基础图谱
        kg_for_call = self._attach_kg_user(user_id, behavior_profile)

        context = AgentContext(
            session_id=session_id,
            user_id=user_id,
            input_data={
                "user_query":      user_query,
                "user_profile":    user_profile,
                "market_context":  market_context,
                "knowledge_graph": kg_for_call,    # 给匹配 agent 用
                **(extra_context or {}),
            },
        )
        # behavior_profile 注入 shared_state (matching agent 会读)
        context.shared_state["behavior_profile"] = (
            behavior_profile.to_dict() if behavior_profile else None
        )

        result = RecommendationResult(
            session_id=session_id, user_id=user_id,
        )

        # === 1. Pipeline ===
        for step in self.pipeline:
            step_start = time.time()
            if step.skip_condition and context.shared_state.get(step.skip_condition):
                result.execution_log.append({
                    "step": step.name, "status": "skipped", "time_ms": 0,
                })
                continue

            # matching_agent 可能拿了 _attach_kg_user 出来的 kg
            if isinstance(step.agent, MatchingAgent) and self.knowledge_graph is not None:
                step.agent.kg = kg_for_call

            output: AgentOutput = step.agent.run(context)
            step_time = (time.time() - step_start) * 1000
            result.execution_log.append({
                "step":      step.name,
                "status":    output.status.value,
                "confidence": output.confidence,
                "reasoning": output.reasoning,
                "time_ms":   round(step_time, 2),
                "agent_writes": list(step.agent.last_written),
            })

            if output.status == AgentStatus.ERROR and step.required:
                log.error("[Orchestrator] step=%s ERROR: %s",
                          step.name, output.errors)
                result.success = False
                # 带上失败步骤与原因 —— 上游接口据此返回错误, 前端据此提示.
                # 否则"流水线挂了"会被显示成"已出 0 个推荐", 用户误以为没有合适产品.
                result.failed_step = step.name
                result.failure_reason = (
                    str(output.errors[0]) if output.errors
                    else (output.reasoning or "未知原因")
                )
                result.total_time_ms = (time.time() - start_time) * 1000
                return result

        # 语义召回是否降级 —— 从 matching agent 的产出里取。
        # 退回哈希词袋向量时, 语义通道的排序是无意义的, 但它仍以 0.40 的权重
        _matched = context.shared_state.get("matched_products") or {}
        if isinstance(_matched, dict) and _matched.get("semantic_degraded"):
            result.semantic_source = "degraded"
            result.semantic_error = str(_matched.get("semantic_error") or "")

        # === 2. 生成推荐理由 ===
        compliance_result = context.shared_state.get("compliance_result", {})
        approved = compliance_result.get("approved_products", [])
        if approved:
            reasons = self.generator.generate_batch(approved, user_profile, market_context)
            for i, product in enumerate(approved):
                product["recommendation"] = reasons[i] if i < len(reasons) else {}

            # === 2.b 话术合规复审 (顺序要紧) ===
            approved, text_blocked = self.compliance_agent.screen_texts(approved)
            compliance_result["approved_products"] = approved
            if text_blocked:
                compliance_result["blocked_products"] = (
                    list(compliance_result.get("blocked_products") or []) + text_blocked
                )
                compliance_result["text_issues"] = (
                    list(compliance_result.get("text_issues") or [])
                    + [
                        {
                            "product_id": b["product_id"],
                            # screen_texts 的 violations 可能是字符串(红线词)或字典(缺失法定披露)
                            "issue": (v["message"] if isinstance(v, dict) else v),
                            "severity": (v.get("severity", "block") if isinstance(v, dict) else "block"),
                            **({"rule": v["rule"]} if isinstance(v, dict) else {}),
                        }
                        for b in text_blocked for v in b["violations"]
                    ]
                )
                compliance_result["compliance_passed"] = False
                log.warning("[Orchestrator] 话术合规拦截 %d 个产品: %s",
                            len(text_blocked),
                            [b["product_id"] for b in text_blocked])

        # === 3. 装配返回 ===
        result.recommendations   = approved
        result.intent_summary    = context.shared_state.get("intent", {})
        result.risk_assessment   = context.shared_state.get("risk_assessment", {})
        result.compliance_report = compliance_result
        result.portfolio         = context.shared_state.get("portfolio", {})
        result.behavior_boosted  = context.shared_state.get("behavior_boosted", []) or []
        result.success           = True
        result.total_time_ms     = (time.time() - start_time) * 1000
        return result

    # 辅助方法                                                              #
    def _load_behavior_profile(self, user_id: str) -> Optional[BehaviorProfile]:
        if not self.behavior_tracker:
            return None
        try:
            events = self.data_source.get_behavior_events(user_id)
        except (AttributeError, KeyError):
            events = []
        if not events:
            return None
        self.behavior_tracker.record_batch(events)
        return self.behavior_tracker.profile_for(user_id)

    def _attach_kg_user(self,
                         user_id: str,
                         behavior: Optional[BehaviorProfile]) -> KnowledgeGraph:
        """复制基础 KG, 加上 USER 节点 + 行为相关边.
        返回的新 KG 可被 MatchingAgent 和前端 for that user 单独使用.
        """
        if self.knowledge_graph is None:
            return None
        user_kg = self.knowledge_graph.shallow_view()

        # 1) 加 USER 节点 (基于用户画像)
        profile = self.data_source.get_user_profile(user_id) or {}
        # 直接构造节点
        from models.knowledge_graph import GraphNode, NodeType
        user_kg.add_node(GraphNode(
            node_id=f"USER:{user_id}",
            node_type=NodeType.USER,
            label=profile.get("name", user_id),
            properties={
                "age": profile.get("age"),
                "life_stage": profile.get("life_stage"),
                "risk_level":  profile.get("risk_level"),
                "total_assets": profile.get("total_assets"),
            },
        ))
        # 2) 加 HOLDS / INTERESTED_IN / REJECTS 边
        e_idx = len(user_kg.edges) + 1
        for pid in profile.get("holding_products", []):
            if pid in user_kg.nodes:
                user_kg.add_edge(self._quick_edge(e_idx, f"USER:{user_id}", pid, "holds", 1.0, 1.0))
                e_idx += 1
        if behavior:
            for pid in behavior.interested_product_ids(top_n=10, min_score=0.8):
                if pid in user_kg.nodes:
                    user_kg.add_edge(self._quick_edge(
                        e_idx, f"USER:{user_id}", pid, "interested_in",
                        0.85, 0.85,
                        metadata={"score": behavior.product_signals[pid].score}
                    ))
                    e_idx += 1
            for pid in behavior.complaint_products:
                if pid in user_kg.nodes:
                    user_kg.add_edge(self._quick_edge(
                        e_idx, f"USER:{user_id}", pid, "rejects", 1.0, 1.0
                    ))
                    e_idx += 1
        return user_kg

    @staticmethod
    def _quick_edge(idx: int, src: str, tgt: str, rel: str,
                    weight: float, confidence: float,
                    metadata: Optional[Dict] = None):
        from models.knowledge_graph import GraphEdge, RelationType
        return GraphEdge(
            edge_id=f"E{idx:03d}",
            source_id=src, target_id=tgt,
            relation=RelationType(rel),
            weight=weight, confidence=confidence,
            metadata=metadata or {},
        )

    def get_execution_report(self, result: RecommendationResult) -> str:
        lines = [
            "=== 推荐执行报告 ===",
            f"Session: {result.session_id}",
            f"User: {result.user_id}",
            f"Success: {result.success}",
            f"Total Time: {result.total_time_ms:.1f}ms",
            "",
            "--- 执行步骤 ---",
        ]
        for log in result.execution_log:
            lines.append(
                f"  [{log['status']}] {log['step']} "
                f"({log['time_ms']:.1f}ms, confidence={log.get('confidence', 'N/A')})"
            )
        lines.append(f"\n--- 推荐结果: {len(result.recommendations)} 个产品 ---")
        for rec in result.recommendations:
            lines.append(f"  - {rec.get('product_id', 'unknown')}")
        # portfolio
        if result.portfolio:
            lines.append("\n--- 组合配置 ---")
            w = result.portfolio.get("weights", {})
            lines.append("  桶权重: " + ", ".join(
                f"{k}:{v:.0%}" for k, v in w.items() if v > 0))
            for h in result.portfolio.get("suggested_holdings", []):
                lines.append(
                    f"    - {h['product_id']} ({h['bucket']}, weight={h['weight']:.0%})"
                )
        return "\n".join(lines)
