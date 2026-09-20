# _*_ coding : utf-8 _*_
"""登录认证 — 理财经理身份 / 签名 token / 账号库.

为什么需要它
    v0.9.0 之前 25 个 API **一个都不要求身份**: 只要网络能通, 任何人按客户号
    就能把姓名 / 月收入 / 总资产 / 持仓拉走, 而且 ``manager_id`` 虽然写在响应里,
    代码里**没有任何一处用它过滤** —— 经理 A 可以查经理 B 的名下客户。这既是
    越权, 也是《个人信息保护法》"最小必要 / 授权访问" 上的硬伤。

本模块提供三件事
    1. **口令哈希** —— PBKDF2-HMAC-SHA256 + 随机盐, 绝不存明文;
    2. **无状态签名 token** —— HMAC-SHA256, 不依赖进程内存, ``--workers N`` 可用;
    3. **账号库** —— MySQL (`manager` 表) 为主, 连不上时回退本地 JSON 文件
       (演示/离线环境), 两者接口一致。

权限 (v0.9.1 起落在 ``manager`` 表里, 不再由 role 硬推)
    | 字段                     | 取值              | 作用 |
    |--------------------------|-------------------|------|
    | ``customer_scope``       | ``self`` / ``all`` | 客户数据范围: 只看自己名下 / 看全部 |
    | ``can_manage_products``  | ``0`` / ``1``      | 产品库管理 (reload / sync / import / rollback) |
    | ``can_manage_rules``     | ``0`` / ``1``      | 合规规则库编辑 (新增 / 修改 / 删除 / 恢复默认) |

    ``role`` 保留为**账号类型 + 建号时的权限模板**: 建号时按角色写默认权限位,
    之后一切判定都以表里的权限位为准 —— 给某个经理单独放开"看全部客户"
    不需要改角色, 更不需要改代码。判定入口都在 ``api/deps.py``:
    ``manager_scope()`` 读 ``customer_scope``, ``require_admin()`` 读
    ``can_manage_products``, ``require_rule_admin()`` 读 ``can_manage_rules``。
    **权限改动立即生效**: ``Authenticator.resolve`` 每请求回表取最新记录
    (权限**不进** token), 改完不用等 token 过期, 也不用重新登录。

    ``can_manage_rules`` 与 ``can_manage_products`` 分开 (v0.10.0): 改一条
    合规阈值动的是**判定逻辑**, 刷新产品库动的是**数据**, 两者绑在一起会出现
    "为了让人能同步产品库, 顺手把合规阈值也交出去了"。

    但规则编辑**只给管理员**: 判定口径是 ``can_edit_rules()`` = ``role == admin``
    **且**权限位为 1 —— 权限位仍然保留, 用途是"上线冻结期把某位管理员的规则编辑
    权关掉", 而不是把规则编辑权发给非管理员。

刻意**不做**的事
    · 不设计通用 RBAC —— 只有上面两个权限位, 不做角色×资源的权限矩阵。
      客户可见范围最终仍是 ``customer.manager_id == 登录人工号``
      (数据层的 ``find_customers`` 早就写好了, 这里只是把它接到 API 上)。
    · 不自建会话存储 —— token 自包含; 登出走 jti 黑名单 (默认落盘, 有上限)。
      认真上生产时应由网关/SSO 注入可信身份 (``LC_AUTH_TRUSTED_HEADER``),
      本模块退化为兜底。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional

log = logging.getLogger("lc_recommend_system.auth")

# 口令哈希参数 —— 迭代次数写进哈希串, 以后调大不影响老口令校验
# OWASP 2024 建议 ≥600k
PBKDF2_ITERATIONS = 600_000
PBKDF2_ALGO = "pbkdf2_sha256"
SALT_BYTES = 16

#: 角色 —— 账号类型, 同时是**建号时的权限模板** (真正的判定看权限位, 见下)
ROLE_MANAGER = "manager"
ROLE_ADMIN = "admin"
ROLES = (ROLE_MANAGER, ROLE_ADMIN)

# 权限位                                                                        #
#: 客户数据范围 —— 决定 ``find_customers(manager_id=...)`` 传什么
SCOPE_SELF = "self"          # 只看自己名下客户 (理财经理默认)
SCOPE_ALL = "all"            # 全部客户 (运营 / 管理员)
SCOPES = (SCOPE_SELF, SCOPE_ALL)

#: 建号时的默认权限 —— 只是模板, 建完即可对单个账号调整
ROLE_DEFAULT_PERMISSIONS = {
    ROLE_MANAGER: {"customer_scope": SCOPE_SELF, "can_manage_products": 0,
                   "can_manage_rules": 0},
    ROLE_ADMIN: {"customer_scope": SCOPE_ALL, "can_manage_products": 1,
                 "can_manage_rules": 1},
}

#: 权限字段名 —— 与 ``/api/auth/me`` 的 ``permissions``、``manager`` 表列名三方一致
PERMISSION_FIELDS = ("customer_scope", "can_manage_products", "can_manage_rules")

MIN_PASSWORD_LEN = 8


def default_permissions(role: str) -> Dict:
    """按角色取默认权限位 —— 未知角色按**最小权限**(经理)处理."""
    return dict(ROLE_DEFAULT_PERMISSIONS.get(
        str(role or ""), ROLE_DEFAULT_PERMISSIONS[ROLE_MANAGER]))


def normalize_scope(value, role: str = ROLE_MANAGER) -> str:
    """把任意输入收敛成合法 scope.

    非法值**不静默放宽**: 认不出来就按该角色的默认范围 (而不是一律 all)。
    """
    v = str(value or "").strip().lower()
    if v in SCOPES:
        return v
    return default_permissions(role)["customer_scope"]


def normalize_permissions(rec: Optional[Dict]) -> Dict:
    """读出账号的权限位; 字段缺失 (迁移前的老库 / 老 JSON) 时按角色兜底.

    兜底方向必须是**保守**的: 认不出来就当"只看自己名下、不能管产品库、
    不能管规则库", 免得一次升级把所有人的数据范围悄悄放大。老记录里 admin
    仍然兜到 all/1/1 —— 那是 v0.9.0 就有的行为, 不是这次放宽的。
    """
    rec = rec or {}
    default = default_permissions(rec.get("role"))
    scope = str(rec.get("customer_scope") or "").strip().lower()
    if scope not in SCOPES:
        scope = default["customer_scope"]
    return {
        "customer_scope": scope,
        "can_manage_products": _perm_flag(rec.get("can_manage_products"),
                                          default["can_manage_products"]),
        "can_manage_rules": _perm_flag(rec.get("can_manage_rules"),
                                       default["can_manage_rules"]),
    }


def _perm_flag(raw, default: int) -> int:
    """单个权限位收敛成 0/1; ``None`` = 字段缺失 → 按角色默认."""
    if raw is None:
        return int(default)
    try:
        return 1 if int(raw or 0) else 0
    except (TypeError, ValueError):
        # 列里塞了 'yes' / '' 这种脏值 → 保守当 0 (而不是崩掉整个权限读取)
        return 0


def permissions_of(rec: Optional[Dict]) -> Dict:
    """对外的权限视图 —— ``/api/auth/me`` 与前端按钮显隐都读它."""
    rec = rec or {}
    perms = normalize_permissions(rec)
    return {
        "role": str(rec.get("role") or ROLE_MANAGER),
        "customer_scope": perms["customer_scope"],
        "can_manage_products": bool(perms["can_manage_products"]),
        "can_manage_rules": bool(perms["can_manage_rules"]),
    }


def can_edit_rules(rec: Optional[Dict]) -> bool:
    """**能否编辑合规规则库** —— 规则编辑的唯一判定口径.

    要求 ``role == admin`` **且** 权限位 ``can_manage_rules`` 为 1, 两个条件都要:

    · 只看权限位不够 —— 那是"可单独授权"的设计, 而按用户口径, 规则编辑
      **只给管理员, 其他人没有**。加了角色这一层之后, 即便有人直接改库把
      某位理财经理的 ``can_manage_rules`` 置 1, 他也进不来。
    · 只看角色也不够 —— 管理员若被显式关掉这个权限位 (想让某人暂时不能动
      规则), 应该尊重那个设置。

    单点定义在这里, ``api/deps.require_rule_admin`` (后端闸门) 与
    ``GET /api/rules`` 的 ``can_manage_rules`` (前端按钮显隐) 都调它 ——
    两处各写一遍会出现"按钮亮着、点下去 403"。
    """
    rec = rec or {}
    if str(rec.get("role") or "") != ROLE_ADMIN:
        return False
    return bool(normalize_permissions(rec)["can_manage_rules"])


# 口令                                                                          #
def hash_password(password: str, iterations: int = PBKDF2_ITERATIONS) -> str:
    """生成 ``pbkdf2_sha256$迭代次数$盐$哈希`` 形态的口令串 (可直接入库)."""
    if not password:
        raise ValueError("口令不能为空")
    salt = secrets.token_bytes(SALT_BYTES)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return "{}${}${}${}".format(
        PBKDF2_ALGO, iterations,
        base64.b64encode(salt).decode("ascii"),
        base64.b64encode(dk).decode("ascii"),
    )


def verify_password(password: str, stored: str) -> bool:
    """校验口令 — 用 ``compare_digest`` 做常数时间比较, 防时序侧信道."""
    if not password or not stored:
        return False
    try:
        algo, iters, salt_b64, hash_b64 = stored.split("$", 3)
        if algo != PBKDF2_ALGO:
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(hash_b64)
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, int(iters))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(dk, expected)


def check_password_strength(password: str) -> Optional[str]:
    """口令强度检查 — 返回错误文案, 合格返回 None.

    规则刻意保持"够用不折腾": 长度 >= 8 且同时含字母与数字。银行场景下通常有
    更细的复杂度要求, 但更该由统一身份平台管; 应用层只挡住 "123456" 这类。
    """
    if not password or len(password) < MIN_PASSWORD_LEN:
        return f"口令至少 {MIN_PASSWORD_LEN} 位"
    if not any(c.isdigit() for c in password):
        return "口令需包含数字"
    if not any(c.isalpha() for c in password):
        return "口令需包含字母"
    return None


def password_version(password_hash: str) -> str:
    """口令指纹 — 写进 token, 使"改了密码, 旧 token 立即失效".

    取哈希串的 sha256 前 16 位即可: 哈希串本身已含随机盐, 改密码必然变。
    不要直接放哈希串进 token —— 那等于把口令材料随身携带。
    """
    return hashlib.sha256((password_hash or "").encode("utf-8")).hexdigest()[:16]


# token                                                                         #
def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class TokenError(Exception):
    """token 非法 / 过期 / 被撤销."""


class TokenCodec:
    """无状态签名 token (HMAC-SHA256).

    格式: ``base64url(payload_json).base64url(签名)``。
    payload 里带 ``pv`` (口令指纹) —— 改密码即失效; ``jti`` 供登出撤销。

    为什么不用 JWT 库: 少一个依赖, 且这里只需要"签名 + 过期 + 撤销"三件事,
    自己实现 20 行, 比引入 PyJWT 再解释它的算法白名单更可控。

    撤销名单可选落盘 (``deny_path``): 落盘后重启与多 worker 都不会"登出了还能用"。
    """

    def __init__(self, secret: str, ttl_hours: float = 12.0,
                 deny_max: int = 2000,
                 deny_path: str = "data/auth_denylist.json"):
        if not secret:
            raise ValueError("token 签名密钥不能为空")
        self._secret = secret.encode("utf-8")
        self.ttl_seconds = max(60.0, float(ttl_hours) * 3600.0)
        self._lock = threading.Lock()
        # jti -> 过期时间戳 (登出撤销). 有上限, 过期即清 —— 长跑进程不会只增不减。
        self._deny: Dict[str, float] = {}
        self._deny_max = deny_max
        # ---- 撤销名单落盘 (默认开启) ---- #
        # 默认落到 data/auth_denylist.json: 服务重启 / 多 worker 部署后,
        # "已登出" 的 token 仍保持失效 (否则重启即可复用旧 token, 等于登出无效)。
        # 若该文件的父目录不存在, 不自动建目录、不强行落盘, 退化为纯内存并告警,
        # 由运维预先建好 data/ 目录。单测 / CLI 仍可用 deny_path="" 显式关闭。
        self._deny_path = deny_path or ""
        #: 落盘文件的 mtime_ns —— 变了说明别的进程写过, 需要重新合并
        self._deny_stamp: Optional[int] = None
        if self._deny_path:
            parent = os.path.dirname(os.path.abspath(self._deny_path))
            if not os.path.isdir(parent):
                log.warning(
                    "撤销名单目录不存在 (%s) — 撤销名单将**不落盘**, "
                    "重启后已登出的 token 仍可复用。请预先创建该目录再重启服务。",
                    parent)
                self._deny_path = ""
            else:
                with self._lock:
                    self._sync_deny_locked()

    # ---- 签发 / 校验 ---- #
    def issue(self, manager: Dict) -> Dict:
        """按账号记录签发 token, 返回 ``{token, expires_at, payload}``."""
        now = int(time.time())
        payload = {
            "sub":  str(manager.get("manager_id") or ""),
            "name": str(manager.get("name") or ""),
            "role": str(manager.get("role") or ROLE_MANAGER),
            "pv":   password_version(str(manager.get("password_hash") or "")),
            "iat":  now,
            "exp":  now + int(self.ttl_seconds),
            "jti":  uuid.uuid4().hex,
        }
        body = _b64e(json.dumps(payload, ensure_ascii=False,
                                separators=(",", ":")).encode("utf-8"))
        sig = _b64e(hmac.new(self._secret, body.encode("ascii"),
                             hashlib.sha256).digest())
        return {
            "token": f"{body}.{sig}",
            "expires_at": datetime.fromtimestamp(payload["exp"], timezone.utc)
                          .astimezone().isoformat(timespec="seconds"),
            "payload": payload,
        }

    def verify(self, token: str) -> Dict:
        """校验签名 / 过期 / 撤销, 返回 payload; 任何不合法都抛 ``TokenError``."""
        if not token or "." not in token:
            raise TokenError("token 格式不正确")
        body, sig = token.split(".", 1)
        expected = _b64e(hmac.new(self._secret, body.encode("ascii"),
                                  hashlib.sha256).digest())
        # 先比签名再解 payload —— 不给伪造内容任何被解析的机会
        if not hmac.compare_digest(sig, expected):
            raise TokenError("token 签名校验失败")
        try:
            payload = json.loads(_b64d(body).decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as e:
            raise TokenError(f"token 内容无法解析: {e}") from e
        if not isinstance(payload, dict) or not payload.get("sub"):
            raise TokenError("token 内容不完整")
        now = time.time()
        if float(payload.get("exp") or 0) <= now:
            raise TokenError("登录已过期, 请重新登录")
        with self._lock:
            # 别的进程 (或重启前的本进程) 拉黑过的 jti 要先并进来, 否则
            # "在 A 进程登出、请求落到 B 进程" 依然能通过。
            self._sync_deny_locked()
            if payload.get("jti") in self._deny:
                raise TokenError("登录已退出, 请重新登录")
        return payload

    def revoke(self, payload: Dict) -> None:
        """登出 —— 把 jti 拉黑到 token 自然过期为止."""
        jti = (payload or {}).get("jti")
        if not jti:
            return
        exp = float((payload or {}).get("exp") or (time.time() + self.ttl_seconds))
        with self._lock:
            self._prune_locked()
            self._deny[str(jti)] = exp
            if len(self._deny) > self._deny_max:
                # 只增不减会让长跑进程内存只涨 —— 超上限时先丢最快过期的那些
                for k in sorted(self._deny, key=lambda x: self._deny[x])[
                        :len(self._deny) - self._deny_max]:
                    self._deny.pop(k, None)
            self._persist_locked()

    def _prune_locked(self) -> None:
        now = time.time()
        for k in [k for k, exp in self._deny.items() if exp <= now]:
            self._deny.pop(k, None)

    # ---- 撤销名单落盘 (调用方已持锁) ---- #
    def _sync_deny_locked(self) -> None:
        """把磁盘上的名单并进内存 (只在文件 mtime 变过时才读)。"""
        if not self._deny_path:
            return
        try:
            stamp = os.stat(self._deny_path).st_mtime_ns
        except OSError:
            return
        if stamp == self._deny_stamp:
            return
        try:
            with open(self._deny_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            # 文件被删/写坏: 不能因此放行, 保留内存里的名单即可
            self._deny_stamp = stamp
            return
        if isinstance(data, dict):
            for k, v in data.items():
                if isinstance(v, (int, float)):
                    self._deny[str(k)] = float(v)
        self._deny_stamp = stamp
        self._prune_locked()

    def _persist_locked(self) -> None:
        if not self._deny_path:
            return
        # 先并一次 —— 两个进程同时登出时, 后写的那个会把先写的覆盖掉
        self._sync_deny_locked()
        try:
            folder = os.path.dirname(self._deny_path)
            if folder:
                os.makedirs(folder, exist_ok=True)
            tmp = f"{self._deny_path}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._deny, f, ensure_ascii=False)
            try:
                os.chmod(tmp, 0o600)          # 里面的 jti 不该被同机其他账号读到
            except OSError:                                  # pragma: no cover
                pass
            os.replace(tmp, self._deny_path)
            self._deny_stamp = os.stat(self._deny_path).st_mtime_ns
        except OSError as e:                                 # pragma: no cover
            log.warning("撤销名单落盘失败 (登出仍在本进程内生效): %s", e)

    @property
    def revoked_count(self) -> int:
        with self._lock:
            self._sync_deny_locked()      # 计数要含别的进程登出的那些
            self._prune_locked()
            return len(self._deny)

    @property
    def persisted(self) -> bool:
        """撤销名单是否落盘 —— False 表示重启后"已登出"的 token 又能用了."""
        return bool(self._deny_path)


# 登录失败锁定                                                                   #
class LoginThrottle:
    """连续登录失败锁定 —— 防口令爆破.

    进程内实现 (不落库)。多实例部署时每个实例各锁各的, 相当于放宽了阈值;
    认真上生产应在网关侧按 IP 限流, 这里是"应用层别完全不设防"的兜底。
    """

    def __init__(self, max_fail: int = 5, lock_seconds: int = 300):
        self.max_fail = max(1, int(max_fail))
        self.lock_seconds = max(1, int(lock_seconds))
        self._lock = threading.Lock()
        self._fails: Dict[str, List[float]] = {}

    def _key(self, manager_id: str, ip: str) -> str:
        return f"{(manager_id or '').strip().lower()}|{(ip or '').strip()}"

    def locked_for(self, manager_id: str, ip: str) -> int:
        """还要锁多少秒 (0 = 未锁定)."""
        k = self._key(manager_id, ip)
        now = time.time()
        with self._lock:
            hits = [t for t in self._fails.get(k, []) if now - t < self.lock_seconds]
            self._fails[k] = hits
            if len(hits) >= self.max_fail:
                return int(self.lock_seconds - (now - hits[0])) + 1
        return 0

    def record_fail(self, manager_id: str, ip: str) -> None:
        k = self._key(manager_id, ip)
        now = time.time()
        with self._lock:
            hits = [t for t in self._fails.get(k, []) if now - t < self.lock_seconds]
            hits.append(now)
            self._fails[k] = hits
            # 顺带清理已过期的键, 否则 IP 很多时字典只增不减
            if len(self._fails) > 5000:
                for kk in [kk for kk, v in self._fails.items()
                           if not v or now - v[-1] > self.lock_seconds]:
                    self._fails.pop(kk, None)

    def reset(self, manager_id: str, ip: str) -> None:
        with self._lock:
            self._fails.pop(self._key(manager_id, ip), None)


# 账号库                                                                        #
PUBLIC_FIELDS = ("manager_id", "name", "role", "status",
                 "customer_scope", "can_manage_products", "can_manage_rules",
                 "last_login_at", "created_at", "updated_at")


def public_view(rec: Optional[Dict]) -> Optional[Dict]:
    """去掉口令哈希的对外视图 —— 响应里**永远不该**出现 password_hash.

    权限位在这里补齐 (老记录没有这些列时按角色兜底), 所以调用方拿到的
    ``manager`` 字典**一定**带 ``customer_scope`` / ``can_manage_products`` /
    ``can_manage_rules``。
    """
    if not rec:
        return None
    out = {k: rec.get(k) for k in PUBLIC_FIELDS}
    perms = normalize_permissions(rec)
    out["customer_scope"] = perms["customer_scope"]
    out["can_manage_products"] = perms["can_manage_products"]
    out["can_manage_rules"] = perms["can_manage_rules"]
    return out


class BaseManagerStore:
    """账号库契约 —— MySQL 与本地 JSON 两套实现共用."""

    kind = "base"

    def get(self, manager_id: str) -> Optional[Dict]:        # pragma: no cover
        raise NotImplementedError

    def list_all(self) -> List[Dict]:                        # pragma: no cover
        raise NotImplementedError

    def count(self) -> int:                                  # pragma: no cover
        raise NotImplementedError

    def upsert(self, manager_id: str, password: Optional[str] = None,
               name: Optional[str] = None, role: Optional[str] = None,
               status: Optional[int] = None,
               customer_scope: Optional[str] = None,
               can_manage_products: Optional[int] = None,
               can_manage_rules: Optional[int] = None) -> Dict:  # pragma: no cover
        raise NotImplementedError

    def delete(self, manager_id: str) -> bool:                # pragma: no cover
        raise NotImplementedError

    def mark_login(self, manager_id: str) -> None:
        """记录最近登录时间 — 失败不抛 (登录成功不该因为写日志失败而失败)."""

    def health(self) -> Dict:
        return {"store": self.kind, "managers": self.count()}

    # ---- 通用工具 ---- #
    @staticmethod
    def _normalize(manager_id: str) -> str:
        return (manager_id or "").strip()


class LocalManagerStore(BaseManagerStore):
    """本地 JSON 账号库 — 演示 / 离线 / 单测用 (MySQL 不可用时的兜底).

    文件形态 (原子写, 不留半截文件)::

        {"version": 1, "managers": {"M001": {...含 password_hash...}}}

    权限 ``0600``: 里面有口令哈希, 同机其他账号不该读得到。
    """

    kind = "local"

    def __init__(self, path: str, auto_seed: bool = False,
                 default_password: str = "", seed: Optional[List[Dict]] = None):
        # auto_seed 默认 False: 漏传参数时宁可"库是空的、谁也进不来",
        # 也不要静默冒出一个演示管理员。要播种必须显式 auto_seed=True。
        self.path = path
        self._lock = threading.RLock()
        self._cache: Optional[Dict[str, Dict]] = None
        #: 缓存对应的文件时间戳 (st_mtime_ns) —— 见 ``_read``
        self._cache_stamp: Optional[int] = None
        #: 本次是不是自动播种出来的 —— 前端据此在登录页显示"演示账号"提示
        self.auto_seeded = False
        os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
        if not os.path.exists(path) and auto_seed:
            self._seed(seed or default_seed_accounts(), default_password)
            self.auto_seeded = True
        else:
            # 已存在的账号库可能是 v0.9.0 建的 (没有权限字段) —— 补一次, 幂等
            self._backfill_permissions()

    # ---- 落盘 ---- #
    def _stamp(self) -> Optional[int]:
        """文件时间戳 (纳秒). 文件不存在 → None.

        用 ``st_mtime_ns`` 而不是秒级的 ``st_mtime``: 同一秒内"改密 + 立刻登录"
        是很常见的操作序列, 秒级精度会把这两次写盘看成同一个版本。
        """
        try:
            return os.stat(self.path).st_mtime_ns
        except OSError:
            return None

    def _read(self) -> Dict[str, Dict]:
        """读账号库. 缓存**按文件时间戳失效**, 不是"进程内读一次就永远不读".

        为什么必须有这个失效判据: 账号库不止本进程在写 ——
        ``scripts/manage_managers.py`` 是一个独立进程, 管理员用它改口令/改权限后
        服务端**不会重启**。若缓存无条件命中, 那么"改完立即生效"就是假的:
        口令改了旧口令照样能登进来, 权限改了等于没改, 用户只能靠重启服务来
        "让它生效" —— 那正是最容易被忽略的一类安全缺陷。
        """
        with self._lock:
            stamp = self._stamp()
            if self._cache is not None and stamp == self._cache_stamp:
                return self._cache
            data: Dict[str, Dict] = {}
            if stamp is not None:
                try:
                    with open(self.path, "r", encoding="utf-8") as f:
                        data = (json.load(f) or {}).get("managers") or {}
                except (OSError, ValueError) as e:
                    log.error("本地账号库读取失败 (%s) — 本次按空库处理: %s", self.path, e)
                    data = {}
            self._cache = data
            self._cache_stamp = stamp
            return data

    def _write(self, data: Dict[str, Dict]) -> None:
        with self._lock:
            tmp = f"{self.path}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"version": 1, "managers": data}, f,
                          ensure_ascii=False, indent=2)
            try:
                os.chmod(tmp, 0o600)
            except OSError:                                  # pragma: no cover
                pass
            os.replace(tmp, self.path)      # 原子替换 —— 不会读到写一半的文件
            self._cache = data
            self._cache_stamp = self._stamp()   # 自己写的: 时间戳同步成新值

    def _backfill_permissions(self) -> None:
        """把缺失的权限字段补进 JSON (幂等) —— 让账号库文件本身就是"一张表".

        只在真缺字段时写盘。补齐值走角色模板, 方向见 ``normalize_permissions``。
        """
        try:
            with self._lock:
                data = self._read()
                changed = False
                for mid, rec in list(data.items()):
                    if all(f in rec for f in PERMISSION_FIELDS):
                        continue
                    rec.update(self._shape(rec))
                    data[mid] = rec
                    changed = True
                if changed:
                    self._write(data)
                    log.info("本地账号库已补权限位 (%s)", " / ".join(PERMISSION_FIELDS))
        except Exception as e:                               # noqa: BLE001
            log.warning("补权限位失败 (不影响登录): %s", e)

    @staticmethod
    def _shape(rec: Optional[Dict]) -> Dict:
        """统一出口 —— 无论文件里有没有权限字段, 调用方都拿得到."""
        out = dict(rec or {})
        out.update(normalize_permissions(out))
        return out

    def _seed(self, accounts: List[Dict], default_password: str) -> None:
        # 没配 LC_AUTH_DEFAULT_PASSWORD 就现随机生成 —— 见 random_seed_password 的说明。
        generated = not default_password
        pwd = default_password or random_seed_password()
        weak = check_password_strength(pwd) is not None
        data: Dict[str, Dict] = {}
        now = _now()
        for a in accounts:
            mid = self._normalize(a["manager_id"])
            data[mid] = {
                "manager_id": mid,
                "name": a.get("name") or mid,
                "role": a.get("role") if a.get("role") in ROLES else ROLE_MANAGER,
                "status": 1,
                "password_hash": hash_password(pwd),
                "last_login_at": None,
                "created_at": now,
                "updated_at": now,
            }
            data[mid].update(default_permissions(data[mid]["role"]))
        self._write(data)
        if generated:
            # 口令必须打出来, 否则播种出来的账号谁也进不去 (等于把服务锁死);
            # 但只在这里出现**一次**, 且每次重启若又重新播种都是新的随机值。
            log.warning(
                "本地账号库为空 — 已播种 %d 个演示账号 (%s)。"
                "本次口令为**临时随机口令** (只在此出现一次, 请立即记录或改密):  %s\n"
                "  ⚠️  上生产前必须逐个改密 (python3 scripts/manage_managers.py passwd --id <工号>) "
                "并设 LC_AUTH_AUTO_SEED=0",
                len(data), "、".join(data), pwd)
        else:
            log.warning(
                "本地账号库为空 — 已播种 %d 个演示账号 (%s)。口令取自 %s%s。"
                "**上生产前必须逐个改密或删除演示账号** (python3 scripts/manage_managers.py list / passwd)",
                len(data), "、".join(data),
                "LC_AUTH_DEFAULT_PASSWORD",
                " (注意: 该口令未通过强度检查)" if weak else "")

    # ---- 契约实现 ---- #
    def get(self, manager_id: str) -> Optional[Dict]:
        rec = self._read().get(self._normalize(manager_id))
        return self._shape(rec) if rec else None

    def list_all(self) -> List[Dict]:
        return [self._shape(v) for v in self._read().values()]

    def count(self) -> int:
        return len(self._read())

    def upsert(self, manager_id: str, password: Optional[str] = None,
               name: Optional[str] = None, role: Optional[str] = None,
               status: Optional[int] = None,
               customer_scope: Optional[str] = None,
               can_manage_products: Optional[int] = None,
               can_manage_rules: Optional[int] = None) -> Dict:
        mid = self._normalize(manager_id)
        if not mid:
            raise ValueError("工号不能为空")
        if role and role not in ROLES:
            raise ValueError(f"角色只能是 {' / '.join(ROLES)}")
        with self._lock:
            data = dict(self._read())
            rec = dict(data.get(mid) or {
                "manager_id": mid, "name": mid, "role": ROLE_MANAGER, "status": 1,
                "password_hash": "", "last_login_at": None,
                "created_at": _now(), "updated_at": _now(),
            })
            if password:
                rec["password_hash"] = hash_password(password)
            if name:
                rec["name"] = name
            if role:
                # 角色变了 → 权限位先回到新角色的模板 (本次显式传的权限仍以显式值为准)
                if role != (rec.get("role") or ""):
                    rec.pop("customer_scope", None)
                    rec.pop("can_manage_products", None)
                    rec.pop("can_manage_rules", None)
                rec["role"] = role
            if status is not None:
                rec["status"] = 1 if status else 0
            if customer_scope is not None:
                if str(customer_scope).strip().lower() not in SCOPES:
                    # 与 MySQL 实现保持一致: 非法值**报错**, 不静默兜底。
                    # 静默兜底会让"我明明设成 all 了怎么还看不到"变成一个谜。
                    raise ValueError(f"客户数据范围只能是 {' / '.join(SCOPES)}")
                rec["customer_scope"] = normalize_scope(customer_scope, rec["role"])
            if can_manage_products is not None:
                rec["can_manage_products"] = 1 if can_manage_products else 0
            if can_manage_rules is not None:
                rec["can_manage_rules"] = 1 if can_manage_rules else 0
            rec.update(normalize_permissions(rec))       # 没指定的按角色兜底
            rec["updated_at"] = _now()
            data[mid] = rec
            self._write(data)
            return dict(rec)

    def delete(self, manager_id: str) -> bool:
        mid = self._normalize(manager_id)
        with self._lock:
            data = dict(self._read())
            if mid not in data:
                return False
            data.pop(mid)
            self._write(data)
            return True

    def mark_login(self, manager_id: str) -> None:
        try:
            self.upsert(manager_id)
            with self._lock:
                data = dict(self._read())
                rec = data.get(self._normalize(manager_id))
                if rec:
                    rec["last_login_at"] = _now()
                    data[self._normalize(manager_id)] = rec
                    self._write(data)
        except Exception as e:                               # noqa: BLE001
            log.warning("记录登录时间失败 (%s): %s", manager_id, e)


class MySQLManagerStore(BaseManagerStore):
    """MySQL 账号库 (`manager` 表) — 生产形态.

    :param conn_factory: 无参可调用, 返回一个 pymysql 连接 (客户域连接参数复用,
        见 ``MySQLDataSource.connect``)。复用连接工厂而不是自己读配置, 免得
        "客户库改了密码、账号库还连老库" 这类漂移。
    """

    kind = "mysql"

    #: v0.9.1 后加的列 —— (列名, 列定义, 只在**本次真的新加该列**时执行的回填)
    _ADDED_COLUMNS = (
        ("customer_scope",
         "VARCHAR(8) NOT NULL DEFAULT 'self' "
         "COMMENT '客户数据范围: self=仅本人名下 / all=全部客户'",
         "UPDATE `manager` SET `customer_scope` = 'all' WHERE `role` = 'admin'"),
        ("can_manage_products",
         "TINYINT NOT NULL DEFAULT 0 "
         "COMMENT '1=可管理产品库(reload/sync/import/rollback)'",
         "UPDATE `manager` SET `can_manage_products` = 1 WHERE `role` = 'admin'"),
        ("can_manage_rules",
         "TINYINT NOT NULL DEFAULT 0 "
         "COMMENT '1=可编辑合规规则库(新增/修改/删除规则)'",
         "UPDATE `manager` SET `can_manage_rules` = 1 WHERE `role` = 'admin'"),
    )

    def __init__(self, conn_factory: Callable[[], object],
                 auto_create: bool = True):
        self._connect = conn_factory
        if auto_create:
            self._ensure_table()
            self._migrate()

    def _ensure_table(self) -> None:
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                cur.execute(MANAGER_DDL)
        finally:
            conn.close()

    def _migrate(self) -> None:
        """给已存在的 ``manager`` 表补权限列 (幂等).

        为什么不指望 ``CREATE TABLE IF NOT EXISTS``: 表已存在时它什么都不做,
        于是 v0.9.0 建的库**永远不会**长出权限列 —— 表现是"权限改了没效果"。
        回填只在"本次真的新加了这一列"时跑; 否则每次启动都会把管理员手工
        调过的权限刷回默认值。
        """
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT `COLUMN_NAME` AS c FROM `information_schema`.`COLUMNS` "
                    "WHERE `TABLE_SCHEMA` = DATABASE() AND `TABLE_NAME` = 'manager'")
                have = {str((r or {}).get("c") or "").lower()
                        for r in (cur.fetchall() or [])}
                for name, ddl, backfill in self._ADDED_COLUMNS:
                    if name.lower() in have:
                        continue
                    log.warning("manager 表缺少 `%s` 列 — 自动补列并按角色回填", name)
                    cur.execute(f"ALTER TABLE `manager` ADD COLUMN `{name}` {ddl}")
                    cur.execute(backfill)
        finally:
            conn.close()

    def get(self, manager_id: str) -> Optional[Dict]:
        mid = self._normalize(manager_id)
        if not mid:
            return None
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT manager_id, name, role, status, password_hash, "
                    "       customer_scope, can_manage_products, "
                    "       last_login_at, created_at, updated_at "
                    "FROM `manager` WHERE `manager_id` = %s", (mid,))
                row = cur.fetchone()
        finally:
            conn.close()
        return self._shape(row) if row else None

    def list_all(self) -> List[Dict]:
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT manager_id, name, role, status, password_hash, "
                    "       customer_scope, can_manage_products, can_manage_rules, "
                    "       last_login_at, created_at, updated_at "
                    "FROM `manager` ORDER BY manager_id")
                rows = cur.fetchall()
        finally:
            conn.close()
        return [self._shape(r) for r in rows]

    @staticmethod
    def _shape(row: Dict) -> Dict:
        row = row or {}
        rec = {
            "manager_id":    row.get("manager_id"),
            "name":          row.get("name"),
            "role":          row.get("role") or ROLE_MANAGER,
            "status":        int(row.get("status") if row.get("status") is not None else 1),
            "password_hash": row.get("password_hash") or "",
            "last_login_at": _iso(row.get("last_login_at")),
            "created_at":    _iso(row.get("created_at")),
            "updated_at":    _iso(row.get("updated_at")),
        }
        # 权限列可能还不存在 (迁移前查询) → 按角色兜底, 保证调用方拿得到
        rec.update(normalize_permissions(row))
        return rec

    def count(self) -> int:
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) AS n FROM `manager`")
                row = cur.fetchone()
        finally:
            conn.close()
        return int((row or {}).get("n") or 0)

    def upsert(self, manager_id: str, password: Optional[str] = None,
               name: Optional[str] = None, role: Optional[str] = None,
               status: Optional[int] = None,
               customer_scope: Optional[str] = None,
               can_manage_products: Optional[int] = None,
               can_manage_rules: Optional[int] = None) -> Dict:
        mid = self._normalize(manager_id)
        if not mid:
            raise ValueError("工号不能为空")
        if role and role not in ROLES:
            raise ValueError(f"角色只能是 {' / '.join(ROLES)}")
        if customer_scope is not None and str(customer_scope).strip().lower() not in SCOPES:
            raise ValueError(f"客户数据范围只能是 {' / '.join(SCOPES)}")
        now = datetime.now().replace(microsecond=0)
        existing = self.get(mid)
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                if existing:
                    sets, args = [], []
                    if password:
                        sets.append("`password_hash` = %s")
                        args.append(hash_password(password))
                    if name:
                        sets.append("`name` = %s")
                        args.append(name)
                    if role:
                        sets.append("`role` = %s")
                        args.append(role)
                    if status is not None:
                        sets.append("`status` = %s")
                        args.append(1 if status else 0)
                    # 角色变更 → 权限位回到新角色模板 (显式传权限的以显式值为准)
                    scope_val = (str(customer_scope).strip().lower()
                                 if customer_scope is not None else None)
                    can_val = (1 if can_manage_products else 0
                               if can_manage_products is not None else None)
                    rules_val = (1 if can_manage_rules else 0
                                 if can_manage_rules is not None else None)
                    if role and role != (existing.get("role") or ""):
                        tpl = default_permissions(role)
                        if scope_val is None:
                            scope_val = tpl["customer_scope"]
                        if can_val is None:
                            can_val = tpl["can_manage_products"]
                        if rules_val is None:
                            rules_val = tpl["can_manage_rules"]
                        log.info("角色变更 %s: %s → %s, 权限位随之重置为 %s / %s / %s",
                                 mid, existing.get("role"), role, scope_val,
                                 can_val, rules_val)
                    if scope_val is not None:
                        sets.append("`customer_scope` = %s")
                        args.append(scope_val)
                    if can_val is not None:
                        sets.append("`can_manage_products` = %s")
                        args.append(can_val)
                    if rules_val is not None:
                        sets.append("`can_manage_rules` = %s")
                        args.append(rules_val)
                    sets.append("`updated_at` = %s")
                    args.append(now)
                    args.append(mid)
                    cur.execute(f"UPDATE `manager` SET {', '.join(sets)} "
                                f"WHERE `manager_id` = %s", tuple(args))
                else:
                    if not password:
                        raise ValueError("新建账号必须设置口令")
                    tpl = default_permissions(role or ROLE_MANAGER)
                    scope_val = (normalize_scope(customer_scope, role or ROLE_MANAGER)
                                 if customer_scope is not None else tpl["customer_scope"])
                    can_val = (1 if can_manage_products else 0
                               if can_manage_products is not None
                               else tpl["can_manage_products"])
                    rules_val = (1 if can_manage_rules else 0
                                 if can_manage_rules is not None
                                 else tpl["can_manage_rules"])
                    cur.execute(
                        "INSERT INTO `manager` (manager_id, name, role, status, "
                        "password_hash, customer_scope, can_manage_products, "
                        "can_manage_rules, created_at, updated_at) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                        (mid, name or mid,
                         role or ROLE_MANAGER,
                         1 if (status is None or status) else 0,
                         hash_password(password), scope_val, can_val, rules_val,
                         now, now))
        finally:
            conn.close()
        return self.get(mid) or {}

    def delete(self, manager_id: str) -> bool:
        mid = self._normalize(manager_id)
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                affected = cur.execute("DELETE FROM `manager` WHERE `manager_id` = %s",
                                       (mid,))
        finally:
            conn.close()
        return bool(affected)

    def mark_login(self, manager_id: str) -> None:
        try:
            conn = self._connect()
            try:
                with conn.cursor() as cur:
                    cur.execute("UPDATE `manager` SET `last_login_at` = %s "
                                "WHERE `manager_id` = %s",
                                (datetime.now().replace(microsecond=0),
                                 self._normalize(manager_id)))
            finally:
                conn.close()
        except Exception as e:                               # noqa: BLE001
            log.warning("记录登录时间失败 (%s): %s", manager_id, e)


#: `manager` 表 DDL — 与 scripts/init_customer_db.sql 保持一致 (幂等)
MANAGER_DDL = """CREATE TABLE IF NOT EXISTS `manager` (
  `manager_id`    VARCHAR(16)  NOT NULL COMMENT '理财经理工号(登录名)',
  `name`          VARCHAR(32)  NOT NULL COMMENT '姓名',
  `role`          VARCHAR(16)  NOT NULL DEFAULT 'manager' COMMENT '账号类型/权限模板: manager=理财经理 / admin=管理员',
  `customer_scope` VARCHAR(8)  NOT NULL DEFAULT 'self' COMMENT '客户数据范围: self=仅本人名下 / all=全部客户',
  `can_manage_products` TINYINT NOT NULL DEFAULT 0 COMMENT '1=可管理产品库(reload/sync/import/rollback)',
  `can_manage_rules` TINYINT    NOT NULL DEFAULT 0 COMMENT '1=可编辑合规规则库(新增/修改/删除规则)',
  `status`        TINYINT      NOT NULL DEFAULT 1 COMMENT '1=启用 0=停用(登录直接拒绝)',
  `password_hash` VARCHAR(255) NOT NULL COMMENT 'PBKDF2-SHA256 口令哈希(绝不明文)',
  `last_login_at` DATETIME              COMMENT '最近一次登录时间',
  `created_at`    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at`    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (`manager_id`),
  KEY `idx_manager_role` (`role`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='理财经理账号'"""

#: 播种口令用的字符集 —— 去掉了 l/I/O/0/1 这些肉眼分不清的字符,
#: 因为演示口令是要人看着日志**手输**的。
_SEED_ALPHABET = "abcdefghijkmnopqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def random_seed_password(length: int = 16) -> str:
    """随机播种口令 —— 由构造保证含字母与数字 (即必定通过强度检查).

    为什么源码里**不留固定口令** (2026-09-17 改动):
        原实现是一个写死的 ``DEFAULT_DEMO_PASSWORD`` 常量。固定口令一旦写进代码,
        就等于把"演示环境的万能钥匙"提交进仓库 —— 谁拿到代码都能 grep 出来试,
        而 ``LC_AUTH_STORE=local`` + ``LC_AUTH_AUTO_SEED=1`` 的机器上它对应的是
        一个真实可登录、**能看全部客户**的 ``ADMIN001``。
        现在改成每次播种现随机生成: 源码、文档、.env 里都不存在可复用的凭据。
    """
    n = max(MIN_PASSWORD_LEN + 2, int(length))
    while True:
        pwd = "".join(secrets.choice(_SEED_ALPHABET) for _ in range(n))
        if check_password_strength(pwd) is None:
            return pwd


def default_seed_accounts() -> List[Dict]:
    """演示账号 —— 两个理财经理 (各带 3 位客户) + 一个管理员.

    与 MySQL 演示客户的 ``manager_id`` (M001/M002) 对齐, 这样才能演示出
    "经理 A 看不到经理 B 的客户"。
    """
    return [
        {"manager_id": "M001", "name": "张经理", "role": ROLE_MANAGER,
         "customer_scope": SCOPE_SELF, "can_manage_products": 0,
         "can_manage_rules": 0},
        {"manager_id": "M002", "name": "李经理", "role": ROLE_MANAGER,
         "customer_scope": SCOPE_SELF, "can_manage_products": 0,
         "can_manage_rules": 0},
        {"manager_id": "ADMIN001", "name": "系统管理员", "role": ROLE_ADMIN,
         "customer_scope": SCOPE_ALL, "can_manage_products": 1,
         "can_manage_rules": 1},
    ]


def build_manager_store(auth_cfg, conn_factory: Optional[Callable[[], object]] = None):
    """按配置构造账号库, 返回 ``(store, mode)``.

    ``mode``: mysql / local / mysql-fallback / local-seed

    规则
        · ``LC_AUTH_STORE=local`` → 直接用本地 JSON (演示/单测); 是否播种看
          ``LC_AUTH_AUTO_SEED``;
        · ``auto`` (默认) → 有可用 MySQL 连接工厂就先试 MySQL; 失败回退本地
          JSON, 标成 ``mysql-fallback``, **且不播种**;
        · ``mysql`` → 连不上直接抛错 (fail-closed, 由上层决定要不要兜底)。

    2026-09-17 安全收紧 (原实现是 fail-open)
        此前**每一条**回退分支都硬编码 ``_local(True)``, 于是:
        生产库抖一下 → 服务照常起来, 但账号库换成了本地文件并**自动播种一个
        管理账号** (全量客户 + 产品库管理权), 口令还是代码里的固定常量。
        运维只看到一行 ERROR 就放过, 因为服务"看起来正常"。而且 ``LC_AUTH_AUTO_SEED=0``
        根本管不到这条路径 —— 配置项形同虚设。
        现在的语义: **"自动建号"只可能发生在 `store=local` 且显式允许播种的
        这一种组合下**; 其余任何回退都是"有个库能读, 但谁也不能凭空进来"
        (本地库为空 → 没人能登录, 日志会明确让人去 ``manage_managers.py init``)。
    """
    want = (getattr(auth_cfg, "store", "") or "auto").strip().lower()
    seed = default_seed_accounts()
    allow_seed = bool(getattr(auth_cfg, "auto_seed", False))

    def _local(seed_it: bool) -> "LocalManagerStore":
        path = auth_cfg.managers_file or os.path.join("data", "managers.json")
        return LocalManagerStore(path, auto_seed=bool(seed_it) and allow_seed,
                                 default_password=auth_cfg.default_password,
                                 seed=seed)

    if want == "local":
        return _local(True), "local"

    if want == "mysql":
        # 显式要求 MySQL: 连不上就让异常冒出去 —— 绝不静默换成本地演示账号库。
        if conn_factory is None:
            raise RuntimeError("LC_AUTH_STORE=mysql 但客户库不可用 — 无法建立账号库")
        return MySQLManagerStore(conn_factory), "mysql"

    if conn_factory is not None:
        try:
            store = MySQLManagerStore(conn_factory)
            return store, "mysql"
        except Exception as e:                               # noqa: BLE001
            log.error("MySQL 账号库不可用 — 回退本地账号库 (%s), **不播种演示账号**。"
                      "生产环境请修复数据库连接, 本地库为空时谁也登不进来。原因: %s",
                      auth_cfg.managers_file or "data/managers.json", e)
            return _local(False), "mysql-fallback"

    return _local(True), "local-seed"


# 组装                                                                          #
@dataclass
class LoginResult:
    ok: bool
    reason: str = ""
    manager: Optional[Dict] = None
    token: Optional[str] = None
    expires_at: str = ""
    locked_seconds: int = 0


class Authenticator:
    """把"账号库 + token + 失败锁定"合成一个门面, 供 API 层直接调用.

    刻意不叫 Service/ManagerFactory 之类 —— 这里就是把三块拼起来, 不做业务。
    """

    def __init__(self, store: BaseManagerStore, codec: TokenCodec,
                 throttle: Optional[LoginThrottle] = None,
                 enabled: bool = True, store_mode: str = "", seed: bool = False,
                 trusted_header: str = ""):
        self.store = store
        self.codec = codec
        self.throttle = throttle or LoginThrottle()
        self.enabled = bool(enabled)
        self.store_mode = store_mode or getattr(store, "kind", "")
        #: 账号库里是不是内置的演示口令 —— 前端登录页据此给出醒目提示
        self.seeded_demo = bool(seed)
        self.trusted_header = trusted_header

    # ---- 登录 / 登出 ---- #
    def login(self, manager_id: str, password: str, ip: str = "") -> LoginResult:
        mid = (manager_id or "").strip()
        if not mid or not password:
            return LoginResult(False, "请输入工号与口令")
        locked = self.throttle.locked_for(mid, ip)
        if locked:
            return LoginResult(False, f"登录失败次数过多, 请 {locked} 秒后重试",
                               locked_seconds=locked)
        rec = self.store.get(mid)
        # 账号不存在 / 口令错 / 已停用 —— 对外一律同一句话, 不泄露"工号是否存在"
        if not rec or not verify_password(password, rec.get("password_hash") or ""):
            self.throttle.record_fail(mid, ip)
            log.warning("登录失败: 工号=%s ip=%s (口令或工号不正确)", mid, ip or "-")
            return LoginResult(False, "工号或口令不正确")
        if int(rec.get("status") or 0) != 1:
            log.warning("登录被拒: 工号=%s 已停用", mid)
            return LoginResult(False, "该账号已停用, 请联系管理员")
        self.throttle.reset(mid, ip)
        issued = self.codec.issue(rec)
        self.store.mark_login(mid)
        _perms = permissions_of(rec)
        log.info("登录成功: 工号=%s 角色=%s 数据范围=%s 管理产品库=%s ip=%s",
                 mid, _perms["role"], _perms["customer_scope"],
                 "是" if _perms["can_manage_products"] else "否", ip or "-")
        return LoginResult(True, "ok", public_view(rec),
                           issued["token"], issued["expires_at"])

    def logout(self, payload: Dict) -> None:
        self.codec.revoke(payload or {})

    # ---- 请求期解析 ---- #
    def resolve(self, token: str) -> Optional[Dict]:
        """token → 当前账号 (已含最新角色/状态检查). 不合法 → None."""
        try:
            payload = self.codec.verify(token)
        except TokenError as e:
            log.info("token 校验未通过: %s", e)
            return None
        rec = self.store.get(str(payload.get("sub") or ""))
        if not rec:
            log.warning("token 指向的账号不存在: %s", payload.get("sub"))
            return None
        if int(rec.get("status") or 0) != 1:
            return None
        # 改过密码 → 旧 token 立即失效 (不用等 TTL 到期)
        if password_version(rec.get("password_hash") or "") != payload.get("pv"):
            log.info("token 因口令已变更而失效: %s", payload.get("sub"))
            return None
        return public_view(rec)

    def change_password(self, manager_id: str, old_password: str,
                        new_password: str) -> LoginResult:
        rec = self.store.get(manager_id)
        if not rec:
            return LoginResult(False, "账号不存在")
        if not verify_password(old_password, rec.get("password_hash") or ""):
            return LoginResult(False, "原口令不正确")
        err = check_password_strength(new_password)
        if err:
            return LoginResult(False, err)
        if new_password == old_password:
            return LoginResult(False, "新口令不能与原口令相同")
        self.store.upsert(manager_id, password=new_password)
        # 口令一变, 该账号所有旧 token 自动失效 (pv 变了), 无需额外处理
        return LoginResult(True, "口令已更新, 请重新登录")

    def health(self, full: bool = False) -> Dict:
        """账号库状态 —— ``last_error`` 的详情只在 ``full=True`` (管理员) 时给.

        与客户库 ``health()`` 同理: 这个 dict 会随 ``/api/runtime_mode`` 发给
        任何登录用户, 而账号库出错时的异常文本里可能带着 MySQL 地址。
        """
        try:
            n = self.store.count()
            err = ""
        except Exception as e:                               # noqa: BLE001
            n, err = -1, str(e)
        return {
            "store": self.store_mode,
            "managers": n,
            "seeded_demo": self.seeded_demo,
            "revoked_tokens": self.codec.revoked_count,
            # 撤销名单是否落盘 (False = 重启后已登出的 token 又能用了)
            "revoked_persisted": self.codec.persisted,
            "last_error": err if full else ("" if not err else "有错误 (管理员可见详情)"),
        }


# 小工具                                                                        #
def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _iso(v) -> Optional[str]:
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.isoformat(timespec="seconds")
    return str(v)


def resolve_secret(secret: str, secret_file: str) -> str:
    """确定 token 签名密钥 — 环境变量 → 文件 → 生成并落盘 (0600).

    为什么不当场随机生成就完事: 每次重启都换密钥 = 所有人都被登出。落盘一次
    之后本机重启也能保持登录态。生产应配 ``LC_AUTH_SECRET`` (走密钥管理),
    这种情况下不会用到这个文件。
    """
    if secret:
        return secret
    path = secret_file or os.path.join("data", ".auth_secret")
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                val = f.read().strip()
            if val:
                return val
        os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
        val = secrets.token_urlsafe(48)
        with open(path, "w", encoding="utf-8") as f:
            f.write(val)
        try:
            os.chmod(path, 0o600)
        except OSError:                                      # pragma: no cover
            pass
        log.warning(
            "未配置 LC_AUTH_SECRET — 已自动生成签名密钥并落盘 %s (0600)。"
            "生产环境请改用密钥管理下发, 否则多实例之间 token 不通用。", path)
        return val
    except OSError as e:
        log.error("签名密钥无法落盘 (%s) — 本次使用临时密钥, 重启后所有登录态失效: %s",
                  path, e)
        return secrets.token_urlsafe(48)
