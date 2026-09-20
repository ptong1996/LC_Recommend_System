"""API 路由 — 客户查询、推荐、知识图谱、产品检索、产品库同步、市场指数、执行轨迹.

v0.9.0 (安全与过载治理) 变化:
    + **全站鉴权**  除 /api/health 与 /api/auth/* 外, 所有路由都要求登录身份。
                    实现方式是路由级的 ``dependencies=[Depends(get_current_manager)]``
                    (见文件末尾 router 定义) —— 新增路由**默认受保护**, 而不是
                    指望后来人记得加装饰器。
    + **行级数据权限**  客户相关接口一律经 ``api.deps.load_customer_or_404``;
                    ``/api/users`` 走 ``find_customers(manager_id=当前登录人)``,
                    经理只能看到自己名下客户 (admin 看全部)。
    + **管理接口需管理员**  reload / sync / sync/rollback / import 四个破坏性接口
                    加 ``require_admin`` + 操作审计 (谁/何时/改了什么)。
    + **推荐并发闸门 + 限流 + 结果缓存**  见 recommend。
    + ``/api/users`` 的 ``limit`` 加硬上限 (此前无上限, 一个请求即可拖走全量名单)。
    + ``/api/runtime_mode`` 收敛为仅运行态字段, 不再输出服务器绝对路径等内部信息。
    + ``/api/explain`` 返回自检用的 ``rule_evaluation`` 时不再外泄内部路径。

v0.8.4 变化:
    + /api/products/import          POST  **上传 Excel 直接建库** (multipart):
                                         解析 → 归一化 → 差量合并 → 备份 → 原子写,
                                         并自动刷新 KG / 向量库; 支持 dry_run 预检.
                                         与 /products/sync 共用同一套落库内核.

v0.7 (产品经理版) 变化:
    + /api/products/sync            POST  立即从产品系统拉数并更新产品库 (自动刷新全链路)
    + /api/products/sync/status     GET   同步配置 / 客户端信息 / 同步历史 / 备份列表
    + /api/products/sync/health     GET   产品系统连通性自检 (不写库)
    + /api/products/sync/rollback   POST  从备份回滚产品库
    + /api/products/reload          POST  纯重读本地产品库并重建 KG/向量库
    + /api/users?user_id=&name=    客户号**精确唯一**, 姓名模糊可多条 (重名提示)
    + /api/indices?refresh=1       市场指数改为**真实行情** (腾讯/新浪, 带缓存与降级)
    + /api/products?status=&include_inactive=  产品库浏览可含已下架产品
    + /api/explain 返回 benchmark_detail   业绩比较基准的结构化解释
    + /api/users/{id}/kg           客户专属知识图谱 (含 USER 节点)
    + /api/products/{id}/peers     同类产品对比 (同分类同开放方式)
    + /api/products/{id}/performance   收益曲线锚定多周期真实业绩点
    + /api/products/facets         产品库筛选项全集 (系列/分类/风险/开放方式)
    + /api/knowledge_graph/tree    分层图谱 (产品线 → 系列 → 产品) —— 可视化入口,
                                   全量 174 节点铺开不可读, 见 tools/kg_view.py

已下线 (能力被替代 / 无消费方, 不保留兼容路径 —— 前端已全部核对过无人调用):
    - /api/products/source              v0.5 起 · 数据源改为纯本地, 不再有在线产品数据
    - /api/state_contract               v0.5 起 · 系统定位调整后不再需要
    - /api/products/refresh             清理 · 与 /api/products/reload 是同一函数的旧别名
    - /api/market                       清理 · 能力已被 /api/indices 真实行情取代
    - /api/regulations                  清理 · 无任何消费方
    - /api/knowledge_graph/concepts     清理 · 无消费方, 完整图谱走 /api/knowledge_graph
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import json
import logging
import os
import tempfile
import threading
from collections import Counter
from typing import Dict, List, Optional

from fastapi import (APIRouter, Depends, File, HTTPException, Query, Request,
                     UploadFile)
from pydantic import BaseModel, Field
# Excel 解析与全量重建是**同步阻塞**的, 而 products_import 必须是 async def
# (它要 await 分块读上传流) —— 所以那两段重活必须搬进线程池, 见该函数内注释.
from starlette.concurrency import run_in_threadpool

from api.deps import (client_ip, get_current_manager, load_customer_or_404,
                      manager_scope, require_admin, require_rule_admin)
from tools.auth import can_edit_rules, permissions_of
from models.risk_level import risk_num
from version import VERSION_LINE, __version__
from tools import excel_import
from tools import market_index
from tools import kg_view
from tools.benchmark import describe_benchmark
from tools.kg_builder import concepts_of
from tools.product_performance import AVAILABLE_MONTHS, build_performance
from tools.rule_skeletons import ParamError, skeleton_catalog
from tools.mysql_data_source import MySQLUnavailableError
from tools.llm_client import EmbeddingUnavailableError, set_cancel_event
from tools.rule_store import (BuiltinProtected, DEGRADED_RULE_SOURCES,
                              RuleConflict, RuleNotFound, RuleStoreError,
                              reload_into, rule_to_api, rules_for_api)
from tools.rate_limit import ConcurrencyGate, TTLCache

log = logging.getLogger("lc_recommend_system.api.routes")

#: 公开路由 — 只放"没有它就没法登录"和"探针"两类接口
public_router = APIRouter()
#: 业务路由 — 全部要求已登录身份 (v0.9.0 的核心改动)
router = APIRouter(dependencies=[Depends(get_current_manager)])
#: 管理路由 — 额外要求 admin 角色 (破坏性操作)
admin_router = APIRouter(dependencies=[Depends(require_admin)])
#: 规则库管理路由 — 单独一个权限位 (can_manage_rules), 见 api/deps.py 的说明
rule_admin_router = APIRouter(dependencies=[Depends(require_rule_admin)])

#: 客户列表单次最多返回多少条 —— 必须有硬上限.
#: v0.9.0 之前这个参数**没有任何上限** (对比 /api/products 早就写了 le=1000):
#: ``GET /api/users?limit=1000000`` 一个请求就能把全行客户名单拖走。导出类需求
#: 应该走单独的审批接口, 而不是把限制放大。
USER_LIST_MAX_LIMIT = 100

#: 产品库写操作 (sync / import) 的并发闸门 —— 破坏性操作同时只允许一个在跑,
#: 避免两个整库替换/整库同步互相踩 (且各自会触发全量重建 KG/向量库, 很重).
_PRODUCTS_WRITE_GATE = ConcurrencyGate(1, name="products_write")
#: /indices?refresh=true 的频率限制缓存 (60s TTL) —— 60s 内重复 refresh 直接命中缓存,
#: 不再去打上游行情源 (P0-3 类重复刷新会放大外部调用与降级)。
_INDICES_REFRESH_CACHE = TTLCache(ttl=60.0, max_items=8)
#: /knowledge_graph 全量原始图谱缓存 (60s TTL) —— 174 节点/1000+ 边的序列化结果较重,
#: 调试态下常被连续轮询, 缓存一轮即可。
_KG_FULL_CACHE = TTLCache(ttl=60.0, max_items=4)


# Schemas                                                                      #
class RecommendRequest(BaseModel):
    user_id: str = Field(..., description="用户 ID")
    user_query: str = Field(..., description="用户自然语言查询")


class ExplainRequest(BaseModel):
    """对某个产品请求'为什么推荐它' - 详细解释卡.

    产品经理视角下**客户是可选的** —— 只看产品档案 / 业绩基准 / 同类位置时
    不该被强制先选一个客户 (右栏产品库检索是主路径, 客户只是联调上下文).
    所以 user_id / user_query 都给了默认值; 缺省时按"无客户上下文"解释,
    适当性规则退回画像默认等级.
    """
    product_id: str
    user_id: Optional[str] = ""
    user_query: str = ""


# 健康检查 / 元信息                                                             #
def _user_ids(state) -> List[str]:
    """安全获取用户 ID 列表 — 委托给 data_source."""
    try:
        return state.data_source.get_all_user_ids()
    except Exception:
        return []


def _scoped_user_ids(state, manager) -> List[str]:
    """按当前登录人的数据范围取客户号列表.

    管理员 → 全部; 理财经理 → 自己名下 (经 ``find_customers``, MySQL 侧有
    ``idx_customer_manager`` 索引)。
    """
    scope = manager_scope(manager)
    if scope is None:
        return _user_ids(state)
    try:
        return [c["user_id"] for c in
                state.data_source.find_customers(manager_id=scope)]
    except Exception:                                        # noqa: BLE001
        log.exception("按经理范围取客户失败 — 本次返回空集")
        return []


@public_router.get("/health")
def health():
    """健康检查 — 顺带回显版本, 便于确认线上跑的是哪一版 (版本源自 version.py).

    刻意保持**公开**: 负载均衡/容器探针不该需要凭据。这里只回版本与存活状态,
    不含任何内部配置 (readiness 详情走 /api/runtime_mode, 那个要登录)。
    """
    return {"status": "ok", "version": __version__, "version_line": VERSION_LINE}


@router.get("/products/status")
def products_status(request: Request,
                    manager: dict = Depends(get_current_manager)):
    """产品库状态 — 产品数 / 在售数 / 数据日期 / catalog 版本 + 指数行情来源.

    ``catalog_version`` 是产品库内容指纹: 前端轮询它来判断"后端产品库是不是
    更新了, 要不要重新拉列表/图谱".

    v0.11.1 (P1-11): 服务器绝对路径 (产品库文件 / 备份目录 / 审计日志) 只给有
    产品库管理权的人。普通经理拿到的是摘掉路径的状态 —— 与 ``/runtime_mode``
    的脱敏口径统一; 此前这个端点漏在外面, 同一信息从另一扇门漏出去。
    """
    state = request.app.state.lc
    catalog = getattr(state, "catalog", None)
    ds_status = (state.data_source.status()
                 if hasattr(state.data_source, "status") else {})
    cat_status = catalog.status() if catalog is not None else {}
    if not _can_see_internals(manager):
        ds_status, cat_status = _strip_paths(ds_status), _strip_paths(cat_status)
    return {
        "status": "ok",
        "data_source": ds_status,
        "runtime": _live_runtime_mode(state, full=_can_see_internals(manager)),
        "catalog": cat_status,
        "sync": catalog.sync_brief() if catalog is not None else {},
        "market": market_index.get_index_meta(),
    }


@admin_router.post("/products/reload")
def products_reload(request: Request,
                    manager: dict = Depends(require_admin)):
    """重读本地产品库并**重建知识图谱 / 向量索引** (全链路刷新).

    纯本地操作, 不发起任何网络请求. 产品库被手工改过、或由外部定时脚本更新后,
    调它就能让服务端立即对齐 (实际上每个请求前也会自动检测, 这里给个显式入口).

    前端顶部「🔄 刷新数据」按钮走这个入口; 旧别名 ``/products/refresh`` 已删除.

    v0.9.0: **需管理员** —— 重建向量索引会重新嵌入全部产品 (产生调用费用),
    不是普通理财经理该有的按钮。
    """
    state = request.app.state.lc
    catalog = getattr(state, "catalog", None)
    if catalog is None:
        raise HTTPException(status_code=500, detail="产品库管理器未初始化")
    result = catalog.reload(reason="api").to_dict()
    log.info("产品库显式刷新: %s", result.get("catalog_version"))
    _audit(state, manager, request, "products.reload",
           target=result.get("catalog_version") or "",
           detail={"errors": result.get("errors"), "counts": result.get("counts")},
           ok=not result.get("errors"))
    return {
        "ok": not result["errors"],
        "reload": result,
        "indices": [
            {"code": i["code"], "name": i["name"],
             "close": i["close"], "change_pct": i["change_pct"],
             "source": i["source"]}
            for i in market_index.get_indices(with_series=False)
        ],
    }


def _audit(state, manager, request, action: str, target: str = "",
           detail: Optional[Dict] = None, ok: bool = True) -> None:
    """留痕一次管理操作 — 失败只告警, 绝不因此让操作本身报错."""
    audit = getattr(state, "audit", None)
    if audit is None:
        return
    try:
        audit.record(manager, action, target=target, detail=detail,
                     client_ip=client_ip(request), ok=ok)
    except Exception:                                        # noqa: BLE001
        log.exception("管理操作审计异常 (已忽略)")


# 产品库同步 (从产品系统拉数 → 更新产品库 → 全链路刷新)                             #
def _catalog_or_503(state):
    catalog = getattr(state, "catalog", None)
    if catalog is None:
        raise HTTPException(status_code=503, detail="产品库管理器未初始化")
    return catalog


@admin_router.post("/products/sync")
def products_sync(request: Request,
                  dry_run: Optional[bool] = None,
                  since: Optional[str] = None,
                  manager: dict = Depends(require_admin)):
    """立即执行一次产品库同步.

    - ``dry_run=true`` 只算变更清单不落库 (上线前先看效果);
    - ``since`` 传 ISO 时间可做增量拉取 (需上游支持, 见 LC_PS_SINCE_PARAM);
    - 落库成功后会自动重建 KG / 向量索引, 前端下次轮询即可看到新数据.

    v0.9.0: **需管理员** —— 会覆盖产品库。
    """
    state = request.app.state.lc
    catalog = _catalog_or_503(state)
    # 写操作并发闸门 (ConcurrencyGate(1)) + 真实超时: 整库同步很重, 同时只允许一个在跑,
    # 且单次最多阻塞 120s, 超时就 504 快速失败而不是占着线程 (闸门在 worker 线程里释放,
    # 见 _run_gated 说明)。管理员权限已由 require_admin 在入口校验过。
    gate = getattr(state, "products_gate", None) or _PRODUCTS_WRITE_GATE
    if gate is not None and not gate.acquire(timeout=5.0):
        raise HTTPException(status_code=429,
                            detail="当前产品库操作较多, 请稍后重试",
                            headers={"Retry-After": "10"})
    manager_id = str(manager.get("manager_id") or "")
    try:
        out = _run_gated(
            gate,
            lambda: catalog.sync(dry_run=dry_run, since=since, trigger="api"),
            timeout=120.0,
            log_ctx=f"manager={manager_id} dry_run={bool(dry_run)} since={since}")
    except HTTPException:
        raise
    if out.get("report") is None:
        raise HTTPException(status_code=503,
                            detail=out.get("detail", "产品系统未配置"))
    _audit(state, manager, request, "products.sync",
           target=str(out.get("report", {}).get("source_file") or "") or "产品系统接口",
           detail={"dry_run": bool(dry_run), "since": since,
                   "summary": out.get("report", {}).get("summary")})
    return out


# 手工上传 Excel 建库 —— 界面「📥 导入产品库」走这里                                #
# 允许的上传体积: 147 只产品约 60KB; 给到 20MB 是为了容纳"上游导出时忘了删历史行"
# 这类大表, 再大就不是正常业务表了 (读进内存解析, 设上限防打挂服务).
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
ALLOWED_SUFFIXES = (".xlsx", ".xlsm")
# 库里没出现的产品怎么处理 — 取值必须在 **落库之前** 校验:
# 这是"会不会误下架"的开关, 传错了必须当场 400 说清楚, 不能让 ValueError
# 从 _merge 里穿出来变成 500 (用户只会看到"服务器错误", 完全猜不到是参数问题).
MISSING_POLICIES = ("keep", "deactivate")


@admin_router.post("/products/import")
async def products_import(request: Request,
                          file: UploadFile = File(...),
                          dry_run: bool = Query(True, description="true=只算变更不落库 (预检)"),
                          sheet: Optional[str] = Query(None, description="工作表名, 缺省自动选"),
                          missing_policy: str = Query(
                              "keep",
                              description="库内有、本次表里没出现的产品: keep=保持原状 / deactivate=下架"),
                          data_date: Optional[str] = Query(None, description="覆盖数据日期"),
                          manager: dict = Depends(require_admin)):
    """**上传 Excel → 直接生成/更新产品库**.

    与 ``/products/sync`` (从产品系统接口拉数) 的区别只在"数据从哪来": 归一化 /
    校验 / 差量合并 / 备份 / 审计 / 原子写全部是同一个内核 (``ProductSyncService.ingest``),
    所以两条路径的产品口径不会漂移。

    - ``dry_run=true`` (默认) 只解析并给出变更清单, **不写库** —— 界面先让用户看
      一眼"会新增/更新多少只", 确认后再以 ``dry_run=false`` 提交一次;
    - ``missing_policy`` 默认 ``keep``: 手工表常常只是全量的一部分, 默认**不会**
      把库里没出现在表中的产品下架 (要下架得显式传 ``deactivate``);
    - 落库成功且确有变更时, 自动重建知识图谱与向量索引。

    v0.9.0: **需管理员** —— 一次上传即可整库替换, 是权限最高的接口。
    """
    state = request.app.state.lc
    catalog = _catalog_or_503(state)

    if missing_policy not in MISSING_POLICIES:
        raise HTTPException(
            status_code=400,
            detail=f"missing_policy 只能是 {' / '.join(MISSING_POLICIES)} "
                   f"(收到「{missing_policy}」)")

    raw_name = os.path.basename(file.filename or "")
    suffix = os.path.splitext(raw_name)[1].lower()
    if not raw_name:
        raise HTTPException(status_code=400, detail="没有收到文件")
    if suffix not in ALLOWED_SUFFIXES:
        raise HTTPException(
            status_code=400,
            detail=f"只支持 .xlsx / .xlsm 格式 (收到「{raw_name}」)。"
                   f"若是旧版 .xls, 请用 Excel 另存为 .xlsx 后再上传。")

    # 分块读进内存并卡体积 —— 一次性 await file.read() 遇到超大文件会直接吃满内存
    buf = bytearray()
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > MAX_UPLOAD_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"文件超过 {MAX_UPLOAD_BYTES // 1024 // 1024}MB 上限, 已拒绝")
    if not buf:
        raise HTTPException(status_code=400, detail="上传的文件是空的")

    # 交给 openpyxl 用临时文件解析: 它要随机访问 zip, 落盘比在内存里 seek 稳,
    # 且用完即删 —— 不把用户上传的文件留在服务器上
    #
    # 这里是**全工程唯一**一个 async def 路由 (其余 34 个都是 def, FastAPI 会派到
    # 线程池)。原因是它必须 await 分块读上传流, 所以下面两段纯同步、且可能长达数分钟
    # 的重活必须显式搬进线程池 —— 否则事件循环被独占, 上传 20MB 表期间**全站冻结**
    # (含登录、客户查询)。2026-09-17 生产审查 P0-2。
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tf:
            tf.write(buf)
            tmp_path = tf.name
        try:
            parsed = await run_in_threadpool(
                excel_import.parse_workbook, tmp_path, sheet=sheet)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError as e:                     # noqa: BLE001
                log.warning("临时文件清理失败 %s: %s", tmp_path, e)

    if not parsed.rows:
        raise HTTPException(
            status_code=400,
            detail=f"工作表「{parsed.sheet}」里没读到带产品代码的数据行 — "
                   f"请确认表头结构与模板一致 (数据应从第 5 行起)")

    # 写操作并发闸门 + 超时: 与 /products/sync 共用同一把闸门 (ConcurrencyGate(1)),
    # 整库替换很重, 同时只允许一个在跑, 且最多阻塞 120s。超时即 504 快速失败,
    # 闸门在 finally 里释放 (超时后底层线程可能仍在跑, 但路由不再等待)。
    gate = getattr(state, "products_gate", None) or _PRODUCTS_WRITE_GATE
    if gate is not None and not gate.acquire(timeout=5.0):
        raise HTTPException(status_code=429,
                            detail="当前产品库操作较多, 请稍后重试",
                            headers={"Retry-After": "10"})
    try:
        try:
            out = await asyncio.wait_for(
                run_in_threadpool(
                    catalog.import_products,
                    parsed.rows, source=raw_name, source_kind="excel", dry_run=dry_run,
                    source_file=raw_name, source_sheet=parsed.sheet,
                    missing_policy=missing_policy, data_date=data_date, trigger="upload"),
                timeout=120.0)
        except asyncio.TimeoutError:
            log.error("Excel 导入落库超时 (file=%s, manager=%s)",
                      raw_name, manager.get("manager_id"))
            _audit(state, manager, request, "products.import.failed",
                   target=raw_name,
                   detail={"reason": "timeout", "dry_run": bool(dry_run),
                           "missing_policy": missing_policy}, ok=False)
            raise HTTPException(
                status_code=504,
                detail="导入处理超时 (120s), 请检查文件后重试或分批次导入")
        except Exception as e:                              # noqa: BLE001
            log.exception("Excel 导入落库异常 (file=%s)", raw_name)
            _audit(state, manager, request, "products.import.failed",
                   target=raw_name,
                   detail={"error": str(e)[:500], "dry_run": bool(dry_run),
                           "missing_policy": missing_policy}, ok=False)
            raise HTTPException(
                status_code=400,
                detail="导入处理失败, 请检查文件格式后重试")
    finally:
        if gate is not None:
            gate.release()
    # 落库服务构造失败 / 库里没记录时 report 会是 None —— 这是"服务端没准备好",
    # 不是用户的表有问题, 所以给 503 并原样带上原因, 绝不静默返回 ok=False
    if not out.get("report"):
        raise HTTPException(status_code=503,
                            detail=out.get("detail") or "落库服务不可用, 本次未做任何写入")
    # 把"怎么读出来的"一并回给前端 —— 界面要如实展示"认了哪几列/哪个sheet",
    # 否则用户看到 147 只成功也不知道是不是按自己那张表读的
    out["parse"] = parsed.to_dict()
    out["file"] = raw_name
    log.info("Excel 导入%s: %s (%s)", "预检" if dry_run else "落库",
             raw_name, out["report"].get("summary"))
    _audit(state, manager, request, "products.import",
           target=raw_name,
           detail={"dry_run": bool(dry_run), "missing_policy": missing_policy,
                   "sheet": parsed.sheet, "data_date": data_date,
                   "summary": out["report"].get("summary")},
           ok=bool(out["report"].get("written", dry_run is not False)))
    return out


@admin_router.get("/products/sync/status")
def products_sync_status(request: Request,
                         manager: dict = Depends(require_admin)):
    """同步配置 / 客户端信息 / 最近同步历史 / 备份列表.

    v0.9.0: **需管理员** —— 返回上游接口地址与备份文件名, 属运维信息, 前端不消费。
    """
    state = request.app.state.lc
    catalog = _catalog_or_503(state)
    return catalog.sync_status()


@admin_router.get("/products/sync/health")
def products_sync_health(request: Request,
                        manager: dict = Depends(require_admin)):
    """产品系统连通性自检 — 只拉数不写库, 用于配置完先验证一下 (仅管理员)."""
    state = request.app.state.lc
    catalog = _catalog_or_503(state)
    return catalog.sync_health()


@admin_router.post("/products/sync/rollback")
def products_sync_rollback(request: Request, backup: str,
                           manager: dict = Depends(require_admin)):
    """从备份回滚产品库 (当前库会先另存为 .pre-rollback).

    v0.9.0: **需管理员** —— 这是权限最高的操作 (能把产品库倒回任意历史版本)。
    ``backup`` 只允许传文件名: ``ProductSyncService.rollback`` 内部走
    ``os.path.basename`` 过滤, 路径遍历进不来。
    """
    state = request.app.state.lc
    catalog = _catalog_or_503(state)
    try:
        path = catalog.sync_service().rollback(backup)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    result = catalog.reload(reason="rollback").to_dict()
    _audit(state, manager, request, "products.sync.rollback",
           target=os.path.basename(str(backup)),
           detail={"restored_from": path, "catalog_version": result.get("catalog_version")})
    return {"ok": True, "restored_from": path, "reload": result}


# 市场指数 (首页展示条) — 真实行情                                          #
@router.get("/indices")
def indices(with_series: bool = True, points: int = 30, refresh: bool = False):
    """沪深宽基指数 + 银行/债券指数 — 真实行情 (腾讯/新浪), 带缓存与降级.

    ``refresh=true`` 绕过缓存强制拉一次 (前端"刷新行情"按钮用).
    返回里每个指数都带 ``source`` / ``is_realtime``, 前端据此如实标注数据来源.
    """
    if refresh:
        # 频率限制: 60s 内重复 refresh 直接命中缓存, 不再打上游行情源
        cached = _INDICES_REFRESH_CACHE.get("indices")
        if cached is not None:
            return cached
        market_index.refresh(force=True)
    result = {
        "indices": market_index.get_indices(with_series=with_series, points=points),
        "meta": market_index.get_index_meta(),
    }
    if refresh:
        _INDICES_REFRESH_CACHE.set("indices", result)
    return result


@router.get("/stats")
def stats(request: Request, manager: dict = Depends(get_current_manager)):
    """诊断用统计 (前端已不再消费) —— 服务器路径同样只给有管理权的人 (P1-11)."""
    state = request.app.state.lc
    catalog = getattr(state, "catalog", None)
    full = _can_see_internals(manager)
    cat_status = catalog.status() if catalog is not None else {}
    if not full:
        cat_status = _strip_paths(cat_status)
    out = {
        "knowledge_graph":    state.kg.to_dict()["stats"],
        "vector_store_size":  state.vector_store.size,
        "rule_count":         state.rule_engine.rule_count,
        "product_count":      len(state.data_source.get_products()),
        "product_total":      len(state.data_source.all_products()),
        # 按当前登录人的可见范围统计, 否则这个数字本身就是在告诉他
        # "全行还有多少客户你没看到"
        "user_count":         len(_scoped_user_ids(state, manager)),
        "runtime_mode":       _live_runtime_mode(state, full=full),
        "catalog_version":    state.data_source.catalog_version,
        "catalog":            cat_status,
    }
    # session_count 只给内部可见的人 (admin): 否则会泄露"当前有多少活跃推荐会话"
    if full:
        out["session_count"] = len(state.sessions)
    return out


# 运行时 / 契约                                                                  #
#: 允许对外的运行态字段白名单 —— **白名单而不是黑名单**:
#: 黑名单的写法在任何一次"顺手多加一个字段"之后就漏了。
#:
#: 划分依据是"这条信息对攻击者有没有用", 而不是"它看起来敏不敏感":
#:   · 模型名 / 调用次数 / 向量库类型 / 各类计数 —— 运维要看的, 保留
#:     (``llm_config`` 的 ``describe()`` 本身就把 api_key 换成了"已配置",
#:      顶栏那个悬浮提示是**唯一**能看出"实际在用哪个模型"的地方);
#:   · **服务器绝对路径**(product_file)、**MySQL 主机/账号/库名**(customer_db)、
#:     内部缓存明细 —— 对经理毫无用处, 却是做信息收集的好材料, 摘掉。
_RUNTIME_PUBLIC_FIELDS = (
    "version", "llm", "llm_config", "llm_health", "vector_store",
    "product_count", "data_source", "customer_source", "customer_health",
    "catalog_version", "auth", "rate_limit", "recommend_gate", "rules",
)

#: 状态字典里"对攻击者有用、对经理无用"的**路径类**字段 (P1-11)。
#:
#: 为什么要有它: ``/runtime_mode`` 早就把 ``product_file`` 摘掉了 (注释还专门
#: 写了"服务器绝对路径对经理毫无用处, 却是做信息收集的好材料"), 但
#: ``/products/status`` 与 ``/stats`` **一直在回原始** ``.status()`` ——
#: 同一个信息换个门漏出去, 等于没脱敏。
_STATUS_PATH_KEYS = (
    "product_file", "library_path", "backup_dir", "audit_path",
    "managers_file", "secret_file", "denylist_file", "cache_file",
)


def _strip_paths(d: Optional[Dict]) -> Dict:
    """摘掉状态字典里的服务器路径字段 (仅对无产品库管理权的登录人).

    这里用**黑名单**而不是白名单是权衡后的选择: 状态字典的键由各模块自己产出
    (``data_source.status()`` / ``catalog.status()``), 白名单会随字段增删频繁
    失效, 还会把运维真正要看的计数一起挡掉; 而路径类字段的名字是收敛可枚举的。
    **新增状态字段时请顺手看一眼它带不带路径。**
    """
    return {k: v for k, v in dict(d or {}).items() if k not in _STATUS_PATH_KEYS}


def _can_see_internals(manager: Optional[Dict]) -> bool:
    """当前登录人能不能看到服务器内部细节 (绝对路径 / 库地址 / 网关地址).

    判据是 ``can_manage_products`` 而**不是** ``customer_scope``:
    "能看多少业务数据"与"能看多少内部配置"必须分开判 —— 否则把某个运营的
    客户范围放开成 all, 会顺带把内部拓扑也暴露给他 (2026-09-17 定过的口径,
    见 tests/test_auth.py::TestPermissionTableTakesEffect)。
    """
    try:
        return bool(int((manager or {}).get("can_manage_products") or 0))
    except (TypeError, ValueError):
        return False


def _rule_runtime(state, full: bool = False) -> Dict:
    """规则库运行态 —— **实时**读, 不取启动快照.

    ``source`` 是四种来源之一 (mysql / builtin / builtin-fallback /
    builtin-empty-guard), 前两种是正常态, 后两种表示"库里的规则没能用上,
    正在跑内置兜底" —— 前端必须把这件事显式显示出来, 否则会出现
    "界面上 5 条规则整整齐齐, 实际改了半天没人读"的诡异情形。

    ``enabled=0`` 单独告警: 那意味着推荐**完全不设防**, 与"降级"是两件事
    (前者是使用者的显式选择, 后者是系统替使用者做了选择)。
    """
    engine = getattr(state, "rule_engine", None)
    source = str(getattr(state, "rule_source", "") or "")
    total = engine.rule_count if engine is not None else 0
    enabled = engine.enabled_count if engine is not None else 0
    info: Dict = {
        "source": source,
        "degraded": source in DEGRADED_RULE_SOURCES,
        "total": total,
        "enabled": enabled,
        # disabled 一定要有: 写操作返回的是 RuleLoadResult.brief() (带这个键),
        # 而这里是实时读引擎。若两边键集不一致, 前端写 `rt.disabled` 会
        # "保存后是数字、刷新后变 undefined" —— 典型到刷新才暴露的坑。
        "disabled": max(total - enabled, 0),
        "invalid": list(getattr(state, "rule_invalid", []) or []),
        "editing": bool(getattr(state, "rule_store", None) is not None),
    }
    if full:
        # 库连接详情 (含 last_error 里的主机名) 只给调试/管理员, 与
        # customer_health 同一口径 —— 见 _live_runtime_mode 的脱敏说明。
        store = getattr(state, "rule_store", None)
        info["store"] = store.health() if store is not None else {}
    return info


def _live_runtime_mode(state, full: bool = False) -> Dict:
    """运行模式 + **实时**的 LLM 调用/降级计数.

    为什么不能直接返回 ``state.runtime_mode``: 那个 dict 是启动时算好的一次性
    快照, 而其中的 ``llm_health`` 更是在**灌库之前**取的 —— 于是真实嵌入 147 个
    产品产生的 15 次调用、以及此后每一次对话降级, 在界面上永远显示为 0。
    照着快照返回, 会让"到底降级了多少次"这个字段彻底失去意义。
    客户数据源 (MySQL) 的状态同理。

    v0.9.0 (**响应脱敏**): 默认只回白名单字段。此前这里会带出
    ``product_file`` = 服务器绝对路径、``llm_config.base_url``、MySQL
    ``host/user/database`` —— 对一个刚登录的普通理财经理来说这些毫无用处,
    却是攻击者做信息收集的好材料。``full=True`` (调试/管理员) 才回全量。
    """
    mode = dict(state.runtime_mode or {})
    # 页面顶栏要能一眼看出"我连的是哪个后端"。前端静态资源是从磁盘实时读的,
    # 后端进程却要重启才更新 —— 于是很容易出现"新前端 + 旧后端"的组合, 表现为
    # 某个新接口 404、面板整块空白, 而用户完全不知道自己在看几轮之前的进程。
    # 把进程自报的版本带上, 页面上直接显示 (2026-09-16 因此被坑过两次)。
    mode["version"] = __version__
    describe = getattr(getattr(state, "llm_client", None), "describe", None)
    if callable(describe):
        mode["llm_health"] = describe()
    # 客户库同样要实时读 —— 客户数是"这一秒从 MySQL 读到了几位", 不是启动时几位;
    # 降级次数/最近一次错误也只有实时读才看得见。
    # full 一路传下去: 库地址 / 错误详情只给管理员 (2026-09-17 修脱敏漏项 ——
    # customer_health 与 auth 的 last_error 曾把 MySQL 地址带给了普通经理)。
    health = getattr(getattr(state, "customer_source", None), "health", None)
    if callable(health):
        mode["customer_health"] = _call_health(health, full)
    # 客户源可能在**运行期**降级 (库断了 → 沿用缓存 / 返回空)。启动快照里的
    # customer_source 恒为 "mysql", 原样返回会让界面看不出"这一刻的数据可能
    # 不是库里的"。降级时翻成 "mysql-degraded"。2026-09-17 生产审查 P1-2。
    if (_customer_degraded(state) or {}).get("degraded"):
        base = str(mode.get("customer_source") or "")
        if base and "degraded" not in base:
            mode["customer_source"] = f"{base}-degraded"
    # 账号库 / 限流 / 并发闸门 —— 运维要看的东西 (同样在保护范围内)
    auth_health = getattr(getattr(state, "auth", None), "health", None)
    mode["auth"] = _call_health(auth_health, full) if callable(auth_health) else {}
    mode["rate_limit"] = getattr(getattr(state, "limiter", None), "stats", lambda: {})()
    gate = getattr(state, "recommend_gate", None)
    if gate is not None:
        mode["recommend_gate"] = gate.stats()
    cache = getattr(state, "recommend_cache", None)
    if cache is not None:
        mode["recommend_cache"] = cache.stats()
    # 规则库同样实时读: 来源标记 (mysql / 内置兜底) 与"当前生效几条"是
    # 改完规则后**立刻**要能在界面上看到的东西。
    mode["rules"] = _rule_runtime(state, full)
    if full:
        return mode
    return {k: _redact_for_manager(k, v) for k, v in mode.items()
            if k in _RUNTIME_PUBLIC_FIELDS}


#: 对外(非管理员)要摘掉的纵深字段 —— 模型网关地址属于"内部拓扑", 排障时管理员能看到。
#: 注意 llm_config 与 llm_health **两处**都带 base_url, 只摘一处等于没摘。
_REDACT_KEYS = ("base_url",)


def _customer_degraded(state) -> Dict:
    """客户源当前的降级态 —— 给界面挂黄条用 (**非敏感**, 任何登录用户可看).

    2026-09-17 生产审查 P1-2: 客户库取不出数时会沿用缓存 / 返回空, 界面上却
    照常显示"未找到匹配客户"或"该客户没有持仓" —— 那是**事实性错误的陈述**,
    不是"加载失败"。理财经理据此给客户做建议属于合规风险。
    所以把降级状态透出来, 并在文案上区分"查不到"与"取数失败"。
    """
    fn = getattr(getattr(state, "customer_source", None), "degraded_status", None)
    if not callable(fn):
        return {"degraded": False}
    try:
        return fn()
    except Exception:                                # noqa: BLE001 — 取数失败 = 视为降级 (fail-closed)
        return {"degraded": True}


def _call_health(fn, full: bool) -> Dict:
    """调 ``health(full=...)`` —— 兼容还没跟上这个签名的小实现 / 测试替身。

    为什么要这个参数: health() 里带 host:port/库名与连接错误详情, 而
    ``/api/runtime_mode`` 是**任何登录用户**都能拿到的接口 (只按白名单摘字段)。
    2026-09-17 实测普通理财经理能读到 ``customer_health.database``。
    """
    try:
        return fn(full=full)
    except TypeError:
        return fn()


def _redact_for_manager(key, value):
    if key in ("llm_config", "llm_health") and isinstance(value, dict):
        return {k: v for k, v in value.items() if k not in _REDACT_KEYS}
    return value


@router.get("/runtime_mode")
def runtime_mode(request: Request,
                 manager: dict = Depends(get_current_manager)):
    """返回当前进程的 LLM / Vector Store 模式 (计数实时, 非启动快照).

    有 ``can_manage_products`` 权限的人拿全量 (排查问题要看 base_url / 库名);
    其余人只有白名单字段。

    这里判**产品库管理权**而不是 ``customer_scope``: v0.9.1 把两者拆开后,
    "能看全部客户" 与 "能看内部配置" 是两件事 —— 若沿用客户范围, 那么把某个
    运营的 ``customer_scope`` 放开成 all 会顺带把 MySQL 主机名 / 网关地址
    也一并暴露, 权限就在不相干的地方漏出去了。
    """
    state = request.app.state.lc
    full = bool(permissions_of(manager).get("can_manage_products"))
    return _live_runtime_mode(state, full=full)


@router.get("/users/{user_id}/behavior")
def user_behavior(user_id: str, request: Request,
                  manager: dict = Depends(get_current_manager)):
    """行为画像 — 用于左侧面板/调试 (v0.9.0 起需登录且有该客户的权限)."""
    state = request.app.state.lc
    load_customer_or_404(state, manager, user_id)      # 行级权限闸门
    try:
        # strict=True: 取数失败要**报错**, 不能退化成"该客户没有行为记录" ——
        # 那是一个事实性错误的陈述 (2026-09-17 生产审查 P1-2)。
        events = state.data_source.get_behavior_events(user_id, strict=True)
    except MySQLUnavailableError as e:
        raise HTTPException(
            status_code=503,
            detail=f"客户行为记录取数失败（不是「没有记录」）：{e}")
    events_data = []
    for e in events:
        events_data.append({
            "type":       e.event_type.value,
            "timestamp":  e.timestamp.isoformat(),
            "product_id": e.product_id,
            "product_ids": e.product_ids,
            "query":      e.query,
            "weight":     e.weight(),
        })
    # profile
    tracker = state.behavior_tracker
    tracker.record_batch(events)
    profile = tracker.profile_for(user_id)
    return {
        "events":  events_data,
        "profile": profile.to_dict(),
    }


@router.get("/users/{user_id}/kg")
def user_knowledge_graph(user_id: str, request: Request,
                         manager: dict = Depends(get_current_manager)):
    """每个用户看自己的 KG (基础 + USER 节点 + 行为相关边)."""
    state = request.app.state.lc
    load_customer_or_404(state, manager, user_id)      # 行级权限闸门
    events = state.data_source.get_behavior_events(user_id)
    tracker = state.behavior_tracker
    tracker.record_batch(events)
    behavior = tracker.profile_for(user_id)
    # 用 orchestrator 的方法加载子图
    user_kg = state.orchestrator._attach_kg_user(user_id, behavior)
    if user_kg is None:
        raise HTTPException(status_code=404, detail="no knowledge graph")
    return user_kg.to_dict()


# 数据查询                                                                      #
# 客户查询 (理财经理用)                                                          #
def _match_customer(profile: dict, keyword: str) -> bool:
    """客户自由模糊匹配 — 支持 客户号 / 姓名 / 风险等级 / 人生阶段 / 投资目标."""
    kw = (keyword or "").strip().lower()
    if not kw:
        return True
    haystack = [
        str(profile.get("user_id", "")),
        str(profile.get("name", "")),
        str(profile.get("risk_level", "")),
        str(profile.get("life_stage", "")),
        str(profile.get("phone", "")),
        *[str(g) for g in (profile.get("investment_goals") or [])],
    ]
    return any(kw in h.lower() for h in haystack)


def _hit(value, keyword: str) -> bool:
    """单个字段的包含匹配 (大小写无关)."""
    kw = (keyword or "").strip()
    return (not kw) or (kw.lower() in str(value or "").lower())


@router.get("/users")
def list_users(request: Request,
               keyword: Optional[str] = None,
               user_id: Optional[str] = None,
               name: Optional[str] = None,
               risk_level: Optional[str] = None,
               limit: int = Query(50, ge=1, le=USER_LIST_MAX_LIMIT),
               manager: dict = Depends(get_current_manager)):
    """客户列表 — 「客户号精确唯一 + 姓名模糊可多条」两级检索.

    **数据权限 (v0.9.0)**: 取数走 ``state.data_source.find_customers(manager_id=…)``
    而不是"遍历全部客户"。理财经理只能看到 ``customer.manager_id == 自己工号``
    的客户; 管理员看全部。这个过滤发生在**取数阶段**, 不是查完再在应用层筛 ——
    后者只是把越权数据搬进了内存, 一旦某个分支忘了筛就漏了。

    为什么这样设计 (检索语义):
        姓名会重名 (「张伟」可能有好几位), 客户号是唯一的. 所以:

        - **填了客户号** → 按客户号**精确匹配**, 最多命中 1 位, 直接定位到人;
          此时若还填了姓名, 姓名只用来**校验一致性** —— 对不上就返回 0 条并明确
          提示"客户号与姓名不匹配", 而不是悄悄按姓名查出一堆同名的人;
        - **只填姓名** → 模糊匹配, 可能返回多条; 响应里的 ``name_duplicated``
          会告诉前端"这个姓名下有 N 位客户", 让经理用客户号进一步确认;
        - ``keyword`` 保留为自由模糊检索 (客户号/姓名/风险等级/人生阶段/投资目标);
        - ``risk_level`` 为精确过滤, 可与上面任意条件叠加.

    响应结构:
        users            命中的客户列表 (最多 limit 条)
        count            本次返回条数
        returned         同上 (语义更明确的别名)
        total            **命中总数** —— 可能大于返回条数
        truncated        命中数是否超过 limit 被截断
        matched_by       customer_id / name / risk_level / keyword / all
        unique           是否唯一定位到一位客户
        name_duplicated  是否出现重名 (仅按姓名查且命中 > 1 时)
        name_matches     同名客户数 (按姓名查时)
        query            回显查询条件
        hint             给前端的提示文案 (可直接展示)
        scope            本次的可见范围 (own / all) —— 前端据此如实告知经理

    为什么要把"命中总数"和"返回条数"分开: 客户量到几万条时, 按风险等级或姓名
    一筛就是成百上千条, 不可能全铺给前端。所以**照实告诉用户被截断了**, 让他
    补条件收窄, 而不是悄悄只给前 N 条、让人以为"符合条件的就这么多"。
    """
    state = request.app.state.lc
    uid_q = (user_id or "").strip()
    name_q = (name or "").strip()
    scope = manager_scope(manager)

    users = []
    total = 0                    # 命中总数 (不受 limit 影响)
    cap = max(1, limit)          # 本次最多返回多少条
    # 取数: 按经理范围取 (MySQL 源内部是内存缓存过滤, 不会每客户一次查询)
    candidates = state.data_source.find_customers(manager_id=scope)
    deg = _customer_degraded(state)
    for profile in candidates:
        if not profile:
            continue
        if risk_level and profile.get("risk_level") != risk_level:
            continue
        # 客户号: 精确匹配 (唯一) —— 与姓名的模糊匹配语义刻意区分开
        if uid_q and str(profile.get("user_id", "")).strip().lower() != uid_q.lower():
            continue
        if name_q and not _hit(profile.get("name"), name_q):
            continue
        if keyword and not _match_customer(profile, keyword):
            continue
        total += 1
        if len(users) < cap:
            users.append(profile)

    # ---- 判定匹配方式与提示 ---- #
    if uid_q:
        matched_by = "customer_id"
    elif name_q:
        matched_by = "name"
    elif risk_level:
        matched_by = "risk_level"
    elif keyword:
        matched_by = "keyword"
    else:
        matched_by = "all"

    truncated = total > len(users)
    name_dup = bool(name_q) and total > 1
    unique = total == 1

    hint = ""
    if uid_q and not users:
        # 客户号查不到有两种可能: 真不存在, 或**不属于当前登录人**。这里刻意
        # 不区分 —— 否则这个接口就成了"某客户号是否存在"的探测器。
        hint = (f"客户号 {uid_q} 未找到匹配客户"
                + (f"（已同时限定姓名「{name_q}」，请核对是否同一人）" if name_q else "")
                + ("" if scope is None else "（或该客户不在您的名下）"))
    elif not users:
        hint = "未找到匹配客户 — 请核对客户号或姓名"
    elif truncated:
        # 截断优先于"重名提醒": 命中上千条时, 先让经理收窄范围才是有用的建议
        hint = (f"命中 {total} 位，当前仅显示前 {len(users)} 位 —— "
                f"请补充客户号或姓名以缩小范围")
    elif name_dup:
        hint = (f"姓名「{name_q}」下有 {total} 位客户 —— "
                f"请再用客户号确认要服务的这一位")

    # 降级提示**放在最后做前缀** —— 不覆盖上面更具体的提示 (截断/重名等)。
    # 2026-09-17 生产审查 P1-2: 库断了时返回的是旧缓存或空, 界面照常显示
    # "未找到匹配客户", 那是在陈述一个它并不知道的事实。
    if deg.get("degraded"):
        if not users:
            hint = ("⚠️ 客户库当前取数异常 —— 这次「未找到」很可能是**取数失败**，"
                    "不是客户不存在。请稍后重试；若持续如此请联系管理员。")
        elif hint:
            hint = "⚠️ 客户库当前取数异常，以下为旧缓存 —— " + hint
        else:
            hint = "⚠️ 客户库当前取数异常，以下为旧缓存，请勿据此做决策。"

    return {
        "users": users,
        "count": len(users),          # 兼容旧字段: 本次返回条数
        "returned": len(users),
        "total": total,               # 命中总数 — 可能被 limit 截断
        "truncated": truncated,
        "matched_by": matched_by,
        "unique": unique,
        "name_duplicated": name_dup,
        "name_matches": total if name_q else 0,
        # 可见范围如实告知: 前端顶栏显示"我的客户 N 位", 避免经理以为
        # "系统里就只有这几位客户"
        "scope": "all" if scope is None else "own",
        "hint": hint,
        # 降级状态如实透出 (非敏感) —— 前端据此在列表上方挂黄条
        "degraded": deg,
        "query": {
            "user_id":    uid_q,
            "name":       name_q,
            "risk_level": risk_level or "",
            "keyword":    (keyword or "").strip(),
        },
    }


@router.get("/users/{user_id}")
def get_user(user_id: str, request: Request,
             manager: dict = Depends(get_current_manager)):
    """单个客户档案 — 经 ``load_customer_or_404`` 做归属校验.

    v0.9.0 之前这里只判"客户是否存在", 于是任何人不带凭据就能按客户号读出
    姓名 / 月收入 / 总资产 / 持仓。现在: 未登录 401; 不是自己名下客户 → 404
    (与"不存在"同一响应, 不泄露客户是否存在)。
    """
    state = request.app.state.lc
    return load_customer_or_404(state, manager, user_id)


@router.get("/products")
def list_products(request: Request,
                  keyword: Optional[str] = None,
                  risk_level: Optional[str] = None,
                  product_type: Optional[str] = None,
                  open_type: Optional[str] = None,
                  series: Optional[str] = None,
                  sale_channel: Optional[str] = None,
                  status: Optional[str] = None,
                  include_inactive: bool = False,
                  limit: int = Query(200, ge=1, le=1000),
                  offset: int = Query(0, ge=0),
                  sort: str = "risk"):
    """产品检索 — 产品经理按系列/分类/风险/开放方式/渠道筛选.

    sort 可选: risk(默认, 风险等级升序 + 代码) / return(近1年年化降序) /
               nav_date / name

    状态: 默认只返回**在售**产品 (status=active); ``status=inactive`` 只看已下架,
    ``include_inactive=true`` 看全部.

    性能: 过滤 + 排序结果按 (筛选条件 + 排序 + 产品库版本) 做**秒级缓存**。
    ``get_products`` 每次都要浅拷贝 147 个产品 dict 再排序, 实测吞吐被 GIL 卡在
    ~96 req/s (并发 32 时 P50 从 11ms 涨到 330ms), 而它和推荐请求抢的是**同一个**
    Starlette 线程池 —— 缓存之后这一块的开销基本消失。产品库一更新 (catalog_version
    变了) 缓存键自然失效, 不会给旧数据。
    """
    state = request.app.state.lc
    filters = {
        "keyword": keyword, "risk_level": risk_level,
        "product_type": product_type, "open_type": open_type,
        "series": series, "sale_channel": sale_channel,
        "status": status, "include_inactive": include_inactive,
    }
    effective = {k: v for k, v in filters.items() if v not in (None, "", False)}
    products = _filtered_products(state, effective, sort)

    total = len(products)
    page = products[offset: offset + limit]
    meta = getattr(state.data_source, "meta", {}) or {}
    return {
        "products": page,
        "total": total,
        "offset": offset,
        "limit": limit,
        "filters": effective,
        "data_date": meta.get("data_date"),
        "last_sync": meta.get("last_sync"),
        "catalog_version": state.data_source.catalog_version,
    }


def _filtered_products(state, effective: Dict, sort: str) -> List[Dict]:
    """过滤 + 排序后的产品全量列表 (带秒级缓存).

    缓存键里必须带 ``catalog_version`` —— 产品库刷新后旧结果必须立刻作废,
    否则会出现"库已经换成新的了, 列表还是旧的"这种最难查的不一致。
    """
    cache = getattr(state, "product_cache", None)
    key = ""
    if cache is not None:
        key = json.dumps(
            {"f": {k: str(v) for k, v in sorted(effective.items())},
             "s": sort, "v": state.data_source.catalog_version},
            sort_keys=True, ensure_ascii=False)
        hit = cache.get(key)
        if hit is not None:
            return hit
    products = state.data_source.get_products(effective)

    def _ret(p):
        v = p.get("annualized_return_1y")
        return v if isinstance(v, (int, float)) else -9.9

    if sort == "return":
        products.sort(key=_ret, reverse=True)
    elif sort == "name":
        products.sort(key=lambda p: p.get("name") or "")
    elif sort == "nav_date":
        products.sort(key=lambda p: p.get("nav_date") or "", reverse=True)
    else:
        products.sort(key=lambda p: (risk_num(p.get("risk_level")),
                                     p.get("product_id") or ""))
    if cache is not None and key:
        cache.set(key, products)
    return products


@router.get("/products/facets")
def product_facets(request: Request,
                   status: Optional[str] = None,
                   include_inactive: bool = False):
    """产品库筛选项全集 — 给前端做下拉/标签用, 顺带给出各维度分布.

    默认只统计在售产品; 另附 ``scope`` 给出在售/已下架/总数, 便于前端做
    "已下架 N 只" 的提示与切换.
    """
    state = request.app.state.lc
    everything = state.data_source.all_products()
    products = state.data_source.get_products({
        k: v for k, v in {"status": status,
                          "include_inactive": include_inactive}.items()
        if v not in (None, "", False)
    })

    def _dist(key, multi=False):
        if multi:
            c = Counter(ch for p in products for ch in (p.get(key) or []))
        else:
            c = Counter(p.get(key) for p in products if p.get(key))
        return dict(c.most_common())

    inactive = sum(1 for p in everything if (p.get("status") or "active") != "active")
    return {
        "total": len(products),
        "scope": {
            "active": len(everything) - inactive,
            "inactive": inactive,
            "all": len(everything),
            "showing": len(products),
            "include_inactive": bool(include_inactive),
            "status_filter": status or "",
        },
        "series": _dist("series"),
        "product_type": {k: {"count": v} for k, v in
                         _dist("product_type").items()},
        "product_type_labels": {
            p["product_type"]: p.get("product_type_label")
            for p in products if p.get("product_type")
        },
        "risk_level": _dist("risk_level"),
        "open_type": _dist("open_type"),
        "sale_channel": _dist("sale_channels", multi=True),
        "meta": getattr(state.data_source, "meta", {}) or {},
    }


@router.get("/products/{product_id}")
def get_product(product_id: str, request: Request):
    state = request.app.state.lc
    p = state.data_source.get_product_by_id(product_id)
    if not p:
        raise HTTPException(status_code=404, detail=f"产品 {product_id} 不存在")
    return p


@router.get("/products/{product_id}/peers")
def product_peers(product_id: str, request: Request, limit: int = 6):
    """同类产品对比 — 同产品分类 + 同开放方式, 按近 1 年年化降序.

    产品经理选品时最常问的一句就是"同类的还有什么、跑得怎么样".
    """
    state = request.app.state.lc
    p = state.data_source.get_product_by_id(product_id)
    if not p:
        raise HTTPException(status_code=404, detail=f"产品 {product_id} 不存在")
    peers = [
        q for q in state.data_source.get_products()
        if q["product_id"] != product_id
        and q.get("product_type") == p.get("product_type")
        and q.get("open_type") == p.get("open_type")
    ]

    def _ret(q):
        v = q.get("annualized_return_1y")
        return v if isinstance(v, (int, float)) else -9.9

    peers.sort(key=_ret, reverse=True)
    own_ret = p.get("annualized_return_1y")
    # 数据来源如实透出 —— 前端此前在这一块**无条件**印着"数据为演示数据",
    # 而这里的均值/年化全部来自真实产品档案。那是"反向误导": 员工要么不敢用,
    # 要么从此不再信任系统的任何标注(把"演示数据"这个标记本身的可信度也污染了)。
    # 现在由后端给出来源与数据日期, 前端按来源说话。2026-09-17 生产审查 P1-4。
    lib_meta = state.data_source.meta or {}
    return {
        "product_id": product_id,
        "criteria": {
            "product_type": p.get("product_type"),
            "product_type_label": p.get("product_type_label"),
            "open_type": p.get("open_type"),
        },
        "meta": {
            "source": lib_meta.get("source"),
            "source_file": lib_meta.get("source_file"),
            "data_date": lib_meta.get("data_date"),
            "catalog_version": state.data_source.catalog_version,
        },
        "self": {
            "product_id": product_id, "name": p.get("name"),
            "annualized_return_1y": own_ret,
            # 展示口径 (m12/ytd/since…) —— 本产品的"年化"可能来自其中任一周期,
            # 不写出来就会把不同周期的数字并排比较 (P1-1)
            "display_period": p.get("display_period"),
            "max_drawdown_1y": p.get("max_drawdown_1y"),
            "risk_level": p.get("risk_level"),
            "min_hold_label": p.get("min_hold_label"),
        },
        "peer_count": len(peers),
        "avg_return_1y": (
            round(sum(_ret(q) for q in peers) / len(peers), 6) if peers else None
        ),
        # 同类之间口径是否一致: 不一致时"均值"是把苹果和橘子平均, 前端要标注
        "return_period_mixed": len({q.get("display_period") for q in peers}) > 1,
        "peers": [
            {
                "product_id": q["product_id"], "name": q.get("name"),
                "risk_level": q.get("risk_level"),
                "min_hold_label": q.get("min_hold_label"),
                "latest_nav": q.get("latest_nav"),
                "annualized_return_1y": q.get("annualized_return_1y"),
                "display_period": q.get("display_period"),
                "max_drawdown_1y": q.get("max_drawdown_1y"),
                "win_rate_1y": q.get("win_rate_1y"),
                "is_self": False,
            }
            for q in peers[:max(1, limit)]
        ],
    }


@router.get("/products/{product_id}/performance")
def product_performance(product_id: str,
                        request: Request,
                        months: int = 12):
    """产品既往收益序列 — 供产品解释器画折线图.

    months 可选值: 6 / 12 / 24 (非法值自动回落到 12).
    数据由本地产品档案字段确定性推导, 为演示数据 (非真实历史净值).
    """
    state = request.app.state.lc
    product = state.data_source.get_product_by_id(product_id)
    if not product:
        raise HTTPException(status_code=404, detail=f"产品 {product_id} 不存在")
    if months not in AVAILABLE_MONTHS:
        months = 12
    return build_performance(product, months=months)


@router.get("/rules")
def rules(request: Request,
          manager: dict = Depends(get_current_manager)):
    """当前生效的合规规则 —— 供规则库面板展示.

    v0.10.0 起规则存放在 ``lc_recommend.compliance_rule`` 表里, 这里返回:
    · ``rules``         规则列表 (含骨架、参数、阈值摘要、依据出处、更新人)
    · ``source``        规则来源: mysql / builtin / builtin-fallback /
                        builtin-empty-guard —— 后两种是**降级**, 前端要显式提示
    · ``can_manage_rules`` 当前登录人能不能编辑 (前端据此决定是否渲染编辑入口,
                        省一次往返; 真正的闸门在 require_rule_admin)

    为什么把"能不能编辑"放在这个接口里而不是让前端自己判断权限: 按钮的显隐和
    后端的 403 必须基于同一份数据, 分开取会出现"按钮亮着但点下去 403"。
    这里与后端闸门调的是**同一个** ``can_edit_rules``。
    """
    state = request.app.state.lc
    store = getattr(state, "rule_store", None)
    runtime = _rule_runtime(state)
    rows: List[Dict] = []
    if store is not None:
        try:
            rows = store.list_all()
        except Exception as e:                                # noqa: BLE001
            log.warning("规则库列表读取失败 — 回落到运行中的规则集: %s", e)
    if not rows:
        # 库不可用时至少把"此刻真正在跑的那几条"展示出来 —— 面板显示"无规则"
        # 会让人误以为合规闸门不存在, 而实际上兜底规则正在生效
        rows = [{"rule_id": r.rule_id, "name": r.name, "description": r.description,
                 "skeleton": r.rule_id, "params": {}, "severity": r.severity.value,
                 "enabled": r.enabled, "source": "", "builtin": True,
                 "sort_order": 0, "updated_by": "", "recognized": True}
                for r in getattr(state, "rule_engine", None).rules] if state.rule_engine else []
    return {
        "rules": rules_for_api(rows),
        "skeletons": skeleton_catalog(),
        "can_manage_rules": can_edit_rules(manager),
        **runtime,
    }


# 规则库管理 (需 can_manage_rules 权限)                                            #
def _rule_store_or_503(state):
    store = getattr(state, "rule_store", None)
    if store is None:
        raise HTTPException(
            status_code=503,
            detail="规则库未启用 (LC_RULE_SOURCE=builtin) —— 无法编辑。"
                   "改成 mysql 并配好 LC_MYSQL_* 后重启即可")
    return store


def _rule_error(e: Exception) -> HTTPException:
    """规则库异常 → HTTP 状态码.

    参数错 → 400 (编辑者能改); 重名/超限 → 409; 内置删除 → 409;
    规则不存在 → 404; 库不可用 → 503。**不把任何异常映射成 500 或静默成功** ——
    "保存看起来成功了但规则没变"是这一块最需要避免的失败模式。
    """
    if isinstance(e, ParamError):
        return HTTPException(status_code=400, detail=str(e))
    if isinstance(e, (RuleConflict, BuiltinProtected)):
        return HTTPException(status_code=409, detail=str(e))
    if isinstance(e, RuleNotFound):
        return HTTPException(status_code=404, detail=f"规则 {e} 不存在")
    if isinstance(e, RuleStoreError):
        return HTTPException(status_code=503, detail=f"规则库不可用: {e}")
    return HTTPException(status_code=400, detail=str(e))


def _apply_and_report(state, manager, request, action: str, target: str,
                      before: Optional[Dict], after: Optional[Dict]) -> Dict:
    """一次规则写入之后的收尾: **原地**重载引擎 + 审计留痕 + 回运行态.

    重载必须在每次写操作之后立刻做, 不能等重启 —— 否则"改完阈值, 推荐结果
    纹丝不动", 使用者的第一反应是"这功能是假的"。
    """
    result = reload_into(state.rule_engine, getattr(state, "rule_store", None))
    state.rule_source = result.source
    state.rule_invalid = list(result.invalid)
    _audit(state, manager, request, action, target=target,
           detail={"before": _rule_audit_brief(before),
                   "after": _rule_audit_brief(after)},
           ok=True)
    log.info("规则库变更 [%s] %s by %s → 生效 %d 条 (来源=%s)",
             action, target, manager.get("manager_id"),
             result.brief()["enabled"], result.source)
    return result.brief()


def _rule_audit_brief(row: Optional[Dict]) -> Dict:
    """审计里只留"改了哪几个值" —— 整行塞进去会让审计日志难读也难查."""
    if not row:
        return {}
    return {
        "name": row.get("name"),
        "skeleton": row.get("skeleton"),
        "params": row.get("params"),
        "severity": row.get("severity"),
        "enabled": bool(row.get("enabled", True)),
        "source": row.get("source"),
        "sort_order": row.get("sort_order"),
    }


@rule_admin_router.get("/rules/audit_view")
def rules_audit_view(request: Request,
                     manager: dict = Depends(require_rule_admin)):
    """规则库的可编辑视图 (含骨架参数说明) —— 与 /rules 的区别是**不做降级兜底**.

    编辑页面要看到"库里到底存了什么", 包括参数坏掉的行与骨架失效的孤儿行;
    而 ``/rules`` 是"当前在跑什么", 两者混在一起会让人改错对象。
    """
    state = request.app.state.lc
    store = _rule_store_or_503(state)
    try:
        rows = store.list_all()
    except Exception as e:                                    # noqa: BLE001
        raise _rule_error(e) from e
    return {"rules": rules_for_api(rows),
            "skeletons": skeleton_catalog(),
            "store": store.health()}


@rule_admin_router.post("/rules")
def rules_create(request: Request, payload: Dict,
                 manager: dict = Depends(require_rule_admin)):
    """新增一条规则 (选一个骨架 + 填参数). **骨架不能自造** —— 见 rule_skeletons."""
    state = request.app.state.lc
    store = _rule_store_or_503(state)
    try:
        row = store.create(payload or {}, actor=manager.get("manager_id") or "")
    except Exception as e:                                    # noqa: BLE001
        raise _rule_error(e) from e
    brief = _apply_and_report(state, manager, request, "rule.create",
                              target=row.get("rule_id") or "", before=None, after=row)
    return {"ok": True, "rule": rule_to_api(row, include_schema=True), **brief}


@rule_admin_router.put("/rules/{rule_id}")
def rules_update(rule_id: str, request: Request, payload: Dict,
                 manager: dict = Depends(require_rule_admin)):
    """修改规则 (局部更新: 只传要改的字段即可). 内部规则 id 不变."""
    state = request.app.state.lc
    store = _rule_store_or_503(state)
    try:
        before = store.get(rule_id)
    except Exception as e:                                    # noqa: BLE001
        raise _rule_error(e) from e
    try:
        row = store.update(rule_id, payload or {},
                           actor=manager.get("manager_id") or "")
    except Exception as e:                                    # noqa: BLE001
        raise _rule_error(e) from e
    brief = _apply_and_report(state, manager, request, "rule.update",
                              target=rule_id, before=before, after=row)
    return {"ok": True, "rule": rule_to_api(row, include_schema=True), **brief}


@rule_admin_router.delete("/rules/{rule_id}")
def rules_delete(rule_id: str, request: Request,
                 manager: dict = Depends(require_rule_admin)):
    """删除规则. **内置规则只能禁用, 删除会返回 409** —— 删空等于推荐不设防."""
    state = request.app.state.lc
    store = _rule_store_or_503(state)
    try:
        row = store.delete(rule_id, actor=manager.get("manager_id") or "")
    except Exception as e:                                    # noqa: BLE001
        raise _rule_error(e) from e
    brief = _apply_and_report(state, manager, request, "rule.delete",
                              target=rule_id, before=row, after=None)
    return {"ok": True, "deleted": rule_id, **brief}


@rule_admin_router.post("/rules/{rule_id}/reset")
def rules_reset_one(rule_id: str, request: Request,
                    manager: dict = Depends(require_rule_admin)):
    """把一条规则恢复成骨架默认参数 (不动 rule_id, 不删规则)."""
    state = request.app.state.lc
    store = _rule_store_or_503(state)
    try:
        before = store.get(rule_id)
        row = store.reset_rule(rule_id, actor=manager.get("manager_id") or "")
    except Exception as e:                                    # noqa: BLE001
        raise _rule_error(e) from e
    brief = _apply_and_report(state, manager, request, "rule.reset",
                              target=rule_id, before=before, after=row)
    return {"ok": True, "rule": rule_to_api(row, include_schema=True), **brief}


@rule_admin_router.post("/rules/reset")
def rules_reset_all(request: Request,
                    manager: dict = Depends(require_rule_admin)):
    """整库恢复: 删掉全部自建规则 + 内置 5 条恢复默认参数与默认开关."""
    state = request.app.state.lc
    store = _rule_store_or_503(state)
    try:
        outcome = store.reset_all(actor=manager.get("manager_id") or "")
    except Exception as e:                                    # noqa: BLE001
        raise _rule_error(e) from e
    brief = _apply_and_report(state, manager, request, "rule.reset_all",
                              target="*", before=None, after=None)
    return {"ok": True, **outcome, **brief}


# 知识图谱                                                                      #
@router.get("/knowledge_graph")
def knowledge_graph(request: Request):
    """全量原始图谱 (概念 ↔ 产品 ↔ 机构, 174 节点 / 1000+ 边).

    留给调试与 agent 侧核对用. **可视化请走 /api/knowledge_graph/tree** —— 147 支
    产品加一个巨型机构枢纽全铺开, 在画布上就是一团毛线.
    """
    state = request.app.state.lc
    # 全量序列化较重 (174 节点/1000+ 边), 调试态常连续轮询, 缓存 60s 一轮
    cached = _KG_FULL_CACHE.get("full")
    if cached is not None:
        return cached
    data = state.kg.to_dict()
    _KG_FULL_CACHE.set("full", data)
    return data


@router.get("/knowledge_graph/tree")
def knowledge_graph_tree(request: Request,
                         level: str = Query("line",
                                            pattern="^(line|series|product)$",
                                            description="line=产品线 / series=系列 / product=产品"),
                         line: Optional[str] = None,
                         series: Optional[str] = None,
                         include_common: bool = False):
    """分层图谱 — **产品线 → 系列 → 产品** 逐级下钻.

    默认只返回产品线这一级 (≈36 节点 / 50 边). 前端点某个节点下钻时, 带上
    ``line`` / ``series`` 再请求一次即可.

    - ``include_common=true`` 把"高频概念"(视图内覆盖率 ≥70% 的, 如稳健收益 /
      本金保护) 也放回来 —— 它们对区分度没贡献, 默认只列在 ``stats.common_concepts``
      里, 由前端提示"已隐去 N 个高频概念";
    - 产品线若只有一个系列 (灵活 20 支全是鸿运), 中间层会**自动跳过**: 该节点的
      ``drill`` 直接指向产品层, 直接请求 ``level=series`` 也会展开成产品层
      (响应里的 ``level`` 会是 ``product``, 以响应为准)。

    注意: 这里**只做投影, 不改图**. ``state.kg`` 仍是 agent 召回用的全量图.
    """
    state = request.app.state.lc
    products = state.data_source.get_products({})
    try:
        view = kg_view.project(state.kg, products, level=level, line=line,
                               series=series, include_common=include_common)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    view["hierarchy"] = kg_view.hierarchy_summary(products)
    return view


# 推荐 (主流程)                                                                  #
@router.post("/recommend")
def recommend(req: RecommendRequest, request: Request,
              manager: dict = Depends(get_current_manager)):
    """推荐 — 数据权限 → 缓存 → 限流 → 并发闸门 → 带真实超时的执行.

    v0.9.0 修掉的四个问题 (都有实测证据, 见 PRODUCTION_REVIEW):
      1. **越权**: 此前可以给"不是自己名下"的客户出方案, 现在先过
         ``load_customer_or_404``;
      2. **超时兜底形同虚设**: 旧写法 ``with ThreadPoolExecutor(...) as ex:
         fut.result(timeout)`` 里 raise 会触发 ``__exit__`` 的 ``shutdown(wait=True)``,
         于是超时设 1s 实际等了 6s 才抛 —— 现在把 shutdown 挪出来用 ``wait=False``,
         并把"要不要放行闸门"交给真正还在跑的那个线程 (见 ``_run_gated``);
      3. **无限流无缓存**: 一次推荐 = 7 次 LLM 计费调用, 经理重复点击就是重复计费。
         现在按经理 + 全局限流, 并对 (客户, 问题, 画像, 产品库版本) 做短 TTL 缓存;
      4. **整站假死**: 闸门拿不到就**立刻**返回 429, 不再把请求压在线程池里
         (实测 20 个并发长推荐即可占满 40 线程池, 连产品列表都转圈)。

    顺序说明: **缓存先于限流**。缓存命中不产生任何模型调用, 让"重看一遍同一份
    方案"不扣额度才合理 (经理翻回上一个客户是高频动作); 而灌请求这种真正的滥用
    由每经理 120/分钟的通用的限流兜着, 不会因为缓存前置而放松。
    """
    state = request.app.state.lc
    limits = getattr(state.config, "rate_limit", None)
    manager_id = str(manager.get("manager_id") or "")

    # ---- 1. 数据权限: 只能给"自己名下"的客户出方案 ----
    profile = load_customer_or_404(state, manager, req.user_id)

    # ---- 2. 结果缓存: 同一客户同一问题不再重复计费 ----
    cache = getattr(state, "recommend_cache", None)
    cache_key = _recommend_cache_key(state, req, profile)
    if cache is not None:
        hit = cache.get(cache_key)
        if hit is not None:
            log.info("推荐命中缓存 — user=%s manager=%s (未产生模型调用)",
                     req.user_id, manager_id)
            return {**hit, "cached": True}

    # ---- 3. 频率限流 (按经理 + 全局) ----
    limiter = getattr(state, "limiter", None)
    if limiter is not None and limits is not None:
        allowed, wait, scope = limiter.check_recommend(manager_id)
        if not allowed:
            log.warning("推荐被限流: 经理=%s scope=%s 需等待 %ds",
                        manager_id, scope, wait)
            raise HTTPException(
                status_code=429,
                detail=("推荐请求过于频繁, 请 %d 秒后重试" % wait) if scope == "user"
                       else ("当前系统推荐请求较多, 请 %d 秒后重试" % wait),
                headers={"Retry-After": str(wait)})

    # ---- 4. 并发闸门 ----
    # 配置取值必须在 acquire() **之前**读完 (2026-09-17 P2-3): 此前它夹在
    # acquire() 与 try 之间, 一旦取值抛异常 (配置项改名/为 None), 槽位就**永久
    # 泄漏** —— 累积到上限后全站推荐恒 429, 且只能重启才能恢复。
    timeout = state.config.recommend.recommend_timeout
    gate = getattr(state, "recommend_gate", None)
    acquire_timeout = getattr(limits, "recommend_acquire_timeout", 5.0)
    if gate is not None and not gate.acquire(timeout=acquire_timeout):
        raise HTTPException(
            status_code=429,
            detail=f"当前正在处理的推荐较多 (上限 {gate.limit} 个), "
                   f"请稍后重试",
            headers={"Retry-After": "10"})

    try:
        result = _run_gated(
            gate,
            lambda: state.orchestrator.recommend(
                user_id=req.user_id, user_query=req.user_query),
            timeout=timeout,
            log_ctx=f"user={req.user_id} manager={manager_id} query={req.user_query!r}",
        )
    except HTTPException:
        raise
    except EmbeddingUnavailableError as e:
        # 嵌入服务挂了, 且**真实向量维度未知** —— 此时兜底等于猜维度, 猜错会在
        # 向量库里混进两种维度, 之后每次检索的 np.dot 都形状不匹配 (降级反而把
        # 接口打挂), 所以 llm_client 选择明确抛错。
        # 必须给它**自己的文案**: 通用的"推荐处理失败"会把唯一的线索也抹掉,
        # 管理员据此不知道该做什么 (配 LC_LLM_EMBED_DIM, 还是查嵌入服务)。
        log.error("语义嵌入不可用且维度未知, 推荐无法进行 (user=%s): %s",
                  req.user_id, e)
        raise HTTPException(
            status_code=503,
            detail=("语义检索服务不可用（嵌入模型调用失败，且服务端未配置向量维度）。"
                    "请联系管理员在服务端配置 LC_LLM_EMBED_DIM 后重启，"
                    "或检查嵌入模型服务。"))
    except Exception as e:                                    # noqa: BLE001
        log.exception("推荐失败 (user=%s manager=%s)", req.user_id, manager_id)
        # 不把原始异常文本回给前端: 里面可能带内部路径 / SQL 片段 / 上游响应体。
        # 预算熔断是"可解释的拒绝", 单独放行它自己的文案。
        if "预算已用完" in str(e):
            raise HTTPException(status_code=503, detail=str(e))
        raise HTTPException(
            status_code=503,
            detail="推荐处理失败, 请稍后重试; 若持续失败请联系管理员查看服务日志")

    state.sessions[result.session_id] = result

    # sessions 上限: 超过就丢最旧的, 防止长跑进程内存只增不减.
    # dict 按插入序保留, 删最早的一批即可 (与 rule_engine 日志截断同思路).
    session_max = state.config.recommend.session_max
    if len(state.sessions) > session_max:
        drop_n = len(state.sessions) - session_max
        for k in list(state.sessions.keys())[:drop_n]:
            state.sessions.pop(k, None)

    # 推荐审计落库 — 把每次推荐(理由/分数/合规结论/组合)写入 recommendation_log,
    # 支撑合规审计与可解释性回溯. 失败不阻塞: 客户库不可用 / MockDataSource
    # 没有此方法时直接跳过 (用 getattr 探测, 不强依赖 MySQL).
    log_fn = getattr(state.customer_source, "log_recommendation", None)
    if callable(log_fn):
        try:
            log_fn(result.to_dict())
        except Exception:                              # noqa: BLE001
            log.exception("推荐审计落库异常 (已忽略, 不影响返回)")

    recommendations = [dict(r) for r in result.recommendations]

    payload = {
        "session_id":      result.session_id,
        "user_id":         result.user_id,
        "success":         result.success,
        "total_time_ms":   round(result.total_time_ms, 2),
        "intent":          result.intent_summary,
        "risk":            result.risk_assessment,
        "compliance": {
            k: v for k, v in result.compliance_report.items()
            if k != "approved_products"
        },
        "recommendations": recommendations,
        "portfolio":       result.portfolio,
        "behavior_boosted": result.behavior_boosted,
        # 语义召回通道来源 (real / degraded) —— 降级时这次推荐的排序依据已失效,
        # 必须让界面显式提示 (2026-09-17 生产审查 P1-1)
        "semantic_source": result.semantic_source,
        "semantic_error":  result.semantic_error or None,
        "execution_log":   result.execution_log,
        "cached":          False,
    }
    if cache is not None and result.success:
        cache.set(cache_key, {k: v for k, v in payload.items() if k != "cached"})
    return payload


def _recommend_cache_key(state, req: RecommendRequest, profile: Dict) -> str:
    """推荐缓存键 = (客户, 问题, 画像指纹, 产品库版本).

    为什么画像与产品库版本必须在键里: 同一个问题在客户画像更新后、或产品库换版后
    本就该给出**不同**答案。少了这两项就会把过期结论当成新结论复述给客户 ——
    在合规上比"多花一次模型调用"严重得多。
    """
    try:
        fingerprint = hashlib.sha1(
            json.dumps(profile, sort_keys=True, ensure_ascii=False,
                       default=str).encode("utf-8")).hexdigest()[:12]
    except (TypeError, ValueError):
        fingerprint = "na"
    raw = "|".join([
        str(req.user_id), (req.user_query or "").strip(),
        fingerprint, str(getattr(state.data_source, "catalog_version", "")),
    ])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _run_gated(gate, fn, timeout: float, log_ctx: str):
    """带**真实**超时的执行, 并把闸门的释放交给真正在跑的那个线程.

    两个要点 (都是踩过的坑):

    1. **不要用 ``with ThreadPoolExecutor(...) as ex``**。超时时 ``raise`` 发生在
       ``with`` 内部 → 触发 ``__exit__`` → ``shutdown(wait=True)`` → **阻塞等那个
       线程跑完**。实测: 超时设 1s、任务跑 6s, 实际 6.00s 才抛出, ``cancel()``
       还返回 False (线程已启动, 取消不掉)。配置里的 ``recommend_timeout``
       因此形同虚设。这里改成显式 ``shutdown(wait=False)``, 请求立刻返回 504。

    2. **闸门在 worker 线程里释放, 不在路由线程里**。因为超时返回后那个线程还在
       跑 (还在烧模型调用), 如果路由线程先释放闸门, 闸门计数就与实际在跑的任务数
       脱钩 —— 一超时反而能塞进更多任务。交给 worker 的 ``finally`` 释放,
       闸门始终等于"真实在跑的推荐数"。

    3. **超时要让 worker 真的能停下来** (2026-09-17 生产审查 P1-11)。
       仅靠 ``future.cancel()`` 是无效的 (线程已启动就取消不掉)。这里额外 set 一个
       取消事件, worker 在下一次模型调用前会检查它并**主动放弃**
       (``tools.llm_client.check_cancelled``)。否则真实模型慢的时候, 8 个闸门位
       会被"已超时但仍在烧额度"的任务占满 → 后续所有推荐 429, 用户永远只看到超时。
    """
    cancel_event = threading.Event()

    def _job():
        # 取消事件挂在 worker 线程自己身上 (线程局部), 路由线程 set 时生效
        set_cancel_event(cancel_event)
        try:
            return fn()
        finally:
            set_cancel_event(None)
            if gate is not None:
                gate.release()

    executor = concurrent.futures.ThreadPoolExecutor(
        max_workers=1, thread_name_prefix="lc-recommend")
    submitted = False
    future = None
    try:
        future = executor.submit(_job)
        submitted = True
        return future.result(timeout=timeout)
    except concurrent.futures.TimeoutError:
        cancel_event.set()           # 通知 worker: 下一个可中断点主动放弃
        if future is not None:
            future.cancel()          # 已在跑时返回 False, 这里只是尽力而为
        log.error("推荐端到端超时 (%.0fs) — %s (已通知 worker 放弃后续模型调用)",
                  timeout, log_ctx)
        raise HTTPException(
            status_code=504,
            detail=f"推荐处理超时 ({timeout:.0f}s), 已放弃. "
                   f"可能原因: LLM 响应慢或降级重试堆积.")
    finally:
        # wait=False: 不等那个可能还在跑的线程 —— 这正是超时能真正生效的前提
        executor.shutdown(wait=False)
        if not submitted and gate is not None:
            gate.release()           # 连提交都没成功 (建线程池就失败) → 别漏放闸门


@router.get("/sessions/{session_id}")
def get_session(session_id: str, request: Request,
                manager: dict = Depends(get_current_manager)):
    """取回一次推荐会话 — v0.9.0 起要校验"这个会话的客户是不是你的".

    会话 ID 只是 8 位随机串 (``uuid4()[:8]``, 仅 32 bit 熵), 在无鉴权时可以被
    枚举。现在即便猜到了 ID, 也还得有那位客户的权限才能读到内容。
    """
    state = request.app.state.lc
    result = state.sessions.get(session_id)
    if not result:
        raise HTTPException(status_code=404, detail="session 不存在或已过期")
    load_customer_or_404(state, manager, result.user_id)
    return {
        "session_id":       result.session_id,
        "user_id":          result.user_id,
        "success":          result.success,
        "total_time_ms":    result.total_time_ms,
        "recommendations":  result.recommendations,
        "intent":           result.intent_summary,
        "risk":             result.risk_assessment,
        "compliance": {
            k: v for k, v in result.compliance_report.items()
            if k != "approved_products"
        },
        "portfolio":        result.portfolio,
        "behavior_boosted": result.behavior_boosted,
        "execution_log":    result.execution_log,
    }


@router.post("/explain")
def explain(req: ExplainRequest, request: Request,
            manager: dict = Depends(get_current_manager)):
    """返回单个产品的详细解释卡.

    v0.6 起返回的内容按"产品经理视角"组织:
        product           产品全量档案 (基本要素/多周期业绩/资产配置/开放安排)
        benchmark_detail  业绩比较基准的结构化解释 (形态/构成/是否跑赢)
        related_concepts  该产品在知识图谱上挂到的选品维度 (来自属性规则)
        rule_evaluation   适当性规则命中情况 (以本次会话评估出的客户等级为准)
        peers_hint        同类产品数量与均值 (用于判断这只产品在同类里的位置)
        market_snapshot   市场环境 (trend / risk_appetite_index, 均来自真实指数行情)

    注: market_snapshot 里**不再有** lpr_rate —— 那是未接数据源时代的硬编码常量,
    与真实宏观口径不符, 已摘除 (详见 tools/local_data_source.get_market_context)。

    v0.9.0: 客户是**可选**的 (只看产品档案时不必先选客户); 但一旦传了 ``user_id``,
    就必须有那位客户的权限 —— 否则这里会变成一个"传任意客户号即可读出其风险等级
    与适当性结论"的越权口子。
    """
    state = request.app.state.lc
    uid = (req.user_id or "").strip()
    # 传了客户就要有权; 没传 (纯看产品) 不校验
    user_profile = load_customer_or_404(state, manager, uid) if uid else {}
    market       = state.data_source.get_market_context()
    product      = state.data_source.get_product_by_id(req.product_id)

    if not product:
        raise HTTPException(status_code=404, detail="产品不存在")

    # 业绩比较基准 — 把业务表里那行原始文本翻译成"是什么/怎么构成/有没有跑赢"
    benchmark_detail = describe_benchmark(product)

    # 该产品挂在哪些概念上 (图谱派生, 即"产品经理选品维度")
    related_concepts = concepts_of(state.kg, req.product_id)

    # 用最近一次推荐会话里评估出来的 final_risk_level (考虑客户当前 query)
    # 兜底用画像 risk_level (跟 compliance_agent.py 同种修复).
    final_risk_level = _latest_final_risk_level(state, uid) \
                       or user_profile.get("risk_level", "PR2")

    # 同类位置 — 同分类同开放方式下的收益均值, 给产品经理一个参照系
    peers = [
        q for q in state.data_source.get_products()
        if q["product_id"] != req.product_id
        and q.get("product_type") == product.get("product_type")
        and q.get("open_type") == product.get("open_type")
    ]
    peer_rets = [q["annualized_return_1y"] for q in peers
                 if isinstance(q.get("annualized_return_1y"), (int, float))]

    return {
        "product":          product,
        "user_profile":     user_profile,
        "benchmark_detail": benchmark_detail,
        # 只放真实可得的字段: trend/risk_appetite_index 由真实指数行情推导。
        # 曾经的 lpr_rate 是硬编码常量(3.45, 与真实口径不符), 已摘除 ——
        # 见 tools/local_data_source.get_market_context() 的说明。
        "market_snapshot": {
            "trend":                market.get("trend"),
            "risk_appetite_index":  market.get("risk_appetite_index"),
            "source":               market.get("source"),
        },
        "related_concepts": related_concepts,
        "rule_evaluation":  _evaluate_rules_for(state, user_profile, product, final_risk_level),
        "assessed_risk_level": final_risk_level,
        "peers_hint": {
            "count":        len(peers),
            "avg_return_1y": round(sum(peer_rets) / len(peer_rets), 6) if peer_rets else None,
            "criteria": {
                "product_type_label": product.get("product_type_label"),
                "open_type":          product.get("open_type"),
            },
        },
    }


def _latest_final_risk_level(state, user_id: str):
    """从最近一次推荐会话中拿 final_risk_level (如果有).

    sessions 按 session_id 字典存, 取任意一个该用户的最近 result.
    """
    try:
        for result in reversed(list(state.sessions.values())):
            if result.user_id == user_id:
                risk = result.risk_assessment or {}
                lvl = risk.get("final_risk_level")
                if lvl:
                    return lvl
    except (AttributeError, TypeError):
        return None
    return None


def _evaluate_rules_for(state, user_profile: dict, product: dict,
                        user_risk_level: str = None) -> list:
    """对单产品跑一遍规则, 给出命中情况.

    user_risk_level 优先用本次会话评估的 final_risk_level (考虑 query 表达的新偏好),
    否则用画像 risk_level. 等级统一走 models.risk_level, 兼容 PRn / Rn 两种写法.
    """
    eff_level = user_risk_level or user_profile.get("risk_level", "PR2")
    # explain 是单产品评估, 没有组合上下文 —— 集中度 (CONCENTRATION_LIMIT)
    # 按 0.1 默认通过合理 (无法判断占比); 但流动性 (LIQUIDITY_MATCH) 要能
    # 触发, 否则和 compliance_agent 一样会"假通过". 从画像投资目标推断应急需求.
    has_emergency = "emergency_fund" in (user_profile.get("investment_goals") or [])
    ctx = {
        "user_risk_level":         eff_level,
        "user_risk_level_num":     risk_num(eff_level),
        "product_risk_level_num":  risk_num(product.get("risk_level")),
        "is_principal_guaranteed": product.get("is_principal_guaranteed", False),
        "recommendation_text":     "",
        "recommended_ratio":       0.1,
        "has_emergency_need":       has_emergency,
        "product_liquidity":       product.get("liquidity"),
        "product_open_type":       product.get("open_type"),
        "product_min_hold_days":   product.get("min_hold_days"),
    }
    out = []
    for r in state.rule_engine.evaluate_all(ctx):
        out.append({
            "rule_id":  r.rule_id,
            "name":     r.rule_name,
            "passed":   r.passed,
            "severity": r.severity.value,
            "message":  r.message,
        })
    return out
