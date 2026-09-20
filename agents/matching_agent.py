# _*_ coding : utf-8 _*_
"""
产品匹配Agent - 基于知识图谱 + 向量检索 + 规则召回的多路召回与精排
核心能力: 多路召回 + 图谱推理 + LLM 精排 + 多因子加权

State Contract:
    READS :   state["intent"], state["risk_assessment"]
              state["behavior_profile"] (可选, 触发个性化召回)
    WRITES:   state["matched_products"], state["behavior_boosted"]
    Schema:   agents/contracts.py::MatchingOutput
"""
import json
import logging
from typing import Dict, List, Optional

from .base_agent import BaseAgent, AgentContext, AgentOutput, AgentStatus
from tools.vector_store import BaseVectorStore, SearchResult
from tools.llm_client import BaseLLMClient, LLMMessage
from models.knowledge_graph import KnowledgeGraph, RelationType
from models.risk_level import risk_num, allowed_levels, is_within
from models.taxonomy import (
    GOAL_CN, RISK_PREF_CN, HORIZON_CN, LIQUIDITY_CN,
)
from tools.data_source import BaseDataSource

log = logging.getLogger("lc_recommend_system.matching_agent")


# 风险等级数值映射统一走 models.risk_level (兼容 PR1~PR5 / R1~R5)


