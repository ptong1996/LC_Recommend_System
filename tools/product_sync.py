# _*_ coding : utf-8 _*_
"""产品库同步 — 从产品系统拉数 → 归一化 → 校验 → 差量合并 → 原子落库 → 审计.

设计要点 (都是为了"每天自动跑、跑完不能把库搞坏")
1. **原子写**: 先写 ``products.json.tmp`` 再 ``os.replace`` —— 服务端任何时刻读到的
   都是完整文件, 不会读到写了一半的 JSON.
2. **先备份**: 每次落库前把旧库复制到 ``data/backups/``, 只保留最近 N 份.
3. **差量合并**: 只把**真的变了**的产品标为 updated; 本地维护字段 (status/
   first_seen_at 等) 不被上游覆盖; 上游不再返回的产品默认**下架 (status=inactive)**
   而不是物理删除 —— 客户持仓 / 历史会话还引用着它.
4. **落库前校验**: 结构性错误 (缺主键/缺名称/风险等级非法) 的单条产品直接拒收并
   记进报告; 存疑数据 (收益率量级离谱、与成立以来严重背离) 照收但打 WARN.
5. **审计留痕**: 每次同步往 ``data/sync_audit.jsonl`` 追加一行, 可回溯"哪天动了什么".
6. **可 dry-run**: ``--dry-run`` 只算不写, 上线前先看变更清单.

用法 (CLI 见 scripts/sync_products.py):
    from integrations import create_client
    from tools.product_sync import ProductSyncService

    svc = ProductSyncService("data/products.json", create_client(cfg))
    report = svc.sync()
    report.added, report.updated, report.warnings, ...

两条入口, **共用同一套落库逻辑** (归一化 / 校验 / 差量合并 / 备份 / 审计 / 原子写):
    - ``sync()``   —— 从产品系统接口拉数 (每日定时/手工)
    - ``ingest()`` —— 由调用方直接喂记录: 手工上传的 Excel
      (``tools/excel_import.py`` → ``POST /api/products/import``)
两条入口若各写一份合并逻辑, 迟早漂移成"接口进来的产品会下架、表进来的不会"这种
说不清的差异 —— 所以 ingest 是唯一实现, sync 只是"取数 + ingest"。
"""
from __future__ import annotations

import functools
import json
import logging
import os
import shutil
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

try:                       # POSIX 才有; 非 POSIX 平台退化为"仅进程内互斥 + 告警"
    import fcntl
except ImportError:        # pragma: no cover - 非 POSIX
    fcntl = None           # type: ignore[assignment]

from tools.product_schema import (
    ISSUER, LOCAL_ONLY_FIELDS, STATUS_ACTIVE, authoritative_fields,
    library_fingerprint, normalize_record, parse_status, validate_product,
)

# products.json 的 _meta 版本号 — 上游结构变一次升一次, 别在函数里写裸字符串
META_VERSION = "2.1"

log = logging.getLogger("lc_recommend_system.product_sync")

DEFAULT_BACKUP_KEEP = 14              # 备份保留份数
DEFAULT_AUDIT_NAME = "sync_audit.jsonl"


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _serialized_write(method):
    """把整个方法体放进实例的 ``_write_guard`` —— 用在真正会写盘的入口上.

    用装饰器而不是给 ``ingest`` 包一层转发: 那个方法有十几个关键字参数,
    手抄一遍转发迟早抄漏一个 —— 而且抄漏了不会报错, 只会"某个选项静默不生效"。

    为什么定义在模块层而不是类里: 类体内装饰器会拿到 staticmethod 对象,
    那要求 Python ≥3.10 才可直接调用; 放模块层就没有这层版本耦合。
    """
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._write_guard():
            return method(self, *args, **kwargs)
    return wrapper


def _norm_status(raw) -> str:
    """上游状态 → active/inactive.

    实现委托 ``product_schema.parse_status``, 保证"归一化时写进库的 status"和
    "合并时再判一次的 status"永远是同一套口径 (历史上两处各写一份词表,
    加一个"暂停"说法就只改了一边).
    """
    return parse_status(raw, default=STATUS_ACTIVE)


