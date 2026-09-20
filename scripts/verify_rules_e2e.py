#!/usr/bin/env python3
"""规则库 v0.10.0 端到端验收 —— 打**真实运行中的服务**, 不用 TestClient.

存在的理由
    TestClient 走的是进程内 ASGI, 与浏览器实际路径差一层 (真实 HTTP / cookie /
    未登录 401 / 静态资源)。历史上多次出现"单测全绿但浏览器拿到 404", 都是这一层
    的差异。所以规则库改完后必须有一次真实 HTTP 的验收。

口令从哪来
    演示账号的口令在播种时是**随机生成**的, 无从得知; 与其去改库里的口令,
    不如用应用自己的 ``Authenticator`` 签一个合法会话 —— 验的是"接口的权限
    闸门", 而不是"口令校验"(后者另有单测覆盖)。改库反而会污染用户数据。

用法
    python3 scripts/verify_rules_e2e.py [--base http://127.0.0.1:8765]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

from tools.env_loader import load_env                        # noqa: E402

load_env(_ROOT / ".env")

import urllib.error                                          # noqa: E402
import urllib.request                                        # noqa: E402

from config import AuthConfig                                # noqa: E402
from tools.auth import (TokenCodec, build_manager_store,     # noqa: E402
                        resolve_secret)

PASS, FAIL = [], []


def check(name: str, ok: bool, detail: str = "") -> bool:
    (PASS if ok else FAIL).append(name)
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  — {detail}" if detail else ""))
    return ok


def http(base: str, method: str, path: str, cookie: str = "",
         body=None) -> tuple[int, object, dict]:
    """最小 HTTP 客户端 (不引 requests: 少一个依赖, 且能精确控制 cookie)."""
    url = base.rstrip("/") + path
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if cookie:
        headers["Cookie"] = cookie
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read().decode("utf-8")
            hdrs = dict(r.headers)
            code = r.status
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8")
        hdrs = dict(e.headers)
        code = e.code
    try:
        parsed = json.loads(raw) if raw else None
    except ValueError:
        parsed = raw
    return code, parsed, hdrs


def _conn_factory():
    """按 .env 的 LC_MYSQL_* 造一个"无参返回连接"的工厂.

    与 api/server.py 的取法不同 (那里复用客户数据源的 ``connect``), 但等价 ——
    这里刻意不复用, 免得为了签个 token 把整个客户数据源拉起来。
    """
    import pymysql

    def connect():
        return pymysql.connect(
            host=os.environ.get("LC_MYSQL_HOST", "127.0.0.1"),
            port=int(os.environ.get("LC_MYSQL_PORT", "3306")),
            user=os.environ.get("LC_MYSQL_USER", "root"),
            password=os.environ.get("LC_MYSQL_PASSWORD", ""),
            database=os.environ.get("LC_MYSQL_DATABASE", "lc_recommend"),
            charset="utf8mb4",
            # DictCursor 必须带 —— 账号库的建表/补列逻辑按列名取字段
            # (tools/auth.MySQLManagerStore._migrate)。给成元组游标会直接 AttributeError,
            # 而报错信息只会说 "tuple has no attribute get", 看不出是游标类型的问题。
            cursorclass=pymysql.cursors.DictCursor,
            connect_timeout=5, autocommit=True)
    return connect


def mint(cfg: AuthConfig, manager_id: str) -> str:
    """按账号记录签一个会话 cookie (与 server.py 的装配方式一致)."""
    store, mode = build_manager_store(cfg, _conn_factory())
    if mode != "mysql":
        raise SystemExit(f"账号库没走到 mysql (store_mode={mode}) —— "
                         "请检查 .env 的 LC_MYSQL_* 与 LC_AUTH_STORE")
    secret = resolve_secret(cfg.secret, cfg.secret_file
                            or str(_ROOT / "data" / ".auth_secret"))
    codec = TokenCodec(secret, ttl_hours=cfg.token_ttl_hours,
                       deny_path=cfg.denylist_file
                       or str(_ROOT / "data" / "auth_denylist.json"))
    rec = store.get(manager_id)
    if not rec:
        raise SystemExit(f"账号 {manager_id} 不存在")
    token = codec.issue(rec)["token"]
    return f"{cfg.cookie_name}={token}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8765")
    args = ap.parse_args()
    base = args.base

    print("=" * 70)
    print(f"规则库端到端验收 @ {base}")
    print("=" * 70)

    cfg = AuthConfig.from_env()

    # ---------------------------------------------------------------- #
    print("\n[1] 未登录必须被拦住 (401) —— 规则库是内部管理面, 不能匿名可读")
    code, _, _ = http(base, "GET", "/api/rules")
    check("GET /api/rules 匿名 → 401", code == 401, f"实际 {code}")
    code, _, _ = http(base, "POST", "/api/rules", body={})
    check("POST /api/rules 匿名 → 401", code == 401, f"实际 {code}")

    # ---------------------------------------------------------------- #
    print("\n[2] 普通经理 (M001) 只读、不可改 —— 用户口径: 规则编辑只有管理员")
    m_cookie = mint(cfg, "M001")
    code, body_, _ = http(base, "GET", "/api/rules", cookie=m_cookie)
    check("M001 GET /api/rules → 200", code == 200, f"实际 {code}")
    if code == 200 and isinstance(body_, dict):
        check("M001 返回体里 can_manage_rules 为 false",
              body_.get("can_manage_rules") is False,
              f"实际 {body_.get('can_manage_rules')!r}")
        check("M001 能看到规则列表 (只读)",
              isinstance(body_.get("rules"), list) and len(body_["rules"]) >= 5,
              f"{len(body_.get('rules') or [])} 条")
    code, body_, _ = http(base, "POST", "/api/rules", cookie=m_cookie,
                          body={"rule_id": "HACK_ONE", "name": "越权新增",
                                "skeleton": "RISK_MATCH"})
    check("M001 POST /api/rules → 403", code == 403, f"实际 {code}")
    code, _, _ = http(base, "DELETE", "/api/rules/RISK_MATCH", cookie=m_cookie)
    check("M001 DELETE 内置规则 → 403", code == 403, f"实际 {code}")
    code, _, _ = http(base, "POST", "/api/rules/reset", cookie=m_cookie)
    check("M001 整库恢复 → 403", code == 403, f"实际 {code}")

    # ---------------------------------------------------------------- #
    print("\n[3] 管理员 (ADMIN001) 可读可改")
    a_cookie = mint(cfg, "ADMIN001")
    code, rules_body, _ = http(base, "GET", "/api/rules", cookie=a_cookie)
    check("ADMIN001 GET /api/rules → 200", code == 200, f"实际 {code}")
    if code != 200 or not isinstance(rules_body, dict):
        print("  !! 拿不到规则列表, 后续用例跳过")
        return 1
    check("管理员 can_manage_rules 为 true",
          rules_body.get("can_manage_rules") is True,
          f"实际 {rules_body.get('can_manage_rules')!r}")
    check("返回体带骨架清单 (前端动态表单要用)",
          isinstance(rules_body.get("skeletons"), list)
          and len(rules_body["skeletons"]) >= 5,
          f"{len(rules_body.get('skeletons') or [])} 个骨架")
    # 注意: GET /api/rules 把运行态字段**平铺**在顶层 (source/degraded/total/...),
    # 没有嵌套的 runtime 子对象 —— 别按 runtime.source 取, 那永远拿不到值。
    check("规则来源为 mysql (真的从库读, 不是兜底)",
          rules_body.get("source") == "mysql", f"实际 {rules_body.get('source')!r}")
    check("总条数如实上报", rules_body.get("total") == 5,
          f"实际 {rules_body.get('total')!r}")
    # 写操作返回 RuleLoadResult.brief(), GET 走 _rule_runtime() —— 两条路必须给出
    # 同一套键。曾经 GET 少一个 disabled, 于是"保存后能读到、刷新后变 undefined"。
    check("GET 与写操作返回同一套计数键",
          set(("source", "degraded", "total", "enabled", "disabled", "invalid"))
          <= set(rules_body), f"实际键 {sorted(rules_body)}")

    rules = {r["rule_id"]: r for r in rules_body.get("rules") or []}
    check("5 条内置规则都在", set(rules) >= {
        "RISK_MATCH", "CONSERVATIVE_PROTECTION", "LIQUIDITY_MATCH",
        "CONCENTRATION_LIMIT", "NO_GUARANTEE"}, f"实际 {sorted(rules)}")
    if "CONSERVATIVE_PROTECTION" in rules:
        cp = rules["CONSERVATIVE_PROTECTION"]
        check("文案按参数现场渲染 (PR1)",
              "PR1" in str(cp.get("message") or ""),
              f"实际 message={cp.get('message')!r}")

    # ---------------------------------------------------------------- #
    print("\n[4] 管理员改写阈值 → 必须真的生效 (热更新)")
    code, body_, _ = http(base, "PUT", "/api/rules/CONSERVATIVE_PROTECTION",
                          cookie=a_cookie,
                          body={"params": {"protected_level": 2}})
    check("PUT 改 protected_level=2 → 200", code == 200, f"实际 {code} {body_}")
    code, rules_body, _ = http(base, "GET", "/api/rules", cookie=a_cookie)
    cp = {r["rule_id"]: r for r in rules_body.get("rules") or []}.get(
        "CONSERVATIVE_PROTECTION", {})
    check("阈值已落库", (cp.get("params") or {}).get("protected_level") == 2,
          f"实际 {cp.get('params')}")
    check("文案跟着参数变 (PR2)",
          "PR2" in str(cp.get("message") or ""),
          f"实际 message={cp.get('message')!r}")
    check("更新人被记录 (审计)",
          str(cp.get("updated_by") or "") == "ADMIN001",
          f"实际 {cp.get('updated_by')!r}")

    # 越界参数必须被拒 (骨架的参数白名单)
    code, body_, _ = http(base, "PUT", "/api/rules/CONSERVATIVE_PROTECTION",
                          cookie=a_cookie, body={"params": {"protected_level": 99}})
    check("越界阈值 → 400 且不静默接受", code == 400, f"实际 {code} {body_}")
    code, body_, _ = http(base, "PUT", "/api/rules/CONSERVATIVE_PROTECTION",
                          cookie=a_cookie, body={"params": {"NOT_A_PARAM": 1}})
    check("未知参数名 → 400", code == 400, f"实际 {code} {body_}")

    # 恢复原值
    http(base, "PUT", "/api/rules/CONSERVATIVE_PROTECTION", cookie=a_cookie,
         body={"params": {"protected_level": 1}})

    # ---------------------------------------------------------------- #
    print("\n[5] 内置规则只能禁用, 不能删除 (防止把闸门删空)")
    code, body_, _ = http(base, "PUT", "/api/rules/RISK_MATCH", cookie=a_cookie,
                          body={"enabled": False})
    check("禁用内置规则 → 200", code == 200, f"实际 {code} {body_}")
    code, rules_body, _ = http(base, "GET", "/api/rules", cookie=a_cookie)
    rm = {r["rule_id"]: r for r in rules_body.get("rules") or []}.get("RISK_MATCH", {})
    check("内置规则已禁用", rm.get("enabled") is False, f"实际 {rm.get('enabled')!r}")
    code, body_, _ = http(base, "DELETE", "/api/rules/RISK_MATCH", cookie=a_cookie)
    check("删除内置规则 → 409", code == 409, f"实际 {code} {body_}")
    http(base, "PUT", "/api/rules/RISK_MATCH", cookie=a_cookie, body={"enabled": True})

    # ---------------------------------------------------------------- #
    print("\n[6] 自建规则的增 / 改 / 删")
    code, body_, _ = http(base, "POST", "/api/rules", cookie=a_cookie, body={
        "rule_id": "E2E_TEST_RULE", "name": "验收用临时规则",
        "description": "端到端验收脚本创建, 结束时会删除",
        "skeleton": "CONCENTRATION_LIMIT", "severity": "warning",
        "params": {"max_ratio": 0.5}})
    check("新增自建规则 → 200/201", code in (200, 201), f"实际 {code} {body_}")
    code, body_, _ = http(base, "POST", "/api/rules", cookie=a_cookie, body={
        "rule_id": "E2E_TEST_RULE", "name": "重复", "skeleton": "RISK_MATCH"})
    check("重复标识 → 409", code == 409, f"实际 {code} {body_}")
    code, body_, _ = http(base, "POST", "/api/rules", cookie=a_cookie, body={
        "rule_id": "e2e_lower", "name": "小写标识", "skeleton": "RISK_MATCH"})
    check("小写标识 → 400 (不静默转大写)", code == 400, f"实际 {code} {body_}")
    code, body_, _ = http(base, "DELETE", "/api/rules/E2E_TEST_RULE",
                          cookie=a_cookie)
    check("删除自建规则 → 200", code == 200, f"实际 {code} {body_}")

    # ---------------------------------------------------------------- #
    print("\n[7] 运行态如实上报规则来源")
    code, rt, _ = http(base, "GET", "/api/runtime_mode", cookie=a_cookie)
    check("GET /api/runtime_mode → 200", code == 200, f"实际 {code}")
    if code == 200 and isinstance(rt, dict):
        rl = rt.get("rules") or {}
        check("runtime_mode.rules.source = mysql",
              rl.get("source") == "mysql", f"实际 {rl.get('source')!r}")
        check("runtime_mode.rules 带条数",
              isinstance(rl.get("total"), int), f"实际 {rl!r}")

    # ---------------------------------------------------------------- #
    print("\n" + "=" * 70)
    print(f"结果: {len(PASS)} passed, {len(FAIL)} failed")
    if FAIL:
        print("失败项:")
        for f in FAIL:
            print("  -", f)
    print("=" * 70)
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
