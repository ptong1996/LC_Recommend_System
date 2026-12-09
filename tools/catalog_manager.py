# _*_ coding : utf-8 _*_
"""产品库统一刷新管理器 — 保证"产品库一变, 全链路都跟着变".

为什么需要它
产品库 (data/products.json) 不止被一个地方读. 除了数据源本身, 还有一堆**派生
状态**在服务启动时一次性建好, 之后就不再看产品库了:

    ┌───────────────────────┬─────────────────────────────────────────────┐
    │ 组件                   │ 之前的问题                                    │
    ├───────────────────────┼─────────────────────────────────────────────┤
    │ LocalJSONDataSource   │ 内存副本; 有 reload() 但没人调用                │
    │ HybridDataSource 缓存  │ TTL 5 分钟, 过期才重建                        │
    │ KnowledgeGraph        │ ⚠️ 只在启动时 build 一次, 产品库更新后**永不重建**│
    │ 向量库索引             │ ⚠️ 同上 — 语义召回永远用老产品的向量            │
    │ MatchingAgent         │ 持有 kg / vector_store 的对象引用              │
    │ RecommendationOrch.   │ 同上                                          │
    │ 客户持仓 (MockDataSource)│ ⚠️ 产品被删除后持仓指向不存在的产品 (悬空引用) │
    │ 前端 state.products   │ ⚠️ 只在页面加载时拉一次, 不感知后端更新         │
    └───────────────────────┴─────────────────────────────────────────────┘

本模块把这些串成一条**幂等的刷新链**, 任何写产品库的动作 (每日同步 / CLI /
手工编辑) 之后调用 ``reload()``, 全链路就都对齐了:

    1. 重读本地 JSON
    2. 重建知识图谱 (概念→产品边由属性规则派生, 产品没了边自然消失)
    3. 向量库**增量覆盖**: 灌入新库 + 摘掉已下架的旧向量 (不留空窗)
    4. 把新的 kg 引用回填给 orchestrator / matching_agent
    5. 清空会话缓存 (里面的推荐结果引用着老产品)
    6. 校验客户持仓是否悬空, 悬空的记进报告 (不自动改客户数据)
    7. 刷新 runtime_mode / catalog_version, 回写向量索引清单

另外提供 ``ensure_fresh()``: 便宜的"按需自愈". 定时同步脚本、别的进程、甚至
有人直接 vim 改 json, 服务端下次处理产品类请求时都会发现并自动重载 —— 不需要
重启服务.

以及 ``sync()``: 调 tools/product_sync.py 拉数落库, 成功后自动接一次 reload.

以及 ``start_scheduler()``: 进程内每日定时同步 (也可不用, 交给系统 cron 跑
scripts/sync_products.py).
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Dict, List, Optional

from tools.indexer import index_products, manifest_for_store
from tools.kg_builder import build_static_kg

log = logging.getLogger("lc_recommend_system.catalog")


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


# 调度工具 (被 CatalogManager 与 scripts/sync_products.py 共用)                  #
def next_run_time(interval_hours: int, at_hour: int) -> datetime:
    """算下一次该跑的时间.

    interval_hours >= 24 且给了合法 at_hour → 每天 at_hour:10 跑;
    否则 → 从现在起 interval_hours 小时后.
    """
    now = datetime.now()
    if interval_hours >= 24 and 0 <= at_hour <= 23:
        target = now.replace(hour=at_hour, minute=10, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        return target
    return now + timedelta(hours=max(1, interval_hours))


def run_scheduler(tick, *, interval_hours: int, at_hour: int,
                  stop_event: threading.Event,
                  sleep_slice: float = 30.0,
                  on_next=None) -> None:
    """阻塞式调度循环 — 到点就调 ``tick()``, 异常不外抛.

    分片等待 (默认 30 秒一片), 保证 stop_event 能被及时响应.
    """
    while not stop_event.is_set():
        nxt = next_run_time(interval_hours, at_hour)
        if on_next:
            on_next(nxt)
        wait = max(1.0, (nxt - datetime.now()).total_seconds())
        while wait > 0 and not stop_event.is_set():
            chunk = min(sleep_slice, wait)
            if stop_event.wait(chunk):
                return
            wait -= chunk
        if stop_event.is_set():
            return
        try:
            tick()
        except Exception:                                # noqa: BLE001
            log.exception("定时任务执行失败 (下一轮继续)")


# 结果                                                                        #
@dataclass
class ReloadResult:
    """一次全链路刷新的结果."""

    reloaded: bool = False
    reason: str = "manual"
    at: str = ""
    duration_ms: int = 0
    product_count: int = 0
    active_count: int = 0
    kg_nodes: int = 0
    kg_edges: int = 0
    vector_size: int = 0
    catalog_version: str = ""
    prev_catalog_version: str = ""
    sessions_cleared: int = 0
    dangling_holdings: Dict[str, List[str]] = field(default_factory=dict)
    errors: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict:
        d = asdict(self)
        d["dangling_customers"] = len(self.dangling_holdings)
        d["dangling_total"] = sum(len(v) for v in self.dangling_holdings.values())
        return d

    def summary(self) -> str:
        return (f"产品库刷新({self.reason}): {self.active_count}/{self.product_count} 在售 · "
                f"KG {self.kg_nodes}节点/{self.kg_edges}边 · 向量库 {self.vector_size} 条 · "
                f"catalog={self.catalog_version} · {self.duration_ms}ms"
                + (f" · ⚠️ 悬空持仓 {len(self.dangling_holdings)} 位客户"
                   if self.dangling_holdings else ""))


# 管理器                                                                      #
class CatalogManager:
    """产品库刷新链 + 同步调度.

    :param state: 服务端 AppState (需要 data_source / kg / vector_store /
                  llm_client / orchestrator / runtime_mode / sessions).
    :param library_path: 产品库路径 (默认取 data_source 的).
    """

    def __init__(self, state, *,
                 library_path: Optional[str] = None,
                 sync_config=None):
        self.state = state
        self.library_path = library_path or str(getattr(state.data_source, "product_path", ""))
        self.sync_config = sync_config
        self.last_reload: Optional[ReloadResult] = None
        self.last_sync: Optional[Dict] = None
        self._indexed_ids: set = set()
        self._lock = threading.RLock()
        self._sched_thread: Optional[threading.Thread] = None
        self._sched_stop = threading.Event()

    # 同步服务 (lazy — 没配产品系统就不构造)                                 #
    def _load_sync_config(self):
        """读产品系统配置 (memoized). **不构造客户端**, 读不到就返回 None.

        与 ``_build_sync_service`` 分开, 是因为"配置摘要"和"能连上上游"是两件事:
        手工上传 Excel 只需要前者 (库路径 / 备份保留 / prune 策略), 与上游是否
        配通毫无关系。
        """
        if self.sync_config is None:
            from config import ProductSystemConfig
            self.sync_config = ProductSystemConfig.from_env()
        return self.sync_config

    def _sync_config_safe(self):
        """``_load_sync_config`` 的吞异常版 —— 给"状态查询"这类不该因配置报错而崩的路径用."""
        try:
            return self._load_sync_config()
        except Exception as e:                            # noqa: BLE001
            log.warning("产品系统配置读取失败: %s", e)
            return None

    def _service_kwargs(self) -> Dict:
        """``ProductSyncService`` 的公共构造参数 —— **不含 client**.

        取配置时吞掉异常: 配置本身读不出来 (字段缺 / 类型错) 时退回默认值,
        也绝不能让"导一张表"这件事因此失败。
        """
        kwargs: Dict = {"library_path": self.library_path}
        try:
            cfg = self._load_sync_config()
        except Exception as e:                            # noqa: BLE001
            log.warning("产品系统配置读取失败, 落库走默认参数: %s", e)
            return kwargs
        if cfg is None:
            return kwargs
        keep = getattr(cfg, "backup_keep", None)
        if isinstance(keep, int) and keep > 0:
            kwargs["backup_keep"] = keep
        kwargs["prune"] = bool(getattr(cfg, "prune", False))
        return kwargs

    def ingest_service(self):
        """**不含客户端**的落库服务 —— 手工上传 Excel 走这条.

        曾经 ``import_products`` 复用 ``sync_service()``, 而后者要 ``create_client(cfg)``;
        于是**没配 LC_PS_* 的环境里, 选完 Excel 必得 HTTP 500** ——
        表格导入被上游接口的配置绑死了, 完全没有道理。
        """
        if getattr(self, "_ingest_service", None) is None:
            from tools.product_sync import ProductSyncService
            self._ingest_service = ProductSyncService(**self._service_kwargs())
        return self._ingest_service

    def _build_sync_service(self):
        from integrations import create_client
        from tools.product_sync import ProductSyncService

        cfg = self._load_sync_config()
        client = create_client(cfg)
        kwargs = self._service_kwargs()
        kwargs.pop("library_path", None)
        return ProductSyncService(library_path=self.library_path, client=client, **kwargs)

    def sync_service(self):
        if getattr(self, "_sync_service", None) is None:
            self._sync_service = self._build_sync_service()
        return self._sync_service

    # 刷新链                                                              #
    def reload(self, reason: str = "manual", force: bool = True,
               progress_cb=None) -> ReloadResult:
        """执行一次完整刷新链 (幂等).

        :param force: False 时只在产品库真的变了才刷 (等价 ensure_fresh).
        :param progress_cb: 可选 ``fn(done, total)``, 向量重建进度; 见 _reindex.
        """
        with self._lock:
            t0 = time.time()
            st = self.state
            res = ReloadResult(reason=reason, at=_now())

            if not force and not st.data_source.is_stale():
                res.reloaded = False
                res.catalog_version = st.data_source.catalog_version
                res.prev_catalog_version = res.catalog_version
                res.duration_ms = int((time.time() - t0) * 1000)
                self.last_reload = res
                return res

            res.prev_catalog_version = st.data_source.catalog_version

            # ---- 1. 重读本地产品库 ---- #
            try:
                st.data_source.reload_local()
            except Exception as e:                       # noqa: BLE001
                res.errors.append(f"重读产品库失败: {type(e).__name__}: {e}")
                res.duration_ms = int((time.time() - t0) * 1000)
                log.error("产品库刷新失败: %s", res.errors[-1])
                self.last_reload = res
                return res

            everything = st.data_source.all_products()
            products = st.data_source.get_products()      # 默认只在售
            res.product_count = len(everything)
            res.active_count = len(products)
            res.catalog_version = st.data_source.catalog_version

            # ---- 2. 重建知识图谱 ---- #
            try:
                kg = build_static_kg(products)
                st.kg = kg
                res.kg_nodes = len(kg.nodes)
                res.kg_edges = len(kg.edges)
                self._rebind_kg(kg)
            except Exception as e:                       # noqa: BLE001
                res.errors.append(f"重建知识图谱失败: {type(e).__name__}: {e}")
                log.exception("重建知识图谱失败")

            # ---- 3. 重建向量索引 ---- #
            try:
                res.vector_size = self._reindex(products, progress_cb=progress_cb)
            except Exception as e:                       # noqa: BLE001
                res.errors.append(f"重建向量索引失败: {type(e).__name__}: {e}")
                log.exception("重建向量索引失败")

            # ---- 4. 清会话缓存 ---- #
            try:
                sessions = getattr(st, "sessions", None)
                if isinstance(sessions, dict):
                    res.sessions_cleared = len(sessions)
                    sessions.clear()
            except Exception:                            # noqa: BLE001
                pass

            # ---- 5. 客户持仓悬空检查 ---- #
            res.dangling_holdings = self._check_dangling_holdings()

            # ---- 6. runtime_mode ---- #
            try:
                st.runtime_mode["product_count"] = res.active_count
                st.runtime_mode["product_total"] = res.product_count
                st.runtime_mode["catalog_version"] = res.catalog_version
            except Exception:                            # noqa: BLE001
                pass

            res.reloaded = True
            res.duration_ms = int((time.time() - t0) * 1000)
            self.last_reload = res
            log.info(res.summary())
            for e in res.errors:
                log.error("  ↳ %s", e)
            return res

    def ensure_fresh(self) -> bool:
        """便宜的按需自愈 — 磁盘产品库变了就刷一次. 返回是否刷了."""
        try:
            if not self.state.data_source.is_stale():
                return False
        except Exception:                                # noqa: BLE001
            return False
        self.reload(reason="auto-detect")
        return True

    # 刷新链的内部步骤                                                     #
    def _rebind_kg(self, kg) -> None:
        """把新图谱引用回填给编排器与其匹配 Agent (它们启动时各存了一份引用)."""
        orch = getattr(self.state, "orchestrator", None)
        if orch is None:
            return
        if hasattr(orch, "knowledge_graph"):
            orch.knowledge_graph = kg
        for attr in ("matching_agent", "risk_agent"):
            agent = getattr(orch, attr, None)
            if agent is not None and hasattr(agent, "knowledge_graph"):
                setattr(agent, "knowledge_graph", kg)

    def _reindex(self, products: List[Dict], progress_cb=None) -> int:
        """把新在售产品灌进向量库, 并摘掉已不在售的旧向量 —— 全程不留空窗.

        不能 ``store.clear()`` 再重灌: 刷新链虽然整体
        在锁内, 但**推荐侧读 state.vector_store 不加读锁** —— 于是管理员点
        「🔄 刷新数据 / 🔗 接口同步」之后约 5 秒里, 在途推荐的语义/规则通道
        **召回不到任何产品**, 表现为"结果缺胳膊少腿", 偶发、难复现、难排查。

        为什么不照 KG 那样"原子换引用"（``_rebind_kg``): 向量库这边持有引用的
        地方更多 (orchestrator + MatchingAgent, 以后可能还有), 换引用要逐处回填,
        漏一处就变成"刷新完还在用旧库"的静默故障。改用**就地增量覆盖**:
            1. 先把新产品向量写进去 (同 ID 覆盖) —— 库里始终有可召回的数据;
            2. 再把"不在新在售集合里"的旧 ID 删掉。
        下架产品即使短暂滞留也不会进结果: ``MatchingAgent._enrich`` 只认
        ``data_source.get_products()`` (在售), 取不到的直接丢弃。
        """
        store = self.state.vector_store
        new_ids = {p["product_id"] for p in products}
        n = index_products(store, self.state.llm_client, products,
                           kg=self.state.kg, progress_cb=progress_cb)
        stale = set(self._indexed_ids) - new_ids
        for item_id in sorted(stale):
            try:
                store.delete(item_id)
            except Exception as e:                           # noqa: BLE001
                log.warning("清理已下架产品的向量失败 (%s): %s", item_id, e)
        if stale:
            log.info("向量库已摘掉 %d 个下架产品: %s",
                     len(stale), "、".join(sorted(stale)[:5])
                     + ("…" if len(stale) > 5 else ""))
        self._indexed_ids = new_ids
        # 回写索引清单: 下次服务启动就能判定"不用重嵌"
        try:
            manifest_for_store(store, self.state.llm_client,
                               self.state.data_source.catalog_version)
        except Exception as e:                               # noqa: BLE001
            log.warning("索引清单回写失败 (不影响本次刷新): %s", e)
        return n

    def _check_dangling_holdings(self) -> Dict[str, List[str]]:
        """客户持仓里指向"产品库里已不存在"的产品 — 只报告, 不改客户数据."""
        out: Dict[str, List[str]] = {}
        ds = self.state.data_source
        try:
            uids = ds.get_all_user_ids()
        except Exception:                                # noqa: BLE001
            return out
        for uid in uids:
            try:
                profile = ds.get_user_profile(uid)
            except Exception:                            # noqa: BLE001
                continue
            if not profile:
                continue
            missing = [pid for pid in (profile.get("holding_products") or [])
                       if ds.get_product_by_id(pid) is None]
            if missing:
                out[uid] = missing
        return out

    # 同步                                                                #
    def sync(self, *, dry_run: Optional[bool] = None, since: Optional[str] = None,
             trigger: str = "manual") -> Dict:
        """从产品系统拉数 → 落库 → (有变化时) 刷新全链路.

        返回 ``{"report": {...}, "reload": {...}|None, "ok": bool}``.
        """
        cfg = self.sync_config
        if cfg is None:
            from config import ProductSystemConfig
            cfg = self.sync_config = ProductSystemConfig.from_env()

        # ⚠️ 只在"确实没配数据源"时提前返回. **不要**在这里按 provider/file_path 下
        # 更细的断言 —— 调用方可以注入现成的客户端 (`cm._sync_service = ...`,
        # scripts/verify_chain.py 与单测都这么做), 那种情况下配置字段有没有填
        # 根本无关紧要; 抢在 sync_service() 之前拦截会把这条路一起堵死.
        # 真正的"构造不出来"由下面的 except 兜住, 并原样带上底层原因
        # (provider=file 时报的是 "文件模式未配置取数文件 (LC_PS_FILE_PATH)")。
        if cfg.provider == "mock" and not cfg.base_url and not cfg.file_path:
            return {"ok": False, "skipped": True,
                    "detail": "产品系统接口未配置 (LC_PS_PROVIDER/LC_PS_BASE_URL) — "
                              "已跳过同步", "report": None, "reload": None}

        dry = cfg.dry_run if dry_run is None else dry_run
        try:
            svc = self.sync_service()
        except Exception as e:                           # noqa: BLE001
            log.error("构造同步服务失败: %s", e)
            return {"ok": False, "detail": f"构造同步服务失败: {e}",
                    "report": None, "reload": None}

        report = svc.sync(dry_run=dry, since=since, trigger=trigger)
        self.last_sync = report.to_dict()
        rd: Optional[Dict] = None
        # 只有产品数据真的变了才需要重建 KG/向量库;
        # 仅更新 _meta.last_sync 的那种写入不必付这个代价 (服务端的
        # ensure_fresh 也会自己判断).
        if report.written and report.changed > 0:
            rd = self.reload(reason=f"sync:{trigger}").to_dict()
        return {
            "ok": not report.errors,
            "dry_run": dry,
            "report": report.to_dict(),
            "reload": rd,
        }

    def import_products(self, records, *, source: str, source_kind: str = "excel",
                        dry_run: bool = False,
                        source_file: Optional[str] = None,
                        source_sheet: Optional[str] = None,
                        missing_policy: str = "keep",
                        data_date: Optional[str] = None,
                        trigger: str = "import",
                        progress_cb=None) -> Dict:
        """把**已经拿到的一批记录**落进产品库 (界面「📥 导入产品库」上传 Excel).

        与 ``sync()`` 是同一个落库内核 (``ProductSyncService.ingest``) ——
        归一化 / 校验 / 差量合并 / 备份 / 审计 / 原子写全部复用, 所以"接口同步"
        与"表格导入"不会有第二套口径。

        :param records:  扁平记录列表 (Excel 行 → ``tools/excel_import`` 已转好).
        :param missing_policy: 库内有、本次表里没出现的产品: 默认 ``keep``
            (**不动它们**) —— 手工上传的表常常只是全量的一部分, 默认下架会把
            其余产品错误停售。要在界面上显式勾选才走 ``deactivate``。

        返回 ``{"ok", "dry_run", "report", "reload"}`` —— 与 ``sync()`` 同构,
        前端可以共用同一套结果渲染。
        """
        try:
            svc = self.ingest_service()
        except Exception as e:                           # noqa: BLE001
            log.error("构造落库服务失败: %s", e)
            return {"ok": False, "detail": f"构造落库服务失败: {e}",
                    "report": None, "reload": None}

        report = svc.ingest(records, source=source, source_kind=source_kind,
                            trigger=trigger, dry_run=dry_run,
                            source_file=source_file, source_sheet=source_sheet,
                            missing_policy=missing_policy, data_date=data_date)
        self.last_sync = report.to_dict()
        rd: Optional[Dict] = None
        # 只有产品数据真的变了才重建 KG/向量库 (与 sync 一致)
        if report.written and report.changed > 0:
            # 只在真的有回调时才把 progress_cb 传下去 —— 这样即便 reload
            # 被替换成只认 reason 的桩 (测试/子类), 也不会因多一个 kwarg 而炸
            rd = (self.reload(reason=f"import:{trigger}", progress_cb=progress_cb)
                  if progress_cb is not None
                  else self.reload(reason=f"import:{trigger}")).to_dict()
        return {
            "ok": not report.errors,
            "dry_run": dry_run,
            "report": report.to_dict(),
            "reload": rd,
        }

    def sync_brief(self) -> Dict:
        """轻量同步状态 — 给 ``/api/products/status`` 这类高频轮询接口用.

        ``last_sync`` 只活在内存里, 服务一重启就没了; 这里回退到审计日志的最后
        一条, 否则前端会一直显示"待首次运行" —— 明明昨天/刚刚同步过.
        (完整的 client / 历史 / 备份列表走 ``sync_status()``, 那个要读目录, 别放进轮询.)
        """
        cfg = self._sync_config_safe()

        last = self.last_sync
        if last is None:
            try:
                # 读审计日志不需要客户端 —— 曾经这里走 sync_service(), 在没配
                # LC_PS_* 的环境里必然抛异常, 于是"刚手工导入完"徽标却显示
                # "同步: 未启用", 让人以为没生效.
                rows = self.ingest_service().last_reports(1)
                last = rows[0] if rows else None
            except Exception:                            # noqa: BLE001
                last = None

        return {
            "config": cfg.describe() if cfg is not None else {},
            "last_sync": last,
            "scheduler_running": bool(self._sched_thread
                                      and self._sched_thread.is_alive()),
        }

    def sync_status(self) -> Dict:
        """同步配置 + 最近几次同步记录 (前端"产品库同步"面板用)."""
        cfg = self._sync_config_safe()
        out: Dict = {
            "config": cfg.describe() if cfg is not None else {},
            "scheduler_running": bool(self._sched_thread and self._sched_thread.is_alive()),
            "last_sync": self.last_sync,
            "last_reload": self.last_reload.to_dict() if self.last_reload else None,
        }
        # 历史 / 备份只读本地文件, 不需要客户端 —— 与"上游是否配通"无关
        try:
            svc = self.ingest_service()
            out["history"] = svc.last_reports(10)
            out["backups"] = svc.list_backups()[:10]
        except Exception as e:                           # noqa: BLE001
            out["history"] = []
            out["backups"] = []
            log.warning("读取同步历史失败: %s", e)
        # 客户端信息单独一段: 没配产品系统时会失败, 但那不该让历史/备份一起消失
        try:
            client = self.sync_service().client
            out["client"] = client.describe() if client else {}
        except Exception as e:                           # noqa: BLE001
            out["client"] = {"error": f"{type(e).__name__}: {e}"}
        return out

    def sync_health(self) -> Dict:
        """只做连通性自检, 不写库."""
        try:
            svc = self.sync_service()
            return svc.client.health() if svc.client else {"ok": False,
                                                           "detail": "未配置客户端"}
        except Exception as e:                           # noqa: BLE001
            return {"ok": False, "detail": f"{type(e).__name__}: {e}"}

    # 定时调度                                                            #
    def start_scheduler(self) -> bool:
        """启动进程内定时同步线程. 返回是否真的启动了."""
        cfg = self._sync_config_safe()
        if cfg is None:
            return False
        if not cfg.enabled:
            log.info("产品库定时同步未启用 (LC_PS_ENABLED=0)")
            return False
        if self._sched_thread and self._sched_thread.is_alive():
            return True
        self._sched_stop.clear()
        self._sched_thread = threading.Thread(
            target=self._scheduler_loop, name="lc-product-sync", daemon=True,
        )
        self._sched_thread.start()
        log.info("产品库定时同步已启动: 每 %d 小时 (每日 %02d:10 优先)",
                 cfg.interval_hours, cfg.run_at_hour)
        return True

    def stop_scheduler(self) -> None:
        self._sched_stop.set()

    def _scheduler_loop(self) -> None:
        cfg = self.sync_config
        if cfg is not None and cfg.sync_on_startup:
            try:
                log.info("启动时同步产品库 …")
                self.sync(trigger="startup")
            except Exception:                            # noqa: BLE001
                log.exception("启动同步失败 (忽略, 继续调度)")

        def _tick():
            try:
                self.sync(trigger="scheduler")
            except Exception:                            # noqa: BLE001
                log.exception("定时同步失败 (下一轮继续)")

        run_scheduler(
            _tick,
            interval_hours=cfg.interval_hours if cfg else 24,
            at_hour=cfg.run_at_hour if cfg else 6,
            stop_event=self._sched_stop,
            on_next=lambda nxt: log.info("下次产品库同步: %s",
                                         nxt.isoformat(timespec="seconds")),
        )

    # 状态                                                                #
    def status(self) -> Dict:
        st = self.state
        return {
            "library_path": self.library_path,
            "catalog_version": st.data_source.catalog_version,
            "is_stale_on_disk": st.data_source.is_stale(),
            "product_count": len(st.data_source.all_products()),
            "active_count": len(st.data_source.get_products()),
            "kg_nodes": len(st.kg.nodes),
            "kg_edges": len(st.kg.edges),
            "vector_size": st.vector_store.size,
            "indexed_ids": len(self._indexed_ids),
            "last_reload": self.last_reload.to_dict() if self.last_reload else None,
            "scheduler_running": bool(self._sched_thread and self._sched_thread.is_alive()),
            "data_source": st.data_source.stats(),
        }


__all__ = ["CatalogManager", "ReloadResult", "run_scheduler", "next_run_time"]
