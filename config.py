# _*_ coding : utf-8 _*_
# @Time : 2026/7/29 11:14
# @Author : pengtong
# @File : settings
# @Project : LC_Recommend_System

"""
全局配置管理 - 集中管理所有可配置项，避免硬编码

所有配置都支持**环境变量覆盖** :
    LC_LLM_*     大模型 (对话 + 嵌入), 见 LLMConfig.from_env
    LC_PS_*      产品系统接口 (每日同步产品库)
    LC_INDEX_*   市场指数数据源

`.env` 由 `tools/env_loader.load_env()` 在入口程序里加载 (api/server.py、main.py),
单测进程不加载
"""
import os
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple


@dataclass
class LLMConfig:
    """LLM 服务配置
    协议是 **OpenAI 兼容**, 所以换服务商只改 base_url + 模型名, 代码不动:
        OpenAI       https://api.openai.com/v1
        通义千问      https://dashscope.aliyuncs.com/compatible-mode/v1
        DeepSeek     https://api.deepseek.com/v1
        Kimi         https://api.moonshot.cn/v1
    ``enabled=False`` (默认) 时服务用内置 MockLLMClient, 离线可跑、单测可复现。
    """
    enabled: bool = False                    # LC_LLM_ENABLED (兼容旧 LC_USE_REAL_LLM)
    provider: str = "openai"                 # 仅作展示标签, 不参与逻辑
    model: str = "gpt-4o"                    # 对话模型
    # fast_model: 轻量任务 (意图识别) 用的小模型, 配了 LC_LLM_FAST_MODEL 才生效.
    # 用小模型 (如 qwen-turbo) 做意图分类, 快 2-3 倍且质量够用; 不配则退回 model.
    fast_model: str = ""                     # LC_LLM_FAST_MODEL
    # 嵌入模型默认值取向"OpenAI 官方可用"，而 README / .env.example 推荐的是
    # DashScope 的 text-embedding-v4（本项目实际在用）
    embed_model: str = "text-embedding-3-small"   # LC_LLM_EMBED_MODEL
    embed_dim: int = 0                       # 0 = 用服务商默认维度 (DashScope v3/v4 为 1024)
    embed_batch: int = 10                    # 单次 embed 请求的文本条数上限
    api_key: str = ""
    base_url: str = "https://api.openai.com/v1"
    temperature: float = 0.3
    max_tokens: int = 2048
    timeout: int = 30
    max_retries: int = 2

    @classmethod
    def from_env(cls) -> "LLMConfig":
        return cls(
            # 新名 LC_LLM_ENABLED 为主, 旧名 LC_USE_REAL_LLM 继续认
            enabled=_env_flag("LC_LLM_ENABLED", _env_flag("LC_USE_REAL_LLM", False)),
            provider=_env("LC_LLM_PROVIDER", "openai"),
            model=_env("LC_LLM_MODEL", _env("OPENAI_CHAT_MODEL", "gpt-4o")),
            fast_model=_env("LC_LLM_FAST_MODEL", ""),
            embed_model=_env("LC_LLM_EMBED_MODEL",
                             _env("OPENAI_EMBED_MODEL", "text-embedding-3-small")),
            embed_dim=_env_int("LC_LLM_EMBED_DIM", 0),
            embed_batch=_env_int("LC_LLM_EMBED_BATCH", 10),
            # key 名字各家不同 —— 按 LC_LLM_API_KEY → DASHSCOPE_API_KEY → OPENAI_API_KEY 找
            api_key=_first_env("LC_LLM_API_KEY", "DASHSCOPE_API_KEY", "OPENAI_API_KEY"),
            base_url=_env("LC_LLM_BASE_URL",
                          _env("OPENAI_BASE_URL", "https://api.openai.com/v1")),
            temperature=_env_float("LC_LLM_TEMPERATURE", 0.3),
            max_tokens=_env_int("LC_LLM_MAX_TOKENS", 2048),
            timeout=_env_int("LC_LLM_TIMEOUT", 30),
            max_retries=_env_int("LC_LLM_MAX_RETRIES", 2),
        )

    def describe(self) -> Dict:
        """给 ``/api/runtime_mode`` 的安全摘要 — **绝不回显 api_key 本身**."""
        return {
            "enabled":    self.enabled,
            "provider":   self.provider,
            "model":      self.model,
            "embed_model": self.embed_model,
            "embed_dim":  self.embed_dim or "(服务商默认)",
            "base_url":   self.base_url,
            "api_key":    "已配置" if self.api_key else "(未配置)",
        }


