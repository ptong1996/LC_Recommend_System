# _*_ coding : utf-8 _*_
# @Time : 2026/7/30 14:55
# @Author : pengtong
# @File : generator
# @Project : finance_recommendation


"""
推荐理由生成器 - 生成可解释的、合规的推荐话术
"""
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List

from tools.llm_client import BaseLLMClient, LLMMessage
from tools.local_data_source import describe_return

log = logging.getLogger("lc_recommend_system.engine.generator")

# 话术并发生成的并发度.
# 为什么是 4 而不是"有多少条就铺多少": 服务商对 QPS 有配额, 一次铺 5+ 条容易撞 429,
# 撞了反而要退避重试, 更慢. 4 在"省时间"和"不触发限流"之间比较稳.
MAX_CONCURRENT_REASONS = 4


# 推荐理由的**来源标记** —— 挂在每条 recommendation 的 source 字段上.
#
# 存在的理由: 链路上其实有三层降级 (没接模型 / 模型调用失败 / 模型输出无法解析),
# 而三层产出的文字与真模型写的**在界面上完全没法区分**. 产品经理拿着降级话术
# 去对客户讲, 自己却不知道 —— 这是合规风险, 所以必须逐条标出来.
SOURCE_LIVE     = "llm"           # 真模型生成
SOURCE_FALLBACK = "llm_fallback"  # 模型调用失败, 已回退兜底话术
SOURCE_MOCK     = "mock"          # 压根没接真模型 (缺 key / 单测环境)
SOURCE_RULE     = "rule"          # 模型返回无法解析, 规则模板兜底


