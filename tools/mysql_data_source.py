# _*_ coding : utf-8 _*_
"""客户域 MySQL 数据源 — 客户档案 / 投资目标 / 持仓 / 行为事件的权威读取实现.

背景
v0.7 及以前, 客户档案与行为事件硬编码在 ``tools/data_source.py::MockDataSource``
的 Python 常量里 —— "换一个客户"要改代码发版, 而且演示数据和真实客户数据在
代码层面无从区分。

v0.8 起客户数据落到本地 MySQL 的**独立 schema** (默认 ``lc_recommend``)::

    customer          客户档案
    customer_goal     投资目标   (一对多)
    customer_holding  持仓明细   (一对多)
    behavior_event    行为事件

本模块是这份数据的**唯一读取入口**, 返回结构与 ``MockDataSource`` 完全一致,
所以上层 (orchestrator / agents / api.routes) 一行都不用改。

读取策略
- **档案 / 目标 / 持仓**: 一次性全量装载并进程内缓存 (TTL 可配, 默认 30s)。
  客户是"少而宽"的数据,全量比逐条查更省往返。
- **行为事件**: 按客户按需查询 (每人可能上千条, 全量装没意义), 同样带 TTL 缓存。
- **失败不阻断**: 构造阶段连不上 → 抛 ``MySQLUnavailableError``, 由装配层决定
  回退; 运行期查询失败 → 记 ERROR + 返回上一次缓存, **不把 500 抛给前端**。
"""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

from models.behavior import BehaviorEvent, BehaviorEventType
from tools.auth import MANAGER_DDL
from tools.data_source import BaseDataSource, MockDataSource

log = logging.getLogger("lc_recommend_system.mysql_data_source")

#: 管理操作审计表 — 谁在什么时候动了产品库 (reload / sync / rollback / import).
#: 与 recommendation_log 分开: 那张是"给客户出了什么方案", 这张是"谁改了系统"。
ADMIN_AUDIT_DDL = """CREATE TABLE IF NOT EXISTS `admin_audit` (
  `id`         BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  `manager_id` VARCHAR(16)     NOT NULL COMMENT '操作人工号',
  `action`     VARCHAR(48)     NOT NULL COMMENT '动作: products.reload / products.sync / ...',
  `target`     VARCHAR(255)             COMMENT '操作对象(产品库/备份名/文件名)',
  `detail`     JSON                     COMMENT '请求参数与结果摘要',
  `client_ip`  VARCHAR(64)              COMMENT '来源 IP',
  `created_at` DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  KEY `idx_audit_manager_time` (`manager_id`, `created_at`),
  KEY `idx_audit_action`       (`action`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='管理操作审计'"""


class MySQLUnavailableError(RuntimeError):
    """客户库不可用 (连不上 / schema 缺失 / 驱动缺失)."""


def _num(v: Any) -> Optional[float]:
    """DECIMAL → int/float.

    pymysql 对 DECIMAL 列返回 ``decimal.Decimal``, 它既不能被 FastAPI 的 JSON
    编码器序列化, 也不能直接和 float 做算术混用。这里统一收敛成 int (整数值)
    或 float, 与 MockDataSource 返回的 25000 / 500000 形态保持一致。
    """
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return int(f) if f.is_integer() else f


def _json_load(v: Any):
    """解析 JSON 列 (pymysql 返回 str / bytes / None / 已解析对象)."""
    if v is None or v == "":
        return None
    if isinstance(v, (list, dict)):
        return v
    try:
        return json.loads(v)
    except (TypeError, ValueError, UnicodeDecodeError):
        return None


def _iso(v: Any) -> Optional[str]:
    """datetime → isoformat 字符串 (与 MockDataSource 的返回形态一致)."""
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.isoformat()
    return str(v)


def _to_naive_datetime(v: Any) -> Optional[datetime]:
    """DATETIME 列 → datetime (mock 用 naive datetime, 这里保持一致)."""
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.replace(tzinfo=None) if v.tzinfo else v
    try:
        return datetime.fromisoformat(str(v))
    except ValueError:
        return None


