"""推荐引擎层 - Recommendation Engine.

当前只保留**推荐理由生成** (``generator``) —— 把融合召回的候选集渲染成
面向理财经理的推荐卡片 (理由 / 匹配点 / 风险提示)
"""

from .generator import RecommendationGenerator

__all__ = ["RecommendationGenerator"]
