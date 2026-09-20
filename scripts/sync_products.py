# _*_ coding : utf-8 _*_
"""产品库同步 CLI — 从产品系统拉数更新 data/products.json.

用法
    # 1. 先看看接口通不通 (只拉数不写库)
    python scripts/sync_products.py health

    # 2. 演练: 只看变更清单, 不落库
    python scripts/sync_products.py run --dry-run

    # 3. 真跑一次
    python scripts/sync_products.py run

    # 4. 查看配置 / 最近同步历史 / 备份列表
    python scripts/sync_products.py status
    python scripts/sync_products.py backups

    # 5. 出问题回滚
    python scripts/sync_products.py rollback products-20260916-060010.json

    # 6. 常驻定时 (交给 launchd / supervisor / nohup 托管)
    python scripts/sync_products.py schedule

    # 7. 接口还没通? 先用每天导出的 Excel 当数据源跑通整条链路
    python scripts/sync_products.py from-excel ~/Desktop/产品统计.xlsx

配置走环境变量 (见 config.ProductSystemConfig), 最常用的几个:

    LC_PS_PROVIDER=http
    LC_PS_BASE_URL=https://product-system.example.com
    LC_PS_PATH=/api/v1/products
    LC_PS_AUTH_TYPE=bearer
    LC_PS_AUTH_TOKEN=xxxxx
    LC_PS_RECORDS_PATH=data.list
    LC_PS_ENABLED=1                 # 服务内定时同步也打开

配合系统 cron 每日推送 (推荐, 比常驻进程更省心):

    10 6 * * *  cd /path/to/LC_Recommend_System && \
                /usr/bin/python3 scripts/sync_products.py run >> /var/log/lc_sync.log 2>&1

退出码:  0 成功 / 1 失败 / 3 上游无有效数据 (保持原库不变)
"""
from __future__ import annotations

import argparse
import json
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from config import ProductSystemConfig                    # noqa: E402
from integrations import create_client
from integrations.product_system import ProductSystemError        # noqa: E402
from tools.product_sync import ProductSyncService          # noqa: E402

DEFAULT_LIBRARY = os.path.join(_ROOT, "data", "products.json")


# 输出                                                                        #
def _print_report(rep, as_json: bool = False) -> None:
    if as_json:
        print(json.dumps(rep.to_dict(), ensure_ascii=False, indent=2))
        return
    if rep.dry_run:
        tag = "[演练]"
    elif not rep.written:
        tag = "[未写库]"
    elif rep.meta_only:
        tag = "[已同步·无变化]"
    else:
        tag = "[已落库]"
    print(f"\n{tag} 数据来源: {rep.source}   模式: {rep.mode}   耗时 {rep.duration_ms} ms")
    print(f"  上游记录 {rep.fetched} 条 → 采纳 {rep.accepted} 条 "
          f"(拒收 {rep.rejected})")
    print(f"  新增 {len(rep.added)} | 更新 {len(rep.updated)} | "
          f"无变化 {len(rep.unchanged)} | 恢复在售 {len(rep.reactivated)} | "
          f"下架 {len(rep.deactivated)} | 删除 {len(rep.removed)}")
    print(f"  库内 {rep.product_count} 只 (在售 {rep.active_count})  "
          f"数据日期 {rep.data_date or '-'}")
    print(f"  catalog: {rep.prev_catalog_version} → {rep.catalog_version}")
    if rep.backup_path:
        print(f"  已备份旧库: {rep.backup_path}")
    if rep.changed_fields:
        print("  字段级变更 (最多列 15 条):")
        for pid, fields in list(rep.changed_fields.items())[:15]:
            print(f"    {pid}: {', '.join(fields)}")
    if rep.errors:
        print(f"  ⚠️ 错误 {len(rep.errors)} 条:")
        for e in rep.errors[:10]:
            print(f"    - {e}")
    if rep.warnings:
        print(f"  ⚠️ 告警 {len(rep.warnings)} 条 (最多列 10 条):")
        for w in rep.warnings[:10]:
            print(f"    - {w}")