@dataclass
class RiskConfig:
    """风险等级配置"""
    # 风险等级映射 — 监管口径 PR1(谨慎) -> PR5(激进); 兼容旧写法 R1~R5
    risk_levels: Dict[str, int] = field(default_factory=lambda: {
        "PR1": 1,  # 谨慎型
        "PR2": 2,  # 稳健型
        "PR3": 3,  # 平衡型
        "PR4": 4,  # 进取型
        "PR5": 5,  # 激进型
    })
    # 合规红线: 用户风险等级 >= 产品风险等级 才允许推荐
    max_risk_gap: int = 0  # 0表示严格匹配, 1表示允许跨一级


# 客户数据库 (MySQL) — 客户档案 / 投资目标 / 持仓 / 行为事件                      #
@dataclass
class RuleLibraryConfig:
    """合规规则库配置
        mysql   —— 从库读 (默认)。**读不到时回落内置 5 条**, 并把
                   ``/api/runtime_mode.rule_source`` 标成 ``builtin-fallback``
                   (连不上库) 或 ``builtin-empty-guard`` (库为空/全认不出来)。
        builtin —— 显式只用代码里的内置 5 条, 不开规则编辑接口。
                   离线演示、单测、以及"库被人搞坏了要先用内置规则顶住"时用。
    """

    source: str = "mysql"                 # LC_RULE_SOURCE: mysql | builtin
    auto_create: bool = True              # LC_RULE_AUTO_CREATE: 自动建表
    seed_if_empty: bool = True            # LC_RULE_SEED_IF_EMPTY: 空表播种内置 5 条

    @classmethod
    def from_env(cls) -> "RuleLibraryConfig":
        source = _env("LC_RULE_SOURCE", "mysql").strip().lower() or "mysql"
        if source not in ("mysql", "builtin"):
            # 认不出来的值按最保守的处理: 只用内置规则, 不去猜用户想要什么
            source = "builtin"
        return cls(
            source=source,
            auto_create=_env_flag("LC_RULE_AUTO_CREATE", True),
            seed_if_empty=_env_flag("LC_RULE_SEED_IF_EMPTY", True),
        )


@dataclass
class CustomerDBConfig:
    """客户域数据库配置.

    客户数据与产品数据**分开存**: 产品是静态知识库 (products.json + 定时同步),
    客户是随时变动的交易/行为数据, 生命周期不同, 因此独立 schema (默认
    ``lc_recommend``).

    ``source`` 决定客户数据从哪来:
        mysql —— 从 MySQL 读 (默认, 生产形态)
        mock  —— 用内置 MockDataSource, 离线跑演示/单测用

    mysql 模式下连不上库时会**显式告警并回退 mock** —— 保持服务可用, 但
    ``/api/runtime_mode`` 会把真实来源标成 ``mysql-fallback``, 免得把演示数据当成真实客户数据用.
    """
    source: str = "mysql"                 # LC_CUSTOMER_SOURCE: mysql | mock
    host: str = "127.0.0.1"               # LC_MYSQL_HOST
    port: int = 3306                      # LC_MYSQL_PORT
    user: str = "root"                    # LC_MYSQL_USER
    password: str = ""                    # LC_MYSQL_PASSWORD
    database: str = "lc_recommend"        # LC_MYSQL_DATABASE
    charset: str = "utf8mb4"
    connect_timeout: int = 5
    cache_ttl: float = 30.0               # 档案/行为的进程内缓存秒数 (0=不缓存)

    @classmethod
    def from_env(cls) -> "CustomerDBConfig":
        return cls(
            source=_env("LC_CUSTOMER_SOURCE", "mysql").strip().lower() or "mysql",
            host=_env("LC_MYSQL_HOST", "127.0.0.1"),
            port=_env_int("LC_MYSQL_PORT", 3306),
            user=_env("LC_MYSQL_USER", "root"),
            password=_env("LC_MYSQL_PASSWORD"),
            database=_env("LC_MYSQL_DATABASE", "lc_recommend"),
            charset=_env("LC_MYSQL_CHARSET", "utf8mb4"),
            connect_timeout=_env_int("LC_MYSQL_CONNECT_TIMEOUT", 5),
            cache_ttl=_env_float("LC_MYSQL_CACHE_TTL", 30.0),
        )

    @property
    def has_password(self) -> bool:
        return bool(self.password)

    def describe(self) -> Dict:
        """安全摘要 — **绝不回显 password 本身**."""
        return {
            "source":   self.source,
            "host":     self.host,
            "port":     self.port,
            "user":     self.user,
            "database": self.database,
            "password": "已配置" if self.password else "(未配置)",
            "cache_ttl": self.cache_ttl,
        }


