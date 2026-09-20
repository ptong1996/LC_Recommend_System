"""API 层 — FastAPI 应用工厂 + 全局编排器单例.

环境变量:
    LC_USE_REAL_LLM    1/0        默认 0, 设 1 启用 OpenAI
    OPENAI_API_KEY     ...        OpenAI 密钥 (启用真实 LLM 时必需)
    OPENAI_BASE_URL    https://api.openai.com/v1
    LC_USE_CHROMA      1/0        默认 0 (走 InMemory), 设 1 启用 Chroma 持久化
    LC_VECTOR_DIR      ./vector_db
    LC_PRODUCTS_JSON   data/products.json   本地产品库路径
    LC_PORT            8765

数据来源 (v0.5 起为**纯本地**):
    LocalJSONDataSource  →  本地 JSON 知识库 (data/products.json)
    HybridDataSource     →  本地缓存 + 用户/行为数据委托 (不再联网)

产品库更新 (v0.7):
    产品库由 tools/product_sync.py 从产品系统每日同步, 或由
    scripts/build_product_library.py 从 Excel 建库. 服务端不重启也能生效:
      · tools/catalog_manager.CatalogManager 负责"产品库变了 → 重建 KG/向量库";
      · 每个 /api 请求前会做一次 stat 检查 (ensure_fresh), 发现文件被改就自动刷新.

市场指数来自 tools/market_index.py —— 真实行情 (腾讯/新浪), 带缓存与降级.
"""
from __future__ import annotations

import logging
import os
import sys
import threading
from contextlib import asynccontextmanager
from typing import Optional

# 让应用既能独立运行也能被作为模块导入
_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = os.path.dirname(_THIS_DIR)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

# 默认产品库用绝对路径 — 不依赖当前工作目录.
os.environ.setdefault("LC_PRODUCTS_JSON", os.path.join(_PROJECT_ROOT, "data", "products.json"))

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
# 把同步阻塞的重活搬离事件循环 —— 见 _catalog_freshness 中间件与 routes.products_import
from starlette.concurrency import run_in_threadpool

from config import SystemConfig
from version import VERSION_LINE, __version__
from tools.env_loader import load_env
from tools.llm_client import BaseLLMClient, build_llm_client
from tools.vector_store import (
    InMemoryVectorStore, ChromaVectorStore, BaseVectorStore,
)
from tools.rule_engine import RuleEngine, create_default_rules
from tools.rule_store import (RULE_SOURCE_BUILTIN, MySQLRuleStore, reload_into)
from tools.local_data_source import LocalJSONDataSource
from tools.hybrid_data_source import HybridDataSource
from tools.mysql_data_source import build_customer_source
from tools.kg_builder import build_static_kg
from tools.catalog_manager import CatalogManager
from tools.audit import AdminAudit
from tools.auth import (Authenticator, LoginThrottle, TokenCodec,
                        build_manager_store, resolve_secret)
from tools.rate_limit import (ConcurrencyGate, DailyBudget, ProviderCallBudget,
                              RateLimiter, TTLCache)

from models.knowledge_graph import KnowledgeGraph
from models.behavior import BehaviorTracker
from agents.intent_agent import IntentAgent
from agents.risk_agent import RiskAgent
from agents.matching_agent import MatchingAgent
from agents.compliance_agent import ComplianceAgent
from agents.portfolio_agent import PortfolioAgent
from engine.generator import RecommendationGenerator
from orchestrator import (
    RecommendationOrchestrator, AGENT_INSTITUTIONS,
)

log = logging.getLogger("lc_recommend_system.api")

# 读项目根 .env (幂等; pytest 进程里会自动跳过, 见 tools/env_loader)
# 放在模块级是最早的时机 —— 下面所有 _env_flag / SystemConfig() / OpenAIClient()
# 都在它之后执行, 所以 .env 里的模型配置一定生效.
load_env()

# 版本号唯一来源是项目根的 version.py — 这里不再硬编码, 避免与包根 __version__ 打架
APP_VERSION = __version__


def _env_flag(name: str, default: bool = False) -> bool:
    return os.environ.get(name, "1" if default else "0") not in ("0", "false", "")


# 单例 — 整个进程共享同一份编排器                                                  #
class AppState:
    orchestrator:        RecommendationOrchestrator
    kg:                  KnowledgeGraph
    vector_store:        BaseVectorStore
    data_source:         HybridDataSource
    rule_engine:         RuleEngine
    llm_client:          BaseLLMClient
    config:              SystemConfig
    sessions:            dict
    runtime_mode:        dict      # 标记当前为 mock/real, 便于前端展示
    behavior_tracker:    BehaviorTracker
    catalog:             CatalogManager
    # v0.9.0 — 安全与过载治理
    auth:                Authenticator       # 登录身份 / 账号库
    limiter:             RateLimiter         # 频率限流 (按经理 + 全局)
    recommend_gate:      ConcurrencyGate     # 推荐并发闸门
    recommend_cache:     TTLCache            # 推荐结果复用 (避免重复计费)
    product_cache:       TTLCache            # 产品列表过滤+排序结果
    audit:               AdminAudit          # 管理操作留痕


