#!/usr/bin/env python3
# _*_ coding : utf-8 _*_
"""建库 / 灌数 — 把客户档案与行为事件落到本地 MySQL (schema: lc_recommend).

用法
    # 只建 schema + 表 + 视图 (幂等, 可重复执行)
    python3 scripts/build_customer_db.py --init

    # 灌数据 (表非空时跳过; 加 --force 先清空再灌)
    python3 scripts/build_customer_db.py --seed
    python3 scripts/build_customer_db.py --seed --force

    # 只读校验: 表 / 行数 / 产品 ID 是否都能在产品库里找到
    python3 scripts/build_customer_db.py --check

    # 建理财经理登录账号 (v0.9.0 起没有账号谁也登不进来)
    python3 scripts/build_customer_db.py --seed-managers --manager-password 'Xx@123456'
    # 更推荐交互式设置口令 (不进 shell 历史):
    python3 scripts/manage_managers.py init

    # 一条命令搞定
    python3 scripts/build_customer_db.py --init --seed

数据来源
- 6 位客户档案: 从 ``tools/data_source.py::MockDataSource`` 迁移 —— 保证与既有
  演示数据完全一致, 迁移的是"数据从哪来", 不是"数据长什么样"。
- U001 / U002 行为事件: 同样原样迁移。
- U003 ~ U006 行为事件: **本次新增**。此前这 4 位客户一条行为都没有, 行为画像
  (BehaviorProfile) 恒为空, 个性化召回与 risk_tilt 都拿不到信号。补的数据贴合
  各自画像 (王芳教育+养老、陈明退休前保守、赵磊年轻激进、孙倩极保守应急金)。
- 持仓金额 / 买入日期 / 归属经理: **本次新增** —— 原先 Mock 只有 product_id 列表,
  没有金额与时间, 落库后补上以形成可用作查询的持仓明细。

连接参数全部走环境变量 (见 config.CustomerDBConfig / .env 的 LC_MYSQL_*).
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tools.env_loader import load_env            # noqa: E402

load_env()

from config import CustomerDBConfig              # noqa: E402
from tools.auth import (MySQLManagerStore, check_password_strength,   # noqa: E402
                        default_seed_accounts)
from tools.data_source import MockDataSource     # noqa: E402
from tools.mysql_data_source import build_customer_source             # noqa: E402

SQL_FILE = ROOT / "scripts" / "init_customer_db.sql"
PRODUCTS_FILE = ROOT / "data" / "products.json"


# 本次补充的数据                                                               #
# 归属理财经理: 便于"查我名下的客户"这类查询
MANAGER_ASSIGNMENT = {
    "U001": "M001", "U002": "M001", "U003": "M001",
    "U004": "M002", "U005": "M002", "U006": "M002",
}

# 持仓金额与首次持有日期 (元 / 距今天数).
# 金额按各自总资产的合理比例分配, 不改变"是否持有"这一事实。
HOLDINGS = {
    "U001": [("0900099C93", 120000, 20), ("2101DK001B", 200000, 120)],
    "U003": [("1801ZQ0204", 300000, 200), ("2101DP0001", 180000, 150)],
    "U004": [("1801ZQ0220", 600000, 300), ("2101DK0001", 350000, 100)],
    "U005": [("2101AL0015", 30000, 45)],
    "U006": [("2501HN004A", 45000, 30)],
}

# U003 ~ U006 的行为事件。
# 格式: (event_type, 距今天数, product_id, product_ids, query)
# 产品 ID 全部取自 data/products.json, 由 --check / --seed 双重校验。
EXTRA_EVENTS = {
    # 王芳 42 岁 / 家庭成长期 / PR2 / 80 万 — 教育金 + 养老, 偏中长期固收
    "U003": [
        ("hold",      200, "1801ZQ0204", None, None),
        ("hold",      150, "2101DP0001", None, None),
        ("search",      2, None, None, "孩子教育金 怎么存"),
        ("view",        3, "2101EF0001", None, None),
        ("view",        5, "1801ZQ0229", None, None),
        ("compare",     3, None, ["1801ZQ0229", "2101EF0001"], None),
        ("search",      8, None, None, "养老 长期 稳健"),
    ],
    # 陈明 51 岁 / 退休前 / PR2 / 150 万 — 养老 + 财富保全, 大额资金求稳
    "U004": [
        ("hold",      300, "1801ZQ0220", None, None),
        ("hold",      100, "2101DK0001", None, None),
        ("search",      1, None, None, "养老 本金安全"),
        ("view",        4, "2001UY0001", None, None),
        ("view",        6, "1801ZQ0488", None, None),
        ("search",     20, None, None, "大额 保本 长期"),
        ("compare",     5, None, ["2001UY0001", "2001UY0002"], None),
    ],
    # 赵磊 30 岁 / 职场初期 / PR3 / 6 万 — 资本增值, 关注定开权益
    "U005": [
        ("hold",       45, "2101AL0015", None, None),
        ("purchase",   45, "2101AL0015", None, None),
        ("view",        1, "2101AL0017", None, None),
        ("view",        2, "2101AL0031", None, None),
        ("view",        3, "2101AL0015", None, None),
        ("search",      2, None, None, "高收益 定开"),
        ("search",      9, None, None, "成长 权益"),
        ("compare",     2, None, ["2101AL0017", "2101AL0031"], None),
    ],
    # 孙倩 26 岁 / 职场初期 / PR1 / 8 万 — 应急金 + 稳定收益, 只看现金管理
    "U006": [
        ("hold",       30, "2501HN004A", None, None),
        ("view",        1, "2501HM004A", None, None),
        ("view",        3, "2501HM004G", None, None),
        ("search",      1, None, None, "活期 随用随取"),
        ("search",      7, None, None, "应急 备用金"),
        ("compare",     2, None, ["2501HN004A", "2501HM004A"], None),
        ("view",       12, "2501HK008A", None, None),
    ],
}


# 工具                                                                         #
def connect(cfg: CustomerDBConfig, with_db: bool = True):
    import pymysql
    from pymysql.cursors import DictCursor
    kw = dict(host=cfg.host, port=cfg.port, user=cfg.user, password=cfg.password,
              charset=cfg.charset, connect_timeout=cfg.connect_timeout,
              cursorclass=DictCursor, autocommit=True)
    if with_db:
        kw["database"] = cfg.database
    return pymysql.connect(**kw)


def split_sql(text: str):
    """按行切 SQL 语句, 正确跳过 ``--`` 行注释.

    注意: **不能**简单按 ``;`` 切 —— 注释里出现分号 (中文说明很常见) 会把
    半行注释切成一段"看起来像 SQL"的碎片, 报 1064 语法错。
    """
    stmts, buf = [], []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("--"):
            continue                       # 整行注释 / 空行
        if s.endswith(";"):
            buf.append(line.rstrip()[:-1])
            stmt = "\n".join(buf).strip()
            if stmt:
                stmts.append(stmt)
            buf = []
        else:
            buf.append(line)
    tail = "\n".join(buf).strip()
    if tail:
        stmts.append(tail)
    return stmts


def load_product_ids():
    raw = json.loads(PRODUCTS_FILE.read_text(encoding="utf-8"))
    products = raw["products"]
    items = list(products.values()) if isinstance(products, dict) else products
    return {p["product_id"] for p in items}


# 动作                                                                         #
def do_init(cfg: CustomerDBConfig) -> None:
    print(f"[init] 目标库 {cfg.host}:{cfg.port} / schema `{cfg.database}`")
    stmts = split_sql(SQL_FILE.read_text(encoding="utf-8"))
    conn = connect(cfg, with_db=False)
    try:
        with conn.cursor() as cur:
            for s in stmts:
                cur.execute(s)
        print(f"[init] 已执行 {len(stmts)} 条语句 "
              f"(schema + 6 表 + 1 视图, 含 manager / admin_audit)")
    finally:
        conn.close()


def do_seed_managers(cfg: CustomerDBConfig, password: str) -> None:
    """建 ``manager`` 表并写入演示账号 (M001 / M002 / ADMIN001).

    v0.9.0 起没有账号就**谁也登不进来**, 所以建库流程里必须有这一步。
    口令由调用方提供 (``--manager-password`` 或交互输入) —— 不给就跳过并提示,
    绝不悄悄用内置默认口令建生产账号。
    """
    if not password:
        print("[mgr ] 跳过: 未提供口令。请执行 "
              "`python3 scripts/manage_managers.py init` (会交互输入口令)")
        return
    err = check_password_strength(password)
    if err:
        print(f"[mgr ] ✗ 口令不合格: {err}")
        return
    src, _mode = build_customer_source(cfg, strict=True)
    connect = getattr(src, "connect", None)
    if not callable(connect):
        print("[mgr ] ✗ 客户库连接不可用 — 无法建账号表")
        return
    store = MySQLManagerStore(connect)
    created, existed = [], []
    for a in default_seed_accounts():
        if store.get(a["manager_id"]):
            existed.append(a["manager_id"])
            continue
        # 权限位显式传: 建号这一步就把"这张表"写全, 不依赖 upsert 内部的
        # 角色模板兜底 —— 表里存的是什么, 灌进去的就是什么。
        store.upsert(a["manager_id"], password=password,
                     name=a["name"], role=a["role"],
                     customer_scope=a.get("customer_scope"),
                     can_manage_products=a.get("can_manage_products"))
        created.append(a["manager_id"])
    print(f"[mgr ] ✓ 新建 {len(created)} 个账号: {created or '无'}")
    for mid in created:
        r = store.get(mid) or {}
        print(f"        {mid:<10} {str(r.get('name') or ''):<8} "
              f"{r.get('role'):<8} 数据范围={r.get('customer_scope')} "
              f"产品库管理={r.get('can_manage_products')}")
    if existed:
        print(f"[mgr ]   已存在(口令未改): {existed}")
    print("[mgr ] ⚠️  上线前请逐个改密: python3 scripts/manage_managers.py passwd --id M001")


def do_seed(cfg: CustomerDBConfig, force: bool = False) -> None:
    product_ids = load_product_ids()
    ds = MockDataSource()
    now = datetime.now()

    # ---- 1. 组装客户档案 ---- #
    customers = []
    for uid in ds.get_all_user_ids():
        p = ds.get_user_profile(uid) or {}
        customers.append({
            "user_id": uid,
            "name": p.get("name"),
            "age": p.get("age"),
            "life_stage": p.get("life_stage"),
            "risk_level": p.get("risk_level"),
            "monthly_income": p.get("monthly_income"),
            "total_assets": p.get("total_assets"),
            "last_risk_assessment": p.get("last_risk_assessment"),
            "manager_id": MANAGER_ASSIGNMENT.get(uid),
            "goals": list(p.get("investment_goals") or []),
        })

    # ---- 2. 组装行为事件 ---- #
    events = []          # (user_id, type, when, product_id, product_ids, query)
    for uid in ("U001", "U002"):
        for e in ds.get_behavior_events(uid):
            events.append((uid, e.event_type.value, e.timestamp, e.product_id,
                           e.product_ids, e.query))
    for uid, rows in EXTRA_EVENTS.items():
        for etype, days_ago, pid, pids, q in rows:
            events.append((uid, etype, now - timedelta(days=days_ago), pid, pids, q))

    # ---- 3. 完整性校验: 所有引用的产品 ID 必须真实存在 ---- #
    bad = []
    for uid, _, _, pid, pids, _ in events:
        for x in ([pid] if pid else []) + list(pids or []):
            if x not in product_ids:
                bad.append((uid, x))
    for uid, rows in HOLDINGS.items():
        for pid, _, _ in rows:
            if pid not in product_ids:
                bad.append((uid, pid))
    if bad:
        print("[seed] ✗ 以下产品 ID 不在 data/products.json 中, 已中止:")
        for uid, pid in bad:
            print(f"        {uid} -> {pid}")
        raise SystemExit(1)

    # ---- 4. 写库 ---- #
    conn = connect(cfg)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS n FROM `customer`")
            existing = cur.fetchone()["n"]
            if existing and not force:
                print(f"[seed] 已有 {existing} 位客户 — 跳过写入 "
                      f"(要覆盖请加 --force)")
                return
            if force:
                # 外键 ON DELETE CASCADE, 清 customer 即可连带清空子表
                cur.execute("SET FOREIGN_KEY_CHECKS = 0")
                for t in ("behavior_event", "customer_holding", "customer_goal", "customer"):
                    cur.execute(f"TRUNCATE TABLE `{t}`")
                cur.execute("SET FOREIGN_KEY_CHECKS = 1")
                print("[seed] --force: 已清空 4 张表")

            for c in customers:
                cur.execute(
                    "INSERT INTO `customer` (user_id, name, age, life_stage, "
                    "  risk_level, monthly_income, total_assets, "
                    "  last_risk_assessment, manager_id) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                    "ON DUPLICATE KEY UPDATE name=VALUES(name), age=VALUES(age), "
                    "  life_stage=VALUES(life_stage), risk_level=VALUES(risk_level), "
                    "  monthly_income=VALUES(monthly_income), "
                    "  total_assets=VALUES(total_assets), "
                    "  last_risk_assessment=VALUES(last_risk_assessment), "
                    "  manager_id=VALUES(manager_id)",
                    (c["user_id"], c["name"], c["age"], c["life_stage"],
                     c["risk_level"], c["monthly_income"], c["total_assets"],
                     c["last_risk_assessment"], c["manager_id"]))
                for i, g in enumerate(c["goals"]):
                    cur.execute(
                        "INSERT INTO `customer_goal` (user_id, goal, sort_order) "
                        "VALUES (%s,%s,%s) ON DUPLICATE KEY UPDATE sort_order=VALUES(sort_order)",
                        (c["user_id"], g, i))

            days = 0
            for uid, rows in HOLDINGS.items():
                for pid, amount, days_ago in rows:
                    cur.execute(
                        "INSERT INTO `customer_holding` (user_id, product_id, "
                        "  holding_amount, hold_since, status) VALUES (%s,%s,%s,%s,1) "
                        "ON DUPLICATE KEY UPDATE holding_amount=VALUES(holding_amount), "
                        "  hold_since=VALUES(hold_since), status=1",
                        (uid, pid, amount, (now - timedelta(days=days_ago)).date()))
                    days += 1

            for uid, etype, when, pid, pids, q in events:
                cur.execute(
                    "INSERT INTO `behavior_event` (user_id, event_type, event_time, "
                    "  product_id, product_ids, query) VALUES (%s,%s,%s,%s,%s,%s)",
                    (uid, etype, when.replace(microsecond=0), pid,
                     json.dumps(pids, ensure_ascii=False) if pids else None, q))

        print(f"[seed] 已写入 {len(customers)} 位客户 / {days} 条持仓 / {len(events)} 条行为事件")
        per = {}
        for uid, *_ in events:
            per[uid] = per.get(uid, 0) + 1
        for uid in sorted(per):
            print(f"        {uid}: {per[uid]} 条行为事件")
    finally:
        conn.close()


def do_check(cfg: CustomerDBConfig) -> None:
    product_ids = load_product_ids()
    conn = connect(cfg)
    try:
        with conn.cursor() as cur:
            cur.execute("SHOW TABLES")
            tables = sorted(r[list(r.keys())[0]] for r in cur.fetchall())
            print(f"[check] 表/视图: {tables}")

            for t in ("customer", "customer_goal", "customer_holding",
                      "behavior_event", "manager"):
                cur.execute(f"SELECT COUNT(*) AS n FROM `{t}`")
                print(f"        {t:18} {cur.fetchone()['n']:>4} 行")

            # 账号与权限表 —— v0.9.1 起权限(customer_scope / can_manage_products)
            # 就是这张表里的列, 所以校验时必须一并显示, 否则"权限配错了"要等到
            # 有人抱怨看不到客户才发现。
            cur.execute("SELECT manager_id, name, role, status, customer_scope, "
                        "       can_manage_products, last_login_at "
                        "FROM `manager` ORDER BY manager_id")
            print("\n[check] 账号与权限 (manager 表):")
            for r in cur.fetchall():
                print(f"        {r['manager_id']:<10} {str(r['name'] or ''):<8} "
                      f"{r['role']:<8} "
                      f"{'启用' if int(r['status'] or 0) == 1 else '已停用':<6} "
                      f"数据范围={r['customer_scope']:<5} "
                      f"产品库管理={int(r['can_manage_products'] or 0)} "
                      f"最近登录={r['last_login_at'] or '-'}")

            cur.execute("SELECT user_id, name, risk_level, total_assets, manager_id "
                        "FROM `customer` ORDER BY user_id")
            print("\n[check] 客户档案 (库中实际数据):")
            for r in cur.fetchall():
                print(f"        {r['user_id']}  {r['name']:4} {r['risk_level']}  "
                      f"资产 {int(r['total_assets']):>9,}  经理 {r['manager_id']}")

            cur.execute("SELECT user_id, COUNT(*) AS n FROM `behavior_event` "
                        "GROUP BY user_id ORDER BY user_id")
            print("\n[check] 行为事件分布:")
            for r in cur.fetchall():
                print(f"        {r['user_id']}  {r['n']} 条")

            # 引用完整性: 库里被引用的产品必须都能在产品库找到
            cur.execute("SELECT DISTINCT product_id FROM `behavior_event` "
                        "WHERE product_id IS NOT NULL "
                        "UNION SELECT DISTINCT product_id FROM `customer_holding`")
            used = {r["product_id"] for r in cur.fetchall()}
            missing = sorted(used - product_ids)
            print(f"\n[check] 库中引用的产品 ID {len(used)} 个 — "
                  f"缺失 {missing if missing else '无 (全部命中产品库)'}")
    finally:
        conn.close()


def main() -> None:
    ap = argparse.ArgumentParser(description="建库 / 灌数 — 客户域 MySQL")
    ap.add_argument("--init", action="store_true", help="建 schema + 表 + 视图")
    ap.add_argument("--seed", action="store_true", help="灌入客户与行为数据")
    ap.add_argument("--force", action="store_true", help="灌数前清空已有数据")
    ap.add_argument("--check", action="store_true", help="只读校验")
    ap.add_argument("--seed-managers", action="store_true",
                    help="建 manager 表并写入演示账号 (M001/M002/ADMIN001)")
    ap.add_argument("--manager-password", default="",
                    help="演示账号的初始口令 (不传则跳过建账号, 改由 "
                         "manage_managers.py init 交互设置)")
    args = ap.parse_args()

    if not (args.init or args.seed or args.check or args.seed_managers):
        ap.print_help()
        return

    cfg = CustomerDBConfig.from_env()
    print(f"[cfg ] {cfg.host}:{cfg.port} user={cfg.user} db={cfg.database} "
          f"password={'已配置' if cfg.has_password else '(未配置!)'}")
    if not cfg.has_password:
        print("[cfg ] ✗ 未读到密码 — 请在 .env 里设置 LC_MYSQL_PASSWORD")
        raise SystemExit(2)

    if args.init:
        do_init(cfg)
    if args.seed:
        do_seed(cfg, force=args.force)
    if args.seed_managers:
        do_seed_managers(cfg, args.manager_password)
    if args.check:
        do_check(cfg)


if __name__ == "__main__":
    main()