def _svc(args) -> ProductSyncService:
    """构造同步服务.

    注意: status / backups / rollback 这些子命令**不需要**能连上产品系统
    (只看本地库与备份), 所以客户端建不出来时降级成 client=None 而不是报错.
    """
    cfg = ProductSystemConfig.from_env()
    if args.provider:
        cfg.provider = args.provider
    if args.file:
        cfg.provider = "file"
        cfg.file_path = args.file
    if args.sheet:
        cfg.file_sheet = args.sheet
    if args.base_url:
        cfg.base_url = args.base_url
    if args.token:
        cfg.auth_token = args.token

    client = None
    try:
        client = create_client(cfg)
    except ProductSystemError as e:
        if args.cmd == "run":
            raise
        print(f"(提示: 产品系统客户端未配置 — {e})")

    return ProductSyncService(
        library_path=args.library or DEFAULT_LIBRARY,
        client=client,
        backup_keep=cfg.backup_keep,
        prune=cfg.prune,
    )


# 子命令                                                                      #
def cmd_health(args) -> int:
    svc = _svc(args)
    print(f"客户端: {svc.client.describe()}")
    res = svc.client.health()
    if res.get("ok"):
        print(f"✅ 连通 — 拉到 {res['records']} 条记录 ({res['elapsed_ms']} ms)")
        return 0
    print(f"❌ 不通 — {res.get('detail')}")
    return 1


def cmd_run(args) -> int:
    svc = _svc(args)
    if args.prune:
        svc.prune = True
    try:
        rep = svc.sync(dry_run=args.dry_run, since=args.since, trigger="cli")
    except ProductSystemError as e:
        print(f"❌ 取数失败: {e}")
        return 1
    except ValueError as e:
        print(f"❌ {e}")
        return 1
    _print_report(rep, as_json=args.json)

    if args.notify and rep.written and rep.changed > 0:
        _notify(args.notify)

    if rep.errors:
        return 3 if not rep.written else 1
    return 0


def cmd_status(args) -> int:
    from config import MarketIndexConfig
    svc = _svc(args)
    cfg = ProductSystemConfig.from_env()
    products, meta = svc.load_library()
    info = {
        "library_path": svc.library_path.as_posix(),
        "product_count": len(products),
        "active_count": sum(1 for p in products.values()
                            if (p.get("status") or "active") == "active"),
        "data_date": meta.get("data_date"),
        "catalog_version": meta.get("catalog_version"),
        "last_sync": meta.get("last_sync"),
        "sync_config": cfg.describe(),
        "client": svc.client.describe(),
        "index_config": MarketIndexConfig.from_env().describe(),
    }
    print(json.dumps(info, ensure_ascii=False, indent=2))
    hist = svc.last_reports(5)
    if hist:
        print("\n最近 5 次同步:")
        for h in hist:
            flag = "OK " if not h.get("errors") else "ERR"
            print(f"  [{flag}] {h.get('finished_at') or h.get('started_at')}  "
                  f"{h.get('summary')}")
    return 0


def cmd_backups(args) -> int:
    svc = _svc(args)
    rows = svc.list_backups()
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    if not rows:
        print("暂无备份 (第一次成功同步后会生成)")
        return 0
    print(f"备份目录: {svc.backup_dir}")
    for r in rows:
        print(f"  {r['file']:<40} {r['size_kb']:>8} KB   {r['mtime']}")
    return 0


def cmd_rollback(args) -> int:
    svc = _svc(args)
    try:
        path = svc.rollback(args.backup)
    except FileNotFoundError as e:
        print(f"❌ {e}")
        return 1
    print(f"✅ 已从备份恢复: {path}")
    print("   服务端会在下次请求时自动重载 (或调 POST /api/products/reload 立即生效)")
    return 0


