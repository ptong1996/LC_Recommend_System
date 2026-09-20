# _*_ coding : utf-8 _*_
"""系统入口 — 组装所有组件并运行 Demo.

可两种方式运行:
    1. 直接运行 (推荐):        python main.py
    2. 包内运行:               python -m lc_recommend_system.main
"""
import logging
import os
import sys

# 兼容两种运行方式 — 把项目根加进 sys.path
_PROJECT_ROOT = __file__.rsplit("/", 1)[0]
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

# 先读 .env 再导入其它模块 —— 必须在 import config / llm_client 之前,
# 否则模块级读环境变量时会漏掉 .env 里的配置 (pytest 下会自动跳过).
from tools.env_loader import load_env
load_env()

from config import SystemConfig
from tools.llm_client import build_llm_client
from tools.vector_store import InMemoryVectorStore
from tools.rule_engine import RuleEngine, create_default_rules
from tools.local_data_source import LocalJSONDataSource
from tools.hybrid_data_source import HybridDataSource
from tools.mysql_data_source import build_customer_source
from tools.kg_builder import build_static_kg
from models.behavior import BehaviorTracker
from agents.intent_agent import IntentAgent
from agents.risk_agent import RiskAgent
from agents.matching_agent import MatchingAgent
from agents.compliance_agent import ComplianceAgent
from agents.portfolio_agent import PortfolioAgent
from engine.generator import RecommendationGenerator
from orchestrator import RecommendationOrchestrator, AGENT_INSTITUTIONS


def setup_logging(level: int = logging.INFO) -> logging.Logger:
    """统一日志配置 - 替换原 print."""
    logger = logging.getLogger("lc_recommend_system")
    if logger.handlers:
        return logger
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter(
        "[%(asctime)s] %(levelname)-7s | %(name)-18s | %(message)s",
        datefmt="%H:%M:%S",
    ))
    logger.addHandler(handler)
    logger.setLevel(level)
    logger.propagate = False
    return logger


def build_hybrid_data_source() -> HybridDataSource:
    """构造产品数据源 — 纯本地 JSON 知识库 + 用户/行为数据源.

    v0.5 起不再联网: 产品档案 (含收益/回撤/净值/规模) 全部由 data/products.json
    维护. 客户档案 + 行为事件走客户域数据源 (默认本地 MySQL, 见
    config.CustomerDBConfig), 库不可用时回退内置演示数据.

    环境变量:
        LC_PRODUCTS_JSON = data/products.json
    """
    json_path = os.environ.get("LC_PRODUCTS_JSON", "data/products.json")
    local = LocalJSONDataSource(json_path=json_path)
    # 客户档案 + 行为事件 —— 默认读本地 MySQL (schema lc_recommend),
    # 连不上会告警并回退到内置演示数据; 与 api/server.py 共用同一工厂.
    user_behavior, customer_mode = build_customer_source(
        SystemConfig().customer_db)

    hybrid = HybridDataSource(
        local=local, online_client=None, user_behavior_source=user_behavior,
    )
    summary = hybrid.refresh()
    log.info("本地产品库: %d 个产品 (数据源=%s)", summary["products"], summary["mode"])
    log.info("客户数据源: %s — %d 位客户", customer_mode,
             len(hybrid.get_all_user_ids()))
    return hybrid


log = setup_logging()


