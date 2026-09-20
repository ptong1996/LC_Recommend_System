# _*_ coding : utf-8 _*_
# @Time : 2026/7/30 14:53
# @Author : pengtong
# @File : intent_agent
# @Project : finance_recommendation


"""
意图识别Agent - 解析用户真实投资需求
核心能力: 从模糊表述中提取结构化投资意图
"""
import json
from typing import Dict, List
from .base_agent import BaseAgent, AgentContext, AgentOutput, AgentStatus
from tools.llm_client import BaseLLMClient, LLMMessage


class IntentAgent(BaseAgent):
    """意图识别智能体.

    State Contract:
        READS :   (none, 这是 Pipeline 第一步)
        WRITES:   state["intent"]
        Schema:   agents/contracts.py::IntentOutput
    """

    READS:  List[str] = []
    WRITES: List[str] = ["intent"]

    SYSTEM_PROMPT = """你是一个专业的金融投资顾问助手。你的任务是从用户的表述中识别其真实投资意图。

请以JSON格式输出，包含以下字段:
{
    "investment_goal": "投资目标(wealth_preservation/steady_income/capital_growth/education_fund/retirement_fund/emergency_fund/house_fund/marriage_fund/big_purchase)",
    "time_horizon": "投资期限(short:<1年/medium:1-3年/long:>3年)",
    "amount_range": "投资金额范围",
    "liquidity_need": "流动性需求(high/medium/low)",
    "risk_preference": "风险偏好(conservative/moderate/aggressive)",
    "special_requirements": ["特殊要求列表"],
    "confidence": 0.0-1.0,
    "clarification_questions": ["需要进一步确认的问题"]
}"""

    def __init__(self, llm_client: BaseLLMClient, config: Dict = None):
        super().__init__(name="IntentAgent", config=config)
        self.llm_client = llm_client

    def execute(self, context: AgentContext) -> AgentOutput:
        user_input = context.input_data.get("user_query", "")
        user_profile = context.input_data.get("user_profile", {})

        # 构建prompt
        messages = [
            LLMMessage(role="system", content=self.SYSTEM_PROMPT),
            LLMMessage(role="user", content=self._build_user_prompt(user_input, user_profile))
        ]

        # 调用LLM
        # 走快通道 (chat_fast): 意图识别是简单分类, 配了 LC_LLM_FAST_MODEL
        # 时用小模型 (如 qwen-turbo), 没配则退回主模型, 行为不变.
        response = self.llm_client.chat_fast(messages, temperature=0.2, response_format="json")

        try:
            intent = json.loads(response)
        except json.JSONDecodeError:
            intent = self._fallback_parse(user_input)

        # 将识别结果写入共享状态 (via contract recorder)
        intent["raw_query"] = user_input
        self.record_write(context.shared_state, "intent", intent)

        return AgentOutput(
            agent_name=self.name,
            status=AgentStatus.COMPLETED,
            result=intent,
            confidence=intent.get("confidence", 0.5),
            reasoning=f"从用户表述中识别到投资目标: {intent.get('investment_goal', 'unknown')}"
        )

    def _build_user_prompt(self, user_input: str, profile: Dict) -> str:
        return f"""用户表述: "{user_input}"

用户基本信息:
- 年龄: {profile.get('age', '未知')}
- 生命阶段: {profile.get('life_stage', '未知')}
- 当前风险等级: {profile.get('risk_level', '未知')}
- 已有投资目标: {profile.get('investment_goals', [])}

请分析用户的真实投资意图。"""

    def _fallback_parse(self, user_input: str) -> Dict:
        """降级解析 - 当LLM不可用时"""
        intent = {
            "investment_goal": "steady_income",
            "time_horizon": "medium",
            "risk_preference": "moderate",
            "confidence": 0.3,
            "clarification_questions": ["请确认您的投资期限和金额"]
        }
        # 简单关键词匹配
        if any(w in user_input for w in ["保本", "安全", "不能亏"]):
            intent["risk_preference"] = "conservative"
        if any(w in user_input for w in ["高收益", "翻倍", "激进"]):
            intent["risk_preference"] = "aggressive"
        if any(w in user_input for w in ["孩子", "教育", "学费"]):
            intent["investment_goal"] = "education_fund"
        return intent