def create_app() -> FastAPI:
    state = AppState()
    # CORS 白名单必须在 add_middleware 之前就知道, 而中间件要早于 lifespan 装配,
    # 所以在建 app 时先把配置读一次 (与 lifespan 里 SystemConfig() 同源同值).
    boot_config = SystemConfig()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        _warn_if_multi_worker()
        _hold_singleton_lock()
        # 启动重活 (向量库灌库 / 规则加载 / KG 构建) 同步执行 —— lifespan 阶段没有并发请求,
        # 阻塞事件循环是无害的; 包进 run_in_threadpool 反而在 TestClient 的同步 lifespan
        # 上下文里会死等线程池, 实测导致 pytest 卡死。保持同步最稳。
        _init_components(state, boot_config)
        log.info(
            "API 启动完成 (mode=%s) — KG %d 节点, 向量库 %d 产品, LLM=%s, catalog=%s, "
            "账号库=%s, 认证=%s",
            state.runtime_mode["vector_store"],
            len(state.kg.nodes),
            state.vector_store.size,
            state.runtime_mode["llm"],
            state.runtime_mode.get("catalog_version"),
            state.runtime_mode.get("auth_store"),
            "开启" if state.auth.enabled else "**已关闭(危险)**",
        )
        if not state.auth.enabled:
            log.warning("=" * 72)
            log.warning("认证已被显式关闭 (LC_AUTH_ENABLED=0) —— 任何人都能读取全部客户数据。")
            log.warning("此状态仅用于本机排障, 生产环境必须保持认证开启。")
            log.warning("=" * 72)
        state.catalog.start_scheduler()
        yield
        state.catalog.stop_scheduler()
        log.info("API 关闭")

    app = FastAPI(
        title="LC Recommend System API",
        description=f"{VERSION_LINE} - 产品经理工作台: 产品库可同步 / 真实市场指数 / "
                    f"客户查询 / 知识图谱 / 多周期业绩",
        version=APP_VERSION,
        lifespan=lifespan,
    )

    # CORS — **白名单, 绝不通配**
    # 此前是 allow_origins=["*"] + allow_credentials=True。Starlette 在
    # allow_credentials=True 时会把 Access-Control-Allow-Origin 回显成请求方
    # 的 Origin —— 等于对全网开放: 任意网站都能跨域读取本服务的客户数据
    # (实测 Origin: https://evil.example.com 会被回显, 且响应体含客户姓名)。
    # 现在的默认值是**空列表 = 只允许同源**: 前端静态资源由本服务提供, 同源部署
    # 根本不需要 CORS。真要跨域, 用 LC_CORS_ORIGINS 显式列出来。
    #
    # allow_credentials 跟着白名单走 —— 不能恒为 True:
    # Starlette 的 ``simple_headers`` 是**无条件**塞进每个简单请求(无预检的 GET)
    # 响应的, 与"这个 Origin 准不准"无关。于是实测出现"ACAO 没有、但
    # Access-Control-Allow-Credentials: true 照发"的组合 —— 浏览器不会因此放行,
    # 但这是错的信号 (等于宣称"我支持带凭据跨域"), 任何安全扫描都会报。
    # 同源请求带 Cookie 本来就不需要 CORS 头, 所以没白名单就别声明支持凭据。
    cors_origins = list(boot_config.auth.cors_origins)
    if cors_origins:
        log.info("CORS 白名单: %s (允许带凭据)", ", ".join(cors_origins))
    else:
        log.info("CORS: 未配置白名单 — 不发任何 CORS 头, 只允许同源访问 (推荐的生产形态)")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=bool(cors_origins),   # 没白名单就不声明支持凭据
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Requested-With"],
        expose_headers=["Retry-After"],
        max_age=600,
    )

    app.state.lc = state
    app.state.lc.sessions = {}

    from api.routes import (admin_router, public_router, router,
                            rule_admin_router)
    from api.routes_auth import router as auth_router
    # 公开: /api/health 探针 + /api/auth/login (没它就登不进来)
    app.include_router(public_router, prefix="/api")
    app.include_router(auth_router, prefix="/api")
    # 受保护: 其余全部业务接口
    app.include_router(router, prefix="/api")
    app.include_router(admin_router, prefix="/api")
    # 规则库编辑: 需 can_manage_rules (与产品库管理权分开, 见 api/deps.py)
    app.include_router(rule_admin_router, prefix="/api")

    # 前端资源（HTML/CSS/JS）每次都强制重新拉取 — 避免前端改了但浏览器缓存看不到
    @app.middleware("http")
    async def _no_cache_static(request, call_next):
        response = await call_next(request)
        path = request.url.path
        if path == "/" or path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
        return response

    # /api/ 的 GET 响应统一加 "private, no-cache": 含认证态的 JSON 不能被代理/浏览器
    # 长期缓存 (否则可能把上一个经理的响应喂给另一个人); no-cache 仍允许按需重校验。
    @app.middleware("http")
    async def _no_cache_api(request, call_next):
        response = await call_next(request)
        if request.url.path.startswith("/api/") and request.method == "GET":
            response.headers["Cache-Control"] = "private, no-cache"
        return response

    # 产品库自愈检查的并发闸门 —— 同一时刻只允许一个请求去做"检查 + 可能的全量重建".
    #
    # 为什么必须有这把锁 (2026-09-17 生产审查 P0-1):
    #   ensure_fresh() 的**廉价路径**只是一次 stat() (tools/local_data_source.py),
    #   但它命中变化后会走 reload() → _reindex() → 对 147 只产品做分批 embedding
    #   (15 次网络调用, 数十秒) + 重建知识图谱, 且全程持 CatalogManager 的锁.
    #   若只是把它扔进线程池, 20 个并发请求就会各占一个线程去排队等那把锁 ——
    #   线程池 (默认 40) 被抽干后连 /api/auth/login 都拿不到线程, 全站照样假死.
    #   用**非阻塞**抢锁: 拿不到就说明刷新正在进行, 本次请求直接跳过检查用当前
    #   缓存服务 (下次请求再 stat). 检查是幂等的, 跳过不会漏掉任何变化.
    catalog_refresh_guard = threading.Lock()

    @app.middleware("http")
    async def _catalog_freshness(request, call_next):
        """产品库被外部改动 (定时同步/CLI/手工编辑) 后自动刷新, 无需重启服务.

        常规情况只是一次 stat(), 开销可忽略; 真的变了才会走完整刷新链.
        **必须** await run_in_threadpool: 这段是同步阻塞代码, 直接在事件循环里
        跑会在"文件被改后的第一个请求"上冻结全站数十秒~数分钟 (含登录接口),
        而且触发条件根本不需要攻击者 —— 每日定时同步改一次文件就够了.
        """
        path = request.url.path
        if path.startswith("/api/") and path != "/api/health":
            cm = getattr(request.app.state, "catalog", None)
            if cm is not None and catalog_refresh_guard.acquire(blocking=False):
                try:
                    await run_in_threadpool(cm.ensure_fresh)
                except Exception:                        # noqa: BLE001 — 不能拖垮请求
                    log.exception("产品库自动刷新失败 (继续用当前缓存服务)")
                finally:
                    catalog_refresh_guard.release()
        return await call_next(request)

    web_dir = os.path.join(_PROJECT_ROOT, "web")
    if os.path.isdir(web_dir):
        app.mount("/static", StaticFiles(directory=web_dir), name="static")

        @app.get("/")
        async def index():
            return FileResponse(os.path.join(web_dir, "index.html"))

    return app