# 登录认证 (理财经理)                             #
#: 回环地址的几种写法 —— "只在本机可达吗"这类判断共用一份
_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


def _default_cookie_secure() -> bool:
    """未显式配 ``LC_AUTH_COOKIE_SECURE`` 时的默认值 —— **跟随监听地址**.
    """
    host = (os.environ.get("LC_HOST") or "127.0.0.1").strip()
    return host not in _LOOPBACK_HOSTS


@dataclass
class AuthConfig:
    """理财经理登录认证配置
    安全默认
        ``enabled`` 默认 True
    """
    enabled: bool = True                 # LC_AUTH_ENABLED (生产必须为 1)
    # 签名密钥。空 = 自动生成并落盘到 ``secret_file`` (0600), 生产应走密钥管理
    secret: str = ""                     # LC_AUTH_SECRET
    secret_file: str = ""                # LC_AUTH_SECRET_FILE, 默认 data/.auth_secret
    token_ttl_hours: float = 12.0        # LC_AUTH_TTL_HOURS — 登录态有效期
    cookie_name: str = "lc_sid"          # LC_AUTH_COOKIE_NAME
    cookie_secure: bool = field(default_factory=_default_cookie_secure)
    # ---- 账号库 ---- #
    store: str = "auto"                  # LC_AUTH_STORE: auto | mysql | local
    managers_file: str = ""              # LC_AUTH_MANAGERS_FILE, 默认 data/managers.json
    # LC_AUTH_AUTO_SEED — 本地账号库为空时是否自动播种演示账号。
    # **默认 False (fail-closed)**: 想自动建演示账号必须显式写 LC_AUTH_AUTO_SEED=1
    auto_seed: bool = False
    # LC_AUTH_DEFAULT_PASSWORD — 仅播种时用; 留空则每次随机生成一个临时口令
    # (只打一次日志, 源码/文档里不留任何可复用凭据)。
    default_password: str = ""
    # 登出撤销名单 (jti 黑名单) 的落盘文件。空 = 纯内存, 重启后
    # "已登出"的 token 在 TTL 内又能用。默认 data/auth_denylist.json,
    # 由 api/server.py 兜底补全。
    denylist_file: str = ""              # LC_AUTH_DENYLIST_FILE
    # ---- 暴力破解防护 ---- #
    max_login_fail: int = 5              # LC_AUTH_MAX_FAIL — 连续失败几次后锁定
    lock_seconds: int = 300              # LC_AUTH_LOCK_SECONDS — 锁定时长(秒)
    # ---- 跨域白名单 ---- #
    # 空 = 只允许同源 (静态资源由本服务提供, 同源部署根本不需要 CORS)。
    # **绝不允许 "*"** —— 配合 allow_credentials 等于对全网开放。
    cors_origins: List[str] = field(default_factory=list)   # LC_CORS_ORIGINS
    # 由网关/SSO 注入可信身份头时的头名 (如 "X-Auth-User")。
    # 配了它就信任该头 —— **前提是服务只能被网关访问**, 否则等于没有认证。
    trusted_header: str = ""             # LC_AUTH_TRUSTED_HEADER
    # 可信反向代理白名单 (LC_AUTH_TRUSTED_PROXIES, 逗号分隔)。
    # 支持精确 IP / CIDR (`10.0.0.0/8`) / 前缀 (`10.0.0.`)。
    #
    # **只有来自这些地址的请求, 才采信它带来的 X-Forwarded-For**;
    # 留空 (默认) = 完全不采信 XFF, 一律用 TCP 对端地址。
    trusted_proxies: List[str] = field(default_factory=list)

    @classmethod
    def from_env(cls) -> "AuthConfig":
        return cls(
            enabled=_env_flag("LC_AUTH_ENABLED", True),
            secret=_env("LC_AUTH_SECRET"),
            secret_file=_env("LC_AUTH_SECRET_FILE"),
            token_ttl_hours=_env_float("LC_AUTH_TTL_HOURS", 12.0),
            cookie_name=_env("LC_AUTH_COOKIE_NAME", "lc_sid").strip() or "lc_sid",
            cookie_secure=_env_flag("LC_AUTH_COOKIE_SECURE", _default_cookie_secure()),
            store=_env("LC_AUTH_STORE", "auto").strip().lower() or "auto",
            managers_file=_env("LC_AUTH_MANAGERS_FILE"),
            # 默认 False —— 与 dataclass 字段一致, 别让"没配 .env"变成"自动建管理员"
            auto_seed=_env_flag("LC_AUTH_AUTO_SEED", False),
            default_password=_env("LC_AUTH_DEFAULT_PASSWORD"),
            denylist_file=_env("LC_AUTH_DENYLIST_FILE"),
            max_login_fail=_env_int("LC_AUTH_MAX_FAIL", 5),
            lock_seconds=_env_int("LC_AUTH_LOCK_SECONDS", 300),
            cors_origins=[s.strip() for s in _env("LC_CORS_ORIGINS").split(",") if s.strip()],
            trusted_header=_env("LC_AUTH_TRUSTED_HEADER").strip(),
            trusted_proxies=[s.strip() for s in
                             _env("LC_AUTH_TRUSTED_PROXIES").split(",") if s.strip()],
        )

    def describe(self) -> Dict:
        """安全摘要 — **绝不回显 secret / 默认口令本身**."""
        return {
            "enabled": self.enabled,
            "secret": "已配置" if self.secret else "(自动生成/落盘)",
            "token_ttl_hours": self.token_ttl_hours,
            "store": self.store,
            "auto_seed": self.auto_seed,
            "cors_origins": list(self.cors_origins) or ["(仅同源)"],
            "cookie_secure": self.cookie_secure,
            "trusted_header": self.trusted_header or "(未启用)",
            "trusted_proxies": list(self.trusted_proxies) or ["(不采信 X-Forwarded-For)"],
        }