class MatchingAgent(BaseAgent):
    """产品匹配智能体 — 多路召回 + 图谱推理 + 多因子排序 + LLM 精排.

    4 通道:
        - semantic  (向量相似度)
        - graph     (知识图谱 concept → product)
        - rule      (风险等级过滤兜底)
        - personalized (用户行为信号: 兴趣 / 相似用户)

    state["behavior_profile"] 存在时, personalized 通道会启动并提升权重.
    """

    READS  = ["intent", "risk_assessment", "behavior_profile"]
    WRITES = ["matched_products", "behavior_boosted"]

    def __init__(self,
                 llm_client: BaseLLMClient,
                 vector_store: BaseVectorStore,
                 knowledge_graph: KnowledgeGraph,
                 data_source: BaseDataSource,
                 config: Optional[Dict] = None):
        super().__init__(name="MatchingAgent", config=config)
        self.llm_client = llm_client
        self.vector_store = vector_store
        self.kg = knowledge_graph
        self.data_source = data_source
        self.top_k = (config or {}).get("top_k", 5)
        self.recall_k = (config or {}).get("recall_k", 20)

        # 默认通道权重 (有 behavior 时 personalized 自动调到 0.30)
        weights = (config or {}).get("channel_weights", {})
        self.w_semantic     = weights.get("semantic",     0.40)
        self.w_graph        = weights.get("graph",        0.25)
        self.w_rule         = weights.get("rule",         0.15)
        self.w_personalized = weights.get("personalized", 0.20)

    # 主流程                                                              #
    def execute(self, context: AgentContext) -> AgentOutput:
        intent = context.shared_state.get("intent", {})
        risk_assessment = context.shared_state.get("risk_assessment", {})
        user_profile = context.input_data.get("user_profile", {})
        behavior = context.shared_state.get("behavior_profile")  # may be None

        # === 1. 多路召回 ===
        semantic_results = self._semantic_recall(intent, risk_assessment)
        # 语义召回是否降级 —— **紧接着**读, 因为后面精排还会调 chat (那是另一套
        # 标记), 而任何一次新的 embed 都会复位这个标记。线程局部存储保证并发下
        # 不会读到别人的结果 (与 last_chat_degraded 同款)。
        semantic_degraded = bool(getattr(self.llm_client, "last_embed_degraded", False))
        semantic_error = str(getattr(self.llm_client, "last_embed_error", "") or "")
        kg_results      = self._graph_recall(intent, risk_assessment)
        rule_results    = self._rule_recall(risk_assessment)
        # 个性化通道 (仅在 behavior_profile 存在时启动)
        personalized_results, behavior_boosted = self._behavior_recall(
            behavior, risk_assessment, user_profile
        )

        # 加权融合
        merged = self._weighted_merge(
            semantic_results, kg_results, rule_results, personalized_results,
            w_semantic=self.w_semantic, w_graph=self.w_graph,
            w_rule=self.w_rule, w_personalized=self.w_personalized,
        )

        log.debug(
            "召回: 语义=%d 图谱=%d 规则=%d 个性化=%d -> 融合=%d",
            len(semantic_results), len(kg_results),
            len(rule_results), len(personalized_results), len(merged),
        )

        # === 2. LLM 精排 (语义感知) ===
        ranked_ids = self._llm_rerank(merged, intent, risk_assessment, user_profile)

        # === 3. 用产品全量数据补全卡片信息 ===
        enriched = self._enrich(ranked_ids, merged)

        # === 4. 截断到 top_k ===
        final = enriched[: self.top_k]

        result = {
            "candidates_count": len(merged),
            "ranked_products": final,
            "recall_sources": {
                "semantic":     len(semantic_results),
                "knowledge_graph": len(kg_results),
                "rule_based":   len(rule_results),
                "personalized": len(personalized_results),
            },
            "channel_weights": {
                "semantic":     self.w_semantic,
                "graph":        self.w_graph,
                "rule":         self.w_rule,
                "personalized": self.w_personalized,
            },
            "behavior_boosted": behavior_boosted,
            # 语义通道降级标记 — 见 execute() 里的说明 (P1-1)
            "semantic_degraded": semantic_degraded,
            "semantic_error":    semantic_error or None,
        }

        # contract-aware: 双写
        self.record_write(context.shared_state, "matched_products", result)
        self.record_write(context.shared_state, "behavior_boosted", behavior_boosted)

        has_behavior = bool(behavior)
        return AgentOutput(
            agent_name=self.name,
            status=AgentStatus.COMPLETED,
            result=result,
            confidence=0.80 if final else 0.30,
            reasoning=(
                f"多路召回 {len(merged)} 个候选 (含 {'个性化' if has_behavior else '默认'} 通道), "
                f"LLM 精排后推荐 {len(final)} 个"
            ),
        )

    # 召回通道                                                            #
    def _semantic_recall(self, intent: Dict, risk: Dict) -> List[SearchResult]:
        """语义向量召回 — 约束到用户风险等级以内."""
        query_text = self._intent_to_text(intent)
        query_emb = self.llm_client.embed([query_text])[0]

        # 加上风险等级过滤: 用户等级以内的产品才能进
        allowed = allowed_levels(risk.get("final_risk_level"))

        return self.vector_store.search(
            query_embedding=query_emb,
            top_k=self.recall_k,
            filter_expr={"risk_level_num": allowed},
        )

    def _graph_recall(self, intent: Dict, risk: Dict) -> List[SearchResult]:
        """知识图谱推理召回 — concept → SUITABLE_FOR → product.

        召回后按客户风险等级过滤: 只保留 ``is_within(客户等级, 产品等级)`` 的产品,
        与语义/规则通道的 ``allowed_levels`` 口径一致 —— 图谱通道也不得突破合规。
        """
        results: List[SearchResult] = []
        goal = intent.get("investment_goal", "")
        if not goal:
            return results

        customer_risk_level = (risk or {}).get("final_risk_level")
        products_index = {p["product_id"]: p for p in self.data_source.get_products()}

        target_nodes = self.kg.multi_hop_query(
            start_id=f"concept_{goal}",
            relations=[RelationType.SUITABLE_FOR],
            max_hops=2,
        )
        for node in target_nodes:
            if node.node_type.value == "product":
                prod = products_index.get(node.node_id)
                if prod is None:
                    continue
                # 风险合规过滤: 产品风险等级超出客户可承受范围则丢弃
                if not is_within(customer_risk_level, prod.get("risk_level")):
                    continue
                results.append(SearchResult(
                    item_id=node.node_id,
                    score=0.85,
                    metadata={"source": "knowledge_graph"},
                ))
        return results

    def _rule_recall(self, risk: Dict) -> List[SearchResult]:
        """规则召回 — 用风险等级过滤所有产品.

        这条通道保证: 即使图谱和向量都漏掉一个合规产品，规则层也会兜住.
        """
        allowed = allowed_levels(risk.get("final_risk_level"))

        # 这里用一个空向量查询, 只看过滤后还剩多少
        # 用零向量做相似度检索, 配合 top_k=self.recall_k
        zero_emb = [0.0] * getattr(self.vector_store, "dimension", 1536)
        results = self.vector_store.search(
            query_embedding=zero_emb,
            top_k=self.recall_k,
            filter_expr={"risk_level_num": allowed},
        )
        # 给规则通道一个中性分 0.5 (避免主导排序)
        for r in results:
            r.score = 0.5
            r.metadata = {"source": "rule"}
        return results

    def _behavior_recall(self,
                          behavior: Optional[Dict],
                          risk: Dict,
                          profile: Dict) -> tuple:
        """个性化召回 — 利用行为画像.

        策略:
            1) 把用户**兴趣度高**的产品直接拉进来 (look-alike of interest)
            2) 通过知识图谱找"相似用户→产品" (collaborative over KG)
            3) **投诉 / 偏好的发行人**对应的产品降权

        Returns:
            (List[SearchResult], boosted_ids: List[str])
        """
        if not behavior:
            return [], []

        results: List[SearchResult] = []
        boosted: List[str] = []

        # 1) 直接召回兴趣度 Top 产品
        ranked_signals = sorted(
            behavior.get("product_signals", {}).items(),
            key=lambda kv: kv[1].get("score", 0), reverse=True,
        )
        # 用户风险等级 ≤ 推荐产品风险 (个性化不能破合规)
        allowed = allowed_levels(risk.get("final_risk_level"))
        products_index = {
            p["product_id"]: p for p in self.data_source.get_products()
        }
        for pid, sig in ranked_signals[: self.recall_k]:
            prod = products_index.get(pid)
            if not prod:
                continue
            if risk_num(prod.get("risk_level", "PR3")) not in allowed:
                continue
            if behavior.get("complaint_products") and pid in behavior["complaint_products"]:
                continue   # 用户讨厌, 不要
            # 兴趣分 ∈ [0.5, 1.0] 直接作为通道分
            raw_score = float(sig.get("score", 0))
            score = min(1.0, max(0.5, raw_score / 5.0))
            results.append(SearchResult(
                item_id=pid,
                score=score,
                metadata={"source": "personalized",
                          "interactions": sig.get("interactions", 0),
                          "behavior_score": raw_score},
            ))
            boosted.append(pid)

        # 2) 相似用户 → 产品 (从知识图谱中找)
        user_id = behavior.get("user_id")
        if user_id and self.kg.nodes.get(f"USER:{user_id}"):
            for edge, neighbor in self.kg.get_neighbors(
                f"USER:{user_id}", RelationType.SIMILAR_TO
            ):
                # 找相似用户持有的产品
                for e2, prod_node in self.kg.get_neighbors(
                    neighbor.node_id, RelationType.HOLDS
                ):
                    if (prod_node.node_type.value == "product"
                            and prod_node.node_id not in [r.item_id for r in results]):
                        prod = products_index.get(prod_node.node_id)
                        if (prod
                                and risk_num(
                                    prod.get("risk_level", "PR3")
                                ) in allowed):
                            results.append(SearchResult(
                                item_id=prod_node.node_id,
                                score=0.55 * edge.confidence,
                                metadata={"source": "collab",
                                          "via_user": neighbor.node_id},
                            ))
                            boosted.append(prod_node.node_id)
        return results, boosted

    # 融合与精排                                                          #
    def _weighted_merge(self,
                        semantic:  List[SearchResult],
                        graph:     List[SearchResult],
                        rule:      List[SearchResult],
                        personalized: List[SearchResult] = None,
                        *,
                        w_semantic: float = 0.40,
                        w_graph:    float = 0.25,
                        w_rule:     float = 0.15,
                        w_personalized: float = 0.20,
                        ) -> List[Dict]:
        """按通道加权融合 — 每个产品得到一个综合分, 包含渠道来源."""
        personalized = personalized or []
        score_map: Dict[str, float] = {}
        source_map: Dict[str, set] = {}

        def _accumulate(items: List[SearchResult], weight: float):
            for it in items:
                pid = it.item_id
                score_map[pid] = score_map.get(pid, 0.0) + it.score * weight
                source_map.setdefault(pid, set()).add(
                    (it.metadata or {}).get("source", "vector")
                )

        _accumulate(semantic,     w_semantic)
        _accumulate(graph,        w_graph)
        _accumulate(rule,         w_rule)
        _accumulate(personalized, w_personalized)

        merged = sorted(score_map.items(), key=lambda x: x[1], reverse=True)
        return [
            {"item_id": pid, "score": score, "channels": list(source_map.get(pid, []))}
            for pid, score in merged
        ]

    def _llm_rerank(self,
                    candidates: List[Dict],
                    intent: Dict,
                    risk: Dict,
                    profile: Dict) -> List[str]:
        """LLM 精排 — 返回按推荐顺序排列的 product_id 列表.

        候选行里**带上产品真实属性**(分类/风险档/开放方式/最短持有天数/近1年收益与实际
        回撤/名称), 这样即便是 mock LLM 也能按属性与意图的贴合度排序, 而不是靠硬编码 ID.
        """
        if not candidates:
            return []

        products_by_id = {p["product_id"]: p for p in self.data_source.get_products()}

        def _line(c: Dict) -> str:
            p = products_by_id.get(c["item_id"], {})
            ret = p.get("annualized_return_1y")
            dd = p.get("max_drawdown_1y")
            return (
                f"- {c['item_id']} | {p.get('product_type_label') or p.get('product_type') or '-'} "
                f"| {p.get('risk_level') or '-'} "
                f"| {p.get('open_type') or '-'} "
                f"| {p.get('min_hold_days') if p.get('min_hold_days') is not None else '-'} "
                f"| {round(ret, 4) if isinstance(ret, (int, float)) else '-'} "
                f"| {round(dd, 4) if isinstance(dd, (int, float)) else '-'} "
                f"| {p.get('name') or '-'} | {','.join(c.get('channels') or [])}"
            )

        # merged 已按加权分数粗排, 取前 18 送精排即可 (最终只要 top_k=5).
        # 实测: 40 候选精排 ~10.6s, 18 候选 ~5-6s — 输入/输出 token 减半,
        # 自回归生成时间直接砍掉一半, 而粗排已保证 top 18 覆盖最终 top 5.
        # (2026-09-18 性能优化: 候选 40 → 18)
        candidate_info = "\n".join(_line(c) for c in candidates[:18])

        # ⚠️ 精排 prompt **不要**让模型给每个候选写理由.
        #
        # 这里只需要排名, 而"给候选各写一句理由"会把输出从 ~600 字符顶到
        # ~3000 字符 —— 2026-09-16 对照实验实测:
        #     40候选 + reasons = 45.8s      40候选 + 仅ids = 10.6s
        # 输出 token 是自回归逐个生成的, 多写的字全是实打实的等待时间.
        # 更早的版本确实要求过 reasons, 但下游从来只读 ranked_ids —— 那段输出
        # 从头到尾没人用. 这正是"推荐一直卡在推荐中"的主因之一.
        messages = [
            LLMMessage(role="system", content="""你是理财产品排序专家。根据客户需求和风险约束，对候选产品进行排序。
候选行格式: 产品代码 | 分类 | 风险档位 | 开放方式 | 最短持有天数 | 近1年年化 | 近1年最大回撤 | 名称 | 召回通道
只输出重排后的产品代码, 按推荐程度从高到低。仅输出 JSON: {"ranked_ids": ["<产品代码>", ...]}"""),
            LLMMessage(role="user", content=(
                f"用户需求: {json.dumps(intent, ensure_ascii=False)}\n"
                f"风险等级: {risk.get('final_risk_level', 'PR1')}\n"
                f"候选产品:\n{candidate_info}\n\n请排序。只输出 JSON。"
            )),
        ]

        try:
            response = self.llm_client.chat(messages, temperature=0.1, response_format="json")
            rank_result = json.loads(response)
            ranked = rank_result.get("ranked_ids") or [c["item_id"] for c in candidates]
        except (json.JSONDecodeError, Exception) as e:
            log.warning("LLM 精排失败, 回退到加权排序: %s", e)
            ranked = [c["item_id"] for c in candidates]

        # 过滤掉不存在于候选池的 ID + 保证所有候选都至少出现一次
        allowed = {c["item_id"] for c in candidates}
        seen = set()
        out = []
        for pid in ranked:
            if pid in allowed and pid not in seen:
                seen.add(pid)
                out.append(pid)
        for c in candidates:
            if c["item_id"] not in seen:
                seen.add(c["item_id"])
                out.append(c["item_id"])
        return out

    # 工具                                                                #
    # 推荐卡片需要的产品字段 — 一次摊平, 前端不用再回查产品库
    _CARD_FIELDS = (
        "name", "series", "product_type", "product_type_label",
        "risk_level", "risk_level_num", "issuer", "sale_channels",
        "open_type", "min_hold_days", "min_hold_label",
        "liquidity", "min_investment", "is_principal_guaranteed",
        "nav_date", "latest_nav", "benchmark", "benchmark_range",
        "returns", "drawdowns", "win_rates", "recovery_days",
        "asset_allocation", "annualized_return_1y", "max_drawdown_1y",
        "win_rate_1y", "inception_date", "tags",
        # 收益的展示口径 (m12/ytd/since…) —— 必须跟着收益一起走, 否则
        # "近1年"的标签会贴到"今年以来"的数字上 (P1-1)
        "display_period",
    )

    def _card(self, detail: Dict, rank: int,
              score: float, channels: List[str]) -> Dict:
        card = {"product_id": detail.get("product_id")}
        for k in self._CARD_FIELDS:
            if k in detail:
                card[k] = detail[k]
        card.setdefault("product_type", detail.get("product_type"))
        card.setdefault("risk_level", detail.get("risk_level"))
        card.setdefault("liquidity", detail.get("liquidity", "T1"))
        card.setdefault("is_principal_guaranteed",
                        detail.get("is_principal_guaranteed", False))
        # 缺字段时按 models.risk_level.risk_num 兜底 —— 拿不到等级就取最严档 PR1(=1),
        # 而不是硬编码 3: "不知道客户能承受多少"只能向下收, 不能当成中等风险放宽。
        card["risk_level_num"] = detail.get(
            "risk_level_num", risk_num(detail.get("risk_level")))
        # 缺数据保持 None —— **不要**填 0: 前端会把它渲染成 0.00%,
        # 客户读到的"不赚不赔"是假的, 真相是"该产品没有这个周期的数据"(P1-1)。
        # 前端 pct() 收到 null 会显示 "—", 那才是正确语义。
        card["annualized_return_1y"] = detail.get("annualized_return_1y")
        card["max_drawdown_1y"] = detail.get("max_drawdown_1y")
        # 展示口径: 近1年 / 今年以来 / 成立以来 —— 与收益数字必须同进同出
        card["display_period"] = detail.get("display_period")
        card["issuer"] = detail.get("issuer")
        card["rank"] = rank
        card["score"] = score
        card["channels"] = channels
        # 话术由 orchestrator 在 pipeline 之后调 generator 回填。字段名必须是
        # recommendation —— ComplianceAgent 也按这个名字取话术做违规词审查;
        # 曾经这里是 reason, 与生成侧字段错位, 导致话术合规**整条链路空转**.
        card["recommendation"] = {}
        return card

    def _enrich(self, ranked_ids: List[str], merged: List[Dict]) -> List[Dict]:
        """根据 ranked_ids 从 data_source 拉取产品全量信息.

        如果 ranked_ids 不够 top_k, 从 merged 中按综合分降序 fill.
        防止 mock 排序返回过短列表时 Top-K 缺失.
        """
        products_by_id = {p["product_id"]: p for p in self.data_source.get_products()}
        score_lookup = {c["item_id"]: c for c in merged}

        enriched = []
        seen = set()
        for pid in ranked_ids:
            if pid in seen:
                continue
            detail = products_by_id.get(pid)
            if not detail:
                continue
            seen.add(pid)
            cand = score_lookup.get(pid, {})
            enriched.append(self._card(detail, len(enriched) + 1,
                                       cand.get("score", 0),
                                       cand.get("channels", [])))
            if len(enriched) >= self.top_k:
                break

        # fill: 从 merged 按 score 降序补全 ranked 缺失的产品
        if len(enriched) < self.top_k:
            fill_pool = sorted(merged, key=lambda x: x.get("score", 0), reverse=True)
            for c in fill_pool:
                if len(enriched) >= self.top_k:
                    break
                if c["item_id"] in seen:
                    continue
                detail = products_by_id.get(c["item_id"])
                if not detail:
                    continue
                seen.add(c["item_id"])
                enriched.append(self._card(detail, len(enriched) + 1,
                                           c.get("score", 0),
                                           c.get("channels", [])))
        return enriched

    @staticmethod
    def _intent_to_text(intent: Dict) -> str:
        """意图 → 中文检索文本.

        必须用中文并把概念词写全 —— 向量库里的产品文档也是中文标签,
        mock 模式的哈希词袋 embed 只有两边词面重合才有相似度.
        """
        goal = intent.get("investment_goal") or ""
        pref = intent.get("risk_preference") or "moderate"
        hz = intent.get("time_horizon") or "medium"
        liq = intent.get("liquidity_need") or "medium"
        parts = [
            f"投资目标 {GOAL_CN.get(goal, goal)}",
            f"风险偏好 {RISK_PREF_CN.get(pref, pref)}",
            f"投资期限 {HORIZON_CN.get(hz, hz)}",
            f"流动性需求 {LIQUIDITY_CN.get(liq, liq)}",
            intent.get("raw_query") or "",
            " ".join(intent.get("special_requirements") or []),
        ]
        return "\n".join(p for p in parts if p)
