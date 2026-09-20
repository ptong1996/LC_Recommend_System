#!/usr/bin/env python3
"""产品库管理 CLI — 状态 / 列表 / 查看 / 增删 / 重载.

用法:
    python scripts/manage_products.py status
    python scripts/manage_products.py list [--risk PR2] [--type fixed_income] [--top 20]
    python scripts/manage_products.py show 0900099C93
    python scripts/manage_products.py add 2601AB001C --name "邮银财富·XX" \\
        --type fixed_income --risk PR2 --open-type 最短持有期 --min-hold-days 90
    python scripts/manage_products.py remove 2601AB001C
    python scripts/manage_products.py reload

批量建库请用 scripts/build_product_library.py (从业务 Excel 直接生成),
本 CLI 只用于日常零散维护.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

# 跟 api/server.py / main.py 保持一致. 用绝对路径, 避免从非项目根目录调用时找不到.
os.environ.setdefault("LC_PRODUCTS_JSON", str(_PROJECT_ROOT / "data" / "products.json"))

from tools.hybrid_data_source import HybridDataSource  # noqa: E402
from tools.local_data_source import LocalJSONDataSource  # noqa: E402
from tools import market_index  # noqa: E402
from models.risk_level import risk_num  # noqa: E402

PRODUCT_TYPES = ["cash_management", "fixed_income", "mixed", "equity"]
OPEN_TYPES = ["每日开放", "最短持有期", "定期开放", "投资周期"]

# 产品分类 → 流动性编码 (与 data/products.json 的编码口径一致)
#   T0 = 每日开放 / T{n} = 最短持有 n 天 / OD{m} = 定期开放 m 月 / CY{m} = 投资周期 m 月
PERIOD_KEYS = ("m1", "m3", "m6", "m12", "ytd", "since")


def _local() -> LocalJSONDataSource:
    return LocalJSONDataSource(os.environ["LC_PRODUCTS_JSON"])


def _pct(v) -> str:
    return f"{v:.2%}" if isinstance(v, (int, float)) else "  —  "


def cmd_status(_args) -> None:
    hybrid = HybridDataSource(local=_local(), online_client=None)
    print(json.dumps(hybrid.status(), ensure_ascii=False, indent=2))


def cmd_list(args) -> None:
    local = _local()
    filters = {}
    if args.risk:
        filters["risk_level"] = args.risk
    if getattr(args, "type", None):
        filters["product_type"] = args.type
    if args.open_type:
        filters["open_type"] = args.open_type
    products = local.get_products(filters or None)
    products.sort(key=lambda p: (risk_num(p.get("risk_level")), p["product_id"]))
    print(f"产品库: 命中 {len(products)} 个产品"
          f"{' (筛选: ' + json.dumps(filters, ensure_ascii=False) + ')' if filters else ''}")
    for p in products[: max(1, args.top)]:
        print(f"  {p['product_id']:14s} {str(p.get('name'))[:26]:28s} "
              f"{p.get('risk_level', '?'):4s} "
              f"{str(p.get('product_type_label')):6s} "
              f"{str(p.get('open_type')):6s} "
              f"{str(p.get('min_hold_label')):5s} "
              f"1y={_pct(p.get('annualized_return_1y'))}")


def cmd_show(args) -> None:
    p = _local().get_product_by_id(args.product_id)
    if not p:
        print(f"产品 {args.product_id} 不存在", file=sys.stderr)
        sys.exit(1)
    print(json.dumps(p, ensure_ascii=False, indent=2))


def cmd_add(args) -> None:
    returns, drawdowns, win_rates = {}, {}, {}
    for key in PERIOD_KEYS:
        for prefix, bucket in (("return", returns),
                               ("drawdown", drawdowns),
                               ("win-rate", win_rates)):
            v = getattr(args, f"{prefix}_{key}", None)
            if v is not None:
                bucket[key] = v

    new_product = {
        "product_id":   args.product_id,
        "parent_code":  args.parent_code or args.product_id,
        "name":         args.name,
        "series":       args.series or args.name,
        "tags":         args.tags or [],
        "issuer":       args.issuer or "中邮理财",
        "sale_channels": args.channel or ["母行"],
        "inception_date": args.inception,
        "risk_level":   args.risk,
        "risk_level_num": risk_num(args.risk),
        "product_type": args.type,
        "open_type":    args.open_type,
        "min_hold_days": args.min_hold_days,
        "liquidity":    args.liquidity,
        "min_investment": args.min or 1,
        "is_principal_guaranteed": False,   # 资管新规后无保本产品
        "latest_nav":   args.nav,
        "nav_date":     args.nav_date,
        "benchmark":    args.benchmark,
    }
    if returns:
        new_product["returns"] = returns
    if drawdowns:
        new_product["drawdowns"] = drawdowns
    if win_rates:
        new_product["win_rates"] = win_rates
    new_product = {k: v for k, v in new_product.items() if v is not None}

    _local().upsert_product(new_product)
    print(f"已添加/更新产品 {args.product_id}: {args.name}")


def cmd_remove(args) -> None:
    if _local().remove_product(args.product_id):
        print(f"已删除产品 {args.product_id}")
    else:
        print(f"产品 {args.product_id} 不存在", file=sys.stderr)
        sys.exit(1)


def cmd_refresh(_args) -> None:
    """重新读取本地 JSON + 打印当前指数快照 (纯本地, 不联网)."""
    hybrid = HybridDataSource(local=_local(), online_client=None)
    summary = hybrid.reload_local()
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print("\n市场指数快照:")
    for idx in market_index.get_indices(with_series=False):
        print(f"  {idx['name']:8s} {idx['close']:>10.2f}  "
              f"{idx['change_pct'] * 100:+.2f}%   ({idx['date']})")


def main():
    parser = argparse.ArgumentParser(description="LC_Recommend_System 产品库管理")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="查看产品库状态").set_defaults(func=cmd_status)
    sub.add_parser("reload", help="重新读取本地产品库 + 查看指数快照").set_defaults(func=cmd_refresh)

    p_list = sub.add_parser("list", help="列出产品 (可筛选)")
    p_list.add_argument("--risk", choices=["PR1", "PR2", "PR3", "PR4", "PR5"])
    p_list.add_argument("--type", dest="type", choices=PRODUCT_TYPES)
    p_list.add_argument("--open-type", dest="open_type", choices=OPEN_TYPES)
    p_list.add_argument("--top", type=int, default=30, help="最多展示多少行 (默认 30)")
    p_list.set_defaults(func=cmd_list)

    p_show = sub.add_parser("show", help="查看单个产品详情")
    p_show.add_argument("product_id")
    p_show.set_defaults(func=cmd_show)

    p_add = sub.add_parser("add", help="新增/更新一个产品")
    p_add.add_argument("product_id")
    p_add.add_argument("--name", required=True)
    p_add.add_argument("--type", dest="type", required=True, choices=PRODUCT_TYPES)
    p_add.add_argument("--risk", required=True,
                       choices=["PR1", "PR2", "PR3", "PR4", "PR5"])
    p_add.add_argument("--open-type", dest="open_type", choices=OPEN_TYPES,
                       default="每日开放")
    p_add.add_argument("--min-hold-days", dest="min_hold_days", type=int,
                       help="最短持有天数 (最短持有期类必填)")
    p_add.add_argument("--liquidity", help="流动性编码: T0 / T90 / OD6 / CY12")
    p_add.add_argument("--parent-code", dest="parent_code")
    p_add.add_argument("--series")
    p_add.add_argument("--tags", nargs="+", help="主题标签, 如 养老 安盈款")
    p_add.add_argument("--issuer", default="中邮理财")
    p_add.add_argument("--channel", nargs="+", help="销售渠道, 如 母行 网商")
    p_add.add_argument("--inception", help="成立日 YYYY-MM-DD")
    p_add.add_argument("--min", type=int, help="起投金额 (元)")
    p_add.add_argument("--nav", type=float, help="最新单位净值")
    p_add.add_argument("--nav-date", dest="nav_date", help="净值日期 YYYY-MM-DD")
    p_add.add_argument("--benchmark", help="业绩基准文字描述")

    # 多周期业绩 (年化收益率 / 最大回撤 / 区间胜率) — 与产品库的 returns /
    # drawdowns / win_rates 三个字典一一对应
    for key, label in (("m1", "近1月"), ("m3", "近3月"), ("m6", "近6月"),
                       ("m12", "近12月"), ("ytd", "今年以来"),
                       ("since", "成立以来")):
        p_add.add_argument(f"--return-{key}", dest=f"return_{key}", type=float,
                           help=f"{label}年化收益率, 如 0.042")
        p_add.add_argument(f"--drawdown-{key}", dest=f"drawdown_{key}", type=float,
                           help=f"{label}最大回撤, 如 0.012")
        p_add.add_argument(f"--win-rate-{key}", dest=f"win_rate_{key}", type=float,
                           help=f"{label}区间胜率, 如 0.85")
    p_add.set_defaults(func=cmd_add)

    p_rm = sub.add_parser("remove", help="删除一个产品")
    p_rm.add_argument("product_id")
    p_rm.set_defaults(func=cmd_remove)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