# 限流与成本控制                                                                #
@dataclass
class RateLimitConfig:
    """限流 / 并发闸门 / 成本预算
    """
    enabled: bool = True                 # LC_RATELIMIT_ENABLED
    per_user_per_minute: int = 120       # 通用 API: 每位经理每分钟请求数
    recommend_per_user_per_minute: int = 6
    recommend_global_per_minute: int = 60
    recommend_max_concurrency: int = 8   # 同时执行的推荐数上限
    recommend_acquire_timeout: float = 5.0   # 等闸门的最长秒数, 超时 429
    # 推荐结果缓存 —— 同客户+同问题+同画像指纹+同产品库版本 直接复用, 不再计费
    recommend_cache_ttl: float = 300.0
    recommend_cache_max: int = 200
    # LLM 日预算 (chat 调用次数)。0 = 不限。超预算拒绝新推荐并告警。
    llm_daily_budget: int = 20000

    @classmethod
    def from_env(cls) -> "RateLimitConfig":
        return cls(
            enabled=_env_flag("LC_RATELIMIT_ENABLED", True),
            per_user_per_minute=_env_int("LC_RL_USER_PER_MIN", 120),
            recommend_per_user_per_minute=_env_int("LC_RL_RECOMMEND_USER_PER_MIN", 6),
            recommend_global_per_minute=_env_int("LC_RL_RECOMMEND_GLOBAL_PER_MIN", 60),
            recommend_max_concurrency=_env_int("LC_REC_RECOMMEND_MAX_CONCURRENCY", 8),
            recommend_acquire_timeout=_env_float("LC_REC_RECOMMEND_ACQUIRE_TIMEOUT", 5.0),
            recommend_cache_ttl=_env_float("LC_REC_RECOMMEND_CACHE_TTL", 300.0),
            recommend_cache_max=_env_int("LC_REC_RECOMMEND_CACHE_MAX", 200),
            llm_daily_budget=_env_int("LC_LLM_DAILY_BUDGET", 20000),
        )

    def describe(self) -> Dict:
        return {
            "enabled": self.enabled,
            "user_per_minute": self.per_user_per_minute,
            "recommend_user_per_minute": self.recommend_per_user_per_minute,
            "recommend_global_per_minute": self.recommend_global_per_minute,
            "recommend_max_concurrency": self.recommend_max_concurrency,
            "recommend_cache_ttl": self.recommend_cache_ttl,
            "llm_daily_budget": self.llm_daily_budget or "(不限)",
        }