class MySQLDataSource(BaseDataSource):
    """从 MySQL 读客户域数据的 BaseDataSource 实现.

    :param config: ``config.CustomerDBConfig``
    :param strict: True = 构造时连不上直接抛异常; False = 只告警 (用于可选挂载)
    """

    #: 与 MockDataSource 对齐的产品域行为 —— 本数据源不含产品.
    def __init__(self, config, strict: bool = True, auto_create: bool = True):
        self.config = config
        self._lock = threading.RLock()
        #: 每线程长连接 (轻量连接复用, 见 _get_conn) — threading.local 隔离各 worker
        self._tls = threading.local()
        self._customers: Dict[str, Dict] = {}          # user_id -> profile
        self._events: Dict[str, List[BehaviorEvent]] = {}
        self._loaded_at: float = 0.0
        self._event_loaded_at: Dict[str, float] = {}
        self.last_error: str = ""
        self.query_count: int = 0
        self.fallback_count: int = 0
        # ---- 运行期降级状态 (2026-09-17 生产审查 P1-2) ---- #
        # 上面那个 fallback_count 只统计"取数失败过几次", 但**不告诉任何人
        # 现在这一刻是否正在降级** —— 于是可能出现: 库断了, 档案沿用旧缓存、
        # 持仓返回空列表, 而 /api/runtime_mode 仍报 customer_source="mysql",
        # 界面上一片正常。理财经理据此说"您没有持仓", 这是**事实性错误的陈述**。
        # 下面这些字段让它变成可观测状态, 由 health() / runtime_mode 透出。
        # 按"取数种类"分别记录 —— 单一全局标记会被"另一类查询恰好成功"清掉。
        self._failures: Dict[str, float] = {}   # kind -> 最近失败时间戳
        self._failure_detail: Dict[str, str] = {}   # kind -> 最近失败描述
        #: 距最近一次失败多久之内算"降级中" (失败后同类别成功会立刻清零)。
        self.degraded_window: float = 120.0

        self._pymysql = self._import_driver()
        self._verify_or_create(auto_create=auto_create, strict=strict)
        self._load_customers(force=True)

    # 降级状态                                                            #
    #: 取数种类 —— 收敛成固定几个值, 免得 op 字符串里带 user_id 变成不可枚举的状态
    DEGRADED_KINDS = ("customers", "events", "holdings")

    #: "多久之内算降级中" —— 做成**类属性**默认值, 这样绕过 __init__ 的构造路径
    #: (见 _ensure_degraded_state 的说明) 也有值可用。
    degraded_window: float = 120.0

    def _ensure_degraded_state(self) -> None:
        """保证降级状态的容器存在 —— 缺了就补, 绝不让它抛.

        为什么不"在 __init__ 里建好就够了": 生产路径确实都走 __init__, 但**替代
        装配**会绕过它 —— ``tests/test_customer_db.py`` 用
        ``MySQLDataSource.__new__()`` 注入假连接 (为了不依赖开发机上的 MySQL)。
        于是 ``_mark_failure`` 里 ``self._failures[kind] = ...`` 直接
        ``AttributeError`` —— 20 个用例一次性全红。

        更严重的是它在生产语义上的含义: **降级处理本身抛异常**, 而它正是"库连不上"
        时唯一在跑的那条路 —— 于是"数据库抖动"升级成"接口 500"。降级路径必须比
        正常路径更不可能失败。同理任何 ``__new__``/反序列化构造也自动安全。
        """
        if getattr(self, "_failures", None) is None:
            self._failures = {}
        if getattr(self, "_failure_detail", None) is None:
            self._failure_detail = {}
        if not hasattr(self, "fallback_count"):
            self.fallback_count = 0
        if not hasattr(self, "last_error"):
            self.last_error = ""
        # 降级状态读写锁: 与 self._lock (客户缓存锁) 解耦, 避免取数失败时锁范围被
        # 无意放大; 惰性创建以兼容 __new__ 注入路径 (见下方说明).
        if not hasattr(self, "_fail_lock"):
            self._fail_lock = threading.Lock()

    def _mark_failure(self, kind: str, op: str, err: Exception) -> None:
        self._ensure_degraded_state()
        with self._fail_lock:
            self.fallback_count += 1
            self._failures[kind] = time.time()
            self._failure_detail[kind] = f"{op}: {err}"
            self.last_error = self._failure_detail[kind]

    def _mark_ok(self, kind: str) -> None:
        """该类取数成功 —— 清掉它的降级标记 (保留 text 供管理员回看原因)."""
        self._ensure_degraded_state()
        with self._fail_lock:
            if self._failures.pop(kind, None) is not None:
                log.info("客户库取数已恢复: %s (此前的失败: %s)",
                         kind, self._failure_detail.get(kind, "?"))

    def degraded_status(self) -> Dict:
        """当前是否处于降级态 —— 给 /api/runtime_mode 与前端黄条用.

        只回**非敏感**信息 (不含库地址与错误详情): 它是任何登录用户都能看到的
        状态位。错误详情走 ``health(full=True)``, 只给管理员。
        """
        self._ensure_degraded_state()
        now = time.time()
        window = float(getattr(self, "degraded_window", 120.0) or 120.0)
        active = {k: t for k, t in self._failures.items() if now - t < window}
        if not active:
            return {"degraded": False, "kinds": [], "since_seconds": None,
                    "count": self.fallback_count}
        latest = max(active.values())
        return {
            "degraded": True,
            "kinds": sorted(active),
            "since_seconds": round(now - latest),
            "count": self.fallback_count,
        }

    # 驱动 / 连接                                                          #
    @staticmethod
    def _import_driver():
        try:
            import pymysql          # pymysql.cursors 随包一同导入
            return pymysql
        except ImportError as e:                          # pragma: no cover
            raise MySQLUnavailableError(
                f"pymysql 未安装 — 无法读取客户库 ({e})。"
                f"装法: pip install pymysql") from e

    def _connect(self, with_db: bool = True):
        """新建一条连接.

        每次操作新建连接而不是共享单连接: FastAPI 的同步端点跑在线程池里,
        共享连接会有并发串包问题; 本机 TCP 建连开销可忽略.
        """
        kwargs = dict(
            host=self.config.host,
            port=self.config.port,
            user=self.config.user,
            password=self.config.password,
            charset=self.config.charset,
            connect_timeout=self.config.connect_timeout,
            read_timeout=max(self.config.connect_timeout * 2, 10),
            write_timeout=max(self.config.connect_timeout * 2, 10),
            cursorclass=self._pymysql.cursors.DictCursor,
            autocommit=True,
        )
        if with_db:
            kwargs["database"] = self.config.database
        return self._pymysql.connect(**kwargs)

    def _get_conn(self, with_db: bool = True):
        """取一条连接, 优先复用本线程已有的 (threading.local), ping 不通就重建.

        轻量连接复用: 客户数据"少而宽", 全量装载后进程内缓存, 真正落库的是少量
        审计/持仓查询; 按线程复用一条长连接省去重复 TCP 握手. 连接是每线程常驻的,
        由 ping 健康检查驱动重建, 因此调用方**不必** close (pooling 交给本方法).
        无新依赖 (不引 DBUtils). 兼容 ``__new__`` 注入路径: 缺 ``_tls`` 时退化为
        每次新建, 行为与旧 ``_connect`` 一致.
        """
        tls = getattr(self, "_tls", None)
        if tls is not None:
            conn = getattr(tls, "conn", None)
            if conn is not None:
                try:
                    conn.ping(reconnect=False)
                    return conn
                except Exception:                          # noqa: BLE001
                    try:
                        conn.close()
                    except Exception:                      # noqa: BLE001
                        pass
                    tls.conn = None
        conn = self._connect(with_db=with_db)
        if tls is not None:
            tls.conn = conn
        return conn

    def connect(self):
        """对外暴露的连接工厂.

        v0.9.0 起账号库 (``manager`` 表) 与操作审计 (``admin_audit`` 表) 也在这
        同一个 schema 里, 它们需要一个"按客户域配置连库"的入口 —— 复用这个方法
        而不是各自再读一遍 ``LC_MYSQL_*``, 免得"客户库改了密码、账号库还连老库"
        这类漂移。
        """
        return self._connect()

    def _verify_or_create(self, auto_create: bool = True, strict: bool = True) -> None:
        """探测库是否可用; 缺 schema / 缺表时尝试建 (幂等 DDL).

        建表语句内联在 ``_DDL`` 里, 与 ``scripts/init_customer_db.sql`` 等价 ——
        这样"库还没建"这种最常见的情况能被自动修复, 而不是让人先去翻脚本。
        """
        try:
            conn = self._connect(with_db=False)
        except Exception as e:                            # noqa: BLE001
            msg = f"客户库连接失败 ({self.config.host}:{self.config.port}) — {e}"
            self.last_error = msg
            if strict:
                raise MySQLUnavailableError(msg) from e
            log.error("%s — 客户数据将不可用", msg)
            return

        try:
            with conn.cursor() as cur:
                cur.execute("SELECT SCHEMA_NAME FROM information_schema.SCHEMATA "
                            "WHERE SCHEMA_NAME = %s", (self.config.database,))
                exists = cur.fetchone() is not None
                if not exists:
                    if not auto_create:
                        raise MySQLUnavailableError(
                            f"schema `{self.config.database}` 不存在, 且未开启自动建库")
                    log.warning("schema `%s` 不存在 — 自动创建", self.config.database)
                    cur.execute(
                        f"CREATE DATABASE IF NOT EXISTS `{self.config.database}` "
                        f"DEFAULT CHARACTER SET utf8mb4 "
                        f"DEFAULT COLLATE utf8mb4_0900_ai_ci")
                    exists = True
                if exists:
                    cur.execute(f"USE `{self.config.database}`")
                    self._ensure_tables(cur)
        except MySQLUnavailableError:
            raise
        except Exception as e:                            # noqa: BLE001
            msg = f"客户库初始化失败: {e}"
            self.last_error = msg
            if strict:
                raise MySQLUnavailableError(msg) from e
            log.error("%s", msg)
        finally:
            conn.close()

    # 与 scripts/init_customer_db.sql 保持一致 (这里只建表, 不建视图)
    _DDL = (
        """CREATE TABLE IF NOT EXISTS `customer` (
  `user_id`              VARCHAR(16)      NOT NULL                 COMMENT '客户号',
  `name`                 VARCHAR(32)      NOT NULL                 COMMENT '客户姓名',
  `age`                  TINYINT UNSIGNED                          COMMENT '年龄',
  `life_stage`           VARCHAR(32)                               COMMENT '人生阶段',
  `risk_level`           VARCHAR(8)       NOT NULL                 COMMENT '风险承受等级 PR1~PR5',
  `monthly_income`       DECIMAL(14,2)                             COMMENT '月收入(元)',
  `total_assets`         DECIMAL(16,2)                             COMMENT '在我行金融资产合计(元)',
  `last_risk_assessment` DATETIME                                  COMMENT '最近一次风险测评时间',
  `manager_id`           VARCHAR(16)                               COMMENT '归属理财经理工号',
  `status`               TINYINT          NOT NULL DEFAULT 1       COMMENT '1=有效客户 0=已销户',
  `created_at`           DATETIME         NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at`           DATETIME         NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (`user_id`),
  KEY `idx_customer_risk`    (`risk_level`),
  KEY `idx_customer_stage`   (`life_stage`),
  KEY `idx_customer_manager` (`manager_id`),
  KEY `idx_customer_name`    (`name`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='客户档案'""",
        """CREATE TABLE IF NOT EXISTS `customer_goal` (
  `id`         BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  `user_id`    VARCHAR(16)     NOT NULL COMMENT '客户号',
  `goal`       VARCHAR(32)     NOT NULL COMMENT '目标代码',
  `sort_order` TINYINT         NOT NULL DEFAULT 0 COMMENT '展示顺序',
  `created_at` DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_goal_user` (`user_id`, `goal`),
  KEY `idx_goal_code` (`goal`),
  CONSTRAINT `fk_goal_customer` FOREIGN KEY (`user_id`)
    REFERENCES `customer` (`user_id`) ON DELETE CASCADE ON UPDATE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='客户投资目标'""",
        """CREATE TABLE IF NOT EXISTS `customer_holding` (
  `id`             BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  `user_id`        VARCHAR(16)     NOT NULL COMMENT '客户号',
  `product_id`     VARCHAR(32)     NOT NULL COMMENT '产品代码',
  `holding_amount` DECIMAL(16,2)            COMMENT '持仓金额(元)',
  `hold_since`     DATE                     COMMENT '首次持有日期',
  `status`         TINYINT         NOT NULL DEFAULT 1 COMMENT '1=持有中 0=已赎回',
  `created_at`     DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at`     DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_holding_user_product` (`user_id`, `product_id`),
  KEY `idx_holding_product` (`product_id`),
  CONSTRAINT `fk_holding_customer` FOREIGN KEY (`user_id`)
    REFERENCES `customer` (`user_id`) ON DELETE CASCADE ON UPDATE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='客户持仓明细'""",
        """CREATE TABLE IF NOT EXISTS `behavior_event` (
  `id`          BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  `user_id`     VARCHAR(16)     NOT NULL COMMENT '客户号',
  `event_type`  VARCHAR(24)     NOT NULL COMMENT 'view/search/compare/hold/purchase/complaint/income_update',
  `event_time`  DATETIME        NOT NULL COMMENT '事件发生时间',
  `product_id`  VARCHAR(32)              COMMENT '关联产品(单产品事件)',
  `product_ids` JSON                     COMMENT '关联产品列表(多产品事件)',
  `query`       VARCHAR(255)             COMMENT '搜索关键词',
  `payload`     JSON                     COMMENT '扩展字段',
  `created_at`  DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  KEY `idx_event_user_time` (`user_id`, `event_time`),
  KEY `idx_event_type`      (`event_type`),
  KEY `idx_event_product`   (`product_id`),
  CONSTRAINT `fk_event_customer` FOREIGN KEY (`user_id`)
    REFERENCES `customer` (`user_id`) ON DELETE CASCADE ON UPDATE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='客户行为事件'""",
        """CREATE TABLE IF NOT EXISTS `recommendation_log` (
  `id`                 BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  `session_id`         VARCHAR(16)     NOT NULL COMMENT '推荐会话 ID(orchestrator 生成, 8 位)',
  `user_id`            VARCHAR(16)     NOT NULL COMMENT '客户号',
  `user_query`         VARCHAR(500)             COMMENT '用户原始自然语言 query',
  `intent_goal`        VARCHAR(32)              COMMENT '识别出的投资目标',
  `final_risk_level`   VARCHAR(8)               COMMENT '本次评估最终风险等级 PR1~PR5',
  `success`            TINYINT         NOT NULL DEFAULT 0 COMMENT '1=推荐成功 0=失败/降级',
  `recommend_count`    TINYINT         NOT NULL DEFAULT 0 COMMENT '最终推荐产品数',
  `total_time_ms`      DECIMAL(12,2)             COMMENT '端到端耗时(毫秒)',
  `recommendations`    JSON                     COMMENT '完整推荐列表(含理由/分数/渠道)',
  `compliance_report`  JSON                     COMMENT '合规审查结论(通过/拦截/警告)',
  `portfolio`          JSON                     COMMENT '组合配置(桶权重/持仓)',
  `behavior_boosted`   JSON                     COMMENT '行为增强命中的产品 ID 列表',
  `source`             VARCHAR(24)              COMMENT '话术来源: llm/llm_fallback/rule/mock',
  `created_at`         DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_recsession` (`session_id`),
  KEY `idx_reclog_user_time` (`user_id`, `created_at`),
  KEY `idx_reclog_goal`      (`intent_goal`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='推荐审计日志(每次推荐结果落库)'""",
    )

    def _ensure_tables(self, cur) -> None:
        # 理财经理账号表 (manager) 与操作审计表 (admin_audit) 也在这个 schema 里。
        # DDL 常量从 tools.auth 引进来 (而不是在这里再抄一份) —— 单一事实来源,
        # 两处建表语句不会漂移。manager 表在 MySQLManagerStore 里也会建一次,
        # 两边都是 IF NOT EXISTS, 幂等。
        for ddl in (MANAGER_DDL, ADMIN_AUDIT_DDL):
            cur.execute(ddl)
        for ddl in self._DDL:
            cur.execute(ddl)

    # 装载                                                                 #
    def _stale(self, ts: float) -> bool:
        if self.config.cache_ttl <= 0:
            return True
        return (time.time() - ts) > self.config.cache_ttl

    def _load_customers(self, force: bool = False) -> Dict[str, Dict]:
        """全量装载客户档案 (含目标与持仓), 进程内缓存 TTL 内不重复查.

        查询失败时**保留上一次的缓存**并记 ERROR —— 数据库抖动不该让整个
        推荐流程失去客户上下文, 也不该把 500 抛给前端。
        """
        with self._lock:
            if not force and self._customers and not self._stale(self._loaded_at):
                return self._customers
            try:
                conn = self._get_conn()
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT user_id, name, age, life_stage, risk_level, "
                        "       monthly_income, total_assets, last_risk_assessment, "
                        "       manager_id "
                        "FROM `customer` WHERE `status` = 1")
                    rows = cur.fetchall()
                    self.query_count += 1

                    goals: Dict[str, List[str]] = {}
                    cur.execute("SELECT user_id, goal FROM `customer_goal` "
                                "ORDER BY user_id, sort_order, id")
                    for r in cur.fetchall():
                        goals.setdefault(r["user_id"], []).append(r["goal"])
                    self.query_count += 1

                    holdings: Dict[str, List[str]] = {}
                    cur.execute("SELECT user_id, product_id FROM `customer_holding` "
                                "WHERE `status` = 1 ORDER BY user_id, id")
                    for r in cur.fetchall():
                        holdings.setdefault(r["user_id"], []).append(r["product_id"])
                    self.query_count += 1

                self._customers = {
                    r["user_id"]: {
                        "user_id":       r["user_id"],
                        "name":          r["name"],
                        "age":           r["age"],
                        "life_stage":    r["life_stage"],
                        "risk_level":    r["risk_level"],
                        "monthly_income": _num(r["monthly_income"]),
                        "total_assets":  _num(r["total_assets"]),
                        "investment_goals":  goals.get(r["user_id"], []),
                        "holding_products":  holdings.get(r["user_id"], []),
                        "last_risk_assessment": _iso(r["last_risk_assessment"]),
                        "manager_id":    r.get("manager_id"),
                    }
                    for r in rows
                }
                self._loaded_at = time.time()
                self.last_error = ""
                self._mark_ok("customers")
                log.debug("客户档案已装载: %d 位 (schema=%s)",
                          len(self._customers), self.config.database)
            except Exception as e:                        # noqa: BLE001
                self._mark_failure("customers", "客户档案查询", e)
                log.error("%s — 沿用上一次缓存 (%d 位)", self.last_error,
                          len(self._customers))
                if not self._customers:
                    # 最坏的一种降级: 从没成功装载过, 返回空 ⇒ 界面上是"查不到
                    # 任何客户"。那是**取数失败**, 不是"真的没有客户", 必须说清楚。
                    log.error("客户档案为空且本次取数失败 —— 界面会显示"
                              "'未找到客户', 这是**取数失败**而非真的没有客户。"
                              "客户源已标记为降级 (runtime_mode.customer_source)。")
            return self._customers

    def _load_events(self, user_id: str, force: bool = False,
                     strict: bool = False) -> List[BehaviorEvent]:
        """按客户装载行为事件 (带 TTL 缓存).

        ``strict=True`` 时**取数失败直接抛** ``MySQLUnavailableError`` —— 供
        "绝不能把失败当成空"的调用方使用 (例如给客户看的持仓/行为明细)。
        默认 False 保持既有"沿用缓存 / 返回空"的行为, 但会记进降级状态,
        ``health().degraded`` 会如实翻成 True。
        """
        with self._lock:
            cached_at = self._event_loaded_at.get(user_id, 0.0)
            if not force and user_id in self._events and not self._stale(cached_at):
                return self._events[user_id]
            try:
                conn = self._get_conn()
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT user_id, event_type, event_time, product_id, "
                        "       product_ids, query, payload "
                        "FROM `behavior_event` WHERE `user_id` = %s "
                        "ORDER BY event_time", (user_id,))
                    rows = cur.fetchall()
                self.query_count += 1
            except Exception as e:                        # noqa: BLE001
                self._mark_failure("events", f"行为事件查询 ({user_id})", e)
                log.error("%s — 沿用上一次缓存", self.last_error)
                if strict:
                    raise MySQLUnavailableError(self.last_error) from e
                return self._events.get(user_id, [])

            out: List[BehaviorEvent] = []
            for r in rows:
                try:
                    etype = BehaviorEventType(str(r["event_type"]).strip().lower())
                except ValueError:
                    # 库里出现未知事件类型 (上游写脏数据) —— 跳过并告警,
                    # 不要让一个脏枚举炸掉整条推荐链路.
                    log.warning("跳过未知行为事件类型: %r (user=%s, id=%s)",
                                r["event_type"], r["user_id"], r.get("id"))
                    continue
                ts = _to_naive_datetime(r["event_time"])
                if ts is None:
                    continue
                out.append(BehaviorEvent(
                    user_id=r["user_id"],
                    event_type=etype,
                    timestamp=ts,
                    product_id=r["product_id"],
                    product_ids=_json_load(r["product_ids"]),
                    query=r["query"],
                    payload=_json_load(r["payload"]) or {},
                ))
            self._events[user_id] = out
            self._event_loaded_at[user_id] = time.time()
            self._mark_ok("events")
            return out

    # BaseDataSource 契约                                                  #
    def get_user_profile(self, user_id: str) -> Optional[Dict]:
        # 返回**副本** —— 免得上游就地改字段污染进程内缓存
        p = self._load_customers().get(user_id)
        return dict(p) if p else None

    def get_products(self, filters: Optional[Dict] = None) -> List[Dict]:
        """客户库不含产品 — 产品走 LocalJSONDataSource / HybridDataSource."""
        return []

    def get_market_context(self) -> Dict:
        """市场环境不属客户域 — 由 LocalJSONDataSource 提供."""
        return {}

    def get_behavior_events(self, user_id: str,
                            strict: bool = False) -> List[BehaviorEvent]:
        """客户行为事件.

        ``strict=True`` 时取数失败会**抛** ``MySQLUnavailableError`` ——
        API 的客户行为端点用这个口径 (界面不能把"取数失败"说成"没有行为记录");
        推荐链路保持容错 (行为为空只是个性化减弱, 不是事实陈述错误)。
        """
        return list(self._load_events(user_id, strict=strict))

    def get_all_user_ids(self) -> List[str]:
        return list(self._load_customers().keys())

    # ---------------- 额外查询 (供 API / 调试 用) ---------------- #
    def get_holdings(self, user_id: str, strict: bool = True) -> List[Dict]:
        """持仓明细 (带金额与买入日期) — get_user_profile 只给 product_id 列表.

        ``strict`` 默认 **True** (2026-09-17 生产审查 P1-2 改): 取数失败时
        **抛** ``MySQLUnavailableError``, 而不是返回 ``[]``。

        为什么把默认改严: 返回 ``[]`` 时界面上的表现是**"该客户没有持仓"** ——
        这是一个**事实性错误的陈述**, 不是"加载失败"。理财经理据此给客户做资产
        配置建议属于合规风险。调用方若确实想要"失败就当空"的容错语义, 必须显式
        传 ``strict=False`` 并自行把降级状态显示出来。
        """
        try:
            conn = self._get_conn()
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT product_id, holding_amount, hold_since FROM "
                    "`customer_holding` WHERE `user_id` = %s AND `status` = 1 "
                    "ORDER BY id", (user_id,))
                rows = cur.fetchall()
            self.query_count += 1
        except Exception as e:                            # noqa: BLE001
            self._mark_failure("holdings", f"持仓查询 ({user_id})", e)
            log.error("%s%s", self.last_error,
                      "" if strict else " — 调用方要求容错, 按空持仓返回")
            if strict:
                raise MySQLUnavailableError(self.last_error) from e
            return []
        self._mark_ok("holdings")
        return [{
            "product_id": r["product_id"],
            "holding_amount": _num(r["holding_amount"]),
            "hold_since": _iso(r["hold_since"]),
        } for r in rows]

    def find_customers(self, manager_id: Optional[str] = None,
                       keyword: Optional[str] = None) -> List[Dict]:
        """理财经理常用检索: 按经理工号 / 姓名或客户号关键字.

        v0.9.0 起这是 **API 层行级数据权限的唯一取数口** ——
        ``/api/users`` 通过它把"当前登录经理"传下来, 越权查询在取数阶段就被切断,
        而不是查完再在应用层筛 (那只是把越权数据搬进了内存)。
        客户档案本身是进程内缓存, 所以这里是纯内存过滤, 不是每客户一次查询。
        """
        out = []
        kw = (keyword or "").strip()
        for p in self._load_customers().values():
            if manager_id and p.get("manager_id") != manager_id:
                continue
            if kw and kw not in str(p.get("user_id", "")) and kw not in str(p.get("name", "")):
                continue
            out.append(dict(p))
        return out

    # 管理操作审计                                                          #
    def log_admin_audit(self, manager_id: str, action: str, target: str = "",
                        detail: Optional[Dict] = None, client_ip: str = "") -> bool:
        """记录一次管理类操作 (谁 / 何时 / 改了什么).

        与 ``log_recommendation`` 同样的约束: **失败不抛异常** —— 审计写失败不该
        让"产品库已经刷好了"这个事实变成一个 500 (操作本身是成功的, 只丢一条记录)。
        但仍要打 ERROR 日志, 因为审计缺失在合规上是要交代的。
        """
        try:
            conn = self._get_conn()
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO `admin_audit` "
                    "(manager_id, action, target, detail, client_ip) "
                    "VALUES (%s,%s,%s,%s,%s)",
                    (str(manager_id or "")[:16], str(action or "")[:48],
                     str(target or "")[:255],
                     json.dumps(detail or {}, ensure_ascii=False, default=str),
                     str(client_ip or "")[:64]))
                self.query_count += 1
                return True
        except Exception as e:                            # noqa: BLE001
            self.last_error = f"管理操作审计落库失败: {e}"
            log.error("%s — 该操作未留痕(不阻塞操作本身)", self.last_error)
            return False

    def invalidate(self, user_id: Optional[str] = None) -> None:
        """清缓存 — 库里改了数据后调, 不用重启服务."""
        with self._lock:
            if user_id is None:
                self._customers = {}
                self._events = {}
                self._event_loaded_at = {}
                self._loaded_at = 0.0
            else:
                self._events.pop(user_id, None)
                self._event_loaded_at.pop(user_id, None)

    # 状态                                                                 #
    def health(self, full: bool = False) -> Dict:
        """客户库运行状态.

        ``database`` (host:port/库名) 与 ``last_error`` 的**详情**只在
        ``full=True`` (管理员) 时给。原因: 这个 dict 会经 ``/api/runtime_mode``
        发到前端, 而普通理财经理也能拿到那份白名单字段 ——
        2026-09-17 实测 M001 能看到 ``"database": "127.0.0.1:3306/lc_recommend"``,
        属于脱敏漏项 (同源的 ``customer_db`` 早已摘掉, 漏了这一个)。
        库地址对普通经理毫无用处, 对做信息收集的人是材料。
        """
        out: Dict = {
            "source":       "mysql",
            "customers":    len(self._customers),
            "queries":      self.query_count,
            "fallbacks":    self.fallback_count,
            "cache_age":    (time.time() - self._loaded_at) if self._loaded_at else None,
            # 运行期降级态 (非敏感, 普通经理也能看到"当前客户数据可能不准")
            "degraded":     self.degraded_status(),
            # 保持键存在 (前端与测试都按这个键取值), 但**默认只回"有没有错"**,
            # 不回错误详情 —— pymysql 的连接错误里带着 host:port。
            "last_error":   ("" if not self.last_error
                             else "有错误 (管理员可见详情)"),
        }
        if full:
            out["database"] = (f"{self.config.host}:{self.config.port}"
                               f"/{self.config.database}")
            out["last_error"] = self.last_error
        return out

    def stats(self) -> Dict:
        events = sum(len(v) for v in self._events.values())
        return {
            "backend": "mysql",
            "database": self.config.database,
            "users": len(self._customers),
            "events_cached": events,
        }

    # 推荐审计落库                                                          #
    def log_recommendation(self, payload: Dict) -> bool:
        """把一次推荐结果(``RecommendationResult.to_dict()`` 格式)写入
        ``recommendation_log`` 审计表.

        设计约束: **失败不抛异常** —— 审计落库不能阻塞推荐主流程. 推荐结果
        已经算出来了, 落库失败只是损失审计记录, 不该让用户拿不到结果
        (CODE_REVIEW: 推荐结果无落库表, 合规审计/可解释性回溯缺数据底座).

        payload 字段 (与 orchestrator.RecommendationResult.to_dict 一致):
            session_id / user_id / success / total_time_ms /
            recommendations(list) / intent(dict) / risk(dict) /
            compliance(dict) / portfolio(dict) / behavior_boosted(list)
        """
        try:
            conn = self._get_conn()
            with conn.cursor() as cur:
                intent = payload.get("intent") or {}
                risk = payload.get("risk") or {}
                recs = payload.get("recommendations") or []
                source = ""
                if recs and isinstance(recs[0].get("recommendation"), dict):
                    source = str(recs[0]["recommendation"].get("source") or "")[:24]
                cur.execute(
                    "INSERT INTO `recommendation_log` "
                    "(session_id, user_id, user_query, intent_goal, "
                    " final_risk_level, success, recommend_count, total_time_ms, "
                    " recommendations, compliance_report, portfolio, "
                    " behavior_boosted, source) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (
                        str(payload.get("session_id") or "")[:16],
                        str(payload.get("user_id") or "")[:16],
                        str(intent.get("raw_query") or "")[:500],
                        str(intent.get("investment_goal") or "")[:32],
                        str(risk.get("final_risk_level") or "")[:8],
                        1 if payload.get("success") else 0,
                        len(recs),
                        float(payload.get("total_time_ms") or 0),
                        json.dumps(recs, ensure_ascii=False, default=str),
                        json.dumps(payload.get("compliance") or {},
                                   ensure_ascii=False, default=str),
                        json.dumps(payload.get("portfolio") or {},
                                   ensure_ascii=False, default=str),
                        json.dumps(payload.get("behavior_boosted") or [],
                                   ensure_ascii=False, default=str),
                        source,
                    ))
                self.query_count += 1
                return True
        except Exception as e:                            # noqa: BLE001
            self.last_error = f"推荐审计落库失败: {e}"
            log.error("%s — 推荐结果未落库(不阻塞主流程)", self.last_error)
            return False


