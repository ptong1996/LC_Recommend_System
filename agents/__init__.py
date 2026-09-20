"""AI Agent 层 - Agent Layer.

每个 Agent 实现 BaseAgent 接口，通过 AgentContext 共享状态。
Pipeline: IntentAgent -> RiskAgent -> MatchingAgent -> ComplianceAgent
"""

from .base_agent import BaseAgent, AgentContext, AgentOutput, AgentStatus
from .intent_agent import IntentAgent
from .risk_agent import RiskAgent
from .matching_agent import MatchingAgent
from .compliance_agent import ComplianceAgent

__all__ = [
    "BaseAgent", "AgentContext", "AgentOutput", "AgentStatus",
    "IntentAgent", "RiskAgent", "MatchingAgent", "ComplianceAgent",
]
