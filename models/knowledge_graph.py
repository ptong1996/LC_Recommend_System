# _*_ coding : utf-8 _*_
# @Time : 2026/7/30 14:49
# @Author : pengtong
# @File : knowledge_graph
# @Project : finance_recommendation


"""
知识图谱数据模型
采用四元组结构: (主体, 关系, 客体, 时间戳) 支持时序推理
"""
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import List, Dict, Optional, Any, Tuple


class NodeType(Enum):
    """图谱节点类型"""
    USER = "user"
    PRODUCT = "product"
    INSTITUTION = "institution"
    MARKET_EVENT = "market_event"
    REGULATION = "regulation"
    CONCEPT = "concept"              # 抽象概念(如"教育储蓄")
    LIFE_STAGE = "life_stage"


class RelationType(Enum):
    """关系类型"""
    HOLDS = "holds"                  # 用户持有产品
    INTERESTED_IN = "interested_in"  # 用户对产品感兴趣 (来自行为信号)
    REJECTS = "rejects"              # 用户明确拒绝/投诉的产品
    SUITABLE_FOR = "suitable_for"    # 产品适合某类用户
    ISSUED_BY = "issued_by"          # 产品由机构发行
    AFFECTED_BY = "affected_by"      # 产品受事件影响
    REGULATED_BY = "regulated_by"    # 产品受法规约束
    BELONGS_TO = "belongs_to"        # 概念归属
    LEADS_TO = "leads_to"            # 因果关系
    SIMILAR_TO = "similar_to"        # 相似关系 (用户 ↔ 用户)
    REQUIRES = "requires"            # 前置条件


@dataclass
class GraphNode:
    """图谱节点"""
    node_id: str
    node_type: NodeType
    label: str
    properties: Dict[str, Any] = field(default_factory=dict)
    embedding: Optional[List[float]] = None  # 向量表示
    created_at: datetime = field(default_factory=datetime.now)
    updated_at: datetime = field(default_factory=datetime.now)


@dataclass
class GraphEdge:
    """图谱边 - 四元组结构"""
    edge_id: str
    source_id: str
    target_id: str
    relation: RelationType
    weight: float = 1.0              # 关系强度
    confidence: float = 1.0          # 置信度
    valid_from: datetime = field(default_factory=datetime.now)
    valid_until: Optional[datetime] = None  # None表示永久有效
    metadata: Dict[str, Any] = field(default_factory=dict)

    def is_active(self) -> bool:
        """边是否当前有效"""
        now = datetime.now()
        if self.valid_until and now > self.valid_until:
            return False
        return now >= self.valid_from


@dataclass
class KnowledgeGraph:
    """知识图谱容器"""
    nodes: Dict[str, GraphNode] = field(default_factory=dict)
    edges: List[GraphEdge] = field(default_factory=list)
    _adjacency: Dict[str, List[GraphEdge]] = field(default_factory=dict)

    def add_node(self, node: GraphNode):
        """添加节点"""
        self.nodes[node.node_id] = node
        if node.node_id not in self._adjacency:
            self._adjacency[node.node_id] = []

    def add_edge(self, edge: GraphEdge):
        """添加边"""
        self.edges.append(edge)
        if edge.source_id not in self._adjacency:
            self._adjacency[edge.source_id] = []
        self._adjacency[edge.source_id].append(edge)

    def get_neighbors(self, node_id: str,
                      relation: Optional[RelationType] = None,
                      active_only: bool = True) -> List[Tuple[GraphEdge, GraphNode]]:
        """获取邻居节点"""
        results = []
        for edge in self._adjacency.get(node_id, []):
            if active_only and not edge.is_active():
                continue
            if relation and edge.relation != relation:
                continue
            target = self.nodes.get(edge.target_id)
            if target:
                results.append((edge, target))
        return results

    def multi_hop_query(self, start_id: str,
                        relations: List[RelationType],
                        max_hops: int = 3) -> List[GraphNode]:
        """多跳查询 - 支持路径推理"""
        visited = {start_id}
        current_level = [start_id]
        results = []

        for hop in range(min(max_hops, len(relations))):
            next_level = []
            target_relation = relations[hop] if hop < len(relations) else None
            for node_id in current_level:
                for edge, neighbor in self.get_neighbors(node_id, target_relation):
                    if neighbor.node_id not in visited:
                        visited.add(neighbor.node_id)
                        next_level.append(neighbor.node_id)
                        results.append(neighbor)
            current_level = next_level

        return results

    def invalidate_edges(self, source_id: str, relation: RelationType):
        """使指定边失效 - 用于增量更新"""
        now = datetime.now()
        for edge in self._adjacency.get(source_id, []):
            if edge.relation == relation and edge.is_active():
                edge.valid_until = now

    def shallow_view(self) -> "KnowledgeGraph":
        """返回一个**不深拷贝**的视图 KG: 共享基础节点/边对象, 但容器独立.

        用于 orchestrator._attach_kg_user —— 每次推荐都要给某个客户挂 USER 节点,
        原先用 ``deepcopy(self.knowledge_graph)`` 会把 174 节点 / 1004 边整体
        复制一遍, 是 recommend 主路径上明显的 CPU 浪费 (CODE_REVIEW P2-9).

        安全前提: add_node / add_edge 只往**新容器**里加键 / 追加元素, 不会修改
        已存在的 GraphNode / GraphEdge 对象 (它们在召回路径上只被读取). 所以
        共享对象引用不会污染基础图. 若日后有人改 add_node 让它就地修改已存在
        节点属性, 这条优化就不再安全 —— 届时要么改回 deepcopy, 要么让 add_node
        显式 copy 再写.
        """
        view = KnowledgeGraph()
        view.nodes = dict(self.nodes)                       # 新 dict, 同一批 node 对象
        view.edges = list(self.edges)                       # 新 list, 同一批 edge 对象
        view._adjacency = {
            nid: list(adj) for nid, adj in self._adjacency.items()
        }
        return view

    # 序列化 / 可视化辅助                                                  #
    def to_dict(self) -> Dict[str, Any]:
        """导出为 dict — 供前端可视化使用.

        结构:
            {
              "nodes": [{"id", "label", "type", "properties"}, ...],
              "edges": [{"id", "source", "target", "relation", "weight", "confidence"}, ...],
              "stats": {"node_count", "edge_count", "node_types", "relation_types"}
            }
        """
        from collections import Counter
        nodes: List[Dict[str, Any]] = []
        for nid, node in self.nodes.items():
            nodes.append({
                "id":     nid,
                "label":  node.label,
                "type":   node.node_type.value,
                "properties": {
                    k: (v.isoformat() if isinstance(v, datetime) else v)
                    for k, v in (node.properties or {}).items()
                },
            })

        edges: List[Dict[str, Any]] = []
        for edge in self.edges:
            edges.append({
                "id":         edge.edge_id,
                "source":     edge.source_id,
                "target":     edge.target_id,
                "relation":   edge.relation.value,
                "weight":     edge.weight,
                "confidence": edge.confidence,
                "active":     edge.is_active(),
            })

        return {
            "nodes": nodes,
            "edges": edges,
            "stats": {
                "node_count":     len(nodes),
                "edge_count":     len(edges),
                "node_types":     dict(Counter(n["type"] for n in nodes)),
                "relation_types": dict(Counter(e["relation"] for e in edges)),
            },
        }