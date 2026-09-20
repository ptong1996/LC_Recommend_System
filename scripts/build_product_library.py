# _*_ coding : utf-8 _*_
"""从《开放式产品业绩表现统计》Excel 重建 / 更新本地产品库 (data/products.json).

用法:
    python scripts/build_product_library.py \
        --xlsx ~/Desktop/开放式产品业绩表现统计_副本.xlsx \
        --sheet 已确认净值

    python scripts/build_product_library.py --dry-run     # 先看变更清单, 不写库

定位
本脚本只做两件事: **读表** (委托 ``tools/excel_import``, 表头自适应) 和
**把结果交给落库内核** (``tools/product_sync.ProductSyncService.ingest``)。
字段口径 (风险等级 / 最短持有期 / 流动性 / 分类 / 系列拆分 / 基准区间 / 脏数据校验)
与"从产品系统接口每日同步"走的是**同一份代码** —— 所以不会出现
"Excel 建库一个口径、接口同步另一个口径"的漂移 (这正是本脚本存在的意义)。

与界面「📥 导入产品库」的关系
两条路是同一个内核: 界面走 ``POST /api/products/import`` → ``CatalogManager.import_products``
→ ``ingest``; 本脚本直接 → ``ingest``。差别只有: 脚本跑完不会重建服务的 KG / 向量库
(服务端下一次请求会自己检测 ``catalog_version`` 变化并重挂, 或显式调
``POST /api/products/reload``)。

⚠️ 数据来源为业务提供的已确认净值统计表, 仅用于系统演示与内部展业辅助.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from typing import Dict

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from tools.excel_import import load_products                    # noqa: E402
from tools.product_schema import validate_library               # noqa: E402
from tools.product_sync import ProductSyncService               # noqa: E402

DEFAULT_XLSX = None  # 不硬编码桌面路径; 用 --xlsx 指定源 Excel
DEFAULT_OUT = os.path.join(_PROJECT_ROOT, "data", "products.json")


def _print_parse(res) -> None:
    print(f"[import] {res.summary()}")
    h = res.header
    print(f"[import] 表头识别: {h.mode} 模式, 认出 {h.recognized} 列"
          f" (固定列位兜底 {len([1 for v in h.sources.values() if v == 'fallback'])} 列)")
    if h.unknown:
        print(f"[import] 未识别的列 (已忽略): {', '.join(h.unknown[:8])}")
    for w in res.warnings:
        print(f"[import] ⚠️  {w}")


def _print_report(report, out: str) -> None:
    print(f"[import] {'[dry-run] ' if report.dry_run else ''}{report.summary()}")
    print(f"[import] 目标库 {out}  (库内 {report.product_count} 只 / 在售 {report.active_count})")
    if report.catalog_version:
        print(f"[import] catalog_version {report.prev_catalog_version} → {report.catalog_version}")
    if report.backup_path:
        print(f"[import] 已备份原库 → {report.backup_path}")
    for e in report.errors[:10]:
        print(f"[import] ✗ {e}")
    for w in report.warnings[:10]:
        print(f"[import] ⚠️  {w}")
    if len(report.warnings) > 10:
        print(f"[import] ⚠️  ... 另有 {len(report.warnings) - 10} 条告警 (见 data/sync_audit.jsonl)")


def _print_library_health(products: Dict[str, Dict]) -> None:
    """落库后对整库跑一次校验, 让脏数据在命令行就暴露出来."""
    problems = validate_library(products)
    errors = [(pid, m) for pid, ms in problems.items() for m in ms if m.startswith("ERROR")]
    warns = [(pid, m) for pid, ms in problems.items() for m in ms if m.startswith("WARN")]
    print(f"[import] 整库校验: {len(errors)} 条 ERROR / {len(warns)} 条 WARN")
    for pid, m in (errors + warns)[:10]:
        print(f"        {pid} {m.split(' ', 1)[-1]}")
    print(f"[import] 风险等级: {dict(Counter(p['risk_level'] for p in products.values()))}")
    print(f"[import] 产品分类: {dict(Counter(p['product_type_label'] for p in products.values()))}")
    print(f"[import] 未填业绩比较基准: {sum(1 for p in products.values() if not p['benchmark'])}")
    print(f"[import] 无近12月收益: "
          f"{sum(1 for p in products.values() if (p.get('returns') or {}).get('m12') is None)}")


def main() -> None:
    ap = argparse.ArgumentParser(description="从 Excel 重建 / 更新本地产品库")
    ap.add_argument("--xlsx", default=DEFAULT_XLSX, help="源 Excel (.xlsx)")
    ap.add_argument("--sheet", default=None, help="工作表名 (缺省: 已确认净值 / 第一个)")
    ap.add_argument("--out", default=DEFAULT_OUT, help="目标产品库 JSON")
    ap.add_argument("--dry-run", action="store_true", help="只算变更清单, 不写库")
    ap.add_argument("--keep-missing", action="store_true",
                    help="表里没出现的产品**保持原状**; 缺省按'全量重建'口径把它们下架")
    args = ap.parse_args()

    if not args.xlsx or not os.path.exists(args.xlsx):
        raise SystemExit(f"[import] 请用 --xlsx 指定有效的源 Excel 文件: {args.xlsx}")

    try:
        products, res = load_products(args.xlsx, sheet=args.sheet)
    except ValueError as e:
        raise SystemExit(f"[import] 解析失败: {e}")
    _print_parse(res)

    if not res.rows:
        raise SystemExit("[import] 没有读到任何数据行, 已中止 (不会动原库)")

    svc = ProductSyncService(library_path=args.out)
    report = svc.ingest(
        res.rows,
        source=os.path.basename(args.xlsx),
        source_kind="excel",
        trigger="cli",
        dry_run=args.dry_run,
        source_file=os.path.basename(args.xlsx),
        source_sheet=res.sheet,
        data_date=res.data_date,
        # 命令行建库的语义是"这张表就是全量" → 表里没有的按停售处理;
        # 想要"只增补、不动其余"就加 --keep-missing (界面导入的默认口径)
        missing_policy="keep" if args.keep_missing else "deactivate",
    )
    _print_report(report, args.out)

    if not args.dry_run and report.written and not report.errors:
        # 从磁盘重读落库结果再体检 —— 校验的必须是"真的写进去了"的那份
        with open(args.out, encoding="utf-8") as f:
            written = (json.load(f).get("products") or {})
        _print_library_health(written)
        if len(written) != len(products):
            print(f"[import] 注意: 表内有效产品 {len(products)} 只, 落库后库内 {len(written)} 只 "
                  f"— 差额来自既有的下架/保留产品")
        print(f"[import] 文件大小 = {os.path.getsize(args.out) / 1024:.1f} KB")


if __name__ == "__main__":
    main()
