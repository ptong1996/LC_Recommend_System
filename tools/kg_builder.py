# _*_ coding : utf-8 _*_
"""知识图谱构建器 (v0.6 数据驱动版).

职责: 把**产品库**翻译成"概念 ↔ 产品 ↔ 机构"的图谱, 供 MatchingAgent 做图谱召回.

v0.6 的关键改动 —— **彻底去掉硬编码的产品 ID**:
    旧版把 concept→P001/P002/Z001 这些边写死在代码里, 产品库一换就全断.
    新版改为"概念规则表": 每个概念声明一个 `match(product) -> Optional[confidence]`
    判定函数, 由产品自身的属性 (风险等级 / 产品分类 / 开放方式 / 期限 / 主题标签 /
    收益回撤) 决定它挂到哪些概念上.

概念命名空间必须与 agents/intent_agent.py 的 investment_goal 合法值一致
(education_fund / retirement_fund / emergency_fund / steady_income /
 capital_growth / wealth_preservation) —— 否则图谱召回会静默漏召 (历史 bug).
"""
from __future__ import annotations

from typing import Callable, Dict, List, Optional, Tuple

from models.knowledge_graph import (
    KnowledgeGraph, GraphNode, GraphEdge, NodeType, RelationType,
)
from models.behavior import BehaviorProfile
from models.risk_level import risk_num
from tools.data_source import BaseDataSource

# 概念规则表                                                                    #
#   (概念 key, 中文名, 判定函数)                                                  #
#   判定函数返回 None 表示"不适合", 否则返回置信度 (0~1)                            #

# ---- 与投资目标一一对应的主概念 -------------------------------------------- #
PRIMARY_CONCEPTS = ("education_fund", "retirement_fund", "emergency_fund",
                    "steady_income", "capital_growth", "wealth_preservation",
                    "house_fund", "marriage_fund", "big_purchase")


def _is_cash(p: Dict) -> bool:
    return p.get("product_type") == "cash_management"


def _is_fixed(p: Dict) -> bool:
    return p.get("product_type") == "fixed_income"


def _is_mixed(p: Dict) -> bool:
    return p.get("product_type") == "mixed"


def _is_equity(p: Dict) -> bool:
    return p.get("product_type") == "equity"


def _hold_days(p: Dict) -> int:
    v = p.get("min_hold_days")
    return int(v) if isinstance(v, (int, float)) else 0


def _dd_1y(p: Dict) -> Optional[float]:
    v = (p.get("drawdowns") or {}).get("m12")
    if isinstance(v, (int, float)):
        return float(v)
    v = p.get("max_drawdown_1y")
    return float(v) if isinstance(v, (int, float)) else None


def _ret_1y(p: Dict) -> Optional[float]:
    v = (p.get("returns") or {}).get("m12")
    if isinstance(v, (int, float)):
        return float(v)
    v = p.get("annualized_return_1y")
    return float(v) if isinstance(v, (int, float)) else None


def _texts(p: Dict) -> str:
    parts = [str(p.get("name") or ""), str(p.get("series") or ""),
             *[str(t) for t in (p.get("tags") or [])]]
    return " ".join(parts)


# 概念判定                                                                      #
def _c_emergency(p: Dict) -> Optional[float]:
    """"应急资金" —— 随时能取的钱: 每日开放 或 7~14 天最短持有."""
    if _is_cash(p):
        return 0.98
    d = _hold_days(p)
    if p.get("open_type") == "每日开放":
        return 0.95
    if 0 < d <= 14:
        return 0.90
    if 0 < d <= 30:
        return 0.72
    return None


def _c_wealth_preservation(p: Dict) -> Optional[float]:
    """"本金保护" —— 低风险 + 回撤极小."""
    lvl = risk_num(p.get("risk_level"))
    dd = _dd_1y(p)
    if lvl == 1:
        return 0.95
    if lvl == 2 and (dd is None or dd <= 0.003):
        return 0.88 if _is_cash(p) else 0.80
    if lvl == 2:
        return 0.70
    return None


