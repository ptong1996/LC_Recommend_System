# _*_ coding : utf-8 _*_
"""管理操作审计 — 谁 / 什么时候 / 动了什么.

为什么单独做一个模块
    产品库的 ``reload`` / ``sync`` / ``rollback`` / ``import`` 是**破坏性**操作
    (rollback 能把产品库倒回任意历史备份, import 能整库替换)。在 v0.9.0 之前
    这四类接口**无鉴权、无角色校验、无留痕** —— 出了事无法回答"是谁改的"。

两条落点, 一条代码路径
    · **JSONL 文件** (默认 ``data/admin_audit.jsonl``): 任何部署形态都有, 按大小
      轮转, 不依赖数据库;
    · **数据库** (``admin_audit`` 表): 客户库可用时**额外**写一份, 便于用 SQL 查
      "上周谁动过产品库"。

    两条都失败也只是打 ERROR —— 审计失败**不该阻塞业务操作本身** (操作已经成功,
    不能因为留痕失败就回滚或报错)。
"""
from __future__ import annotations

import ipaddress
import json
import logging
import os
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence

log = logging.getLogger("lc_recommend_system.audit")

DEFAULT_MAX_BYTES = 5 * 1024 * 1024


class AdminAudit:
    """管理操作留痕器.

    :param path: JSONL 落盘路径; 传空字符串则只走 DB/日志。
    :param db_sink: 可选, ``callable(manager_id, action, target, detail, client_ip)`` —
        通常是 ``MySQLDataSource.log_admin_audit``。
    """

    def __init__(self, path: str = "", db_sink=None, max_bytes: int = DEFAULT_MAX_BYTES):
        self.path = path
        self.db_sink = db_sink
        self.max_bytes = max(64 * 1024, int(max_bytes))
        self._lock = threading.Lock()
        self.count = 0

    # ---- 主入口 ---- #
    def record(self, manager: Optional[Dict], action: str, target: str = "",
               detail: Optional[Dict] = None, client_ip: str = "",
               ok: bool = True) -> Dict:
        """记录一次操作, 返回落下来的那条记录 (便于顺带回给调用方)."""
        rec = {
            "time": datetime.now().isoformat(timespec="seconds"),
            "manager_id": str((manager or {}).get("manager_id") or "")[:16],
            "manager_name": str((manager or {}).get("name") or "")[:32],
            "role": str((manager or {}).get("role") or ""),
            "action": str(action or "")[:48],
            "target": str(target or "")[:255],
            "ok": bool(ok),
            "client_ip": str(client_ip or "")[:64],
            "detail": _safe(detail or {}),
        }
        self.count += 1
        self._write_file(rec)
        self._write_db(rec)
        log.info("管理操作: %s 由 %s(%s) 执行 target=%s ok=%s",
                 rec["action"], rec["manager_id"], rec["role"], rec["target"], rec["ok"])
        return rec

    # ---- 落点 ---- #
    def _write_file(self, rec: Dict) -> None:
        if not self.path:
            return
        try:
            with self._lock:
                self._rotate_if_needed()
                os.makedirs(os.path.dirname(os.path.abspath(self.path)) or ".", exist_ok=True)
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
                # 权限收敛 (P2-4): 审计内容含操作人工号 / 来源 IP / 改了哪条合规规则,
                # 同机其它账号不该读得到。原来只 `open(...,"a")`, 权限跟着 umask 走
                # (实测 0644), 而 `.env` / `.auth_secret` 都是 0600 —— 信息就从这里漏。
                # 每次写完都 chmod 一遍: 开销可忽略, 且能**顺带修好已存在的旧文件**。
                try:
                    os.chmod(self.path, 0o600)
                except OSError as e:
                    log.warning("审计日志权限收敛失败 (%s): %s", self.path, e)
        except OSError as e:
            log.error("审计落盘失败 (%s): %s", self.path, e)

    def _rotate_if_needed(self) -> None:
        """超过上限就滚一版 —— 长期运行不能把磁盘写满 (也不该无声无息地一直涨)."""
        try:
            if not os.path.exists(self.path):
                return
            if os.path.getsize(self.path) < self.max_bytes:
                return
            bak = f"{self.path}.{time.strftime('%Y%m%d%H%M%S')}"
            os.replace(self.path, bak)
            try:
                os.chmod(bak, 0o600)        # 轮转出的旧审计含操作人工号/IP, 同样收紧
            except OSError:                                  # pragma: no cover
                pass
        except OSError as e:                                  # pragma: no cover
            log.warning("审计日志轮转失败: %s", e)

    def _write_db(self, rec: Dict) -> None:
        if not callable(self.db_sink):
            return
        try:
            self.db_sink(rec["manager_id"], rec["action"], rec["target"],
                         rec["detail"], rec["client_ip"])
        except Exception as e:                               # noqa: BLE001
            log.error("审计落库失败 (文件已留痕): %s", e)

    def stats(self) -> Dict:
        return {"records": self.count, "path": self.path or "(仅数据库/日志)",
                "db_sink": bool(callable(self.db_sink))}