def _vector_dim() -> Optional[int]:
    """向量维度: 显式配了 LC_LLM_EMBED_DIM 才返回数字, 否则 None = 自适应.

    为什么不再硬编码 256: 那个值是配合 mock 的 256 维哈希向量写的. 换真实
    embedding (通义千问 text-embedding-v4 = 1024 维) 之后, ChromaVectorStore.add
    会因维度不符直接 raise ValueError, 服务根本起不来.
    """
    raw = os.environ.get("LC_LLM_EMBED_DIM", "").strip()
    return int(raw) if raw.isdigit() and int(raw) > 0 else None


def _build_vector_store(state: AppState) -> tuple:
    """按环境变量选向量库实现 → (store, mode)."""
    dim = _vector_dim()
    use_chroma = _env_flag("LC_USE_CHROMA", False)
    if use_chroma:
        try:
            vector_dir = os.environ.get("LC_VECTOR_DIR", "./vector_db")
            store = ChromaVectorStore(persist_directory=vector_dir, dimension=dim)
            return store, "chroma"
        except ImportError as e:
            log.warning("ChromaVectorStore 不可用 — 回退到 InMemory (%s)", e)
            return InMemoryVectorStore(dimension=dim), "in-memory-fallback"
        except Exception as e:                    # noqa: BLE001
            # 包**装着**、但库建不起来: 目录不可写 / 磁盘满 / sqlite 损坏 /
            # 多进程争用 journal。这类错此前不接 —— 后果是**整个服务起不来**，
            # 明明退回内存库就能跑。降级必须显式告警：内存库每次重启都要重新
            # 嵌入全部产品，那是真花钱的。
            log.error(
                "ChromaVectorStore 初始化失败 — 本次回退到 InMemory。"
                "注意: 重启后会重新嵌入全部产品(可能产生调用费用)。原因: %s", e)
            # 实证过的一种失败: 进程被强杀 (SIGKILL / OOM / 容器被重建) 时, Chroma
            # 的 SQLite 会留下 hot journal (vector_db/chroma.sqlite3-journal), 下次
            # 启动报 "disk I/O error (code 2570)" 而打不开 —— 嵌入数据其实完好, 只是
            # SQLite 要先回滚那个 journal。日志里直接给恢复口令, 免得运维上来就删库重建。
            log.error("排查: 若 vector_db/ 下有 chroma.sqlite3-journal 残留 (强杀留下的), "
                      "把它移走再重启即可 —— 嵌入数据本身是好的, 不必重新嵌入。")
            return InMemoryVectorStore(dimension=dim), "in-memory-fallback"
    return InMemoryVectorStore(dimension=dim), "in-memory"