class RecommendationGenerator:
    """推荐理由生成器"""

    SYSTEM_PROMPT = """你是专业的理财顾问，需要为用户生成产品推荐理由。

要求:
1. 语言专业但易懂
2. 必须包含风险提示
3. 不得承诺收益
4. 说明推荐依据(数据来源)
5. 控制在100字以内

输出JSON:
{
    "summary": "一句话推荐理由",
    "detail": "详细说明",
    "risk_disclosure": "风险提示",
    "data_source": "数据来源说明"
}"""

    def __init__(self, llm_client: BaseLLMClient):
        self.llm_client = llm_client

    def generate(self, product: Dict, user_context: Dict,
                 market_context: Dict) -> Dict:
        """生成单个产品的推荐理由.

        返回值 = 模型给的 JSON + 一个额外的 ``source`` 字段, 标明这段文字是谁写的
        (见模块顶部的 SOURCE_* 常量). 上层据此决定要不要给用户打"降级"标记.
        """
        messages = [
            LLMMessage(role="system", content=self.SYSTEM_PROMPT),
            LLMMessage(role="user", content=self._build_prompt(product, user_context, market_context))
        ]

        response = self.llm_client.chat(messages, temperature=0.3, response_format="json")

        # chat() 返回后**立刻**读降级状态 —— 下一轮循环会把它复位, 迟读就串了
        degraded = bool(getattr(self.llm_client, "last_chat_degraded", False))
        live = bool(getattr(self.llm_client, "is_live", False))
        degrade_reason = getattr(self.llm_client, "last_chat_error", "") or ""

        try:
            out = json.loads(response)
            if not isinstance(out, dict):
                raise ValueError(f"期望 JSON 对象, 实际是 {type(out).__name__}")
        except ValueError as e:
            # 真模型返回了但不是合法 JSON —— 退到规则模板
            fallback = self._fallback_generate(product)
            fallback["source"] = SOURCE_RULE
            if degrade_reason:
                # LLM 调用本身已降级: 真实失败原因在 degrade_reason 里
                fallback["source_error"] = degrade_reason
            else:
                # 模型返回不可解析 JSON: 显式记录解析失败 (截断到 200 字符, 便于审计)
                fallback["source_error"] = f"llm_json_parse_failed: {str(e)[:200]}"
            return fallback

        # 确保话术含法定披露语 —— LLM 不会主动写, 由 generator 兜底补齐.
        # 合规层 (compliance_agent.REQUIRED_DISCLOSURES) 会校验这两条是否在话术里,
        # 缺了就拦; 这里补上后正常推荐不会被空拦.
        _DISCLOSURE_FULL = "理财有风险，投资需谨慎；过往业绩不代表未来表现"
        _rd = str(out.get("risk_disclosure") or "")
        if "理财有风险，投资需谨慎" not in _rd or "过往业绩不代表未来表现" not in _rd:
            out["risk_disclosure"] = (_rd + "；" + _DISCLOSURE_FULL).lstrip("；") if _rd else _DISCLOSURE_FULL

        # 顺序要紧: 先判"压根没接真模型", 再判"接了但这次失败".
        # 反过来的话, 缺 key 场景会被误报成"降级"(实际是全程 mock).
        if not live:
            out["source"] = SOURCE_MOCK
        elif degraded:
            out["source"] = SOURCE_FALLBACK
            out["source_error"] = degrade_reason
        else:
            out["source"] = SOURCE_LIVE
        return out

    def generate_batch(self, products: List[Dict], user_context: Dict,
                       market_context: Dict) -> List[Dict]:
        """批量生成推荐理由 —— **并发**跑.

        为什么并发: 每条话术是一次独立的 chat 调用(实测单条约 3.5s), 串行 5 条就是
        ~17s, 在"用户点一次推荐"的总时长里占了很大一块. 并发后总耗时回落到**最慢
        的那一条**, 而不是各条之和. 这是 2026-09-16 "一直卡在推荐中"的第二处耗时源
        (第一处是精排 prompt 里的无用 reasons, 见 matching_agent._llm_rerank).

        ⚠️ 线程安全前提: 每个线程读完自己那次 chat 的降级标记才算数, 所以
        OpenAIClient 的 last_chat_degraded / last_chat_error 必须是**线程局部**的
        (已改). 若哪天把它改回普通实例属性, 这里并发就会出现"降级了却标成正常"。

        返回顺序与入参 products **严格一一对应** —— 调用方是按
        ``product["recommendation"] = reasons[i]`` 回填的.
        """
        items = list(products)
        if not items:
            return []
        if len(items) == 1:
            return [self._safe_generate(items[0], user_context, market_context)]

        workers = min(MAX_CONCURRENT_REASONS, len(items))
        with ThreadPoolExecutor(max_workers=workers,
                                thread_name_prefix="reason") as pool:
            # executor.map 保序, 不要换成 as_completed (那会打乱与入参的对应关系)
            return list(pool.map(
                lambda p: self._safe_generate(p, user_context, market_context),
                items,
            ))

    def _safe_generate(self, product: Dict, user_context: Dict,
                       market_context: Dict) -> Dict:
        """单条生成的兜底包装.

        并发之后, 一条出问题不再能"把整批带下去"(串行时异常会直接冒到 orchestrator
        变成 500). 这里就地降级成规则话术并标记 source=rule —— 宁可这一条是模板写的
        且明确标出来, 也不要让用户拿不到任何推荐.
        """
        try:
            return self.generate(product, user_context, market_context)
        except Exception as e:
            log.warning("[Generator] 产品 %s 的话术生成失败, 退回规则模板: %s",
                        product.get("product_id"), e)
            out = self._fallback_generate(product)
            out["source"] = SOURCE_RULE
            out["source_error"] = str(e)[:200]
            return out

    def _build_prompt(self, product: Dict, user: Dict, market: Dict) -> str:
        # 收益必须带上展示口径, 且**缺数据时如实说"未提供"** ——
        # 原先写的是 ``product.get('annualized_return_1y') or 0``, 于是
        # "没有这个周期的数据"在提示词里变成了 0.00%, 模型据此写出
        # "收益平稳"之类的话术 (P1-1)。
        ret, period = describe_return(product)
        ret_txt = f"{ret:.2%}" if ret is not None else "未提供"
        dd = product.get("max_drawdown_1y")
        dd_txt = f"{dd:.2%}" if isinstance(dd, (int, float)) else "未提供"
        return f"""产品信息:
- 名称: {product.get('name', '')}
- 分类: {product.get('product_type_label') or product.get('product_type', '')}
- 风险等级: {product.get('risk_level', '')}
- {period or '区间'}收益: {ret_txt}
- 最大回撤: {dd_txt}

用户情况:
- 风险等级: {user.get('risk_level', '')}
- 投资目标: {user.get('investment_goals', [])}

市场环境:
- 趋势: {market.get('trend', 'neutral')}

请生成推荐理由。业绩字段若显示"未提供"，请如实说明该产品暂无此周期数据，不要编造收益。"""

    def _fallback_generate(self, product: Dict) -> Dict:
        """规则模板兜底 —— 不调模型, 只用产品档案里已有的字段拼一段话.

        默认带上 ``source=rule``: 这样即使有人绕过 generate() 直接调它,
        产出的内容也不会"冒充"模型输出.
        """
        ret, period = describe_return(product)
        dd = product.get("max_drawdown_1y")
        detail_bits = []
        if ret is not None:
            # 口径跟着数字走: "近1年"的标签不能贴到"今年以来"的数字上
            detail_bits.append(f"{period or '区间'}年化{ret:.2%}")
        if isinstance(dd, (int, float)):
            detail_bits.append(f"区间最大回撤{dd:.2%}")
        return {
            # 等级缺失时不要假称 PR2 —— 那是把"未知"说成了"稳健型"
            "summary": f"该产品风险等级{product.get('risk_level') or '未提供'}，符合您的风险偏好",
            "detail": "，".join(detail_bits) or "该产品暂未提供区间业绩数据",
            "risk_disclosure": "理财有风险，投资需谨慎。过往业绩不代表未来表现。",
            "data_source": "基于产品公开披露信息",
            "source": SOURCE_RULE,
        }