def _c_steady_income(p: Dict) -> Optional[float]:
    """"稳健收益" —— 固收/现金管理, 有票息现金流."""
    if _is_cash(p):
        return 0.92
    if _is_fixed(p):
        return 0.88 if risk_num(p.get("risk_level")) <= 2 else 0.74
    return None


def _c_capital_growth(p: Dict) -> Optional[float]:
    """"资本增值" —— 含权益敞口, 要弹性."""
    if _is_equity(p):
        return 0.92
    if _is_mixed(p):
        return 0.88
    eq = (p.get("asset_allocation") or {}).get("equity_commodity") or 0
    if eq >= 0.15:
        return 0.78
    return None


def _c_education_fund(p: Dict) -> Optional[float]:
    """"教育储备" —— 2~3 年确定性用钱: 中期限 + 低波动."""
    d = _hold_days(p)
    if not (180 <= d <= 1200):
        return None
    if risk_num(p.get("risk_level")) > 2:
        return 0.60
    if _is_cash(p):
        return 0.65
    return 0.82 if _is_fixed(p) else 0.60


def _c_retirement_fund(p: Dict) -> Optional[float]:
    """"养老规划" —— 长钱: 长期限 or 带有养老主题."""
    txt = _texts(p)
    if any(k in txt for k in ("养老", "添颐", "安享", "心益")):
        return 0.92
    d = _hold_days(p)
    if d >= 730:
        return 0.85
    if d >= 365:
        return 0.72
    return None


def _c_house_fund(p: Dict) -> Optional[float]:
    """购房储备 — 攒首付周期 1~3 年, 低波动 (与教育储备接近但期限更长)."""
    d = _hold_days(p)
    if not (365 <= d <= 1200):
        return None
    if risk_num(p.get("risk_level")) > 2:
        return 0.60
    return 0.84 if _is_fixed(p) else 0.66


def _c_marriage_fund(p: Dict) -> Optional[float]:
    """婚嫁储备 — 近中期(半年~2 年)用钱, 低风险."""
    d = _hold_days(p)
    if not (180 <= d <= 730):
        return None
    if risk_num(p.get("risk_level")) > 2:
        return 0.58
    return 0.82 if _is_fixed(p) else 0.64


def _c_big_purchase(p: Dict) -> Optional[float]:
    """大额消费 — 1 年内要用的钱(车/家电等), 短期低波动."""
    d = _hold_days(p)
    if not (0 < d <= 365):
        return None
    if risk_num(p.get("risk_level")) > 2:
        return 0.55
    if _is_cash(p):
        return 0.80
    return 0.78 if _is_fixed(p) else 0.58


def _c_cash_management(p: Dict) -> Optional[float]:
    return 0.96 if _is_cash(p) else None


def _c_short_term(p: Dict) -> Optional[float]:
    d = _hold_days(p)
    if p.get("open_type") == "每日开放":
        return 0.90
    if 0 < d <= 90:
        return 0.85
    return None


def _c_medium_term(p: Dict) -> Optional[float]:
    d = _hold_days(p)
    if 90 < d <= 400:
        return 0.82
    return None


def _c_long_term(p: Dict) -> Optional[float]:
    d = _hold_days(p)
    if d > 400:
        return 0.85
    return None


def _c_low_volatility(p: Dict) -> Optional[float]:
    dd = _dd_1y(p)
    if dd is None:
        return None
    if dd <= 0.0005:
        return 0.92
    if dd <= 0.002:
        return 0.85
    return None


def _c_equity_enhanced(p: Dict) -> Optional[float]:
    eq = (p.get("asset_allocation") or {}).get("equity_commodity") or 0
    if eq >= 0.30:
        return 0.90
    if eq >= 0.15:
        return 0.80
    return None


def _c_win_rate_top(p: Dict) -> Optional[float]:
    """高胜率 —— 近 12 个月胜率 ≥ 90%."""
    wr = (p.get("win_rates") or {}).get("m12")
    if isinstance(wr, (int, float)) and wr >= 0.90:
        return 0.88
    return None


def _c_regular_open(p: Dict) -> Optional[float]:
    return 0.85 if p.get("open_type") == "定期开放" else None


def _c_daily_open(p: Dict) -> Optional[float]:
    return 0.88 if p.get("open_type") == "每日开放" else None