def _build_rule_store(state: AppState):
    """构造规则库 (``compliance_rule`` 表); 任何失败都返回 ``None`` → 用内置规则.

    **绝不让服务因为规则库起不来**: 与 ``_build_vector_store`` 的 Chroma 兜底、
    客户库的 ``mysql-fallback`` 同一套思路 —— 合规规则读不到, 就先用代码里的
    内置 5 条顶住, 并把 ``rule_source`` 标成降级让界面显式显示。

    连接工厂复用客户域那份 (``MySQLDataSource.connect``), 避免"客户库改了密码、
    规则库还连老库"这类漂移 —— 账号库也是这么做的。
    """
    cfg = getattr(state.config, "rules", None)
    source = str(getattr(cfg, "source", "mysql") or "mysql").strip().lower()
    if source == RULE_SOURCE_BUILTIN:
        log.warning("规则库已按配置关闭 (LC_RULE_SOURCE=builtin) — 只用内置 %d 条规则, "
                    "规则编辑接口调用时会返回 503",
                    len(create_default_rules()))
        return None
    customer = getattr(state, "customer_source", None)
    conn_factory = getattr(customer, "connect", None)
    if not callable(conn_factory):
        log.warning("客户数据源不提供数据库连接 (customer_source=%s) — "
                    "规则库不可用, 本次使用内置合规规则",
                    getattr(state, "runtime_mode", {}).get("customer_source"))
        return None
    return MySQLRuleStore(
        conn_factory,
        auto_create=bool(getattr(cfg, "auto_create", True)),
        seed_if_empty=bool(getattr(cfg, "seed_if_empty", True)),
    )


def _run_startup_selfcheck(cfg: SystemConfig) -> None:
    """启动配置自检 —— 把"配了但填错"的组合在启动时喊出来.

    2026-09-17 生产审查 P1-6: ``cp .env.example .env`` 之后服务能照常启动、
    照常监听, 但可能正跑着内置演示客户 + root 空口令连库。这类问题不会在任何
    接口上报错, 只能靠启动日志说清楚。

    默认只告警 (不影响本机演示); ``LC_STRICT_CONFIG=1`` 时 error 级直接拒绝启动。
    """
    from config import strict_config_enabled, validate_config
    findings = validate_config(cfg)
    if not findings:
        log.info("配置自检通过 — 未发现\"配了但填错\"的组合")
        return
    errors = [m for lv, m in findings if lv == "error"]
    for lv, m in findings:
        if lv == "error":
            log.error("配置自检 · %s", m)
        else:
            log.warning("配置自检 · %s", m)
    if errors:
        log.error("!" * 72)
        log.error("配置自检发现 %d 项**上线阻断级**问题 (见上方 ERROR)。"
                  "服务仍会照常启动 —— 要让它在配置错误时直接拒绝启动, "
                  "请设 LC_STRICT_CONFIG=1。", len(errors))
        log.error("!" * 72)
        if strict_config_enabled():
            raise RuntimeError(
                f"配置自检未通过 ({len(errors)} 项 ERROR), 且 LC_STRICT_CONFIG=1 "
                f"已启用 → 拒绝启动")


