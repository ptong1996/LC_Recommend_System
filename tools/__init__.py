"""工具层 - Tools Layer.

基础设施组件：LLM 客户端、向量检索、规则引擎、数据源。
所有组件均实现抽象基类，便于替换实现。
"""

from .llm_client import (
    BaseLLMClient,
    MockLLMClient,
    OpenAIClient,
    LLMMessage,
)
from .vector_store import (
    BaseVectorStore,
    InMemoryVectorStore,
    SearchResult,
)
from .rule_engine import (
    RuleEngine,
    Rule,
    RuleResult,
    RuleSeverity,
    create_default_rules,
)
from .rule_skeletons import (
    SKELETONS,
    ParamError,
    Skeleton,
    ParamSpec,
    builtin_rule_rows,
    rule_from_row,
    normalize_rule_payload,
    skeleton_catalog,
    validate_rule_id,
)
from .rule_store import (
    RULE_SOURCE_MYSQL,
    RULE_SOURCE_BUILTIN,
    RULE_SOURCE_FALLBACK,
    RULE_SOURCE_EMPTY_GUARD,
    DEGRADED_RULE_SOURCES,
    BuiltinProtected,
    MySQLRuleStore,
    RuleConflict,
    RuleNotFound,
    RuleStoreError,
    RuleLoadResult,
    build_rule_engine,
    load_rules,
    reload_into,
    rule_to_api,
    rules_for_api,
)
from .data_source import (
    BaseDataSource,
    MockDataSource,
)
from .local_data_source import LocalJSONDataSource
from .online_data import (
    OnlineDataClient, OnlineDataRouter, MockOnlineClient,
    RequestsOnlineClient, OnlineFundData,
)
from .hybrid_data_source import HybridDataSource
from .market_index import (
    get_indices, get_index, get_index_meta, series_for,
    SNAPSHOT_DATE, INDEX_SNAPSHOT,
)
from .product_performance import build_performance, AVAILABLE_MONTHS

__all__ = [
    # llm
    "BaseLLMClient", "MockLLMClient", "OpenAIClient", "LLMMessage",
    # vector_store
    "BaseVectorStore", "InMemoryVectorStore", "SearchResult",
    # rule_engine
    "RuleEngine", "Rule", "RuleResult", "RuleSeverity", "create_default_rules",
    # v10 (可编辑规则库)
    "SKELETONS", "Skeleton", "ParamSpec", "ParamError",
    "builtin_rule_rows", "rule_from_row", "normalize_rule_payload",
    "skeleton_catalog", "validate_rule_id",
    "MySQLRuleStore", "RuleStoreError", "RuleNotFound", "RuleConflict",
    "BuiltinProtected", "build_rule_engine", "load_rules", "reload_into",
    "RuleLoadResult",
    "rule_to_api", "rules_for_api",
    "RULE_SOURCE_MYSQL", "RULE_SOURCE_BUILTIN", "RULE_SOURCE_FALLBACK",
    "RULE_SOURCE_EMPTY_GUARD", "DEGRADED_RULE_SOURCES",
    # data_source
    "BaseDataSource", "MockDataSource",
    # v3 (本地产品库)
    "LocalJSONDataSource",
    "OnlineDataClient", "OnlineDataRouter", "MockOnlineClient",
    "RequestsOnlineClient", "OnlineFundData",
    "HybridDataSource",
    # v8 (客户域 MySQL)
    "MySQLDataSource", "MySQLUnavailableError", "build_customer_source",
    "SOURCE_MYSQL", "SOURCE_MOCK", "SOURCE_MYSQL_FALLBACK",
    # v5 (本地指数 + 产品业绩)
    "get_indices", "get_index", "get_index_meta", "series_for",
    "SNAPSHOT_DATE", "INDEX_SNAPSHOT",
    "build_performance", "AVAILABLE_MONTHS",
]
