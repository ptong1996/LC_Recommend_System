"""推荐引擎层 - Recommendation Engine.

当前只保留**推荐理由生成** (``generator``) —— 把融合召回的候选集渲染成
面向理财经理的推荐卡片 (理由 / 匹配点 / 风险提示).

> 2026-09 清理: v1 的 ``recall.py`` (``MultiChannelRecall``) 与
> ``rank.py`` (``MultiFactorRanker``) 已被 ``agents/matching_agent.py`` 的
> 多路融合召回 + 精排完全取代, 全库无引用, 故移除.
"""

from .generator import RecommendationGenerator

__all__ = ["RecommendationGenerator"]