def _c_indemnity_style(p: Dict) -> Optional[float]:
    """\"安盈/增盈\"风格 —— 名称里带稳收益定位的款别."""
    txt = _texts(p)
    return 0.80 if any(k in txt for k in ("安盈", "增盈")) else None


def _c_institution_only(p: Dict) -> Optional[float]:
    return 0.90 if "机构专属" in _texts(p) else None


def _c_salary_management(p: Dict) -> Optional[float]:
    return 0.88 if "薪享" in _texts(p) else None


def _c_global_diversification(p: Dict) -> Optional[float]:
    txt = _texts(p)
    return 0.88 if any(k in txt for k in ("QDII", "跨境", "全球")) else None


def _c_rural_finance(p: Dict) -> Optional[float]:
    txt = _texts(p)
    return 0.85 if any(k in txt for k in ("惠农", "强县富镇", "县域")) else None


def _c_asset_rotation(p: Dict) -> Optional[float]:
    return 0.82 if "大类资产轮动" in _texts(p) else None


def _c_dividend_tech(p: Dict) -> Optional[float]:
    txt = _texts(p)
    return 0.85 if any(k in txt for k in ("红利", "科技")) else None


def _c_value_style(p: Dict) -> Optional[float]:
    return 0.82 if "价值" in _texts(p) else None


def _c_loan_customer(p: Dict) -> Optional[float]:
    txt = _texts(p)
    return 0.80 if any(k in txt for k in ("房贷", "车贷")) else None


def _c_family(p: Dict) -> Optional[float]:
    return 0.80 if "合家欢" in _texts(p) else None


def _c_bond_series(p: Dict) -> Optional[float]:
    return 0.85 if "债券" in _texts(p) else None


# (概念 key, 中文名, 判定函数)
CONCEPT_RULES: List[Tuple[str, str, Callable[[Dict], Optional[float]]]] = [
    # --- 主概念 (与 investment_goal 对齐) ---
    ("emergency_fund",      "应急资金",   _c_emergency),
    ("wealth_preservation", "本金保护",   _c_wealth_preservation),
    ("steady_income",       "稳健收益",   _c_steady_income),
    ("capital_growth",      "资本增值",   _c_capital_growth),
    ("education_fund",      "教育储备",   _c_education_fund),
    ("retirement_fund",     "养老规划",   _c_retirement_fund),
    ("house_fund",          "购房储备",   _c_house_fund),
    ("marriage_fund",       "婚嫁储备",   _c_marriage_fund),
    ("big_purchase",        "大额消费",   _c_big_purchase),
    # --- 细分概念 (产品经理视角的选品维度) ---
    ("cash_management",        "现金管理",   _c_cash_management),
    ("short_term",             "短期理财",   _c_short_term),
    ("medium_term",            "中期理财",   _c_medium_term),
    ("long_term",              "长期理财",   _c_long_term),
    ("low_volatility",         "低波动",     _c_low_volatility),
    ("equity_enhanced",        "权益增强",   _c_equity_enhanced),
    ("win_rate_top",           "高胜率",     _c_win_rate_top),
    ("regular_open",           "定期开放",   _c_regular_open),
    ("daily_open",             "每日开放",   _c_daily_open),
    ("indemnity_style",        "安盈增盈款", _c_indemnity_style),
    ("institution_only",       "机构专属",   _c_institution_only),
    ("salary_management",      "薪享系列",   _c_salary_management),
    ("global_diversification", "跨境全球",   _c_global_diversification),
    ("rural_finance",          "惠农县域",   _c_rural_finance),
    ("asset_rotation",         "大类资产轮动", _c_asset_rotation),
    ("dividend_tech",          "红利科技",   _c_dividend_tech),
    ("value_style",            "价值风格",   _c_value_style),
    ("loan_customer",          "房贷车贷专属", _c_loan_customer),
    ("family",                 "合家欢",     _c_family),
    ("bond_series",            "债券系列",   _c_bond_series),
]

# 概念因果关系 (LEADS_TO): 稳健收益打底 → 才能做教育/养老规划
CONCEPT_CAUSALITY = [
    ("steady_income", "education_fund",   0.70, 0.75),
    ("steady_income", "retirement_fund",  0.72, 0.78),
    ("capital_growth", "retirement_fund", 0.60, 0.70),
    ("emergency_fund", "steady_income",   0.65, 0.72),
]


