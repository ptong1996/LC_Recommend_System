#!/usr/bin/env python3
# _*_ coding : utf-8 _*_
"""理财经理账号管理 CLI.

用法
    # 查看现有账号 (不回显口令哈希)
    python3 scripts/manage_managers.py list

    # 建一批初始账号 (M001/M002 理财经理 + ADMIN001 管理员), 口令交互输入
    python3 scripts/manage_managers.py init

    # 新增 / 改密 / 停用 / 启用 / 删除
    python3 scripts/manage_managers.py add --id M003 --name 王经理
    python3 scripts/manage_managers.py passwd --id M001
    python3 scripts/manage_managers.py disable --id M003
    python3 scripts/manage_managers.py enable  --id M003
    python3 scripts/manage_managers.py delete  --id M003

    # 改权限 (v0.9.1: 权限是 manager 表里的数据, 改完立即生效, 无需重新登录)
    python3 scripts/manage_managers.py perm --id M003 --scope all
    python3 scripts/manage_managers.py perm --id M003 --manage-products
    python3 scripts/manage_managers.py perm --id M003 --scope self --no-manage-products
    python3 scripts/manage_managers.py perm --id M003 --manage-rules   # 只给规则库权限
    #   建号时也可直接指定
    python3 scripts/manage_managers.py add --id M004 --name 赵经理 --scope all

    # 非交互 (脚本/初始化用)。注意: 口令会进 shell 历史, 生产建议交互输入
    python3 scripts/manage_managers.py passwd --id M001 --password 'Xx@123456'

账号库选哪个
    默认 ``--store auto``: 客户库 (MySQL) 连得上就写 MySQL 的 ``manager`` 表
    (生产形态); 连不上回退 ``data/managers.json`` (演示/离线)。
    **生产环境请确认输出里是「MySQL」而不是「本地文件」** —— 否则服务重启后
    账号库与服务用的不是同一份。

为什么不做"注册"接口: 理财经理账号应由管理员/人事系统下发, 开放自助注册等于
把客户数据的入口交给任何人。所以这里只有一个需要服务器访问权限的 CLI。
"""
from __future__ import annotations

import argparse
import getpass
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tools.env_loader import load_env              # noqa: E402

load_env()

from config import AuthConfig, CustomerDBConfig    # noqa: E402
from tools.auth import (ROLE_ADMIN, ROLE_MANAGER, ROLES, SCOPES,  # noqa: E402
                        SCOPE_ALL, build_manager_store,
                        check_password_strength, public_view)


def _read_password(args, confirm: bool = True) -> str:
    if getattr(args, "password", None):
        return args.password
    pwd = getpass.getpass("请输入口令: ")
    if confirm:
        again = getpass.getpass("再输入一次: ")
        if pwd != again:
            print("✗ 两次输入不一致")
            raise SystemExit(2)
    err = check_password_strength(pwd)
    if err:
        print(f"✗ 口令不合格: {err}")
        raise SystemExit(2)
    return pwd


def _build_store(args):
    auth_cfg = AuthConfig.from_env()
    if args.store:
        auth_cfg.store = args.store
    conn_factory = None
    if auth_cfg.store in ("auto", "mysql"):
        try:
            from tools.mysql_data_source import build_customer_source
            src, mode = build_customer_source(CustomerDBConfig.from_env())
            connect = getattr(src, "connect", None)
            if callable(connect):
                conn_factory = connect
            else:
                print(f"[store] 客户库不可用 ({mode}) — 将使用本地账号库")
        except Exception as e:                            # noqa: BLE001
            print(f"[store] 客户库连接失败: {e}")
    store, mode = build_manager_store(auth_cfg, conn_factory)
    label = {"mysql": "MySQL (manager 表)", "local": "本地文件",
             "mysql-fallback": "本地文件 (MySQL 不可用, 已回退)",
             "local-seed": "本地文件"}.get(mode, mode)
    where = getattr(store, "path", "")
    print(f"[store] {label}{(' — ' + where) if where else ''}")
    if mode in ("local", "mysql-fallback", "local-seed"):
        print("[store] ⚠️  用的是本地账号库: 生产环境请修复 MySQL 连接后重建账号")
    return store


