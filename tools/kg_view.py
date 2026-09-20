# _*_ coding : utf-8 _*_
"""知识图谱的**展示层**分层投影: 产品线 → 系列 → 产品.

为什么需要这一层
----------------
原始 KG 是"概念 ↔ 产品 ↔ 机构"的二部图: 147 支产品 + 26 个概念 + 1 个机构, 直接
铺开是 174 节点 / 1000+ 条边的一团毛线. 根因**不是"产品太多"**, 而是有几个超级
枢纽把结构压平了:

    中邮理财    147 条边 (每支产品都 ISSUED_BY 它)  —— 一颗纯噪声的星
    稳健收益    135 条边 (覆盖 91.8% 的产品)        —— 一条几乎连满的边
    本金保护    107 条边 (覆盖 72.8% 的产品)

所以这里做三件事:

1. **机构节点移出展示** —— 全库只有一个发行人, 零区分度, 画出来只是把所有产品
   连到同一个点上;
2. **概念按区分度筛** —— 在**当前视图范围内**覆盖率 ≥ ``max_coverage`` 的概念默认
   不画 (前端可勾选"显示高频概念"放回来). 一个"几乎所有产品都满足"的概念, 在图上
   只剩噪声, 它的信息量用一句话说比用 100 条边说更清楚;
3. **三级聚合** —— SUITABLE_FOR 由 concept→product 上卷成 concept→产品线 /
   concept→系列, 前端默认只渲染当前这一级 (≈40 节点), 点节点才下钻.

刻意不做的事
------------
本模块**只读不写**: 不往 ``KnowledgeGraph`` 里加任何节点/边. ``state.kg`` 仍然是
agent 召回用的那张全图 (MatchingAgent 的 ``concepts_of`` / ``get_neighbors`` /
``multi_hop_query`` 都依赖它), 这里的投影结果只服务前端可视化. 展示改造与召回
行为因此完全解耦 —— 改图长什么样, 不会动到推荐结果.
"""
from __future__ import annotations

import math
from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple

from models.knowledge_graph import KnowledgeGraph, NodeType, RelationType
from tools.kg_builder import PRIMARY_CONCEPTS

# 层级                                                                          #
LEVEL_LINE = "line"
LEVEL_SERIES = "series"
LEVEL_PRODUCT = "product"

LEVEL_LABELS = {
    LEVEL_LINE:    "产品线",
    LEVEL_SERIES:  "系列",
    LEVEL_PRODUCT: "产品",
}

# 展示层节点类型 (只存在于投影结果里, 不进 NodeType 枚举)
NODE_LINE = "product_line"
NODE_SERIES = "series"
NODE_CONCEPT = "concept"
NODE_PRODUCT = "product"

# 投影参数                                                                      #
DEFAULT_LINE = "邮银财富"      # 产品库的母品牌 —— series 没写前缀的都归到这里
SERIES_SEP = "·"

MAX_CONCEPT_COVERAGE = 0.70    # 覆盖超过此比例 = 无区分度, 默认不画
MIN_CONCEPT_SUPPORT = 2        # concept→聚合节点 至少命中 N 支产品才画这条边
MIN_SCOPE_FOR_FILTER = 15      # 视图内产品少于这个数就别筛了, 一筛就什么都不剩
MIN_VISIBLE_CONCEPTS = 3       # 同质范围兜底: 至少留几个概念, 否则图上只剩孤点

# 「主概念」排前面 —— 与 intent_agent 的 investment_goal 一一对应, 业务含义最重
_PRIMARY_RANK = {key: i for i, key in enumerate(PRIMARY_CONCEPTS)}

# 名称归一                                                                      #
# 产品线: 同一品牌的不同写法
LINE_ALIASES = {
    "邮银财富添颐": "邮银财富",
}

# 系列: 名字里挂了"款别标签"的, 剥掉标签回归主系列 —— 合家欢/心益 本身就是图谱里
# 的独立概念, 留在系列名里只会把同一个系列拆成三份
SERIES_ALIASES = {
    "鸿元合家欢": "鸿元",
    "鸿锦合家欢": "鸿锦",
}