def concept_node_id(key: str) -> str:
    """概念 key → 图谱节点 ID (统一带 concept_ 前缀)."""
    return key if key.startswith("concept_") else f"concept_{key}"


# 图谱构建                                                                      #
def build_static_kg(products: List[Dict],
                    institutions: List[Dict]) -> KnowledgeGraph:
    """构建"静态"部分: 概念 + 产品 + 机构 + 关系 —— 不含客户节点.

    Args:
        products:     产品档案列表 (来自 LocalJSONDataSource)
        institutions: [(node_id, label), ...] 发行/管理机构
    """
    kg = KnowledgeGraph()
    edge_idx = 0

    # ---- 1. 概念节点 ---- #
    for key, label, _fn in CONCEPT_RULES:
        kg.add_node(GraphNode(node_id=concept_node_id(key),
                              node_type=NodeType.CONCEPT, label=label))

    # ---- 2. 产品节点 ---- #
    for p in products:
        kg.add_node(GraphNode(
            node_id=p["product_id"],
            node_type=NodeType.PRODUCT,
            label=p.get("name") or p["product_id"],
            properties={
                "product_type":       p.get("product_type"),
                "product_type_label": p.get("product_type_label"),
                "risk_level":         p.get("risk_level"),
                "issuer":             p.get("issuer"),
                "open_type":          p.get("open_type"),
                "min_hold_label":     p.get("min_hold_label"),
                "series":             p.get("series"),
                "nav_date":           p.get("nav_date"),
            },
        ))

    # ---- 3. 机构节点 ---- #
    for entry in institutions:
        nid, label = entry[0], entry[1]
        kg.add_node(GraphNode(node_id=nid, node_type=NodeType.INSTITUTION,
                              label=label))

    # ---- 4. 概念 → 产品 (SUITABLE_FOR) —— 图谱召回的主路径 ---- #
    for p in products:
        pid = p["product_id"]
        for key, _label, fn in CONCEPT_RULES:
            try:
                conf = fn(p)
            except Exception:            # 单条产品字段异常不该拖垮整图
                conf = None
            if conf is None:
                continue
            kg.add_edge(GraphEdge(
                edge_id=f"E{edge_idx:05d}",
                source_id=concept_node_id(key), target_id=pid,
                relation=RelationType.SUITABLE_FOR,
                weight=round(float(conf), 4), confidence=round(float(conf), 4),
                metadata={"derived": "attribute-rule", "concept": key},
            ))
            edge_idx += 1

    # ---- 5. 产品 → 机构 (ISSUED_BY) ---- #
    issuer_map = {ins[0]: ins[1] for ins in institutions}
    for p in products:
        issuer = p.get("issuer")
        matched = next((k for k, v in issuer_map.items() if v == issuer), None)
        if not matched:
            continue
        kg.add_edge(GraphEdge(
            edge_id=f"E{edge_idx:05d}",
            source_id=p["product_id"], target_id=matched,
            relation=RelationType.ISSUED_BY, weight=1.0, confidence=1.0,
        ))
        edge_idx += 1

    # ---- 6. 概念因果 (LEADS_TO) ---- #
    for src, tgt, w, c in CONCEPT_CAUSALITY:
        kg.add_edge(GraphEdge(
            edge_id=f"E{edge_idx:05d}",
            source_id=concept_node_id(src), target_id=concept_node_id(tgt),
            relation=RelationType.LEADS_TO, weight=w, confidence=c,
        ))
        edge_idx += 1

    return kg


def concepts_of(kg: KnowledgeGraph, product_id: str) -> List[Dict]:
    """反查某产品挂在哪些概念上 —— 供产品解释器展示"选品维度".

    Returns: [{"concept", "key", "weight", "confidence"}, ...] 按置信度降序
    """
    out: List[Dict] = []
    for edge in kg.edges:
        if (edge.target_id != product_id
                or edge.relation != RelationType.SUITABLE_FOR):
            continue
        src = kg.nodes.get(edge.source_id)
        if src and src.node_type == NodeType.CONCEPT:
            out.append({
                "concept":    src.label,
                "key":        src.node_id.replace("concept_", ""),
                "weight":     edge.weight,
                "confidence": edge.confidence,
            })
    out.sort(key=lambda x: x["confidence"], reverse=True)
    return out


