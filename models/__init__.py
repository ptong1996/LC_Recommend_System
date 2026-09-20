"""数据模型层 - Data Models Layer.

当前架构下**实际在用**的模型:

- ``behavior``        客户行为事件 / 信号 / 画像 (行为召回 + 风险投票)
- ``knowledge_graph`` 知识图谱节点 / 边 / 图结构
- ``risk_level``      风险等级换算与合法性校验
- ``taxonomy``        业务词表 (英文枚举 ↔ 中文标签, 与前端 ``*_LABEL`` 对齐)

> 2026-09 清理: v1 mock 时代的 ``user.py`` / ``products.py`` / ``market.py``
> (``UserProfile`` / ``Product`` / ``MarketContext``) 全库已无引用 ——
> 产品档案现由 ``tools/product_schema.py`` 统一约束, 客户与市场数据由
> ``tools/data_source.py`` 直接返回 dict, 不再走这一层模型.
"""

from .behavior import (
    BehaviorEventType,
    BehaviorEvent,
    BehaviorSignal,
    BehaviorProfile,
    BehaviorTracker,
)
from .knowledge_graph import (
    KnowledgeGraph,
    GraphNode,
    GraphEdge,
    NodeType,
    RelationType,
)
from .risk_level import (
    RISK_LEVEL_NUM,
    NUM_LEVEL,
    DEFAULT_LEVEL,
    LEVEL_LABEL,
    risk_num,
    canon,
    level_label,
    allowed_levels,
    is_within,
)
from . import taxonomy

__all__ = [
    # behavior
    "BehaviorEventType", "BehaviorEvent", "BehaviorSignal",
    "BehaviorProfile", "BehaviorTracker",
    # knowledge_graph
    "KnowledgeGraph", "GraphNode", "GraphEdge", "NodeType", "RelationType",
    # risk_level
    "RISK_LEVEL_NUM", "NUM_LEVEL", "DEFAULT_LEVEL", "LEVEL_LABEL",
    "risk_num", "canon", "level_label", "allowed_levels", "is_within",
    # taxonomy
    "taxonomy",
]