def cmd_schedule(args) -> int:
    """常驻定时同步 (交给 launchd / supervisor / nohup 托管)."""
    import threading

    from tools.catalog_manager import run_scheduler

    cfg = ProductSystemConfig.from_env()
    if args.interval_hours:
        cfg.interval_hours = args.interval_hours
    if args.at_hour is not None:
        cfg.run_at_hour = args.at_hour
    if args.file:
        cfg.provider, cfg.file_path = "file", args.file
    if args.base_url:
        cfg.base_url = args.base_url

    svc = ProductSyncService(library_path=args.library or DEFAULT_LIBRARY,
                             client=create_client(cfg),
                             backup_keep=cfg.backup_keep, prune=cfg.prune)
    print(f"产品库定时同步已启动 — 客户端={svc.client.name}")
    print(f"  间隔 {cfg.interval_hours} 小时 / 每日 {cfg.run_at_hour:02d}:10 "
          f"(Ctrl-C 退出)")

    def tick():
        rep = svc.sync(trigger="scheduler")
        _print_report(rep, as_json=args.json)
        if args.notify and rep.written:
            _notify(args.notify)

    stop = threading.Event()
    try:
        run_scheduler(tick, interval_hours=cfg.interval_hours,
                      at_hour=cfg.run_at_hour, stop_event=stop,
                      sleep_slice=5.0,
                      on_next=lambda nxt: print(
                          f"  下次同步: {nxt.isoformat(timespec='seconds')}"))
    except KeyboardInterrupt:
        stop.set()
        print("\n已停止")
    return 0


def cmd_from_excel(args) -> int:
    """接口还没通时的过渡方案: 把每天导出的 Excel 当数据源跑同步链路."""
    args.provider = "file"
    args.file = args.xlsx
    if not os.path.exists(os.path.expanduser(args.xlsx)):
        print(f"❌ 找不到文件: {args.xlsx}")
        return 1
    return cmd_run(args)


def _notify(api_base: str) -> None:
    """通知正在跑的服务端立即刷新 (可选 — 服务端本来也会自动探测)."""
    import urllib.request
    url = api_base.rstrip("/") + "/api/products/reload"
    try:
        req = urllib.request.Request(url, method="POST")
        with urllib.request.urlopen(req, timeout=10) as r:      # noqa: S310
            body = json.loads(r.read().decode("utf-8"))
        rl = (body.get("reload") or {})
        print(f"\n🔔 已通知服务端刷新: 产品 {rl.get('active_count')} 只 / "
              f"KG {rl.get('kg_nodes')} 节点 / 向量库 {rl.get('vector_size')} 条")
    except Exception as e:                                     # noqa: BLE001
        print(f"\n(服务端通知失败, 不影响落库: {type(e).__name__}: {e})")


# 入口                                                                        #
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="产品库同步 — 从产品系统拉数更新 data/products.json",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    ap.add_argument("--library", help=f"产品库路径 (默认 {DEFAULT_LIBRARY})")
    ap.add_argument("--json", action="store_true", help="输出 JSON (便于程序消费)")
    # 连接参数覆盖 (优先级高于环境变量)
    ap.add_argument("--provider", choices=["http", "file", "mock"])
    ap.add_argument("--file", help="file 模式: 取数文件路径")
    ap.add_argument("--sheet", help="file 模式: Excel sheet 名")
    ap.add_argument("--base-url", help="http 模式: 产品系统地址")
    ap.add_argument("--token", help="http 模式: 鉴权令牌")

    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("health", help="连通性自检 (不写库)").set_defaults(func=cmd_health)

    p = sub.add_parser("run", help="执行一次同步")
    p.add_argument("--dry-run", action="store_true", help="只算不写")
    p.add_argument("--since", help="增量拉取起点 (ISO 时间)")
    p.add_argument("--prune", action="store_true",
                   help="上游缺失的产品直接物理删除 (默认只下架)")
    p.add_argument("--notify", help="落库后通知服务端刷新, 如 http://localhost:8765")
    p.set_defaults(func=cmd_run)

    sub.add_parser("status", help="配置 + 库状态 + 同步历史").set_defaults(func=cmd_status)
    sub.add_parser("backups", help="列出备份").set_defaults(func=cmd_backups)

    p = sub.add_parser("rollback", help="从备份回滚")
    p.add_argument("backup", help="备份文件名 (见 backups)")
    p.set_defaults(func=cmd_rollback)

    p = sub.add_parser("schedule", help="常驻定时同步")
    p.add_argument("--interval-hours", type=int)
    p.add_argument("--at-hour", type=int)
    p.set_defaults(func=cmd_schedule)

    p = sub.add_parser("from-excel", help="用每天导出的 Excel 当数据源 (过渡方案)")
    p.add_argument("xlsx", help="Excel 路径")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--since")
    p.add_argument("--prune", action="store_true")
    p.add_argument("--notify")
    p.set_defaults(func=cmd_from_excel)

    return ap


def main() -> int:
    args = build_parser().parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
