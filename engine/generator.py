# -*- coding: utf-8 -*-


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

# 话术并发生成的并发度下限。
#
# 这里曾经写死 4。而推荐条数 top_k 默认就是 5 —— 5 条话术配 4 个 worker,
# ThreadPoolExecutor 会排成两轮, 整段耗时接近翻倍 (实测话术 ~6.5s, 与并发的
# 精排 5~6s 相当, 成了整条链路最大的单点)。
#
# 改成"够用就一轮跑完"之后, 并发度只是**下限**: 实际取 max(下限, 待生成条数)。
# 为什么用 max 而不是固定值:
#   * 固定 4 → top_k=5 就要两轮 (本 bug 的成因)
#   * 固定 8 → top_k 若调大到 10 又要两轮, 同样的坑换个数字再踩一次
#   * 直接取 len(items) → 只剩 1 条时也开 1 个线程, 语义正确, 开销可忽略
# 话术单条成本低 (100 字以内), 不做结果缓存, 并发数随条数走不会撑爆上游
# 限流; 真正需要收敛并发时改这个下限即可。
MAX_CONCURRENT_REASONS = 5


# 推荐理由的**来源标记** —— 挂在每条 recommendation 的 source 字段上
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

        # 确保话术含法定披露语 —— LLM 不会主动写, 由 generator 兜底补齐
        _DISCLOSURE_FULL = "理财有风险，投资需谨慎；过往业绩不代表未来表现"
        _rd = str(out.get("risk_disclosure") or "")
        if "理财有风险，投资需谨慎" not in _rd or "过往业绩不代表未来表现" not in _rd:
            out["risk_disclosure"] = (_rd + "；" + _DISCLOSURE_FULL).lstrip("；") if _rd else _DISCLOSURE_FULL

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
        """批量生成推荐理由 —— **并发**跑
        """
        items = list(products)
        if not items:
            return []
        if len(items) == 1:
            return [self._safe_generate(items[0], user_context, market_context)]

        workers = max(MAX_CONCURRENT_REASONS, len(items))
        with ThreadPoolExecutor(max_workers=workers,
                                thread_name_prefix="reason") as pool:
            # executor.map 保序, 不要换成 as_completed (那会打乱与入参的对应关系)
            return list(pool.map(
                lambda p: self._safe_generate(p, user_context, market_context),
                items,
            ))

    def _safe_generate(self, product: Dict, user_context: Dict,
                       market_context: Dict) -> Dict:
        """单条生成的兜底包装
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
        # 收益必须带上展示口径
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
            "summary": f"该产品风险等级{product.get('risk_level') or '未提供'}，符合您的风险偏好",
            "detail": "，".join(detail_bits) or "该产品暂未提供区间业绩数据",
            "risk_disclosure": "理财有风险，投资需谨慎。过往业绩不代表未来表现。",
            "data_source": "基于产品公开披露信息",
            "source": SOURCE_RULE,
        }