def _warn_if_multi_worker() -> None:
    """本工程隐含"必须单 worker" —— 检测到多 worker / 多进程就**阻断启动**.

    2026-09-17 生产审查 P1-9: 限流 (``tools/rate_limit``)、推荐并发闸门、
    登录失败锁定、登出撤销名单、推荐会话 ``state.sessions``、内存向量库
    **全部是进程内实现**。加 ``--workers 4`` 或套 gunicorn 会让这些保护
    **集体失效** —— 限流量放大 4 倍、熔断各自翻转、登出后仍能登录、同一用户
    两次推荐落到不同 worker 缓存全 miss —— 而**不会报任何错**, 只是"保护措施
    悄悄不起作用了"。

    2026-09-17 第二轮审查 P1-12: 升级为**默认阻断** (原先只打日志)。原因是
    这些保护失效**无声无息**, 而"登录锁定按进程各自计数"直接等于"口令可被
    并行爆破"—— 远不止是"限流量不准"。确实需要多 worker (状态已外置) 时
    显式设 ``LC_ALLOW_MULTI_WORKER=1``。
    """
    suspects = []
    for name in ("WEB_CONCURRENCY", "UVICORN_WORKERS", "LC_WORKERS"):
        raw = (os.environ.get(name) or "").strip()
        if raw.isdigit() and int(raw) > 1:
            suspects.append(f"{name}={raw}")
    if (os.environ.get("GUNICORN_CMD_ARGS") or "").strip():
        suspects.append("GUNICORN_CMD_ARGS 已设置")
    if not suspects:
        return
    log.error("!" * 72)
    log.error("检测到多 worker / 多进程部署 (%s)。本工程**必须单 worker**: "
              "限流 / 推荐并发闸门 / 登录锁定 / 登出撤销名单 / 推荐会话 / 内存向量库 "
              "全部是进程内实现, 多进程会让这些保护集体失效, 且不报任何错。",
              ", ".join(suspects))
    log.error("要横向扩展, 必须先把上述状态外置到 Redis / 独立向量库。")
    log.error("!" * 72)
    # 2026-09-17 第二轮审查 P1-12: 从"只告警"升级为**默认阻断启动**。
    # 告警在日志里滚过去就没了, 而这些保护失效是**无声的** —— 尤其"登录失败
    # 锁定按进程各自计数"意味着口令可以被并行爆破。宁可起不来。
    # 确实要用多 worker 的 (例如已经外置了状态) 显式设 LC_ALLOW_MULTI_WORKER=1,
    # 那时仍会打上面这段横幅, 只是不再阻断。
    if (os.environ.get("LC_ALLOW_MULTI_WORKER") or "").strip().lower() \
            in ("1", "true", "yes", "on"):
        log.error("已显式设置 LC_ALLOW_MULTI_WORKER=1 — 继续启动, 请自行确认"
                  "限流 / 锁定 / 会话 / 向量库都已外置。")
        return
    raise RuntimeError(
        "检测到多 worker / 多进程部署 ({}), 已阻止启动: 本工程隐含"
        "**必须单 worker** —— 限流 / 并发闸门 / 登录失败锁定 / 登出撤销名单 / "
        "推荐会话 / 内存向量库全是进程内实现, 多进程会让它们集体且无声地失效。"
        "若已把状态外置, 请显式设置 LC_ALLOW_MULTI_WORKER=1 以跳过本检查。"
        .format(", ".join(suspects)))


#: 单实例锁的 fd —— 必须一直持有到进程退出 (关掉 fd 就等于释放锁)
_SINGLETON_FD = None