# series 字段既没有分隔符、前缀也不是产品线的特例: 原值 → (产品线, 系列)
BARE_SERIES = {
    "财富日日升":   ("财富", "日日升"),
    "财富鑫鑫向荣": ("财富", "鑫鑫向荣"),
}


def split_series(series: Optional[str]) -> Tuple[str, str]:
    """把原始 ``series`` 字段拆成 (产品线, 系列).

    字段命名不规整, 所以按优先级走三步:

    1. 命中 ``BARE_SERIES`` 白名单 → 直接查表;
    2. 含 ``·`` → 前半 = 产品线, 后半 = 系列;
    3. 其余 (如裸的"鸿锦") → 系列 = 原值, 产品线 = 母品牌 ``邮银财富``.

    最后再各自过一遍别名表。
    """
    raw = (series or "").strip()
    if raw in BARE_SERIES:
        return BARE_SERIES[raw]
    if SERIES_SEP in raw:
        line, name = (part.strip() for part in raw.split(SERIES_SEP, 1))
    else:
        line, name = DEFAULT_LINE, raw
    line = LINE_ALIASES.get(line, line) or DEFAULT_LINE
    name = SERIES_ALIASES.get(name, name) or "未分类"
    return line, name


def build_index(products) -> Dict[str, Dict[str, Any]]:
    """``product_id`` → 展示索引 ``{line, series, name, risk_level, ...}``."""
    if isinstance(products, dict):
        products = list(products.values())
    index: Dict[str, Dict[str, Any]] = {}
    for p in products or []:
        pid = p.get("product_id")
        if not pid:
            continue
        line, name = split_series(p.get("series"))
        index[pid] = {
            "line":       line,
            "series":     name,
            "name":       p.get("name") or pid,
            "series_raw": p.get("series"),
            "risk_level": p.get("risk_level"),
            "product_type_label": p.get("product_type_label"),
            "min_hold_label":     p.get("min_hold_label"),
            "open_type":          p.get("open_type"),
        }
    return index


def hierarchy_summary(products) -> Dict[str, Any]:
    """产品库的层级概览 —— 给前端面包屑/筛选器用.

    Returns: ``{"lines": [{"name", "count", "series": [{"name", "count"}]}], "total"}``
    """
    index = build_index(products)
    lines: Dict[str, Dict[str, Dict]] = defaultdict(lambda: defaultdict(int))
    for meta in index.values():
        lines[meta["line"]][meta["series"]] += 1
    out = []
    for line, series in sorted(lines.items(), key=lambda kv: -sum(kv[1].values())):
        out.append({
            "name":  line,
            "count": sum(series.values()),
            "series": [
                {"name": name, "count": cnt}
                for name, cnt in sorted(series.items(), key=lambda kv: -kv[1])
            ],
        })
    return {"lines": out, "total": len(index)}


def _concept_map(kg: KnowledgeGraph) -> Dict[str, Dict[str, Any]]:
    """``product_id`` → ``[{key, label, weight, confidence}]`` (来自 SUITABLE_FOR)."""
    out: Dict[str, Dict[str, Any]] = defaultdict(dict)
    for edge in kg.edges:
        if edge.relation != RelationType.SUITABLE_FOR:
            continue
        node = kg.nodes.get(edge.source_id)
        if node is None or node.node_type != NodeType.CONCEPT:
            continue
        out[edge.target_id][node.node_id] = {
            "key":        node.node_id.replace("concept_", ""),
            "label":      node.label,
            "weight":     float(edge.weight),
            "confidence": float(edge.confidence),
        }
    return out


def _node_size(count: int) -> int:
    """节点半径 —— 由产品数对数映射, 避免大户产品线把画布撑爆."""
    return int(min(40, 13 + 4.2 * math.log2(max(count, 1) + 1)))