# 报告                                                                        #
@dataclass
class SyncReport:
    """一次同步的结果 — 前端 / CLI / 审计日志共用同一份结构."""

    started_at: str = ""
    finished_at: str = ""
    duration_ms: int = 0
    source: str = ""                       # 上游名 (客户端名 / 上传文件名)
    source_kind: str = "product-system"    # product-system / excel
    source_file: Optional[str] = None      # 仅 excel 导入: 源文件名
    source_sheet: Optional[str] = None     # 仅 excel 导入: 工作表名
    mode: str = "full"                     # full / incremental
    dry_run: bool = False
    written: bool = False                  # 文件是否被写过 (含只更新 _meta 的情况)
    meta_only: bool = False                # 只有 _meta.last_sync 变了, 产品数据没变

    fetched: int = 0                        # 上游返回记录数
    accepted: int = 0                       # 通过校验的记录数
    rejected: int = 0                       # 结构性错误被拒收的记录数

    added: List[str] = field(default_factory=list)
    updated: List[str] = field(default_factory=list)
    unchanged: List[str] = field(default_factory=list)
    # 库内有、本次来源里没出现的产品 (见 missing_policy="keep")
    kept_untouched: List[str] = field(default_factory=list)
    reactivated: List[str] = field(default_factory=list)
    deactivated: List[str] = field(default_factory=list)
    removed: List[str] = field(default_factory=list)

    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    changed_fields: Dict[str, List[str]] = field(default_factory=dict)

    data_date: Optional[str] = None
    product_count: int = 0
    active_count: int = 0
    catalog_version: str = ""
    prev_catalog_version: str = ""
    backup_path: Optional[str] = None
    library_path: str = ""
    # 内部: 报告创建时刻 —— 让 duration_ms 能把"取数/解析"的时间也算进去
    _t0: float = field(default_factory=time.time, repr=False, compare=False)

    @property
    def changed(self) -> int:
        return len(self.added) + len(self.updated) + len(self.reactivated) \
            + len(self.deactivated) + len(self.removed)

    def summary(self) -> str:
        parts = [f"上游 {self.fetched} 条 → 采纳 {self.accepted} 条"]
        if self.added:
            parts.append(f"新增 {len(self.added)}")
        if self.updated:
            parts.append(f"更新 {len(self.updated)}")
        if self.reactivated:
            parts.append(f"恢复在售 {len(self.reactivated)}")
        if self.deactivated:
            parts.append(f"下架 {len(self.deactivated)}")
        if self.removed:
            parts.append(f"删除 {len(self.removed)}")
        if self.kept_untouched:
            parts.append(f"未出现在本次数据中、保持原状 {len(self.kept_untouched)}")
        if not self.changed:
            parts.append("无变化")
        parts.append(f"库内 {self.product_count} 只 (在售 {self.active_count})")
        if self.rejected:
            parts.append(f"拒收 {self.rejected}")
        if self.warnings:
            parts.append(f"告警 {len(self.warnings)}")
        return "; ".join(parts)

    def to_dict(self) -> Dict:
        d = asdict(self)
        d.pop("_t0", None)
        d["changed_total"] = self.changed
        d["summary"] = self.summary()
        return d