def _show(rec: dict) -> str:
    """一行一个账号 —— 权限位也在这里显示, 它是登录之外最常被问的东西."""
    v = public_view(rec) or {}
    status = "启用" if int(v.get("status") or 0) == 1 else "**已停用**"
    role = "管理员" if v.get("role") == ROLE_ADMIN else "理财经理"
    scope = "全部客户" if v.get("customer_scope") == SCOPE_ALL else "仅本人名下"
    manage = "可管产品库" if v.get("can_manage_products") else "—"
    rules = "可管规则库" if v.get("can_manage_rules") else "—"
    return (f"  {v.get('manager_id'):<12} {str(v.get('name') or ''):<10} "
            f"{role:<6} {status:<8} {scope:<10} {manage:<11} {rules:<11} "
            f"最近登录: {v.get('last_login_at') or '-'}")


def cmd_list(store, _args) -> int:
    rows = sorted(store.list_all(), key=lambda r: r.get("manager_id") or "")
    if not rows:
        print("(账号库为空 — 先跑 `manage_managers.py init`)")
        return 1
    print(f"共 {len(rows)} 个账号 (数据范围 = 能看哪些客户):")
    for r in rows:
        print(_show(r))
    return 0


def cmd_init(store, args) -> int:
    pwd = _read_password(args)
    from tools.auth import default_seed_accounts
    created, existed = [], []
    for a in default_seed_accounts():
        if store.get(a["manager_id"]):
            existed.append(a["manager_id"])
            continue
        store.upsert(a["manager_id"], password=pwd, name=a["name"], role=a["role"])
        created.append(a["manager_id"])
    print(f"✓ 新建 {len(created)} 个: {created or '无'}")
    if existed:
        print(f"  已存在(未改动口令) {len(existed)} 个: {existed}")
        print("  —— 如需重置口令: manage_managers.py passwd --id <工号>")
    print("  ⚠️  上线前请逐个改密: manage_managers.py passwd --id M001")
    return 0


def _rule_perm_guard(role: str, manage_rules) -> int:
    """规则库权限只对管理员有意义 —— 给非管理员打开是**无效配置**, 当场拦下.

    判定口径是 ``tools.auth.can_edit_rules`` (role=admin **且** 权限位为 1)。
    允许把它设成 1 而不给管理员角色, 会造出一个"权限显示已开、实际进不去"
    的谜题 —— 这类"设置看起来生效了其实没有"的东西最费时间。
    """
    if manage_rules and str(role) != ROLE_ADMIN:
        print(f"✗ 规则库编辑权仅管理员可用 —— {role} 账号即使置 1, "
              "接口仍会按 can_edit_rules 拒绝 (403)。")
        print("  如确需让他改规则: --role admin")
        return 2
    return 0


def cmd_add(store, args) -> int:
    if store.get(args.id):
        print(f"✗ 工号 {args.id} 已存在 — 改密请用 passwd")
        return 2
    if args.role not in ROLES:
        print(f"✗ 角色只能是 {' / '.join(ROLES)}")
        return 2
    if _rule_perm_guard(args.role, args.manage_rules):
        return 2
    pwd = _read_password(args)
    kwargs = {}
    if args.scope:
        kwargs["customer_scope"] = args.scope
    if args.manage_products is not None:
        kwargs["can_manage_products"] = 1 if args.manage_products else 0
    if args.manage_rules is not None:
        kwargs["can_manage_rules"] = 1 if args.manage_rules else 0
    rec = store.upsert(args.id, password=pwd, name=args.name or args.id,
                       role=args.role, **kwargs)
    print(f"✓ 已创建 {args.id} ({args.name or args.id}, {args.role})")
    print(f"  数据范围: {rec.get('customer_scope')} · "
          f"产品库管理: {'是' if rec.get('can_manage_products') else '否'} · "
          f"规则库管理: {'是' if rec.get('can_manage_rules') else '否'}"
          f"{'  (按角色模板给的默认值)' if not kwargs else ''}")
    return 0


def cmd_passwd(store, args) -> int:
    if not store.get(args.id):
        print(f"✗ 工号 {args.id} 不存在")
        return 2
    pwd = _read_password(args)
    store.upsert(args.id, password=pwd, name=args.name)
    print(f"✓ {args.id} 口令已更新 (该账号的所有登录态立即失效)")
    return 0