@dataclass
class RecommendConfig:
    """推荐参数配置 — 把原先写死在装配层的权重 / 阈值 / 资源上限集中到这里

    环境变量 (均可选, 不设走默认):
        LC_RECOMMEND_TOP_K / LC_RECOMMEND_RECALL_K / LC_RECOMMEND_SIM_THRESHOLD
        LC_RECOMMEND_VOTE_WEIGHTS     "base=0.4&intent=0.3&behavior=0.3"
        LC_RECOMMEND_CHANNEL_WEIGHTS  "semantic=0.4&graph=0.25&rule=0.15&personalized=0.2"
        LC_RECOMMEND_SESSION_MAX      state.sessions 最多保留多少条推荐结果
        LC_RECOMMEND_LOG_MAX          rule_engine._execution_log 最多保留多少条
        LC_RECOMMEND_TIMEOUT          端到端超时秒数, 超时返回降级结果
    """
    top_k: int = 5                      # 最终推荐数量
    recall_k: int = 20                  # 召回数量
    similarity_threshold: float = 0.7   # 语义相似度阈值
    # 风险评估三方投票权重 (base/intent/behavior 之和应为 1.0)
    vote_weights: Dict[str, float] = field(default_factory=lambda: {
        "base": 0.40, "intent": 0.30, "behavior": 0.30,
    })
    # 四路召回通道权重 (semantic/graph/rule/personalized 之和应为 1.0)
    channel_weights: Dict[str, float] = field(default_factory=lambda: {
        "semantic": 0.40, "graph": 0.25, "rule": 0.15, "personalized": 0.20,
    })
    # 运行时资源上限 — 防止长跑进程内存只增不减 (CODE_REVIEW P2-? 内存泄漏)
    session_max: int = 500              # state.sessions 最多保留多少条推荐结果
    execution_log_max: int = 2000       # rule_engine._execution_log 最多保留多少条
    recommend_timeout: float = 300.0

    @classmethod
    def from_env(cls) -> "RecommendConfig":
        return cls(
            top_k=_env_int("LC_RECOMMEND_TOP_K", 5),
            recall_k=_env_int("LC_RECOMMEND_RECALL_K", 20),
            similarity_threshold=_env_float("LC_RECOMMEND_SIM_THRESHOLD", 0.7),
            vote_weights=_env_weights("LC_RECOMMEND_VOTE_WEIGHTS",
                                      {"base": 0.40, "intent": 0.30, "behavior": 0.30}),
            channel_weights=_env_weights("LC_RECOMMEND_CHANNEL_WEIGHTS",
                                         {"semantic": 0.40, "graph": 0.25,
                                          "rule": 0.15, "personalized": 0.20}),
            session_max=_env_int("LC_RECOMMEND_SESSION_MAX", 500),
            execution_log_max=_env_int("LC_RECOMMEND_LOG_MAX", 2000),
            # ⚠️ 这里的默认值**必须与上面 dataclass 字段的默认值一致** (都是 300)。
            recommend_timeout=_env_float("LC_RECOMMEND_TIMEOUT", 300.0),
        )

    def describe(self) -> Dict:
        return {
            "top_k": self.top_k, "recall_k": self.recall_k,
            "similarity_threshold": self.similarity_threshold,
            "vote_weights": dict(self.vote_weights),
            "channel_weights": dict(self.channel_weights),
            "session_max": self.session_max,
            "execution_log_max": self.execution_log_max,
            "recommend_timeout": self.recommend_timeout,
        }


@dataclass
class SystemConfig:
    """系统总配置"""
    # 必须走 from_env() —— 否则用户在 .env / 环境变量里配的模型名、base_url、
    # API Key 会被**静默忽略**, 表现为"配了真 key 却一直跑 mock".
    llm: LLMConfig = field(default_factory=lambda: LLMConfig.from_env())
    risk: RiskConfig = field(default_factory=RiskConfig)
    # 客户域数据库 (客户档案 / 投资目标 / 持仓 / 行为事件)
    customer_db: CustomerDBConfig = field(
        default_factory=lambda: CustomerDBConfig.from_env())
    product_system: "ProductSystemConfig" = field(
        default_factory=lambda: ProductSystemConfig.from_env())
    market_index: "MarketIndexConfig" = field(
        default_factory=lambda: MarketIndexConfig.from_env())
    # 推荐参数 (权重 / 阈值 / 资源上限 / 超时)
    recommend: "RecommendConfig" = field(
        default_factory=lambda: RecommendConfig.from_env())
    # 登录认证 / 跨域白名单 — 见 AuthConfig 的"为什么要有它"
    auth: "AuthConfig" = field(default_factory=lambda: AuthConfig.from_env())
    # 合规规则库 (规则定义存 MySQL, 支持参数化编辑) — 见 RuleLibraryConfig
    rules: "RuleLibraryConfig" = field(
        default_factory=lambda: RuleLibraryConfig.from_env())
    # 限流 / 并发闸门 / LLM 成本预算 — 见 RateLimitConfig
    rate_limit: "RateLimitConfig" = field(
        default_factory=lambda: RateLimitConfig.from_env())
    market_update_interval: int = 300  # 市场数据更新间隔(秒)
    compliance_check_interval: int = 3600  # 合规规则检查间隔(秒)
    audit_file: str = field(default_factory=lambda: _env("LC_AUDIT_FILE"))


