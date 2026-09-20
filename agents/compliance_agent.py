# _*_ coding : utf-8 _*_
"""
合规审查Agent - 最终推荐结果的合规把关
核心能力: 规则校验 + 话术审查 + 风险披露
"""
import logging
from typing import Dict, Any, List, Tuple

from .base_agent import BaseAgent, AgentContext, AgentOutput, AgentStatus
from models.risk_level import risk_num
from tools.rule_engine import RuleEngine, RuleSeverity
from tools.data_source import BaseDataSource

log = logging.getLogger("lc_recommend_system.compliance_agent")


class ComplianceAgent(BaseAgent):
    """合规审查智能体.

    State Contract:
        READS : state["intent"], state["risk_assessment"], state["matched_products"]
        WRITES: state["compliance_result"]
        Schema: agents/contracts.py::ComplianceOutput
    """

    READS  = ["intent", "risk_assessment", "matched_products"]
    WRITES = ["compliance_result"]

    # 禁止出现的表述 — 关键词级红线
    FORBIDDEN_PHRASES = [
        "保证收益", "保本保息", "稳赚不赔", "零风险",
        "绝对安全", "100%收益", "不会亏损", "稳赚",
    ]

    # 必须包含的披露
    REQUIRED_DISCLOSURES = [
        "理财有风险，投资需谨慎",
        "过往业绩不代表未来表现",
    ]

    # 一条推荐卡片上承载话术的字段 (engine/generator.py 的输出键)
    TEXT_KEYS = ("summary", "detail", "risk_disclosure", "data_source")

    @classmethod
    def text_of(cls, product: Dict) -> str:
        """把一条推荐卡片上的**所有**话术文本拼成一段, 供违规词审查.

        话术在链路上有两个落点, 两个都要查 —— 审查漏一个落点等于没审查:
          - ``recommendation``: generator 的产物 (dict, 见 engine/generator.py)
          - ``reason``: 旧版遗留的扁平字符串字段 (matching_agent 曾留空占位)
        """
        parts: List[str] = []
        reco = product.get("recommendation")
        if isinstance(reco, dict):
            parts.extend(str(reco.get(k) or "") for k in cls.TEXT_KEYS)
        elif isinstance(reco, str):
            parts.append(reco)
        legacy = product.get("reason")
        if isinstance(legacy, str):
            parts.append(legacy)
        return " ".join(p for p in parts if p)

    def screen_texts(self, products: List[Dict]) -> Tuple[List[Dict], List[Dict]]:
        """对**已生成话术**的产品做一次话术合规复审 → (保留, 拦截).

        为什么必须在 pipeline 之外再补一道: 话术由 generator 在 pipeline
        **跑完之后**才生成 (见 ``orchestrator.recommend`` 步骤 2), 而 pipeline 里的
        ``compliance_check`` 只看得到规则维度. 不补这道, 违规话术会直接进最终结果 ——
        v0.8.2 之前的真实状态正是如此: 本 agent 读 ``product["reason"]``, 而话术写在
        ``product["recommendation"]``, 字段名错位导致 FORBIDDEN_PHRASES 与规则
        ``NO_GUARANTEE`` **一条都不触发**. 所以"检查类功能"必须靠用例证明它在工作,
        不能靠读代码判断 (见 tests/test_compliance_text.py).
        """
        issues = self._check_recommendation_text(products)
        bad = {i["product_id"] for i in issues}
        blocked: List[Dict] = [
            {
                "product_id": pid,
                "violations": [i["issue"] for i in issues if i["product_id"] == pid],
            }
            for pid in bad
        ]

        # === 披露语校验: 每张卡片必须带齐法定披露 ===
        # 缺任意一条都按 WARNING 级违规拦截 —— 法定披露缺失属于话术合规缺陷, 不能静默放过。
        for product in products:
            pid = product.get("product_id")
            text = self.text_of(product)
            missing = [d for d in self.REQUIRED_DISCLOSURES if d not in text]
            if not missing:
                continue
            entry = next((b for b in blocked if b["product_id"] == pid), None)
            if entry is None:
                bad.add(pid)
                entry = {"product_id": pid, "violations": []}
                blocked.append(entry)
            for disc in missing:
                entry["violations"].append({
                    "rule": "DISCLOSURE_REQUIRED",
                    "severity": "WARNING",
                    "message": f"缺失法定披露: {disc}",
                })

        if not blocked:
            return list(products), []
        kept = [p for p in products if p.get("product_id") not in bad]
        log.info("话术复审拦截 %d 个产品: %s", len(blocked), sorted(bad))
        return kept, blocked

    def __init__(self,
                 rule_engine: RuleEngine,
                 data_source: BaseDataSource = None,
                 config: Dict = None):
        super().__init__(name="ComplianceAgent", config=config)
        self.rule_engine = rule_engine
        self.data_source = data_source  # 用于补全产品细节(若 input 缺字段)

    def execute(self, context: AgentContext) -> AgentOutput:
        matched = context.shared_state.get("matched_products", {})
        risk_assessment = context.shared_state.get("risk_assessment", {})
        user_profile = context.input_data.get("user_profile", {})

        ranked_products = matched.get("ranked_products", [])
        violations: List[Dict] = []
        warnings:   List[Dict] = []
        approved:   List[Dict] = []

        # --- 空规则集硬兜底: 一条启用规则都没有 = 推荐完全不设防 ---
        # evaluate_all() 在规则集为空时返回 [], 而 has_blocking_violation([]) 恒为
        # False → 全部候选**静默放行**。两种触发场景都很现实:
        #   ① 运维在规则库里把 5 条内置规则全部禁用;
        #   ② 规则库降级到"空守卫"(库空 / 规则全认不出来) 且兜底规则没挂上。
        # 合规闸门的默认动作必须是**拒绝**(fail-closed): 宁可本次不给推荐,
        # 也不能在"没有任何规则把关"的状态下把产品推给客户。
        # (这条与"规则热更新空窗"是两回事: 那个用 replace_all 原子换引用解决。)
        if getattr(self.rule_engine, "enabled_count", 0) == 0:
            log.error("合规规则引擎中没有启用规则 — 按 fail-closed 阻断全部 %d 个候选",
                      len(ranked_products))
            degraded = {
                "approved_products": [],
                "blocked_products": [
                    {"product_id": p.get("product_id", ""),
                     "violations": ["合规规则库中没有启用规则，无法完成合规审查，"
                                    "已按 fail-closed 策略阻断本次推荐"]}
                    for p in ranked_products
                ],
                "flagged_products": [],
                "compliance_warnings": [],
                "warnings": [],
                "text_issues": [],
                "required_disclosures": self.REQUIRED_DISCLOSURES,
                "compliance_passed": False,
                # 显式降级标记 —— 与 LLM / 客户库那套约定一致: 绝不静默
                "compliance_degraded": True,
                "degraded_reason": "no_enabled_rules",
                "degraded_message": "合规规则库中没有启用规则，本次推荐已被安全阻断",
            }
            self.record_write(context.shared_state, "compliance_result", degraded)
            return AgentOutput(
                agent_name=self.name,
                status=AgentStatus.COMPLETED,
                result=degraded,
                confidence=0.0,
                reasoning="规则库无启用规则 → fail-closed 阻断全部候选",
            )

        # --- 推断应急资金需求 (LIQUIDITY_MATCH 规则依赖) ---
        # 原先 _build_rule_context 的 has_emergency_need 恒为 False (调用方
        # 从未传), 导致"应急客户不应被推荐长锁定期产品"这条警告**永不触发**.
        # 现在从意图 + 画像 + 原始 query 三处推断: 任一处表达应急需求即命中.
        intent = context.shared_state.get("intent", {})
        has_emergency = self._infer_emergency_need(intent, user_profile)

        # --- 估算单一产品占比 (CONCENTRATION_LIMIT 规则依赖) ---
        # 原先 product.get("ratio", 0.1) 恒为 0.1 (产品没有 ratio 字段),
        # 导致"单一产品占比不超过 30%"恒通过. 真实占比要等 portfolio 算出
        # 权重才知道, 而 compliance 跑在 portfolio 之前 —— 这里用"候选数
        # 均分"做预警: 只推 1 个产品时占比 100% 触发警告, 多个则均分.
        # 精确占比以 portfolio 为准 (此处仅 WARNING, 不阻断).
        est_ratio = 1.0 / max(len(ranked_products), 1)

        for product in ranked_products:
            product_id = product.get("product_id", "")

            # 拼接规则评估上下文 — 缺字段时回查 data_source
            rule_context = self._build_rule_context(
                product, user_profile, risk_assessment,
                has_emergency_need=has_emergency,
                recommended_ratio=est_ratio,
            )

            # 执行规则评估
            results = self.rule_engine.evaluate_all(rule_context)

            if self.rule_engine.has_blocking_violation(results):
                violations.append({
                    "product_id": product_id,
                    "violations": [
                        r.message for r in results
                        if not r.passed and r.severity == RuleSeverity.BLOCK
                    ],
                })
                log.info("产品 %s 被合规拦截: %s", product_id,
                         [r.message for r in results if not r.passed])
            else:
                product_warnings = self.rule_engine.get_warnings(results)
                if product_warnings:
                    warnings.append({
                        "product_id": product_id,
                        "warnings": [r.message for r in product_warnings],
                    })
                approved.append(product)

        # 话术审查
        text_issues = self._check_recommendation_text(ranked_products)
        # 话术违规也是阻断
        for issue in text_issues:
            pid = issue["product_id"]
            if pid not in [v["product_id"] for v in violations]:
                violations.append({
                    "product_id": pid,
                    "violations": [issue["issue"]],
                })
                # 从 approved 中移除
                approved = [p for p in approved if p.get("product_id") != pid]

        result = {
            # 新合同字段 (frontend 已对齐)
            "approved_products": approved,
            "blocked_products": violations,
            "flagged_products": warnings,
            "compliance_warnings": [w["warnings"] for w in warnings],

            # 旧字段 (向后兼容)
            "warnings": warnings,
            "text_issues": text_issues,
            "required_disclosures": self.REQUIRED_DISCLOSURES,
            "compliance_passed": len(violations) == 0,
        }

        self.record_write(context.shared_state, "compliance_result", result)

        return AgentOutput(
            agent_name=self.name,
            status=AgentStatus.COMPLETED,
            result=result,
            confidence=1.0 if result["compliance_passed"] else 0.6,
            reasoning=(
                f"审查 {len(ranked_products)} 个产品，"
                f"通过 {len(approved)} 个，"
                f"阻断 {len(violations)} 个"
            ),
        )

    # 内部辅助                                                            #
    def _infer_emergency_need(self, intent: Dict, user_profile: Dict) -> bool:
        """从意图 / 画像 / 原始 query 三处推断客户是否有应急资金需求.

        LIQUIDITY_MATCH 规则依赖此信号: 有应急需求却推荐锁定期 > 30 天的产品,
        应给出警告. 原先这个字段恒为 False (调用方没传), 导致该规则永不触发
        (CODE_REVIEW P1-6, "看起来生效实则空转"的典型).
        """
        goal = str(intent.get("investment_goal") or "").lower()
        if goal == "emergency_fund":
            return True
        if "emergency_fund" in (user_profile.get("investment_goals") or []):
            return True
        raw_q = str(intent.get("raw_query") or "")
        if any(k in raw_q for k in ("应急", "备用金", "活期", "随时取", "急用")):
            return True
        return False

    def _build_rule_context(self,
                            product: Dict,
                            user_profile: Dict,
                            risk: Dict,
                            has_emergency_need: bool = False,
                            recommended_ratio: float = 0.1) -> Dict:
        """拼接规则上下文 — input 缺字段时自动回查 data_source.

        风险等级优先级: 本次评估的 ``final_risk_level`` > 画像 ``risk_level``。
        注: 自 v0.11.1 起 ``final_risk_level`` 已**不会**被客户口述抬高
        (见 ``agents/risk_agent.py`` 的适当性约束——客户自述只能向下收紧),
        所以这里拿到的是"官方测评 + 向下约束"的结果, 不再是"说一句高收益就放宽"。

        ``has_emergency_need`` / ``recommended_ratio`` 由 execute 推断后传入
        (见上方 _infer_emergency_need 与占比估算), 让 LIQUIDITY_MATCH /
        CONCENTRATION_LIMIT 两条 WARNING 规则真正能触发, 而不是恒通过.
        """
        # 不显式给 "PR2": 两者都缺时走 DEFAULT_LEVEL (最严档), 不能把
        # "没做过风险评估"变成"可以买中等风险产品"
        assessed_risk = (risk.get("final_risk_level")
                         or user_profile.get("risk_level"))
        ctx: Dict[str, Any] = {
            "user_risk_level":     assessed_risk,
            "user_risk_level_num": risk_num(assessed_risk),
            "product_risk_level_num": risk_num(product.get("risk_level", "PR3")),
            "is_principal_guaranteed": product.get("is_principal_guaranteed", False),
            # 话术审查必须与话术复审**同源**(``text_of``)。
            # 原先读 ``product["reason"]`` —— 而该键全项目没有任何写入点,
            # 于是规则库里的 NO_GUARANTEE 恒通过: 页面上改了违规词表也毫无作用。
            "recommendation_text": self.text_of(product),
            "recommended_ratio":   recommended_ratio,
            "has_emergency_need":  has_emergency_need,
        }

        # 缺关键字段时回查数据源
        if (product.get("risk_level_num") is None
                or product.get("liquidity") is None
                or product.get("open_type") is None) and self.data_source is not None:
            detail = self._lookup_product(product.get("product_id", ""))
            if detail:
                ctx["product_risk_level_num"] = risk_num(
                    detail.get("risk_level", "PR3")
                )
                ctx["is_principal_guaranteed"] = detail.get(
                    "is_principal_guaranteed", False
                )
                product.setdefault("liquidity", detail.get("liquidity"))
                product.setdefault("open_type", detail.get("open_type"))
                product.setdefault("min_hold_days", detail.get("min_hold_days"))
                product.setdefault("min_hold_label", detail.get("min_hold_label"))
                product.setdefault(
                    "risk_level_num", ctx["product_risk_level_num"]
                )
                product.setdefault("name", detail.get("name"))

        # 流动性规则要用到的三个维度 (T0/Tn/ODm/CYm + 开放方式 + 最短持有天数)
        ctx["product_liquidity"]     = product.get("liquidity")
        ctx["product_open_type"]     = product.get("open_type")
        ctx["product_min_hold_days"] = product.get("min_hold_days")
        return ctx

    def _lookup_product(self, product_id: str) -> Dict:
        if not self.data_source or not product_id:
            return {}
        try:
            return self.data_source.get_product_by_id(product_id) or {}
        except Exception as e:
            log.warning("回查产品 %s 失败: %s", product_id, e)
            return {}

    def forbidden_words(self) -> List[str]:
        """禁用话术词表 = 内置红线 ∪ 规则库 NO_GUARANTEE 的 ``forbidden_words``.

        为什么取**并集**而不是二选一 (v0.11.1 / P1-2):
          · 只用类常量 ``FORBIDDEN_PHRASES`` → 管理员在「🛡 合规规则库」里把词表
            改严**完全不生效**, 界面还显示保存成功 —— "改了规则 ≠ 设了防";
          · 只用规则库参数 → 万一那条规则被禁用或被删, 保本话术红线就凭空消失。
        并集两头都保住: 配置能生效, 且红线不因改配置而丢。
        """
        words = list(self.FORBIDDEN_PHRASES)
        try:
            params = self.rule_engine.params_of("NO_GUARANTEE") or {}
        except Exception as e:        # 规则引擎异常不该让话术审查整体失效
            log.warning("回读 NO_GUARANTEE 参数失败, 本次仅用内置红线: %s", e)
            return words
        for w in (params.get("forbidden_words") or []):
            s = str(w).strip()
            if s and s not in words:
                words.append(s)
        return words

    def _check_recommendation_text(self, products: List[Dict]) -> List[Dict]:
        """检查推荐话术合规性 — 覆盖卡片上所有话术字段 (见 ``text_of``)."""
        issues = []
        forbidden = self.forbidden_words()
        for product in products:
            # 空话术卡片 (recommendation == {}) 没有可审查的内容, 跳过避免空转
            if product.get("recommendation") == {}:
                continue
            text = self.text_of(product)
            if not text:
                continue
            for phrase in forbidden:
                if phrase in text:
                    issues.append({
                        "product_id": product.get("product_id"),
                        "issue": f"包含禁止表述: '{phrase}'",
                        "severity": "block",
                    })
        return issues