def main():
    log.info("=" * 60)
    log.info("  基于 AI Agent 的理财产品智能推荐系统 - Demo (v2)")
    log.info("  ✦ state_contract + behavior + portfolio + KG-user")
    log.info("=" * 60)

    # === 1. 工具组件 ===
    # LLM: 有 .env / 环境变量里配了 API Key 就走真实模型, 否则用 mock.
    # 构造逻辑与 api/server.py 共用 build_llm_client, 免得两边判定漂移.
    sys_cfg = SystemConfig()
    llm_cfg = sys_cfg.llm
    llm_client, llm_mode = build_llm_client(llm_cfg)
    log.info("LLM 模式: %s", llm_mode)
    data_source = build_hybrid_data_source()

    # execution_log 上限走 config (与 api/server.py 同一份配置)
    rule_engine = RuleEngine(
        execution_log_max=sys_cfg.recommend.execution_log_max)
    for rule in create_default_rules():
        rule_engine.register_rule(rule)

    # === 2. 知识图谱 (静态部分) ===
    products = data_source.get_products()
    kg = build_static_kg(products, AGENT_INSTITUTIONS)
    log.info("知识图谱初始化: %d 节点 / %d 边", len(kg.nodes), len(kg.edges))

    # === 3. 向量库 (与 api/server.py 共用 tools/indexer, 避免两边漂移) ===
    # 不传 dimension: 交给向量库按第一条向量的实际长度自适应 —— 真实 embedding
    # 是 1024 维, 写死 256 只会让日志骗人.
    vector_store = InMemoryVectorStore()
    from tools.indexer import index_products
    index_products(vector_store, llm_client, products, kg=kg)
    log.info("向量库初始化: %d 个产品 (维度=%s)", vector_store.size, vector_store.dimension)

    # === 4. 行为信号 tracker ===
    behavior_tracker = BehaviorTracker(half_life_days=14)

    # === 5. Agents ===
    # 权重 / 阈值走 sys_cfg.recommend —— 与 api/server.py 共用同一份配置,
    # 不再各自硬编码 (历史 bug: 两边 vote_weights 漂移).
    rcfg = sys_cfg.recommend
    intent_agent = IntentAgent(llm_client=llm_client)
    risk_agent   = RiskAgent(llm_client=llm_client, rule_engine=rule_engine,
                             config={"vote_weights": rcfg.vote_weights})
    matching_agent = MatchingAgent(
        llm_client=llm_client,
        vector_store=vector_store,
        knowledge_graph=kg,
        data_source=data_source,
        config={"top_k": rcfg.top_k, "recall_k": rcfg.recall_k,
                "channel_weights": rcfg.channel_weights},
    )
    compliance_agent = ComplianceAgent(
        rule_engine=rule_engine, data_source=data_source,
    )
    portfolio_agent  = PortfolioAgent()
    generator = RecommendationGenerator(llm_client=llm_client)

    # === 6. 编排器 ===
    orchestrator = RecommendationOrchestrator(
        intent_agent=intent_agent, risk_agent=risk_agent,
        matching_agent=matching_agent, compliance_agent=compliance_agent,
        portfolio_agent=portfolio_agent,
        generator=generator, data_source=data_source,
        knowledge_graph=kg, behavior_tracker=behavior_tracker,
        vector_store=vector_store,
    )

    # === 7. 场景 1 ===
    log.info("-" * 60)
    log.info("场景 1: 张三 (35 岁, R2) 想为孩子准备教育金")

    result = orchestrator.recommend(
        user_id="U001",
        user_query="我想给孩子准备一笔教育金，大概 3 年后用，希望稳健一些",
    )
    print_result_summary(orchestrator, result, log)

    # === 8. 场景 2 ===
    log.info("=" * 60)
    log.info("场景 2: 李四 (28 岁, R3) 追求高收益")

    result2 = orchestrator.recommend(
        user_id="U002",
        user_query="我想追求高收益，能接受较大波动",
    )
    print_result_summary(orchestrator, result2, log)


def print_result_summary(orchestrator, result, log):
    log.info("推荐结果: success=%s, 耗时=%.1fms, 产品数=%d",
             result.success, result.total_time_ms, len(result.recommendations))

    risk = result.risk_assessment
    log.info("  风险等级: base=%s → final=%s | confidence=%.2f",
             risk.get("base_risk_level"), risk.get("final_risk_level"),
             risk.get("confidence", 0))
    if risk.get("votes"):
        log.info("  投票:")
        for v in risk["votes"]:
            log.info("    - %-10s score=%.2f w=%.2f | %s", v["source"], v["score"], v["weight"], v["note"])

    behavior = result.intent_summary
    log.info("  意图: %s (time=%s, risk=%s, liq=%s)",
             behavior.get("investment_goal"), behavior.get("time_horizon"),
             behavior.get("risk_preference"), behavior.get("liquidity_need"))

    if result.recommendations:
        log.info("  推荐:")
        behavior_boosted = result.behavior_boosted or []
        for i, rec in enumerate(result.recommendations, 1):
            r = rec.get("recommendation", {})
            boosted_mark = "★(behavior)" if rec["product_id"] in behavior_boosted else ""
            log.info("    %d. %s — %s | 评分=%.3f | 渠道=%s | %s %s",
                     i, rec["product_id"], rec.get("name", ""),
                     rec.get("score", 0), rec.get("channels"),
                     r.get("summary", ""), boosted_mark)

    if result.portfolio:
        log.info("  组合配置:")
        w = result.portfolio.get("weights", {})
        log.info("    桶权重: " + ", ".join(
            f"{k}:{v:.0%}" for k, v in w.items() if v > 0))
        for h in result.portfolio.get("suggested_holdings", [])[:6]:
            log.info("    - %s (%s, %s, weight=%s)",
                     h["product_id"], h["bucket"], h["name"],
                     f"{h['weight']:.0%}")

    log.info("\n%s", orchestrator.get_execution_report(result))


if __name__ == "__main__":
    main()