# 统一构造入口 — CLI 与 Web 共用                                                  #
#: ``build_customer_source`` 的返回值, 供 /api/runtime_mode 如实展示
SOURCE_MYSQL = "mysql"
SOURCE_MOCK = "mock"
SOURCE_MYSQL_FALLBACK = "mysql-fallback"


def build_customer_source(cfg, strict: bool = False):
    """按配置构造客户数据源, 返回 ``(source, mode)``.

    ``mode`` 取值:
        mysql           —— 从 MySQL 读到数据 (生产形态)
        mock            —— 配置里显式指定用内置演示数据
        mysql-fallback  —— 配了 mysql 但库连不上, 已回退演示数据

    为什么统一在这里构造: 原先 ``api/server.py`` 与 ``main.py`` 各自
    ``MockDataSource()``, 两处一改就漂移。抽成工厂后换客户数据源只改一处。
    """
    want = (getattr(cfg, "source", "") or SOURCE_MYSQL).strip().lower()
    if want == SOURCE_MOCK:
        log.warning("客户数据源 = 内置演示数据 (LC_CUSTOMER_SOURCE=mock) — "
                    "客户档案与行为事件均非真实数据")
        return MockDataSource(), SOURCE_MOCK

    try:
        src = MySQLDataSource(cfg, strict=True)
    except MySQLUnavailableError as e:
        log.error("客户库不可用 — 本次回退到内置演示数据。"
                  "客户档案/行为事件**不是**真实数据, 请检查 %s:%s 与 .env 的 "
                  "LC_MYSQL_* 配置。原因: %s", cfg.host, cfg.port, e)
        return MockDataSource(), SOURCE_MYSQL_FALLBACK

    n = len(src.get_all_user_ids())
    if n == 0:
        log.warning("客户库已连上但 `customer` 表是空的 — "
                    "先跑一次 python3 scripts/build_customer_db.py --init --seed")
    else:
        log.info("客户数据源: MySQL %s:%s/%s — %d 位客户",
                 cfg.host, cfg.port, cfg.database, n)
    return src, SOURCE_MYSQL