def _env(name: str, default: str = "") -> str:
    """读环境变量 (空字符串视同未设置)."""
    v = os.environ.get(name)
    return default if v is None or v == "" else v


def _first_env(*names: str, default: str = "") -> str:
    """按顺序返回第一个非空环境变量"""
    for n in names:
        v = os.environ.get(n)
        if v:
            return v
    return default


def _env_flag(name: str, default: bool = False) -> bool:
    v = os.environ.get(name)
    if v is None or v == "":
        return default
    return v.strip().lower() not in ("0", "false", "no", "off")


def _env_int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)))
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(_env(name, str(default)))
    except ValueError:
        return default


def _env_kv(name: str) -> Dict[str, str]:
    """解析 "k1=v1&k2=v2" 形式的环境变量."""
    out: Dict[str, str] = {}
    for part in _env(name).split("&"):
        if "=" in part:
            k, v = part.split("=", 1)
            if k.strip():
                out[k.strip()] = v.strip()
    return out


def _env_weights(name: str, default: Dict[str, float]) -> Dict[str, float]:
    raw = _env_kv(name)
    if not raw:
        return dict(default)
    out: Dict[str, float] = {}
    for k, v in raw.items():
        try:
            out[k] = float(v)
        except ValueError:
            return dict(default)
    return out or dict(default)


# 产品系统接口 (每日同步产品库的数据来源)                                        #
@dataclass
class ProductSystemConfig:
    """产品系统接口配置.

    ``provider`` 决定用哪种取数方式:
        http  —— 通用 REST 客户端 (接口开通后用这个)
        file  —— 本地文件 (xlsx/csv/json), 接口没通时的过渡方案
        mock  —— 假数据, 联调/单测用

    接口字段 (base_url / path / auth / records_path / 分页) 全部可配
    """
    enabled: bool = False                # 是否启用「服务内定时同步」
    provider: str = "file"               # http | file | mock

    # ---- http 模式 ---- #
    base_url: str = ""
    path: str = "/products"
    method: str = "GET"
    auth_type: str = "none"              # none | bearer | header | basic | query
    auth_token: str = ""
    auth_header: str = "Authorization"
    auth_query_key: str = "token"
    username: str = ""
    password: str = ""
    records_path: str = ""               # JSON 里记录数组的位置, 如 "data.list"
    page_param: str = "page"
    page_size_param: str = "page_size"
    page_size: int = 500
    max_pages: int = 200
    since_param: str = ""                # 增量拉取参数名; 空 = 全量
    timeout: float = 15.0
    retries: int = 2
    verify_ssl: bool = True
    extra_params: Dict[str, str] = field(default_factory=dict)
    extra_headers: Dict[str, str] = field(default_factory=dict)

    # ---- file 模式 ---- #
    file_path: str = ""
    file_sheet: str = ""

    # ---- 同步行为 ---- #
    interval_hours: int = 24             # 服务内定时同步间隔 (小时)
    run_at_hour: int = 6                 # 每天几点跑 (0-23), 仅 interval=24 时生效
    sync_on_startup: bool = False        # 服务启动时先同步一次
    backup_keep: int = 14                # 产品库备份保留份数
    prune: bool = False                  # True=上游缺失即物理删除; False=下架
    dry_run: bool = False                # 演练模式: 只算不写

    @classmethod
    def from_env(cls) -> "ProductSystemConfig":
        return cls(
            enabled=_env_flag("LC_PS_ENABLED", False),
            provider=_env("LC_PS_PROVIDER", "file").lower(),
            base_url=_env("LC_PS_BASE_URL"),
            path=_env("LC_PS_PATH", "/products"),
            method=_env("LC_PS_METHOD", "GET").upper(),
            auth_type=_env("LC_PS_AUTH_TYPE", "none").lower(),
            auth_token=_env("LC_PS_AUTH_TOKEN"),
            auth_header=_env("LC_PS_AUTH_HEADER", "Authorization"),
            auth_query_key=_env("LC_PS_AUTH_QUERY_KEY", "token"),
            username=_env("LC_PS_USERNAME"),
            password=_env("LC_PS_PASSWORD"),
            records_path=_env("LC_PS_RECORDS_PATH"),
            page_param=_env("LC_PS_PAGE_PARAM", "page"),
            page_size_param=_env("LC_PS_PAGE_SIZE_PARAM", "page_size"),
            page_size=_env_int("LC_PS_PAGE_SIZE", 500),
            max_pages=_env_int("LC_PS_MAX_PAGES", 200),
            since_param=_env("LC_PS_SINCE_PARAM"),
            timeout=_env_float("LC_PS_TIMEOUT", 15.0),
            retries=_env_int("LC_PS_RETRIES", 2),
            verify_ssl=_env_flag("LC_PS_VERIFY_SSL", True),
            extra_params=_env_kv("LC_PS_EXTRA_PARAMS"),
            extra_headers=_env_kv("LC_PS_EXTRA_HEADERS"),
            file_path=_env("LC_PS_FILE_PATH"),
            file_sheet=_env("LC_PS_FILE_SHEET", ""),
            interval_hours=_env_int("LC_PS_INTERVAL_HOURS", 24),
            run_at_hour=_env_int("LC_PS_RUN_AT_HOUR", 6),
            sync_on_startup=_env_flag("LC_PS_SYNC_ON_STARTUP", False),
            backup_keep=_env_int("LC_PS_BACKUP_KEEP", 14),
            prune=_env_flag("LC_PS_PRUNE", False),
            dry_run=_env_flag("LC_PS_DRY_RUN", False),
        )

    def in_place_mode(self) -> bool:
        """本地编辑器场景: 产品系统就是同一台机器上的一个文件."""
        return self.provider == "file" and bool(self.file_path)

    def describe(self) -> Dict:
        return {
            "enabled": self.enabled, "provider": self.provider,
            "interval_hours": self.interval_hours, "run_at_hour": self.run_at_hour,
            "prune": self.prune, "dry_run": self.dry_run,
            "sync_on_startup": self.sync_on_startup,
            "base_url": self.base_url or "(未配置)",
            "path": self.path, "auth_type": self.auth_type,
            "records_path": self.records_path or "(自动探测)",
            "file_path": self.file_path or "(未配置)",
        }