def _agg_key(level: str, pid: str, meta: Dict[str, Any]) -> str:
    """当前层级下, 这支产品该归到哪个聚合节点 (产品层就是它自己)."""
    if level == LEVEL_PRODUCT:
        return pid
    if level == LEVEL_SERIES:
        return f"SERIES:{meta['line']}/{meta['series']}"
    return f"LINE:{meta['line']}"


def project(kg: KnowledgeGraph,
            products,
            level: str = LEVEL_LINE,
            line: Optional[str] = None,
            series: Optional[str] = None,
            include_common: bool = False,
            max_coverage: float = MAX_CONCEPT_COVERAGE,
            min_support: int = MIN_CONCEPT_SUPPORT) -> Dict[str, Any]:
    """把全量 KG 投影成"当前层级"的子图.

    Args:
        level:          ``line`` / ``series`` / ``product``
        line, series:   下钻路径. ``level=series`` 需要 ``line``;
                        ``level=product`` 需要 ``line`` + ``series``
        include_common: 是否把"高频概念"(覆盖率 ≥ ``max_coverage``) 也画出来
        max_coverage:   高频概念阈值, 按**当前视图范围内**的覆盖率算
        min_support:    concept→聚合节点 的最小产品命中数

    Returns:
        ``{"level", "focus", "breadcrumb", "nodes", "edges", "stats"}``

    Raises:
        ValueError: 层级未知 / 下钻路径不完整
        LookupError: 路径指向的产品线·系列下没有任何产品

    Note:
        中间层退化时**不会**返回只有一个节点的空屏: ``level=series`` 且该产品线
        只有一个系列的话, 会直接展开到 ``level=product``, 响应里的 ``level`` 与
        请求不一致 —— 调用方请以响应为准.
    """
    if level not in LEVEL_LABELS:
        raise ValueError(f"未知层级: {level!r}")

    index = build_index(products)
    c_map = _concept_map(kg)

    # ---- 1. 当前视图覆盖哪些产品 ---- #
    if level == LEVEL_LINE:
        scope = dict(index)
    elif level == LEVEL_SERIES:
        if not line:
            raise ValueError("level=series 需要 line")
        scope = {pid: m for pid, m in index.items() if m["line"] == line}
    else:
        if not (line and series):
            raise ValueError("level=product 需要 line + series")
        scope = {pid: m for pid, m in index.items()
                 if m["line"] == line and m["series"] == series}

    if not scope:
        raise LookupError(f"没有匹配的产品: line={line!r} series={series!r}")

    # 中间层退化就不给用户看空屏: 产品线底下只有一个系列时 (灵活 20 支全是鸿运),
    # 直接展开到产品层并如实返回 level=product —— 前端按响应里的 level 渲染即可.
    if level == LEVEL_SERIES:
        kids = {m["series"] for m in scope.values()}
        if len(kids) == 1:
            return project(kg, products, level=LEVEL_PRODUCT, line=line,
                           series=next(iter(kids)), include_common=include_common,
                           max_coverage=max_coverage, min_support=min_support)

    scope_size = len(scope)

    # ---- 2. 聚合桶 (产品线 or 系列) ---- #
    agg_buckets: Dict[str, List[str]] = defaultdict(list)
    for pid, meta in scope.items():
        agg_buckets[_agg_key(level, pid, meta)].append(pid)

    # ---- 3. 概念区分度筛选 (按当前视图范围算覆盖率) ---- #
    # 只在"视图里确实有多个桶可比、且样本够大"时才筛. 整屏只有一个桶的话, 每个概念
    # 都是 100% 覆盖, 一刀切下去会把概念全砍光 —— 那不是筛选, 那是清空; 产品只剩
    # 三四支时也一样, 任何概念都能覆盖到全部, 筛掉就什么也不剩了.
    filter_active = len(agg_buckets) >= 2 and scope_size >= MIN_SCOPE_FOR_FILTER

    support: Dict[str, int] = defaultdict(int)
    conf_sum: Dict[str, float] = defaultdict(float)
    concept_label: Dict[str, str] = {}
    concept_key: Dict[str, str] = {}
    for pid in scope:
        for cid, c in c_map.get(pid, {}).items():
            support[cid] += 1
            conf_sum[cid] += c["confidence"]
            concept_label[cid] = c["label"]
            concept_key[cid] = c["key"]

    common_ids: List[Dict[str, Any]] = []
    visible_concepts: set = set()
    for cid, n in support.items():
        coverage = n / scope_size
        if filter_active and coverage >= max_coverage:
            # 无论最终画不画都记下来 —— 前端要拿这个列表告诉用户"隐去了什么"
            common_ids.append({"id": cid, "key": concept_key[cid],
                               "label": concept_label[cid],
                               "count": n, "coverage": round(coverage, 4)})
            if not include_common:
                continue
        visible_concepts.add(cid)
    common_ids.sort(key=lambda x: -x["coverage"])

    # 同质兜底: 整个视图的选品维度完全一致时 (灵活·鸿运 20 支全是 PR2 + 7/14 天持有,
    # 6 个概念覆盖率都是 100%), 全藏掉只会剩一堆没有边的孤点 —— 挑区分度最高的几个
    # 留作"共同特征", 并在 stats 里如实标出这是"维度一致"而不是"筛选结果"。
    uniform = False
    if filter_active and not include_common and not visible_concepts and common_ids:
        uniform = True
        picked = sorted(common_ids,
                        key=lambda c: (c["coverage"], _PRIMARY_RANK.get(c["key"], 99)))
        for item in picked[:MIN_VISIBLE_CONCEPTS]:
            visible_concepts.add(item["id"])

    # ---- 4. 节点 ---- #
    nodes: List[Dict[str, Any]] = []

    def _concept_node(cid: str, count: int) -> Dict[str, Any]:
        return {
            "id":    cid,
            "label": f"{concept_label[cid]} ({count})" if count else concept_label[cid],
            "type":  NODE_CONCEPT,
            "size":  16,
            "count": count,
            "properties": {"concept_key": concept_key[cid],
                           "coverage": round(count / scope_size, 4)},
            "drill": None,
        }

    if level == LEVEL_PRODUCT:
        for pid, meta in sorted(scope.items(),
                                key=lambda kv: (str(kv[1]["risk_level"]), kv[0])):
            nodes.append({
                "id":   pid,
                "label": meta["name"],
                "type": NODE_PRODUCT,
                "size": 20,
                "count": 1,
                "properties": {
                    "product_id":         pid,
                    "line":               meta["line"],
                    "series":             meta["series"],
                    "risk_level":         meta["risk_level"],
                    "product_type_label": meta["product_type_label"],
                    "min_hold_label":     meta["min_hold_label"],
                    "open_type":          meta["open_type"],
                },
                "drill": None,
            })
    else:
        # 产品线 → 系列 的层级在产品库里大多是"一对多退化成一对一" (灵活 20 支全是
        # 鸿运), 中间层只剩一个节点的话下钻毫无意义. 所以这里直接把 drill 指到产品层,
        # 让前端一次点到底 —— 面包屑仍会把跳过的系列名带上.
        series_per_line: Dict[str, set] = defaultdict(set)
        for meta in index.values():
            series_per_line[meta["line"]].add(meta["series"])

        for key, pids in agg_buckets.items():
            count = len(pids)
            meta0 = scope[pids[0]]
            if level == LEVEL_LINE:
                kids = series_per_line.get(meta0["line"], set())
                if len(kids) == 1:
                    drill = {"level": LEVEL_PRODUCT, "line": meta0["line"],
                             "series": next(iter(kids))}
                else:
                    drill = {"level": LEVEL_SERIES, "line": meta0["line"],
                             "series": None}
                label = meta0["line"]
                props = {"line": meta0["line"], "series_count": len(kids)}
            else:
                drill = {"level": LEVEL_PRODUCT, "line": meta0["line"],
                         "series": meta0["series"]}
                label = meta0["series"]
                props = {"line": meta0["line"], "series": meta0["series"]}
            nodes.append({
                "id":    key,
                "label": f"{label} ({count})",
                "type":  NODE_LINE if level == LEVEL_LINE else NODE_SERIES,
                "size":  _node_size(count),
                "count": count,
                "properties": props,
                "drill": drill,
            })

    for cid in sorted(visible_concepts):
        nodes.append(_concept_node(cid, support[cid]))

    # ---- 5. 边 ---- #
    edges: List[Dict[str, Any]] = []
    e_idx = 0
    if level == LEVEL_PRODUCT:
        for pid in scope:
            for cid, c in c_map.get(pid, {}).items():
                if cid not in visible_concepts:
                    continue
                edges.append({
                    "id": f"PE{e_idx:05d}", "source": cid, "target": pid,
                    "relation": RelationType.SUITABLE_FOR.value,
                    "weight": round(c["weight"], 4),
                    "confidence": round(c["confidence"], 4),
                    "support": 1, "label": "",
                })
                e_idx += 1
    else:
        # concept → 聚合节点: 命中的产品数当权重, 平均置信度当置信度
        agg_support: Dict[Tuple[str, str], int] = defaultdict(int)
        agg_conf: Dict[Tuple[str, str], float] = defaultdict(float)
        for pid, meta in scope.items():
            key = _agg_key(level, pid, meta)
            for cid, c in c_map.get(pid, {}).items():
                if cid not in visible_concepts:
                    continue
                agg_support[(cid, key)] += 1
                agg_conf[(cid, key)] += c["confidence"]
        for (cid, key), n in sorted(agg_support.items()):
            if n < min_support:
                continue
            edges.append({
                "id": f"AE{e_idx:05d}", "source": cid, "target": key,
                "relation": RelationType.SUITABLE_FOR.value,
                "weight": n,
                "confidence": round(agg_conf[(cid, key)] / n, 4),
                "support": n, "label": "",
            })
            e_idx += 1

    # concept → concept 因果, 只在两端都可见时保留
    visible_ids = {n["id"] for n in nodes}
    for edge in kg.edges:
        if edge.relation != RelationType.LEADS_TO:
            continue
        if edge.source_id not in visible_ids or edge.target_id not in visible_ids:
            continue
        edges.append({
            "id": f"CE{e_idx:05d}", "source": edge.source_id,
            "target": edge.target_id,
            "relation": RelationType.LEADS_TO.value,
            "weight": round(float(edge.weight), 4),
            "confidence": round(float(edge.confidence), 4),
            "support": 0, "label": "",
        })
        e_idx += 1

    # ---- 6. 面包屑 ---- #
    crumbs: List[Dict[str, Any]] = [
        {"level": LEVEL_LINE, "label": "全部产品线", "line": None, "series": None}
    ]
    if level in (LEVEL_SERIES, LEVEL_PRODUCT):
        crumbs.append({"level": LEVEL_SERIES, "label": line,
                       "line": line, "series": None})
    if level == LEVEL_PRODUCT:
        crumbs.append({"level": LEVEL_PRODUCT, "label": series,
                       "line": line, "series": series})

    node_types: Dict[str, int] = defaultdict(int)
    for n in nodes:
        node_types[n["type"]] += 1
    relation_types: Dict[str, int] = defaultdict(int)
    for e in edges:
        relation_types[e["relation"]] += 1

    return {
        "level":      level,
        "level_label": LEVEL_LABELS[level],
        "focus":      {"line": line, "series": series},
        "breadcrumb": crumbs,
        "nodes":      nodes,
        "edges":      edges,
        "stats": {
            "node_count":         len(nodes),
            "edge_count":         len(edges),
            "node_types":         dict(node_types),
            "relation_types":     dict(relation_types),
            "scope_products":     scope_size,
            "total_products":     len(index),
            "common_concepts":    common_ids,
            "scope_uniform":      uniform,
            "include_common":     include_common,
            "max_concept_coverage": max_coverage,
        },
    }