def cmd_perm(store, args) -> int:
    """改权限位 —— 就是改 ``manager`` 表里的那几列, 不动角色也不动口令."""
    rec = store.get(args.id)
    if not rec:
        print(f"✗ 工号 {args.id} 不存在")
        return 2
    kwargs = {}
    if args.scope:
        kwargs["customer_scope"] = args.scope
    if args.manage_products is not None:
        kwargs["can_manage_products"] = 1 if args.manage_products else 0
    if _rule_perm_guard(rec.get("role"), args.manage_rules):
        return 2
    if args.manage_rules is not None:
        kwargs["can_manage_rules"] = 1 if args.manage_rules else 0
    if not kwargs:
        print("✗ 没有要改的权限 —— 用 --scope self|all 或 "
              "--manage-products / --no-manage-products / "
              "--manage-rules / --no-manage-rules")
        return 2
    before = (rec.get("customer_scope"), int(rec.get("can_manage_products") or 0),
              int(rec.get("can_manage_rules") or 0))
    after = store.upsert(args.id, **kwargs)
    now = (_scope_label(after.get("customer_scope")),
           "可管产品库" if after.get("can_manage_products") else "—",
           "可管规则库" if after.get("can_manage_rules") else "—")
    print(f"✓ {args.id} 权限已更新: 数据范围={now[0]} · "
          f"产品库管理={now[1]} · 规则库管理={now[2]}")
    if before != (after.get("customer_scope"),
                  int(after.get("can_manage_products") or 0),
                  int(after.get("can_manage_rules") or 0)):
        print("  立即生效 —— 该账号不需要重新登录 (权限不进 token, 每请求回表取)")
    else:
        print("  (值没变)")
    return 0


def _scope_label(scope) -> str:
    return "全部客户" if scope == SCOPE_ALL else "仅本人名下"


def cmd_set_status(store, args, status: int) -> int:
    if not store.get(args.id):
        print(f"✗ 工号 {args.id} 不存在")
        return 2
    store.upsert(args.id, status=status)
    print(f"✓ {args.id} 已{'启用' if status else '停用'}"
          f"{' —— 其现有登录态在下次请求时即失效' if not status else ''}")
    return 0


def cmd_delete(store, args) -> int:
    if args.id == "ADMIN001" and not args.yes:
        print("✗ 拒绝删除内置管理员 ADMIN001 (如确需删除请加 --yes)")
        return 2
    ok = store.delete(args.id)
    print(f"✓ 已删除 {args.id}" if ok else f"✗ 工号 {args.id} 不存在")
    return 0 if ok else 2


def main() -> None:
    ap = argparse.ArgumentParser(
        description="理财经理账号管理 (MySQL manager 表 / 本地账号库)")
    ap.add_argument("action", choices=["list", "init", "add", "passwd",
                                       "disable", "enable", "delete", "perm"])
    ap.add_argument("--id", help="工号")
    ap.add_argument("--name", help="姓名")
    ap.add_argument("--role", default=ROLE_MANAGER, choices=list(ROLES))
    ap.add_argument("--scope", choices=list(SCOPES),
                    help="客户数据范围: self=仅本人名下客户 / all=全部客户")
    ap.add_argument("--manage-products", action=argparse.BooleanOptionalAction,
                    default=None,
                    help="产品库管理权 (reload / sync / import / rollback)")
    ap.add_argument("--manage-rules", action=argparse.BooleanOptionalAction,
                    default=None,
                    help="合规规则库管理权 (新增/修改/删除规则)。**仅管理员可用**: "
                         "判定要求 role=admin 且该权限位为 1, 给非管理员打开无效")
    ap.add_argument("--password", help="口令 (不传则交互输入; ⚠️ 传入会落 shell 历史, 推荐不传)")
    ap.add_argument("--store", choices=["auto", "mysql", "local"],
                    help="账号库: auto(默认) / mysql / local")
    ap.add_argument("--yes", action="store_true", help="跳过确认")
    args = ap.parse_args()

    if args.action in ("add", "passwd", "disable", "enable", "delete",
                       "perm") and not args.id:
        ap.error(f"{args.action} 需要 --id 工号")

    store = _build_store(args)
    handlers = {
        "list": cmd_list, "init": cmd_init, "add": cmd_add, "passwd": cmd_passwd,
        "disable": lambda s, a: cmd_set_status(s, a, 0),
        "enable": lambda s, a: cmd_set_status(s, a, 1),
        "delete": cmd_delete,
        "perm": cmd_perm,
    }
    raise SystemExit(handlers[args.action](store, args))


if __name__ == "__main__":
    main()
