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
from typing import Dict, List, Optional, Tuple

from .base_agent import BaseAgent, AgentContext, AgentOutput, AgentStatus
from tools.vector_store import BaseVectorStore, SearchResult
from tools.llm_client import BaseLLMClient, LLMMessage
from models.knowledge_graph import KnowledgeGraph, RelationType
from models.risk_level import risk_num, allowed_levels, is_within, canon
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
        # 标记), 而任何一次新的 embed 都会复位这个标记。线程局部存储保证并发下不会读到别人的结果 (与 last_chat_degraded 同款)。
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
        # 同时拿回精排分：它和召回分是两套口径，卡片上要分别展示，
        # 只传 ranked_ids 会把精排分丢掉（原实现就是这么丢的）。
        ranked_ids, llm_scores = self._llm_rerank(
            merged, intent, risk_assessment, user_profile)

        # === 3. 用产品全量数据补全卡片信息 ===
        enriched = self._enrich(ranked_ids, merged, llm_scores)

        # === 4. 截断 —— 按流动性档配额, 而不是纯按排名切前 N 个 ===
        #
        # 纯排名截断的问题: 本库 80% 是短/中锁定的固收, 排名前 5 常常全是同一档,
        # 于是组合配置阶段必然有空档, "随时可取" 配 0%、"长期锁定" 配 0%。
        # 改成: 每个有候选的档先保底 MIN_PER_TIER 只, 余量再按总排名补足。
        # 这样既尊重相关性排序, 又保证分档能被填上。
        # 只在「候选里真实存在」且「该客户允许配」的档之间分配名额。
        # 允许的档位由风险等级决定 —— 与 portfolio_agent.BUCKET_BOUNDS_BY_RISK
        # 同源, 避免"这里配了、那里又不让配"的口径打架。
        allow = self._allowed_tiers_for(
            (risk_assessment or {}).get("final_risk_level"))

        final = self._truncate_by_tier(enriched, allow_tiers=allow)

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
            # 语义通道降级标记 — 见 execute() 里的说明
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

        策略: 把用户**兴趣度高**的产品直接拉进来 (look-alike of interest),
        并剔除被投诉过的产品、限制在客户可投风险档内.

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
                    profile: Dict) -> Tuple[List[str], Dict[str, float]]:
        """LLM 精排 — 返回 (按推荐顺序排列的 product_id 列表, {id: 精排分}).

        精排分是 0~1 的契合度，且**保证随顺序递减**（见 _parse_ranked 的保序重排）。
        同时返回顺序与分数，是因为界面要同时展示两样东西：
        名次来自顺序、精排分来自分数 —— 只返回顺序会丢掉分数，
        只返回分数又无法处理模型漏排的情况。

        候选行里**带上产品真实属性**(分类/风险档/开放方式/最短持有天数/近1年收益与实际
        回撤/名称), 这样即便是 mock LLM 也能按属性与意图的贴合度排序, 而不是靠硬编码 ID.
        """
        if not candidates:
            return []

        products_by_id = {p["product_id"]: p for p in self.data_source.get_products()}

        def _line(c: Dict) -> str:
            p = products_by_id.get(c["item_id"], {})
            # 现金管理类产品没有净值时间序列（收益/回撤在库里是空的，会显示成 "-"），
            # 它们的差异全在**功能规格**上：快赎额度、能否直接支付、理财夜市、
            # 预约赎回用途。不把这几个字段给到模型，模型只能看到一串"-"，
            # 自然排不出这类产品的价值 —— 实测就是这样被挤出推荐位的。
            if p.get("is_cash_product"):
                limit = p.get("fast_redeem_limit")
                limit_txt = (f"{(limit / 10000):.0f}万/日" if isinstance(limit, (int, float))
                             else "未标注")
                flags = []
                if p.get("supports_payment"): flags.append("可支付消费")
                if p.get("night_market"):     flags.append("理财夜市")
                if p.get("auto_payment"):     flags.append("自动支付免赎回")
                if p.get("scheduled_redeem_label"):
                    flags.append(f"预约赎回({p['scheduled_redeem_label']})")
                if p.get("target_audience_label"):
                    flags.append(p["target_audience_label"])
                return (f"- {c['item_id']} | 现金管理类 | {p.get('risk_level') or '-'} "
                        f"| 七日年化 {p.get('yield_7d_label') or '-'} "
                        f"| 快赎上限 {limit_txt} "
                        f"| 功能: {'、'.join(flags) if flags else '无特别功能'} "
                        f"| {p.get('name') or '-'} | 现金类 |"
                        f"{','.join(c.get('channels') or [])}")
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
        # 粗排已保证 top 18 覆盖最终 top 5，候选再放多只会徒增 token 与等待
        candidate_info = "\n".join(_line(c) for c in candidates[:18])

        # ⚠️ 精排 prompt **不要**让模型给每个候选写理由
        messages = [
            LLMMessage(role="system", content="""你是理财产品排序专家。根据客户需求和风险约束，对候选产品进行排序。
候选行格式: 产品代码 | 分类 | 风险档位 | 开放方式 | 最短持有天数 | 近1年年化 | 近1年最大回撤 | 名称 | 召回通道

其中「现金管理类」产品的行格式不同，为:
产品代码 | 现金管理类 | 风险档位 | 七日年化 | 快赎上限 | 功能 | 名称 | 现金类 | 召回通道

评估要点:
- 现金管理类不比收益，比的是「这笔钱怎么随时取用」：快赎额度、能否直接支付、
  理财夜市、预约赎回用途。客户表达"随时可能用钱/要能取出来/大额短期资金"时，
  这类产品应当排在前面，并且快赎额度越大越贴合大额变现需求。
- 净值型产品看收益与回撤是否匹配客户的期限与风险偏好。
- 两类产品可以同时出现在结果里，不要因为某一类"没有收益数据"就一律排除。

只输出重排结果并附带契合度分数, 按推荐程度从高到低。仅输出 JSON:
{"ranked": [{"id": "<产品代码>", "score": 0.00}, ...]}

打分要求:
- 每位候选给 0~1 的契合度分数, 越高越贴合该客户本次需求。
- **分数必须与排序一致**: 排在前面的分数不得低于排在后面的 (硬约束)。
- 分数要拉开差距, 不要所有候选都给 0.8 这类雷同值。"""),
            LLMMessage(role="user", content=(
                f"用户需求: {json.dumps(intent, ensure_ascii=False)}\n"
                f"风险等级: {risk.get('final_risk_level', 'PR1')}\n"
                f"候选产品:\n{candidate_info}\n\n请排序并打分。只输出 JSON。"
            )),
        ]

        try:
            # 精排走快通道: 排序+打分是结构化任务, fast 模型(GLM Flash / qwen-flash)
            # 足够, 且比 chat 模型快 2~3 倍 (实测 10.5s -> 4.2s)
            response = self.llm_client.chat_fast(messages, temperature=0.1, response_format="json")
            rank_result = json.loads(response)
            ranked, llm_scores = self._parse_ranked(rank_result, candidates)
        except (json.JSONDecodeError, Exception) as e:
            log.warning("LLM 精排失败, 回退到加权排序: %s", e)
            ranked = [c["item_id"] for c in candidates]
            llm_scores = {}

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
        # 分数只保留最终留在结果里的那些（候选被过滤掉的分数没有意义）
        return out, {pid: llm_scores[pid] for pid in out if pid in llm_scores}

    @staticmethod
    def _parse_ranked(rank_result: Dict, candidates: List[Dict]) -> Tuple[List[str], Dict[str, float]]:
        """解析精排返回 → (有序 ID 列表, {id: 精排分}).

        要兼容三种返回形态（模型不一定听话）：
          1. 新格式 {"ranked": [{"id": "X", "score": 0.9}, ...]}   ← 期望
          2. 只给了顺序 {"ranked_ids": ["X", "Y"]}                 ← 旧格式/模型省略分数
          3. 只给了一串 ID 的数组                                   ← 极端退化

        分数做了**单调性校正**：即便模型把分数写得和顺序矛盾（第 2 名分更高），
        也按顺序压成递减。理由是这个分数会被用户拿来与"第几名"对照，
        两者矛盾时用户只会认为系统出错 —— 保排序、修分数，比两者都保留更稳妥。
        """
        items = rank_result.get("ranked")
        ordered: List[str] = []
        scores: Dict[str, float] = {}

        if isinstance(items, list) and items:
            for it in items:
                if isinstance(it, dict):
                    pid = str(it.get("id") or it.get("product_id") or "").strip()
                    sc = it.get("score")
                else:
                    pid, sc = str(it).strip(), None
                if not pid:
                    continue
                ordered.append(pid)
                if isinstance(sc, (int, float)):
                    # 夹到 0~1，防止模型给出 1.5 / -0.2 这类越界值
                    scores[pid] = max(0.0, min(1.0, float(sc)))
        else:
            raw = rank_result.get("ranked_ids") or []
            ordered = [str(x).strip() for x in raw if str(x).strip()]

        # 分数单调性校正：按最终顺序，后面的分数不得高于前面。
        #
        # 不用"前一名的分数"去压后一名（会把 0.4/0.9/0.6 全压成 0.4，
        # 丢掉全部区分度）。改为**保序重排**：取已给出的分数集合，排序后
        # 按顺序从高到低重新分配 —— 既满足"前面不低于后面"，
        # 又完整保留分数之间的相对差距。
        given = [scores[pid] for pid in ordered if pid in scores]
        if given:
            given_sorted = sorted(given, reverse=True)
            i = 0
            for pid in ordered:
                if pid in scores:
                    scores[pid] = given_sorted[i]
                    i += 1
        return ordered, scores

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
        # 收益的展示口径
        "display_period",
        # 现金管理类专有字段 —— 不进白名单前端就永远看不到, 卡片上只剩下
        # "近7日年化 1.07%" 这类信息, 而快赎额度、能否支付、有无夜市才是
        # 这类产品的核心卖点 (实测漏掉后 CASH_KSJ 的 50 万快赎额度在前端消失)
        "is_cash_product", "yield_7d_low", "yield_7d_high",
        "fast_redeem_limit", "supports_payment", "night_market",
        "auto_payment", "scheduled_redeem", "target_audience", "features",
        "description",
    )

    def _card(self, detail: Dict, rank: int,
              score: float, channels: List[str],
              rank_score: Optional[float] = None) -> Dict:
        card = {"product_id": detail.get("product_id")}
        for k in self._CARD_FIELDS:
            if k in detail:
                card[k] = detail[k]
        card.setdefault("product_type", detail.get("product_type"))
        card.setdefault("risk_level", detail.get("risk_level"))
        card.setdefault("liquidity", detail.get("liquidity", "T1"))
        card.setdefault("is_principal_guaranteed",
                        detail.get("is_principal_guaranteed", False))
        # 缺字段时按 models.risk_level.risk_num 兜底
        card["risk_level_num"] = detail.get(
            "risk_level_num", risk_num(detail.get("risk_level")))
        card["annualized_return_1y"] = detail.get("annualized_return_1y")
        card["max_drawdown_1y"] = detail.get("max_drawdown_1y")
        # 展示口径: 近1年 / 今年以来 / 成立以来
        card["display_period"] = detail.get("display_period")
        card["issuer"] = detail.get("issuer")
        card["rank"] = rank
        card["score"] = score
        # 精排分：AI 判断的契合度（0~1）。补位产品未经精排 → None，
        # 前端显示"—"，不要拿召回分冒充分数。
        card["rank_score"] = round(float(rank_score), 4) if isinstance(rank_score, (int, float)) else None
        card["channels"] = channels
        # 话术由 orchestrator 在 pipeline 之后调 generator 回填
        card["recommendation"] = {}
        return card

    @staticmethod
    def _allowed_tiers_for(risk_level: Optional[str]) -> Optional[set]:
        """该风险等级的客户**允许配置**哪些流动性档.

        直接复用 portfolio_agent.BUCKET_BOUNDS_BY_RISK 的上下限表:
        上限为 0 的档就是不配的档（如 PR1 的长期锁定）。这样"推荐阶段"
        和"配置阶段"用的是同一份规则, 不会出现推荐给了、配置却压回 0 的割裂。

        风险等级缺失/无法识别时返回 None —— 表示不做档位限制,
        由下游的合规与配置逻辑兜底（宁可放宽也不误伤）。
        """
        if not risk_level:
            return None
        try:
            from agents.portfolio_agent import BUCKET_BOUNDS_BY_RISK
        except Exception:                                    # noqa: BLE001
            return None
        bounds = BUCKET_BOUNDS_BY_RISK.get(canon(risk_level))
        if not bounds:
            return None
        allowed = set()
        for t, (lo, hi) in bounds.items():
            # 上下限都是 0 → 该档完全不配
            if hi is not None and hi <= 0:
                continue
            allowed.add(t)
        return allowed or None

    def _truncate_by_tier(self, enriched: List[Dict],
                          allow_tiers: Optional[set] = None) -> List[Dict]:
        """按流动性档做配额截断 —— 每档保底, 余量按原排名补足.

        **为什么要按档配额**
        组合配置按「随时可取 / 短期锁定 / 长期锁定」分三档配比。若推荐列表
        全挤在一档, 另外两档必然 0%, 组合看起来就只有一种产品。
        本库 80% 是短/中锁定固收, 纯按相关性取前 5 几乎一定全是同一档。

        **allow_tiers: 该客户允许配的档位**
        不能只看"候选里有哪几档" —— 客户的风险档可能根本不该买某一档
        （例如 PR1 客户不该碰长期锁定）。传了这个参数后:
          * 配额只在允许的档之间分配, 不让不该买的档白占名额;
          * 不在 allow_tiers 里的产品, 即使排名靠前也不会被选中。

        规则:
          1. 只在允许的档之间平分名额 (每档至少 2 只);
          2. 按原排名顺序, 逐档取到配额为止;
          3. 配额还没用完的, 交回"全局排名最优"补足, 直到预算。
        """
        if not enriched:
            return []

        def tier_of(p: Dict) -> str:
            ot = str(p.get("open_type") or "")
            days = p.get("min_hold_days")
            if ot in ("每日开放", "灵活申赎"):
                return "t0"
            if isinstance(days, (int, float)) and days > 0:
                return "t1" if days <= 90 else "t2"
            if ot in ("定期开放", "投资周期"):
                return "t2"
            return "t1"

        # 只在「候选里真实存在」且「该客户允许配」的档之间分配名额。
        # 两者取交集: 候选里没有的档给名额是浪费; 客户不该买的档给名额是违规。
        present = {tier_of(p) for p in enriched}
        if allow_tiers:
            usable = present & set(allow_tiers)
            # 先把不该配的产品剔掉, 免得第 2 轮"全局补足"又把它们捞回来
            enriched = [p for p in enriched if tier_of(p) in usable]
        else:
            usable = present
        tiers = [t for t in ("t0", "t1", "t2") if t in usable]
        if not tiers:
            return enriched[: self.top_k]
        if len(tiers) == 1:
            return enriched[: self.top_k]

        budget = max(self.top_k, 2 * len(tiers))   # 每档至少 2 只
        per_tier = max(2, budget // len(tiers))

        picked: List[Dict] = []
        picked_ids = set()
        used = {t: 0 for t in tiers}

        # 第 1 轮: 按原排名, 给每档补到配额
        for p in enriched:
            if len(picked) >= budget:
                break
            t = tier_of(p)
            if used.get(t, 0) >= per_tier:
                continue
            pid = p.get("product_id")
            if pid in picked_ids:
                continue
            picked.append(p); picked_ids.add(pid); used[t] = used.get(t, 0) + 1

        # 第 2 轮: 配额没填满的, 用全局最优补足
        for p in enriched:
            if len(picked) >= budget:
                break
            pid = p.get("product_id")
            if pid in picked_ids:
                continue
            picked.append(p); picked_ids.add(pid)

        # 恢复成排名顺序输出, 避免"先各档取一只"打乱相关性直觉
        order = {p.get("product_id"): i for i, p in enumerate(enriched)}
        picked.sort(key=lambda x: order.get(x.get("product_id"), 999))
        return picked[:budget]

    def _enrich(self, ranked_ids: List[str], merged: List[Dict],
                llm_scores: Optional[Dict[str, float]] = None) -> List[Dict]:
        """根据 ranked_ids 从 data_source 拉取产品全量信息.

        如果 ranked_ids 不够 top_k, 从 merged 中按综合分降序 fill.
        防止 mock 排序返回过短列表时 Top-K 缺失.

        ``llm_scores`` 是**精排阶段**给出的契合度分（0~1）。它与
        ``cand["score"]``（召回融合分）是两回事，卡片上分别给出：
          * ``score``      —— 召回匹配分，反映"被几路召回、各通道多相关"
          * ``rank_score`` —— 精排分，反映"AI 认为多贴合客户本次需求"
        补位进来的产品没有精排分，故为 None（前端据此显示"—"而不是编一个）。
        """
        llm_scores = llm_scores or {}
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
                                       cand.get("channels", []),
                                       llm_scores.get(pid)))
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
                # 补位产品未经精排，rank_score 传 None
                enriched.append(self._card(detail, len(enriched) + 1,
                                           c.get("score", 0),
                                           c.get("channels", []),
                                           llm_scores.get(c["item_id"])))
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