# 市场指数数据源                                                                #
@dataclass
class MarketIndexConfig:
    """市场指数行情配置.

    provider:
        auto      —— 按 tencent → sina → local 顺序自动降级 (生产建议)
        tencent   —— 腾讯行情 (qt.gtimg.cn, 无需 key)
        sina      —— 新浪行情 (hq.sinajs.cn, 无需 key)
        akshare   —— akshare 库 (需 pip install akshare)
        local     —— 只用本地快照, 不联网

    offline 环境下会**自动降级**到上一次成功的本地缓存, 再不行才用内置快照,
    且返回值里的 ``source`` 字段会如实标注数据来自哪里, 前端据此展示来源标签.
    """
    provider: str = "auto"
    offline: bool = False            # True = 强制不联网 (演示/离线环境)
    quote_ttl: int = 60              # 报价缓存有效期 (秒)
    kline_ttl: int = 6 * 3600        # 日线缓存有效期 (秒)
    timeout: float = 6.0
    retries: int = 1
    cache_file: str = ""             # 默认 data/market_indices_cache.json
    # 展示哪些指数 (code → 是否展示), 直接对应 market_index.INDEX_UNIVERSE
    symbols: List[str] = field(default_factory=list)

    @classmethod
    def from_env(cls) -> "MarketIndexConfig":
        syms = _env("LC_INDEX_SYMBOLS")
        return cls(
            provider=_env("LC_INDEX_PROVIDER", "auto").lower(),
            offline=_env_flag("LC_INDEX_OFFLINE", False),
            quote_ttl=_env_int("LC_INDEX_QUOTE_TTL", 60),
            kline_ttl=_env_int("LC_INDEX_KLINE_TTL", 6 * 3600),
            timeout=_env_float("LC_INDEX_TIMEOUT", 6.0),
            retries=_env_int("LC_INDEX_RETRIES", 1),
            cache_file=_env("LC_INDEX_CACHE_FILE", ""),
            symbols=[s.strip() for s in syms.split(",") if s.strip()] if syms else [],
        )

    def describe(self) -> Dict:
        return {
            "provider": self.provider, "offline": self.offline,
            "quote_ttl": self.quote_ttl, "kline_ttl": self.kline_ttl,
            "timeout": self.timeout,
        }