def _hold_singleton_lock() -> None:
    """独占 ``data/.lc_singleton.lock`` —— 拿不到说明本机已有另一实例在跑.

    只是**告警**手段 (第二个实例照常启动, 便于灰度/排障), 目的是把"同一台机器
    上跑了两个实例、保护措施各算一份"写进日志 —— 否则这件事完全没有痕迹。
    """
    global _SINGLETON_FD
    try:
        import fcntl
    except ImportError:                       # Windows 没有 fcntl, 跳过
        return
    path = os.path.join(_PROJECT_ROOT, "data", ".lc_singleton.lock")
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd = open(path, "a+")
        try:
            fcntl.flock(fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fd.seek(0)
            pid = (fd.read() or "").strip()
            log.error("=" * 72)
            log.error("本机已有另一个服务实例在运行 (pid=%s) —— 限流 / 闸门 / 登出名单 / "
                      "内存向量库都是**进程内**实现, 多实例等于把保护放大 N 倍。"
                      "若只是临时排障, 请确认端口没有撞车。", pid or "?")
            log.error("=" * 72)
            fd.close()
            return
        fd.seek(0)
        fd.truncate()
        fd.write(str(os.getpid()))
        fd.flush()
        _SINGLETON_FD = fd                    # 刻意不关: 持有到进程退出
    except Exception as e:                    # noqa: BLE001 — 检测失败不能影响启动
        log.warning("单实例检测不可用 (%s)", e)


def _init_components(state: AppState, config: Optional[SystemConfig] = None) -> None:
    """初始化所有组件 — 复用 main.py 的组装逻辑, 兼顾 mock/real 两个模式."""
    state.config = config or SystemConfig()
    _run_startup_selfcheck(state.config)

    # === 1. 本地产品库 (纯本地, 不联网) ===
    json_path = os.environ.get("LC_PRODUCTS_JSON", "data/products.json")
    local_source = LocalJSONDataSource(json_path=json_path)
    # 客户档案 / 行为事件 —— 默认读本地 MySQL (schema 与表结构见
    # config.CustomerDBConfig + scripts/init_customer_db.sql)。
    # 库连不上会显式告警并回退到内置演示数据, 真实来源记在 runtime_mode
    # 的 customer_source 里, 免得把演示数据当真实客户数据用。
    user_behavior_source, customer_mode = build_customer_source(
        state.config.customer_db)
    state.customer_source = user_behavior_source
    state.data_source = HybridDataSource(
        local=local_source,
        online_client=None,               # v0.5: 停用在线行情
        user_behavior_source=user_behavior_source,
    )
    summary = state.data_source.refresh()
    if not getattr(state, "runtime_mode", None):
        state.runtime_mode = {}
    state.runtime_mode["data_source"] = summary["mode"]
    state.runtime_mode["product_count"] = summary["products"]
    state.runtime_mode["product_file"] = json_path
    state.runtime_mode["catalog_version"] = state.data_source.catalog_version
    state.runtime_mode["customer_source"] = customer_mode
    state.runtime_mode["customer_db"] = state.config.customer_db.describe()
    log.info("产品库: %d 个产品 (在售 %d), 数据源=%s (本地文件=%s)",
             len(state.data_source.all_products()),
             len(state.data_source.get_products()),
             summary["mode"], json_path)

    # === 2. 规则引擎 (规则来自数据库, 可参数化编辑) ===
    # execution_log 上限走 config —— 不截断的话长跑进程内存只增不减.
    state.rule_engine = RuleEngine(
        execution_log_max=state.config.recommend.execution_log_max)
    state.rule_store = _build_rule_store(state)
    # 用 reload_into 而不是 build_rule_engine: 引擎**必须原地填充**, 因为
    # ComplianceAgent 稍后构造时会持有这个引用 (见 RuleEngine.replace_all)。
    rule_load = reload_into(state.rule_engine, state.rule_store)
    # 来源标记透出到 /api/runtime_mode.rules.source —— 前端要显式显示"当前用的是
    # 库里的规则, 还是内置兜底"。降级而界面不显示, 等于把合规闸门的状态藏起来。
    state.rule_source = rule_load.source
    state.rule_invalid = list(rule_load.invalid)
    state.runtime_mode["rule_source"] = rule_load.source
    for _rule in state.rule_engine.rules:
        log.info("  合规规则 %-24s %-7s enabled=%s  %s",
                 _rule.rule_id, _rule.severity.value.upper(),
                 _rule.enabled, _rule.error_message)

    # === 2b. 过载与成本保护 (限流 / 闸门 / 缓存 / LLM 预算) ===
    # 装配在最前面, 因为 LLM 客户端要被预算包装器套一层再交给 agents。
    rl_cfg = state.config.rate_limit
    state.limiter = RateLimiter(rl_cfg)
    state.recommend_gate = ConcurrencyGate(
        rl_cfg.recommend_max_concurrency, name="recommend")
    state.recommend_cache = TTLCache(
        ttl=rl_cfg.recommend_cache_ttl, max_items=rl_cfg.recommend_cache_max)
    # 产品列表的过滤+排序结果缓存: 3 秒足够削掉"同一页面连续几发请求"的重复开销,
    # 又短到不会让人看到"库更新了列表没变" (何况键里还带 catalog_version)。
    state.product_cache = TTLCache(ttl=3.0, max_items=128)
    state.llm_budget = DailyBudget(rl_cfg.llm_daily_budget, name="llm_chat")

    # === LLM ===
    # 走 config.llm (由 .env / 环境变量驱动), 不再直接裸读 os.environ ——
    # 否则 config.LLMConfig 里配的模型名、base_url 会被静默忽略.
    # 构造逻辑与 main.py(CLI) 共用 build_llm_client, 免得两边判定漂移.
    llm_cfg = state.config.llm
    raw_llm, llm_mode = build_llm_client(llm_cfg)
    # 套一层预算计数器 —— **只有真实调用才计数**, mock 不计 (它不计费)。
    # 超预算时抛错, 由 recommend 转成 503 的"可解释拒绝", 而不是静默烧额度。
    state.llm_client = ProviderCallBudget(raw_llm, state.llm_budget)
    # 不替换 dict, 用键值赋值 — 保留前面 product 阶段的设置.
    if not getattr(state, "runtime_mode", None):
        state.runtime_mode = {}
    state.runtime_mode["llm"] = llm_mode
    state.runtime_mode["llm_config"] = llm_cfg.describe()
    # 真实调用次数 / 降级次数 — 便于发现"配了 key 但其实一直在降级".
    # 用 getattr 而不是 isinstance: 单测会注入自定义客户端, 不该因此报错.
    _describe = getattr(state.llm_client, "describe", None)
    if callable(_describe):
        state.runtime_mode["llm_health"] = _describe()

    # === 知识图谱 (静态部分: 概念 + 产品 + 机构) — 只在售产品 ===
    active_products = state.data_source.get_products()
    state.kg = build_static_kg(active_products, AGENT_INSTITUTIONS)

    # === 向量库 ===
    state.vector_store, vector_mode = _build_vector_store(state)
    reused = _populate_vector_store(
        state.vector_store, state.llm_client, active_products, kg=state.kg,
        catalog_version=state.data_source.catalog_version)
    # 复用已有索引时在 mode 里带出来 —— 顶栏能看出"这次没花钱重嵌",
    # 注意别引入 "fallback" 字样 (前端用它判降级)。
    state.runtime_mode["vector_store"] = (
        f"{vector_mode} (已复用索引)" if reused else vector_mode)

    # === 行为 tracker ===
    state.behavior_tracker = BehaviorTracker(half_life_days=14)

    # === Agents ===
    # 权重 / 阈值统一走 config.recommend —— 不再硬编码在装配层 (历史 bug:
    # server.py 与 main.py 各写一份 vote_weights / channel_weights, 改一处
    # 忘另一处就漂移; 现在集中到 config.RecommendConfig, 由 .env 驱动).
    rcfg = state.config.recommend
    intent = IntentAgent(llm_client=state.llm_client)
    risk   = RiskAgent(llm_client=state.llm_client,
                       rule_engine=state.rule_engine,
                       config={"vote_weights": rcfg.vote_weights})
    match = MatchingAgent(
        llm_client=state.llm_client,
        vector_store=state.vector_store,
        knowledge_graph=state.kg,
        data_source=state.data_source,
        config={"top_k": rcfg.top_k, "recall_k": rcfg.recall_k,
                "channel_weights": rcfg.channel_weights},
    )
    compliance = ComplianceAgent(
        rule_engine=state.rule_engine, data_source=state.data_source,
    )
    portfolio  = PortfolioAgent()
    generator  = RecommendationGenerator(llm_client=state.llm_client)

    state.orchestrator = RecommendationOrchestrator(
        intent_agent=intent, risk_agent=risk,
        matching_agent=match, compliance_agent=compliance,
        portfolio_agent=portfolio,
        generator=generator, data_source=state.data_source,
        knowledge_graph=state.kg,
        behavior_tracker=state.behavior_tracker,
        vector_store=state.vector_store,
    )

    # === 产品库刷新管理器 (产品库 → KG/向量库/会话 的一致刷新) ===
    state.catalog = CatalogManager(
        state,
        library_path=json_path,
        institutions=AGENT_INSTITUTIONS,
        sync_config=state.config.product_system,
    )
    state.catalog._indexed_ids = {p["product_id"] for p in active_products}
    if state.config.product_system.sync_on_startup:
        try:
            state.catalog.sync(trigger="startup")
        except Exception:                                # noqa: BLE001
            log.exception("启动同步失败 (忽略)")

    # === 3. 登录认证 / 账号库 ===
    # 账号库优先用客户域 MySQL 的同一个连接工厂 (manager 表) —— 复用配置,
    # 免得"客户库改了密码、账号库还连老库"。连不上才回退本地 JSON 账号库
    # (演示/离线), 并把 store 模式记进 runtime_mode 如实展示。
    _init_auth(state, customer_mode)

    # === 4. 管理操作审计 ===
    # 两条落点: JSONL 文件 (任何部署形态都有) + admin_audit 表 (客户库可用时)。
    # 路径可配 (LC_AUDIT_FILE) —— 单测指到 /tmp, 免得每次跑用例都往真实审计日志里
    # 写一批"没发生过的管理操作"。
    state.audit = AdminAudit(
        path=(state.config.audit_file
              or os.path.join(_PROJECT_ROOT, "data", "admin_audit.jsonl")),
        db_sink=getattr(state.customer_source, "log_admin_audit", None),
    )


def _init_auth(state: AppState, customer_mode: str) -> None:
    """装配登录认证 —— 账号库 / token 编解码 / 失败锁定."""
    cfg = state.config.auth
    conn_factory = None
    # 只有真 MySQL 数据源才有 connect(); 演示源 / MySQL 降级时不带这个方法
    connect = getattr(state.customer_source, "connect", None)
    if callable(connect):
        conn_factory = connect

    try:
        store, store_mode = build_manager_store(cfg, conn_factory)
    except Exception as e:                                   # noqa: BLE001
        # 账号库建不起来 ≠ 服务不能起 (客户数据 / 推荐还能用), 但要**大声告警**,
        # 而且回退时**关掉自动播种** —— 否则 MySQL 抖一下就会凭空出现一个
        # 口令写死在代码里的 ADMIN001 (见 tools/auth.py::build_manager_store)。
        log.error("账号库初始化失败 (%s) — 回退本地账号库且不建演示账号; "
                  "本地库为空时**没有人能登录**, 请修复数据库后重启。", e)
        store, store_mode = build_manager_store(
            type(cfg)(**{**cfg.__dict__, "store": "local", "auto_seed": False}), None)

    secret = resolve_secret(cfg.secret, cfg.secret_file
                            or os.path.join(_PROJECT_ROOT, "data", ".auth_secret"))
    state.auth = Authenticator(
        store=store,
        codec=TokenCodec(secret, ttl_hours=cfg.token_ttl_hours,
                         deny_path=cfg.denylist_file
                         or os.path.join(_PROJECT_ROOT, "data",
                                         "auth_denylist.json")),
        throttle=LoginThrottle(max_fail=cfg.max_login_fail,
                               lock_seconds=cfg.lock_seconds),
        enabled=cfg.enabled,
        store_mode=store_mode,
        seed=bool(getattr(store, "auto_seeded", False)),
        trusted_header=cfg.trusted_header,
    )
    state.runtime_mode["auth_store"] = store_mode
    state.runtime_mode["auth"] = cfg.describe()
    if state.auth.store.count() == 0:
        # ERROR 而不是 warning (2026-09-17 P1-10): 账号库为空 = 所有人都登不进来,
        # 业务完全不可用。此前只打 warning, 混在启动日志里很容易被运维忽略 ——
        # 而补救命令当时只存在于这条日志里 (README 已补上这一步)。
        log.error("=" * 72)
        log.error("账号库里**没有任何理财经理账号** —— 没有人能登录, 业务不可用。")
        log.error("请先执行: python3 scripts/manage_managers.py init")
        log.error("=" * 72)


def _populate_vector_store(store: BaseVectorStore,
                           llm_client: BaseLLMClient,
                           products,
                           kg=None,
                           catalog_version: str = "") -> bool:
    """把产品向量写入 store — 委托给 tools/indexer (与 main.py 共用同一实现).

    :return: 是否**跳过**了灌库 (索引清单判定"库里的就是当前的")。
    """
    from tools.indexer import (index_is_current, index_products,
                               manifest_for_store)
    vector_dir = getattr(store, "persist_directory", "")
    embed_model = ""
    _describe = getattr(llm_client, "describe", None)
    if callable(_describe):
        embed_model = str((_describe() or {}).get("embed_model") or "")

    if vector_dir:
        ok, why = index_is_current(vector_dir, store, catalog_version,
                                   len(products), embed_model,
                                   getattr(store, "dimension", None))
        if ok:
            # 2026-09-17: 此前这里是无条件重嵌 —— 每次重启真实调用 15 次嵌入
            # 接口, 改代码 / 看效果 / 崩溃重启都重复付这笔钱。判据见 indexer。
            log.info("向量库已是最新 — 跳过重新嵌入 (%s)", why)
            return True
        log.info("需要重建向量索引: %s", why)

    index_products(store, llm_client, products, kg=kg)
    manifest_for_store(store, llm_client, catalog_version)
    return False


# 入口                                                                          #
app = create_app()


def main():
    """本地开发用入口.

    ``LC_HOST`` 默认 ``127.0.0.1`` —— **不要**为了"让同事能访问"就随手改成
    0.0.0.0: 那会把服务直接暴露在网络上。要对外提供服务应该放在反向代理
    (nginx) 后面, 由代理做 TLS 与访问控制, 此时设 ``LC_HOST=0.0.0.0``
    并确保只有代理能连到这个端口。
    """
    import uvicorn
    port = int(os.environ.get("LC_PORT", "8765"))
    host = os.environ.get("LC_HOST", "127.0.0.1")
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    if host not in ("127.0.0.1", "localhost", "::1"):
        log.warning("监听地址为 %s —— 服务将可被外部访问。"
                    "请确认前面有反向代理做 TLS 与访问控制, 且 "
                    "LC_AUTH_COOKIE_SECURE=1 (HTTPS 下)。", host)
    uvicorn.run(
        "api.server:app",
        host=host,
        port=port,
        reload=False,
        log_level="info",
    )


if __name__ == "__main__":
    main()