def _safe(obj: Any, depth: int = 0) -> Any:
    """把任意对象收敛成可 JSON 序列化的形态 (截断长字符串, 控制深度)."""
    if depth > 4:
        return "..."
    if obj is None or isinstance(obj, (bool, int, float)):
        return obj
    if isinstance(obj, str):
        return obj[:500]
    if isinstance(obj, dict):
        return {str(k)[:64]: _safe(v, depth + 1) for k, v in list(obj.items())[:40]}
    if isinstance(obj, (list, tuple, set)):
        return [_safe(v, depth + 1) for v in list(obj)[:40]]
    return str(obj)[:200]


def _ip_in_trusted(peer: str, patterns: Sequence[str]) -> bool:
    """peer 是否落在可信代理白名单里.

    支持三种写法 (与 §config.AuthConfig.trusted_proxies 的说明一致):
      · 精确地址       ``127.0.0.1``
      · CIDR 网段      ``10.0.0.0/8`` (IPv6 同理)
      · 前缀           ``10.0.0.`` (写在反代地址段里最省事)
    """
    if not peer:
        return False
    ip_obj = None
    try:
        ip_obj = ipaddress.ip_address(peer)
    except ValueError:
        ip_obj = None                      # 例如 TestClient 的 "testclient"
    for raw in patterns or ():
        pat = (raw or "").strip()
        if not pat:
            continue
        if "/" in pat and ip_obj is not None:
            try:
                if ip_obj in ipaddress.ip_network(pat, strict=False):
                    return True
            except ValueError:
                log.warning("LC_AUTH_TRUSTED_PROXIES 里的网段写法无法解析: %s", pat)
            continue
        if pat.endswith("."):
            if peer.startswith(pat):
                return True
            continue
        if peer == pat:
            return True
    return False


def ip_in_trusted(peer: str, patterns: Sequence[str]) -> bool:
    """``_ip_in_trusted`` 的**公开入口** —— 给其它需要判断"请求是否来自网关"的地方复用.

    目前有两个消费方: 审计/限流侧取客户端 IP (``client_ip_of``), 以及
    ``api/deps.py`` 的可信身份头 (``LC_AUTH_TRUSTED_HEADER``)。两者必须用
    **同一套**白名单判定 —— 在这里再写一份"像不像内网地址"的逻辑, 迟早漂移成
    "XFF 不采信了但身份头还采信", 那等于认证被绕过 (P1-8)。
    """
    return _ip_in_trusted(peer, patterns)


def _trusted_proxies_from_env() -> List[str]:
    """没有显式传入白名单时的兜底 —— 直接读环境变量 (测试/脚本路径用)."""
    raw = os.environ.get("LC_AUTH_TRUSTED_PROXIES", "")
    return [s.strip() for s in raw.split(",") if s.strip()]


def client_ip_of(request, trusted_proxies: Optional[Sequence[str]] = None) -> str:
    """取客户端 IP —— **只采信来自可信代理的** ``X-Forwarded-For``.

    这条函数此前无条件取 XFF 首段 (注释里自述"可被伪造"), 后果不是"审计不准"
    这么轻 (2026-09-17 生产审查 P1-5):

      · **可绕过锁定**: 登录失败锁定的键是 ``(工号 + 客户端 IP)``
        (``tools/auth.LoginThrottle._key``)。攻击者每次换一个 XFF 值, 键就不同,
        计数器永远到不了 ``max_login_fail`` → 锁定形同虚设, 可以无限爆破口令;
      · **可误伤**: 反向代理没注入 XFF 时, ``request.client.host`` 是代理地址,
        于是代理后面所有人共享同一个键 —— 有人错 5 次就把该工号对**所有人**
        锁 300 秒。

    现在的口径: 只有当**连接的对端**本身是可信代理 (``trusted_proxies`` 命中)
    时, 才采信它带来的 XFF; 否则一律用 TCP 对端地址。传 ``None`` 时回落到环境
    变量 ``LC_AUTH_TRUSTED_PROXIES`` (留空 = 完全不采信 XFF, 这是生产默认)。

    :param trusted_proxies: 可信代理白名单; ``None`` = 从环境变量读。
    """
    try:
        peer = (request.client.host if request.client else "") or ""
        patterns = (_trusted_proxies_from_env() if trusted_proxies is None
                    else list(trusted_proxies))
        if patterns and _ip_in_trusted(peer, patterns):
            fwd = request.headers.get("x-forwarded-for") or ""
            if fwd:
                # XFF 是 "客户端, 代理1, 代理2" 的形式 —— 最左边是原始客户端
                first = fwd.split(",")[0].strip()
                if first:
                    return first
        return peer
    except Exception as e:                                   # noqa: BLE001
        # 这里**必须**留痕, 不能裸 `return ""`: 曾经因为本模块漏了
        # ``import ipaddress``, 可信代理分支一进去就抛 NameError, 而被这个
        # 兜底静默吞成"IP 为空" —— 后果是审计日志的来源列全空、登录失败锁定
        # 的键退化成"只按工号", 却没有任何日志提示 (2026-09-17 生产审查)。
        # 不抛异常是对的 (审计不该阻塞业务), 但无声无息是错的。
        log.warning("解析客户端 IP 失败, 本次来源记为未知: %s", e)
        return ""