def attach_user_nodes(kg: KnowledgeGraph,
                      data_source: BaseDataSource) -> KnowledgeGraph:
    """给 KG 加上 USER 节点 + 客户与产品的 HOLDS 关系."""
    # 优先用公开方法获取客户列表; MySQLDataSource 有 get_all_user_ids(),
    # LocalJSONDataSource 只有私有 _users 属性. 两路都兼容.
    if hasattr(data_source, "get_all_user_ids"):
        user_ids = list(data_source.get_all_user_ids())
    elif hasattr(data_source, "_users"):
        user_ids = list(data_source._users.keys())
    else:
        user_ids = []
    for uid in user_ids:
        profile = data_source.get_user_profile(uid) or {}
        kg.add_node(GraphNode(
            node_id=f"USER:{uid}",
            node_type=NodeType.USER,
            label=profile.get("name", uid),
            properties={
                "age":          profile.get("age"),
                "life_stage":   profile.get("life_stage"),
                "risk_level":   profile.get("risk_level"),
                "total_assets": profile.get("total_assets"),
            },
        ))

    e_idx = len(kg.edges)
    for uid in user_ids:
        profile = data_source.get_user_profile(uid) or {}
        for pid in profile.get("holding_products", []):
            if pid not in kg.nodes:
                continue
            kg.add_edge(GraphEdge(
                edge_id=f"E{e_idx:05d}",
                source_id=f"USER:{uid}", target_id=pid,
                relation=RelationType.HOLDS, weight=1.0, confidence=1.0,
            ))
            e_idx += 1
    return kg


def attach_user_behavior(kg: KnowledgeGraph,
                         user_id: str,
                         profile: BehaviorProfile) -> int:
    """把 BehaviorProfile 翻译成图上的 INTERESTED_IN / REJECTS 边."""
    node_id = f"USER:{user_id}"
    if node_id not in kg.nodes:
        return 0
    added = 0
    e_idx = len(kg.edges)
    for pid in profile.interested_product_ids(top_n=8, min_score=1.0):
        if pid not in kg.nodes:
            continue
        sig = profile.product_signals.get(pid)
        kg.add_edge(GraphEdge(
            edge_id=f"E{e_idx:05d}",
            source_id=node_id, target_id=pid,
            relation=RelationType.INTERESTED_IN,
            weight=0.85, confidence=0.85,
            metadata={"behavior_score": sig.score if sig else None},
        ))
        e_idx += 1
        added += 1
    for pid in profile.complaint_products:
        if pid not in kg.nodes:
            continue
        kg.add_edge(GraphEdge(
            edge_id=f"E{e_idx:05d}",
            source_id=node_id, target_id=pid,
            relation=RelationType.REJECTS, weight=1.0, confidence=1.0,
        ))
        e_idx += 1
        added += 1
    return added


def attach_user_similarity(kg: KnowledgeGraph,
                           profiles: Dict[str, BehaviorProfile]) -> int:
    """相似客户: 共热概念 or 共关注产品 → SIMILAR_TO 边."""
    added = 0
    e_idx = len(kg.edges)
    uids = list(profiles.keys())
    for i, u1 in enumerate(uids):
        p1 = profiles[u1]
        for u2 in uids[i + 1:]:
            p2 = profiles[u2]
            overlap = (len(set(p1.hot_concepts) & set(p2.hot_concepts))
                       + len(set(p1.product_signals) & set(p2.product_signals)))
            if overlap < 2:
                continue
            weight = min(1.0, 0.4 + 0.2 * overlap)
            kg.add_edge(GraphEdge(
                edge_id=f"E{e_idx:05d}",
                source_id=f"USER:{u1}", target_id=f"USER:{u2}",
                relation=RelationType.SIMILAR_TO,
                weight=weight, confidence=weight,
                metadata={"overlap": overlap},
            ))
            e_idx += 1
            added += 1
    return added