# 同步服务                                                                     #
class ProductSyncService:
    """把"产品系统 → data/products.json"这条链路封装成一个可测的对象."""

    def __init__(self,
                 library_path: str = "data/products.json",
                 client=None,
                 *,
                 aliases: Optional[Dict[str, List[str]]] = None,
                 backup_keep: int = DEFAULT_BACKUP_KEEP,
                 backup_dir: Optional[str] = None,
                 audit_path: Optional[str] = None,
                 prune: bool = False,
                 data_date: Optional[str] = None):
        """
        :param library_path: 本地产品库路径.
        :param client:       BaseProductSystemClient (None → 由调用方注入, sync 时必填)
        :param aliases:      额外字段别名 {规范名: [上游字段名...]}, 补 FIELD_ALIASES
        :param backup_keep:  保留最近多少份备份.
        :param prune:        True = 上游不再返回的产品**物理删除**; False(默认) = 下架.
        :param data_date:    强制指定数据日期 (默认取上游首条记录的 data_date).
        """
        self.library_path = Path(library_path)
        self.client = client
        self.aliases = aliases
        self.backup_keep = max(1, int(backup_keep))
        self.backup_dir = Path(backup_dir or (self.library_path.parent / "backups"))
        self.audit_path = Path(audit_path or (self.library_path.parent / DEFAULT_AUDIT_NAME))
        self.prune = prune
        self.data_date_override = data_date
        # "读-合并-写"整段的互斥 (见 _write_guard); 实例级 RLock, 可重入
        self._write_lock = threading.RLock()

    # 写互斥                                                              #
    @contextmanager
    def _write_guard(self):
        """把 **load → merge → write** 整段串起来: 进程内线程锁 + 跨进程 flock.

        为什么 "原子写" 还不够 (v0.11.1 / P1-5):
            ``_atomic_write`` 只保证"文件不会出现半截", 但写序列之间没有互斥。
            两个写者交错时 —— 例如管理员在页面上传 Excel 的同时, cron 正在跑
            ``scripts/sync_products.py`` (独立进程):
                A.load → B.load → A.write(A') → B.write(B')
            B' 覆盖 A', **A 导入的产品永久丢失, 且两边审计日志都记"成功"**。
            这类"静默丢数据"比报错危险得多, 所以必须真互斥而不是"写得原子就行"。

        锁文件固定为 ``<库路径>.lock`` (不进版本库, 见 .gitignore)。
        flock 失败 (网络盘 / 无权限) 时降级为"仅进程内互斥"并**告警** ——
        不能因为加不上锁就拒绝落库, 但也绝不静默。
        """
        with self._write_lock:
            fh = None
            if fcntl is not None:
                lock_path = self.library_path.with_suffix(
                    self.library_path.suffix + ".lock")
                try:
                    lock_path.parent.mkdir(parents=True, exist_ok=True)
                    fh = open(lock_path, "a+")
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                except OSError as e:
                    log.warning(
                        "产品库跨进程文件锁不可用 (%s: %s) — 本次仅保证进程内互斥, "
                        "请勿同时运行多个写入进程", lock_path, e)
                    if fh is not None:
                        try:
                            fh.close()
                        except OSError:
                            pass
                    fh = None
            try:
                yield
            finally:
                if fh is not None:
                    try:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                    finally:
                        fh.close()

    # 读                                                                  #
    def load_library(self) -> Tuple[Dict[str, Dict], Dict]:
        """读当前产品库 → (products, meta). 文件不存在则返回空库."""
        if not self.library_path.exists():
            return {}, {}
        with open(self.library_path, encoding="utf-8") as f:
            raw = json.load(f)
        products = raw.get("products") or {}
        if isinstance(products, list):        # 兼容误写成数组的情况
            products = {p["product_id"]: p for p in products if p.get("product_id")}
        return products, (raw.get("_meta") or {})

    # 主流程                                                              #
    def sync(self,
             *,
             dry_run: bool = False,
             prune: Optional[bool] = None,
             since: Optional[str] = None,
             trigger: str = "manual") -> SyncReport:
        """从**产品系统接口**拉数并落库.

        :param dry_run: True 只算变更不落库 (仍会拉数 + 校验).
        :param prune:   覆盖实例级 prune 设置.
        :param since:   增量拉取起点 (ISO 时间); 上游不支持则忽略.
        :param trigger: 触发来源 (manual / scheduler / api), 写进审计.

        真正的合并/落库在 ``ingest()`` —— 这里只负责"取数", 取数失败时**不落库**,
        但同样写一条审计 (否则"今天同步失败了"在界面上完全看不出来).
        """
        if self.client is None:
            raise ValueError("未注入产品系统客户端 — 请先设置 ProductSyncService.client")

        rep = SyncReport(source=self.client.name, source_kind="product-system",
                         mode="incremental" if since else "full",
                         dry_run=dry_run, library_path=str(self.library_path))
        try:
            records = self.client.fetch_products(since=since)
        except Exception as e:                       # noqa: BLE001
            rep.errors.append(f"取数失败: {type(e).__name__}: {e}")
            rep.finished_at = _now()
            self._append_audit(rep, trigger)
            log.error("产品库同步失败: %s", rep.errors[-1])
            return rep
        rep.fetched = len(records)
        # 接口每日返回**全量在售**产品 → "没出现"就是停售, 语义是 deactivate.
        # (手工上传的表不走这条路径, 见 ingest 的 missing_policy 说明)
        return self.ingest(records, source=self.client.name, trigger=trigger,
                           source_kind="product-system", dry_run=dry_run,
                           prune=prune, mode=rep.mode, missing_policy="deactivate",
                           report=rep)

    @_serialized_write
    def ingest(self,
               records: List[Dict],
               *,
               source: str,
               source_kind: str = "excel",
               trigger: str = "import",
               dry_run: bool = False,
               prune: Optional[bool] = None,
               mode: str = "full",
               data_date: Optional[str] = None,
               source_file: Optional[str] = None,
               source_sheet: Optional[str] = None,
               missing_policy: str = "keep",
               report: Optional[SyncReport] = None) -> SyncReport:
        """把一批**已经拿到的**记录落进产品库 —— Excel 导入与接口同步共用.

        :param records:      上游记录 (扁平 dict, 字段名差异由 FIELD_ALIASES 吸收).
        :param source:       来源名 (客户端名 / 上传文件名).
        :param source_kind:  excel / product-system —— 写进 ``_meta.source``.
        :param missing_policy: 库内有、本次来源里**没出现**的产品怎么处理:

            - ``"keep"`` (默认)  原样保留, 只计进 ``kept_untouched``
            - ``"deactivate"``   下架 (接口每日返回全量在售时的正确语义)

            默认 keep 是刻意的: 手工上传的表**常常只是全量的一部分** (某个系列、
            某天的一批), 若按"没出现=停售"处理, 传一张 10 行的表会把另外 137 只
            全部下架 —— 而且备份也在, 但没人会想到要回滚。接口同步侧由调用方
            显式传 ``"deactivate"`` 保持原语义。
        :param report:       续用一份已初始化的报告 (sync 路径先建好并记了 fetched).
        """
        rep = report or SyncReport(source=source, source_kind=source_kind, mode=mode,
                                   dry_run=dry_run, library_path=str(self.library_path))
        rep.source = rep.source or source
        rep.source_kind = source_kind
        rep.source_file = source_file
        rep.source_sheet = source_sheet
        rep.dry_run = dry_run
        if report is None:
            rep.fetched = len(records)
        t0 = rep._t0

        current, cur_meta = self.load_library()
        rep.prev_catalog_version = cur_meta.get("catalog_version") \
            or library_fingerprint(current)
        rep.product_count = len(current)

        # ---- 2. 归一化 + 校验 ---- #
        incoming: Dict[str, Dict] = {}
        dup: List[str] = []
        for rec in records:
            try:
                p = normalize_record(rec, self.aliases)
            except Exception as e:                   # noqa: BLE001
                rep.rejected += 1
                rep.errors.append(f"记录解析失败: {type(e).__name__}: {e}")
                continue
            pid = p.get("product_id")
            if not pid:
                rep.rejected += 1
                rep.errors.append("记录缺产品代码, 已跳过")
                continue
            errs, warns = validate_product(p)
            if errs:
                rep.rejected += 1
                rep.errors.append(f"{pid} 拒收: {'; '.join(errs)}")
                continue
            for w in warns:
                rep.warnings.append(f"{pid} {w}")
            if pid in incoming:
                dup.append(pid)
            incoming[pid] = p
        if dup:
            rep.warnings.append(
                f"上游有重复产品代码 {len(dup)} 个 (后一条覆盖前一条): "
                f"{sorted(set(dup))[:5]}"
            )
        rep.accepted = len(incoming)

        # ---- 3. 差量合并 ---- #
        merged, stats = self._merge(current, incoming,
                                    prune=self.prune if prune is None else prune,
                                    missing_policy=missing_policy)
        rep.added, rep.updated, rep.unchanged = stats["added"], stats["updated"], stats["unchanged"]
        rep.reactivated, rep.deactivated = stats["reactivated"], stats["deactivated"]
        rep.removed = stats["removed"]
        rep.kept_untouched = stats["kept_untouched"]
        rep.changed_fields = stats["changed_fields"]

        # ---- 4. 数据日期 ---- #
        rep.data_date = data_date or self.data_date_override \
            or self._pick_data_date(incoming, records) or cur_meta.get("data_date")
        rep.product_count = len(merged)
        rep.active_count = sum(1 for p in merged.values()
                               if (p.get("status") or "active") == "active")
        rep.catalog_version = library_fingerprint(merged)

        if rep.errors:
            # 有拒收记录时补齐上限内的明细, 便于排查
            rep.warnings.append(f"共拒收 {rep.rejected} 条上游记录")

        # ---- 5. 落库 ---- #
        if dry_run:
            rep.finished_at, rep.duration_ms = _now(), int((time.time() - t0) * 1000)
            log.info("[dry-run] %s", rep.summary())
            return rep

        if not incoming:
            # 上游返回空 → 绝不把库清空 (多半是接口故障或参数错), 只记错误
            rep.errors.append("上游返回 0 条有效记录 — 为防误清库, 本次不做任何写入")
            rep.finished_at, rep.duration_ms = _now(), int((time.time() - t0) * 1000)
            self._append_audit(rep, trigger)
            log.error("产品库同步中止: 上游 0 条记录, 保持原库不变")
            return rep

        if rep.changed == 0:
            # 数据没变: 只更新 _meta 的同步时间, 不动 products (指纹不变)
            rep.written = True
            rep.meta_only = True
            rep.finished_at, rep.duration_ms = _now(), int((time.time() - t0) * 1000)
            self._touch_meta(merged, cur_meta, rep, records)
            self._append_audit(rep, trigger)
            log.info("产品库%s完成: %s", "导入" if source_kind == "excel" else "同步",
                     rep.summary())
            return rep

        # 时间戳必须在写库前算好 —— 否则 _meta.last_sync.at 会写进空字符串
        rep.finished_at, rep.duration_ms = _now(), int((time.time() - t0) * 1000)
        rep.backup_path = self._backup()
        self._atomic_write(merged, cur_meta, rep, records)
        rep.written = True
        self._append_audit(rep, trigger)
        log.info("产品库%s完成: %s (catalog=%s→%s)",
                 "导入" if source_kind == "excel" else "同步",
                 rep.summary(), rep.prev_catalog_version, rep.catalog_version)
        return rep

    # 合并                                                                #
    def _merge(self, current: Dict[str, Dict], incoming: Dict[str, Dict],
               prune: bool, missing_policy: str = "deactivate") -> Tuple[Dict[str, Dict], Dict]:
        """差量合并. 返回 (新库, 统计).

        :param missing_policy: 库内有、incoming 里没有的产品: ``keep`` 原样保留 /
            ``deactivate`` 下架 (prune=True 时一律物理删除，见调用方).
        """
        if missing_policy not in ("keep", "deactivate"):
            raise ValueError(f"missing_policy 只能是 keep/deactivate, 收到 {missing_policy!r}")
        now = _now()
        merged: Dict[str, Dict] = {}
        added, updated, unchanged = [], [], []
        reactivated, deactivated, removed = [], [], []
        kept_untouched: List[str] = []
        changed_fields: Dict[str, List[str]] = {}

        for pid, newp in incoming.items():
            old = current.get(pid)
            newp = dict(newp)
            newp["status"] = _norm_status(newp.get("status"))

            if old is None:
                newp["first_seen_at"] = now
                newp["updated_at"] = now
                merged[pid] = newp
                added.append(pid)
                continue

            # 本地维护字段: 优先保留本地值
            for f in LOCAL_ONLY_FIELDS:
                if f in ("status", "updated_at", "delisted_at"):
                    continue
                old_v = old.get(f)
                if old_v not in (None, "", [], {}):
                    newp[f] = old_v
            newp["first_seen_at"] = old.get("first_seen_at") or now
            old_status = old.get("status") or "active"
            if old_status == "inactive" and newp["status"] == "active":
                reactivated.append(pid)
            if newp["status"] == "active":
                newp.pop("delisted_at", None)
            elif not newp.get("delisted_at"):
                # 上游**显式**停售 → 也要记下架时间 (沿用本地已有的, 不刷新 —— 保证幂等)
                newp["delisted_at"] = old.get("delisted_at") or now

            diff = self._diff_fields(old, newp)
            if diff:
                newp["updated_at"] = now
                changed_fields[pid] = diff
                merged[pid] = newp
                # 状态从在售转下架 → 归到 deactivated, 不混进 updated.
                # 报告里"下架 N 只"必须同时覆盖"上游显式停售"和"上游不再返回"
                # 两条路径, 否则 PM 会漏掉前者.
                if old_status == "active" and newp["status"] == "inactive":
                    deactivated.append(pid)
                else:
                    updated.append(pid)
            else:
                newp["updated_at"] = old.get("updated_at") or now
                merged[pid] = newp
                unchanged.append(pid)

        # 本次来源里没出现 → 按 missing_policy 处理
        for pid, old in current.items():
            if pid in incoming:
                continue
            if prune:
                removed.append(pid)
                continue
            if missing_policy == "keep":
                # 原样保留: 连 updated_at 都不动 —— 保留"这条不是本次数据"的事实
                merged[pid] = dict(old)
                kept_untouched.append(pid)
                continue
            kept = dict(old)
            if (kept.get("status") or "active") == "active":
                kept["status"] = "inactive"
                kept["delisted_at"] = now
                kept["updated_at"] = now
                deactivated.append(pid)
            merged[pid] = kept

        return merged, {
            "added": added, "updated": updated, "unchanged": unchanged,
            "reactivated": reactivated, "deactivated": deactivated,
            "removed": removed, "kept_untouched": kept_untouched,
            "changed_fields": changed_fields,
        }

    @staticmethod
    def _diff_fields(old: Dict, new: Dict) -> List[str]:
        """比较两条档案的业务字段, 返回变化的字段名 (忽略同步流程维护的时间戳)."""
        ignore = {"updated_at", "first_seen_at"}
        fields: List[str] = []
        for k in set(old) | set(new):
            if k in ignore:
                continue
            a, b = old.get(k), new.get(k)
            if isinstance(a, (int, float)) and isinstance(b, (int, float)):
                if abs(a - b) > 1e-12:
                    fields.append(k)
            elif a != b:
                fields.append(k)
        return sorted(fields)

    @staticmethod
    def _pick_data_date(incoming: Dict[str, Dict], records: List[Dict]) -> Optional[str]:
        for p in incoming.values():
            if p.get("data_date"):
                return p["data_date"]
        for r in records:
            if isinstance(r, dict) and r.get("data_date"):
                return str(r["data_date"])
        return None

    # 落库                                                                #
    def _build_meta(self, merged: Dict[str, Dict], prev_meta: Dict,
                    rep: SyncReport, records: List[Dict]) -> Dict:
        meta = dict(prev_meta)
        meta.update({
            "version": META_VERSION,
            "generated_at": _now(),
            # 来源要能一眼区分"接口拉的"和"手工传的表" —— 两者的可信度/时效性不同
            "source": f"{rep.source_kind}:{rep.source}",
            "data_date": rep.data_date,
            "product_count": len(merged),
            "active_count": rep.active_count,
            "issuer": prev_meta.get("issuer") or ISSUER,
            "authoritative_fields": authoritative_fields(),
            "catalog_version": rep.catalog_version,
            "last_sync": {
                "at": rep.finished_at,
                "source": rep.source,
                "source_kind": rep.source_kind,
                "mode": rep.mode,
                "added": len(rep.added), "updated": len(rep.updated),
                "deactivated": len(rep.deactivated),
                "removed": len(rep.removed),
                "kept_untouched": len(rep.kept_untouched),
                "rejected": rep.rejected,
                "warnings": len(rep.warnings),
            },
            "field_notes": prev_meta.get("field_notes") or {
                "returns": "多周期**年化**收益率, 小数 (0.0123=1.23%)",
                "drawdowns": "多周期最大回撤, 正小数",
                "win_rates": "多周期区间胜率, 小数",
                "liquidity": "T0=每日开放 T{n}=最短持有n天 OD{m}=定期开放m月",
                "status": "active=在售 / inactive=已下架",
            },
            "note": prev_meta.get("note")
            or "数据来自产品系统接口每日同步, 仅供内部展业辅助.",
        })
        if rep.source_kind == "excel":
            meta["source_file"] = rep.source_file
            meta["source_sheet"] = rep.source_sheet
            meta["note"] = (f"数据来自上传的《{rep.source_file}》"
                            f"(工作表「{rep.source_sheet}」), 仅用于内部展业辅助.")
        return meta

    def _atomic_write(self, merged: Dict[str, Dict], prev_meta: Dict,
                      rep: SyncReport, records: List[Dict]) -> None:
        payload = {
            "_meta": self._build_meta(merged, prev_meta, rep, records),
            "products": merged,
        }
        self.library_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.library_path.with_suffix(self.library_path.suffix + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.library_path)        # 原子替换: 读端永远看到完整文件
        try:
            os.chmod(self.library_path, 0o600)     # 产品库含在售产品明细, 收紧权限
        except OSError:                            # pragma: no cover
            pass

    def _touch_meta(self, merged: Dict[str, Dict], prev_meta: Dict,
                    rep: SyncReport, records: List[Dict]) -> None:
        """数据没变时也要更新 _meta (记录"今天同步过了").

        注意写的是 ``merged`` 而不是从磁盘重读的 ``current`` —— 业务字段两者一致,
        但 merged 里带着本次补齐的 ``first_seen_at`` / ``updated_at``。若重读磁盘,
        首次同步时这些"入库溯源"字段会被丢掉, 于是永远补不上。
        """
        self._atomic_write(merged, prev_meta, rep, records)

    def _backup(self) -> Optional[str]:
        if not self.library_path.exists():
            return None
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        # 毫秒精度 + 同毫秒去重: 同一秒内连续两次同步不能悄悄覆盖上一个回滚点
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:-3]
        dst = self.backup_dir / f"products-{stamp}.json"
        seq = 1
        while dst.exists():
            dst = self.backup_dir / f"products-{stamp}-{seq}.json"
            seq += 1
        try:
            shutil.copy2(self.library_path, dst)
        except OSError as e:
            log.warning("产品库备份失败 (继续同步): %s", e)
            return None
        # 只保留最近 N 份
        olds = sorted(self.backup_dir.glob("products-*.json"))
        for f in olds[:-self.backup_keep]:
            try:
                f.unlink()
            except OSError:
                pass
        return str(dst)

    # 审计                                                                #
    def _append_audit(self, rep: SyncReport, trigger: str) -> None:
        line = {"trigger": trigger, **rep.to_dict()}
        try:
            self.audit_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.audit_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(line, ensure_ascii=False) + "\n")
        except OSError as e:
            log.warning("同步审计写入失败: %s", e)

    def last_reports(self, n: int = 20) -> List[Dict]:
        """读最近 n 次同步记录 (最新在前)."""
        if not self.audit_path.exists():
            return []
        out: List[Dict] = []
        with open(self.audit_path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        return list(reversed(out[-n:]))

    # 工具                                                                #
    def list_backups(self) -> List[Dict]:
        if not self.backup_dir.exists():
            return []
        rows = []
        for f in sorted(self.backup_dir.glob("products-*.json"), reverse=True):
            try:
                st = f.stat()
                rows.append({"file": f.name, "size_kb": round(st.st_size / 1024, 1),
                             "mtime": datetime.fromtimestamp(st.st_mtime)
                             .isoformat(timespec="seconds")})
            except OSError:
                continue
        return rows

    def rollback(self, backup_name: str) -> str:
        """从备份回滚产品库 (把当前库先另存为 .pre-rollback.json)."""
        with self._write_guard():
            src = self.backup_dir / os.path.basename(backup_name)
            if not src.exists():
                raise FileNotFoundError(f"备份不存在: {src}")
            if self.library_path.exists():
                safety = self.library_path.with_suffix(".json.pre-rollback")
                shutil.copy2(self.library_path, safety)
            shutil.copy2(src, self.library_path)
            log.warning("产品库已回滚: %s → %s", src.name, self.library_path)
        return str(src)


__all__ = ["SyncReport", "ProductSyncService", "DEFAULT_BACKUP_KEEP"]
