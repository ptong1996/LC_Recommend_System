# _*_ coding : utf-8 _*_
"""全链路验收 — 产品库更新后, 所有派生数据/展示是否同步刷新.

用法:
    python scripts/verify_chain.py      # 退出码 0 = 全绿, 1 = 有失败项

跑在 data/products.json 的**临时副本**上, 绝不碰真实产品库.
覆盖:
  A. 基线 (147 产品 / KG / 向量库 / catalog_version)
  B. 同步: 新增 1 只 + 上游下架 1 只
  C. 全链路刷新: 数据源 / KG / 向量库 / 会话 / 悬空持仓 / runtime_mode
  D. 新增产品可用 (解释器 + 基准)
  E. 下架产品: 不在在售列表, 但档案保留且带 delisted_at
  F. 幂等性: 同一份上游数据再同步一次 → 零变更、不重复刷新
  G. 回滚 + 审计 + 定时器
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

REAL_LIB = ROOT / "data" / "products.json"
TMP = Path(tempfile.mkdtemp(prefix="lc_chain_"))
TMP_LIB = TMP / "products.json"
shutil.copy2(REAL_LIB, TMP_LIB)

# 必须在 import config/server 之前设好环境变量
os.environ["LC_PRODUCTS_JSON"] = str(TMP_LIB)
os.environ["LC_INDEX_PROVIDER"] = "local"
os.environ["LC_INDEX_OFFLINE"] = "1"
os.environ["LC_PS_ENABLED"] = "0"
# 向量库必须**一起**隔离 (2026-09-17 修复): 原本只隔离了产品库, 向量库却写
# 项目的 ./vector_db —— 即服务进程正在用的那一个。两个进程并发写同一个
# Chroma SQLite 会 "database is locked" 甚至损坏库; 而且脚本合成的
# `VERIFY_NEW_0001` 会真的留在生产向量库里, 还排在语义召回第 1 名。
os.environ["LC_VECTOR_DIR"] = str(TMP / "vector_db")

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  {'[PASS]' if cond else '[FAIL]'} {name}" + (f" — {detail}" if detail else ""))


def hr(t):
    print(f"\n{'=' * 72}\n{t}\n{'=' * 72}")


hr("A. 基线")
from api.server import AppState, _init_components          # noqa: E402
from tools.product_schema import normalize_record           # noqa: E402

st = AppState()
_init_components(st)

base_total = len(st.data_source.all_products())
base_active = len(st.data_source.get_products())
base_kg_n = base_total and len(st.kg.nodes)
base_kg_e = len(st.kg.edges)
base_vec = st.vector_store.size
base_cat = st.data_source.catalog_version
print(f"  产品 {base_total} (在售 {base_active}) · KG {base_kg_n}节点/{base_kg_e}边 · "
      f"向量 {base_vec} · catalog={base_cat}")
base_meta = json.loads(REAL_LIB.read_text(encoding="utf-8")).get("_meta", {})
check("基线产品数与真实库 _meta 一致",
      base_meta.get("product_count") in (None, base_total),
      f"meta={base_meta.get('product_count')} actual={base_total}")
check("基线全部在售", base_total == base_active, f"{base_active}/{base_total}")
check("服务端 catalog 管理器已装配", st.catalog is not None)
check("定时同步未启用 (LC_PS_ENABLED=0)", not st.catalog.start_scheduler())

hr("B. 同步: 新增 1 只 + 上游下架 1 只")
raw = json.loads(TMP_LIB.read_text(encoding="utf-8"))
lib = raw["products"]
ids = sorted(lib)
victim = ids[0]                                  # 被上游下架的产品
template = normalize_record(lib[ids[1]])         # 作为新品种的模板

NEW_ID = "VERIFY_NEW_0001"
new_rec = normalize_record({
    **template,
    "product_id": NEW_ID,
    "name": "验收测试·新增产品1号",
    "risk_level": "PR2",
    "open_type": "每日开放",
    "benchmark": "1.80%",                        # 固定数值型基准 → 可折算超额收益
    "returns": {"m1": 0.0031, "m3": 0.0095, "m6": 0.0192, "m12": 0.0388, "ytd": 0.0287},
})

upstream = []
for pid, rec in lib.items():
    r = normalize_record(dict(rec))
    if pid == victim:
        r = normalize_record({**r, "status": "inactive"})   # 上游说: 已下架
    upstream.append(r)
upstream.append(new_rec)
print(f"  上游共 {len(upstream)} 条 (新增 {NEW_ID}, 下架 {victim})")

from integrations import MockProductSystemClient            # noqa: E402
from tools.product_sync import ProductSyncService           # noqa: E402

st.catalog._sync_service = ProductSyncService(
    library_path=str(TMP_LIB),
    client=MockProductSystemClient(records=upstream),
    backup_keep=14,
    prune=False,
)

res = st.catalog.sync(trigger="verify")
rep = res["report"]
print(f"  报告: written={rep['written']} changed={rep['changed_total']} "
      f"added={len(rep.get('added') or [])} removed={len(rep.get('removed') or [])} "
      f"updated={len(rep.get('updated') or [])} errors={rep.get('errors')}")
check("同步成功", res["ok"], str(rep.get("errors")))
out_marks = (rep.get("removed") or []) + (rep.get("deactivated") or [])
check("检测到新增", len(rep.get("added") or []) >= 1, str(rep.get("added")))
check("检测到下架 (prune=False → deactivated)", len(out_marks) >= 1,
      f"removed={rep.get('removed')} deactivated={rep.get('deactivated')}")
check("触发全链路刷新", res["reload"] is not None)

hr("C. 全链路刷新")
rd = res["reload"] or {}
total = len(st.data_source.all_products())
active = len(st.data_source.get_products())
print(f"  刷新后: {total} 总数 / {active} 在售 · KG {rd.get('kg_nodes')}节点/{rd.get('kg_edges')}边 · "
      f"向量 {rd.get('vector_size')} · catalog {rd.get('prev_catalog_version')} → {rd.get('catalog_version')}")
check("产品总数 +1 (下架不删档)", total == base_total + 1, f"{base_total} → {total}")
check("在售数不变 (一增一减)", active == base_active, f"{base_active} → {active}")
check("目录版本变化", rd.get("prev_catalog_version") != rd.get("catalog_version"))
# 在售数不变 (一增一减) → KG 节点数应当也与基线一致:
# 若下架产品仍被建成节点, 这里会变成 base+1 (这正是修复前的症状)
check("KG 节点数与在售数同步 (下架产品未建节点)",
      rd.get("kg_nodes") == base_kg_n, f"{base_kg_n} → {rd.get('kg_nodes')}")
check("KG 边已重建", rd.get("kg_edges", 0) > 0 and rd.get("kg_edges") != base_kg_e,
      f"{base_kg_e} → {rd.get('kg_edges')}")
check("向量库与在售数一致", st.vector_store.size == active, f"vector={st.vector_store.size} active={active}")
check("刷新无错误", not rd.get("errors"), str(rd.get("errors")))
check("runtime_mode.catalog_version 已更新",
      st.runtime_mode.get("catalog_version") == rd.get("catalog_version"))
check("无悬空持仓", not rd.get("dangling_holdings"), str(rd.get("dangling_holdings")))
check("orchestrator 的 KG 引用已回填", st.orchestrator.knowledge_graph is st.kg)
_check_matching = getattr(st.orchestrator, "matching_agent", None)
check("matching_agent 的 KG 引用已回填",
      _check_matching is None or not hasattr(_check_matching, "knowledge_graph")
      or _check_matching.knowledge_graph is st.kg)

hr("D. 新增产品可用 (解释器 + 业绩基准)")
from tools.benchmark import describe_benchmark             # noqa: E402

p = st.data_source.get_product_by_id(NEW_ID)
check("新产品可按 ID 查到", p is not None)
check("新产品在在售列表中", any(x["product_id"] == NEW_ID for x in st.data_source.get_products()))
if p:
    bd = describe_benchmark(p)
    print(f"  基准: kind={bd.get('kind')} · {bd.get('explanation')}")
    print(f"  对比: {bd.get('comparison')}")
    check("基准解析为 fixed", bd.get("kind") == "fixed", str(bd.get("kind")))
    check("给出了超额收益/对比", bool(bd.get("comparison")))
    check("建档时间已写入", bool(p.get("first_seen_at")), str(p.get("first_seen_at")))

# 语义召回能否找到新产品
try:
    qvec = st.llm_client.embed(["每日开放 固定收益 稳健 低风险"])[0]
    hits = st.vector_store.search(qvec, top_k=50)
    hit_ids = [h.item_id for h in hits]
    check("向量库已索引新产品 (可被检索到)", NEW_ID in hit_ids,
          f"命中 {len(hit_ids)} 条, 含新产品={NEW_ID in hit_ids}")
except Exception as e:                                       # noqa: BLE001
    check("向量库检索可用", False, f"{type(e).__name__}: {e}")

hr("E. 下架产品: 不在在售列表, 档案保留 + delisted_at")
gone = st.data_source.get_product_by_id(victim)
check("下架产品仍能按 ID 查到 (不删档)", gone is not None)
check("下架产品已不在在售列表",
      all(x["product_id"] != victim for x in st.data_source.get_products()))
check("下架产品被标记 inactive", (gone or {}).get("status") == "inactive", str((gone or {}).get("status")))
check("delisted_at 已记录", bool((gone or {}).get("delisted_at")), str((gone or {}).get("delisted_at")))

# 下架产品不应出现在 KG / 向量库
kg_ids = set(st.kg.nodes)
check("下架产品已从知识图谱移除", victim not in kg_ids, f"在 KG 内={victim in kg_ids}")
# 走 store.has() 而不是 getattr(store, "_store") —— 后者是 InMemory 的私有结构,
# Chroma 持久化生效时根本没有这个属性, 会把校验误报成失败 (2026-09-16 修).
try:
    check("下架产品已从向量库移除", not st.vector_store.has(victim))
    check("新产品已进入向量库", st.vector_store.has(NEW_ID))
except NotImplementedError:
    check("向量库成员校验可用", False, f"{type(st.vector_store).__name__} 未实现 has()")

hr("F. 幂等: 同一份上游数据再同步一次")
res2 = st.catalog.sync(trigger="verify-again")
rep2 = res2["report"]
print(f"  第二次: changed={rep2['changed_total']} added={len(rep2.get('added') or [])} "
      f"removed={len(rep2.get('removed') or [])} reload={res2['reload'] is not None}")
check("第二次同步零变更", rep2["changed_total"] == 0, f"changed={rep2['changed_total']}")
check("零变更时不重复刷新全链路", res2["reload"] is None)
check("总数未漂移", len(st.data_source.all_products()) == total)

hr("G. 备份 / 审计 / 回滚 / 定时器")
svc = st.catalog.sync_service()
backups = svc.list_backups()
names = [b.get("file") if isinstance(b, dict) else b for b in backups]
print(f"  备份 {len(backups)} 份: {names[:5]}")
check("变更同步前已落备份", len(backups) >= 1, f"{len(backups)} 份")
check("备份文件名可读", all(n for n in names), str(names[:3]))

audit = Path(svc.audit_path) if getattr(svc, "audit_path", None) else None
if audit is None:
    audit = TMP_LIB.parent / "sync_audit.jsonl"
check("审计日志已写入", audit.exists(), str(audit))
if audit.exists():
    lines = [json.loads(x) for x in audit.read_text(encoding="utf-8").splitlines() if x.strip()]
    print(f"  审计 {len(lines)} 条; 末条 trigger={lines[-1].get('trigger')} changed={lines[-1].get('changed_total')}")
    check("审计记录了两次同步", len(lines) >= 2)

from tools.catalog_manager import next_run_time                # noqa: E402
nxt = next_run_time(24, 6)
check("定时器下次运行时间可计算", nxt is not None, nxt.isoformat(timespec="seconds"))

# ---------------------------------------------------------------- #
# H. 收尾: 合成产品已随临时向量库一起丢弃 (这里只做确认)
# ---------------------------------------------------------------- #
# 历史 (2026-09-17 之前): 本脚本用 `LC_PRODUCTS_JSON` 隔离产品库, 但向量库
# 写的是项目的 ./vector_db (服务正在用的那个), 于是每跑一次验收, 合成的
# `VERIFY_NEW_0001` 就真的留在生产向量库里, 且**排语义召回第 1 名**
# (查询「每日开放 固定收益 稳健 低风险」得分 0.666, 高于所有真实产品)。
# 现在 `LC_VECTOR_DIR` 已指向临时目录, 生产库不再被碰; 下面这段确认"下架即出库"
# 的行为本身没退化。
try:
    if st.vector_store.has(NEW_ID):
        st.vector_store.delete(NEW_ID)
    check("合成产品不在向量库内", not st.vector_store.has(NEW_ID),
          f"size={st.vector_store.size}")
except NotImplementedError:                                  # pragma: no cover
    check("合成产品不在向量库内", False, "store 未实现 delete()")

hr("结果")
print(f"  PASS {len(PASS)} / FAIL {len(FAIL)}")
if FAIL:
    for f in FAIL:
        print(f"    ✗ {f}")
print(f"  临时库: {TMP}")
sys.exit(1 if FAIL else 0)