# 启动自检                                                                      #
def validate_config(cfg: Optional[SystemConfig] = None) -> List[Tuple[str, str]]:
    """启动自检"""
    cfg = cfg or SystemConfig()
    out: List[Tuple[str, str]] = []

    auth, db, llm = cfg.auth, cfg.customer_db, cfg.llm
    pwd = (getattr(db, "password", "") or "").strip()

    # 客户源
    if str(getattr(db, "source", "mysql")).lower() == "mysql" and not pwd:
        out.append((
            "error",
            "LC_CUSTOMER_SOURCE=mysql 但 LC_MYSQL_PASSWORD 为空 —— 会尝试以 "
            "root@localhost 空口令连接, 若目标库允许就会静默连到一个**可能不是你要的**"
            "库。请填真实口令。"))
    if str(getattr(db, "source", "mysql")).lower() == "mock":
        out.append((
            "warning",
            "LC_CUSTOMER_SOURCE=mock —— 客户档案/持仓用的是内置演示数据, "
            "推荐结果**不能对真实客户使用**。生产请设为 mysql。"))

    # 认证
    if not auth.enabled:
        out.append((
            "error",
            "LC_AUTH_ENABLED=0 —— 任何人都能读取全部客户数据。仅限本机排障。"))
    if str(getattr(auth, "store", "auto")).lower() == "mysql" and not pwd:
        out.append((
            "error",
            "LC_AUTH_STORE=mysql 但 LC_MYSQL_PASSWORD 为空 —— 账号库是 fail-closed 的, "
            "连不上会直接让服务起不来; 请先确认连库凭据。"))

    host = (os.environ.get("LC_HOST") or "127.0.0.1").strip()
    tls_terminated = _env_flag("LC_AUTH_TLS_TERMINATED", False)
    if not auth.cookie_secure and (tls_terminated or host not in _LOOPBACK_HOSTS):
        out.append((
            "error",
            f"检测到对外提供 HTTPS 服务 (TLS 终结={tls_terminated}, 监听={host}) 但 "
            "LC_AUTH_COOKIE_SECURE=0 —— 会话 Cookie 会跟着明文 HTTP 子请求一起发出, "
            "任何可监听链路都能截获它 (TTL 内可完全冒充该经理)。请置 1。"))
    if auth.trusted_header and not auth.trusted_proxies:
        out.append((
            "error",
            f"LC_AUTH_TRUSTED_HEADER={auth.trusted_header} 已启用, 但 "
            "LC_AUTH_TRUSTED_PROXIES 为空 —— 可信身份头只接受来自白名单代理的请求"
            "(否则任何人加一个该头就能冒充管理员), 白名单为空时它一律不被采信。"
            "请把网关地址写进 LC_AUTH_TRUSTED_PROXIES。"))

    # LLM
    if getattr(llm, "enabled", False) and not (llm.api_key or "").strip():
        out.append((
            "error",
            "LC_LLM_ENABLED=1 但没配 API Key (LC_LLM_API_KEY / DASHSCOPE_API_KEY / "
            "OPENAI_API_KEY) —— 话术会由内置模板生成, 界面只多一个'降级'角标, "
            "很容易被当成真模型输出。"))
    if getattr(llm, "enabled", False) and not getattr(llm, "embed_dim", 0):
        out.append((
            "warning",
            "启用了真实 LLM 但未设 LC_LLM_EMBED_DIM —— 一旦某批嵌入失败回退到本地"
            "哈希向量, 维度会与库里已有向量不一致 (1536 vs 1024), 相似度计算直接报错。"
            "建议显式设为服务商的嵌入维度 (通义千问 text-embedding-v3/v4 = 1024)。"))

    if getattr(llm, "enabled", False):
        floor = float(getattr(llm, "timeout", 30) or 30) * 7
        rec_timeout = float(getattr(cfg.recommend, "recommend_timeout", 0) or 0)
        if rec_timeout and rec_timeout < floor:
            out.append((
                "error" if strict_config_enabled() else "warning",
                f"LC_RECOMMEND_TIMEOUT={rec_timeout:.0f}s 小于"
                f"「单次 LLM 超时 {llm.timeout}s × 7 次调用」= {floor:.0f}s —— "
                f"模型稍慢就会**必然**超时。建议 ≥ {floor:.0f}s。"))

    return out


def strict_config_enabled() -> bool:
    """``LC_STRICT_CONFIG=1`` 时把自检里的 error 当致命错误 (拒绝启动).
    本机演示/单测保持默认关闭。
    """
    return _env_flag("LC_STRICT_CONFIG", False)