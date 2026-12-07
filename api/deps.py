# _*_ coding : utf-8 _*_
"""API 依赖 — 身份识别、角色校验、客户归属校验"""
from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from fastapi import Depends, HTTPException, Request

from tools.audit import ip_in_trusted
from tools.auth import (ROLE_ADMIN, SCOPE_ALL, SCOPE_SELF, can_edit_rules,
                        permissions_of, public_view)

log = logging.getLogger("lc_recommend_system.api.deps")

_UNAUTHORIZED_HEADERS = {"WWW-Authenticate": "Bearer"}


def _peer_of(request: Request) -> str:
    """TCP 对端地址 —— 注意是**对端**, 不是 XFF (XFF 可伪造, 见 audit.client_ip_of)."""
    return getattr(getattr(request, "client", None), "host", "") or ""


def _audit_deny(request: Request, manager, action: str, path: str,
                required: str) -> None:
    """越权拦截留痕 — 失败只告警, 不阻塞业务."""
    state = getattr(request.app.state, "lc", None)
    audit = getattr(state, "audit", None) if state is not None else None
    if audit is None:
        return
    try:
        audit.record(manager, action, target=path,
                     detail={"required": required},
                     client_ip=client_ip(request), ok=False)
    except Exception:                                        # noqa: BLE001
        log.exception("越权审计异常 (已忽略)")


# 身份                                                                          #
def _extract_token(request: Request) -> str:
    """从 Cookie 或 Authorization 头取 token —— Cookie 优先 (浏览器主路径)."""
    config = getattr(request.app.state.lc, "config", None)
    cookie_name = getattr(getattr(config, "auth", None), "cookie_name", "lc_sid")
    token = request.cookies.get(cookie_name or "lc_sid") or ""
    if token:
        return token
    authz = request.headers.get("authorization") or ""
    if authz.lower().startswith("bearer "):
        return authz[7:].strip()
    return ""


def enforce_api_rate_limit(request: Request) -> None:
    """读接口的通用限流 (按经理维度, 每分钟 ``per_user_per_minute`` 次).

    挂在业务 router 上做**前置依赖**: 产品检索、客户查询这类接口量大且不产生
    费用, 但同样是可被脚本刷的入口 —— 不设闸门时, 一个循环就足以把单进程的
    GIL 占满, 让所有人的推荐一起变慢。

    推荐接口不走这里 —— 它有自己的三层闸门 (全局 + 个人 + 并发), 见
    ``api/routes.py::recommend``。
    """
    state = getattr(request.app.state, "lc", None)
    limiter = getattr(state, "limiter", None) if state is not None else None
    if limiter is None:
        return
    manager = getattr(request.state, "manager", None) or {}
    ident = str(manager.get("manager_id") or "")
    try:
        allowed, wait = limiter.check_api(ident)
    except Exception:                                        # noqa: BLE001
        # 限流器自身故障不该把业务接口一起打挂 —— 记日志并放行
        log.exception("读接口限流检查异常 (已放行)")
        return
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail=f"请求过于频繁，请 {wait} 秒后重试",
            headers={"Retry-After": str(wait)},
        )


def get_authenticator(request: Request):
    return getattr(request.app.state.lc, "auth", None)


def get_current_manager(request: Request) -> Dict[str, Any]:
    """**所有业务路由的身份入口**. 未登录/已过期 → 401.

    返回 ``{"manager_id", "name", "role"}``; 认证被显式关闭时返回一个
    匿名管理员 (并在首次调用时告警)—— 见下方说明。
    """
    state = request.app.state.lc
    auth = getattr(state, "auth", None)

    # 显式关闭认证 (LC_AUTH_ENABLED=0): 只在排障时用。降级成"匿名管理员"而不是
    # 直接 500 —— 但必须**大声告警**, 否则很容易在一次排查之后忘了改回来。
    if auth is None or not getattr(auth, "enabled", True):
        if not getattr(state, "_auth_disabled_warned", False):
            state._auth_disabled_warned = True
            log.warning("认证已关闭 (LC_AUTH_ENABLED=0) — 所有请求按匿名管理员处理, "
                        "**任何人只要能访问本服务就能读取全部客户数据**。生产环境禁止如此。")
        request.state.manager = {"manager_id": "", "name": "未启用认证",
                                 "role": ROLE_ADMIN, "anonymous": True,
                                 # 认证关闭 = 排障模式, 按"全权限"处理。否则管理接口
                                 # 会因为读不到权限位而 403, 排障反而更麻烦。
                                 "customer_scope": SCOPE_ALL,
                                 "can_manage_products": 1,
                                 "can_manage_rules": 1}
        return request.state.manager

    # 1) 网关/SSO 注入的可信身份头 —— **必须来自白名单代理**
    header = getattr(auth, "trusted_header", "") or ""
    if header:
        mid = (request.headers.get(header) or "").strip()
        if mid and not ip_in_trusted(
                _peer_of(request), getattr(auth, "trusted_proxies", None) or []):
            # 忽略该头, 但**不在这里 401**: 同一个请求可能还带着合法的 Cookie,
            # 让它继续走下面的正常鉴权路径 (语义等价于"这个头不存在")。
            # 只记 warning —— 这条日志本身就是"有人在试探身份头"的信号。
            log.warning(
                "可信身份头 %s=%s 来自非白名单地址 %s — 已忽略该头。"
                "若网关确实在这里, 请把它的地址加入 LC_AUTH_TRUSTED_PROXIES。",
                header, mid, _peer_of(request) or "(未知)")
            mid = ""
        if mid:
            rec = auth.store.get(mid)
            if rec and int(rec.get("status") or 0) == 1:
                # 走 public_view 而不是手搓字典 —— 权限位与其它入口保持同一套补齐逻辑
                manager = dict(public_view(rec) or {})
                manager["via"] = "trusted_header"
                request.state.manager = manager
                return manager
            log.warning("可信身份头 %s=%s 对应的账号不存在或已停用 — 视为未登录",
                        header, mid)
            raise HTTPException(status_code=401, detail="身份校验失败, 请重新登录",
                                headers=_UNAUTHORIZED_HEADERS)

    token = _extract_token(request)
    if not token:
        raise HTTPException(status_code=401, detail="未登录, 请先登录",
                            headers=_UNAUTHORIZED_HEADERS)
    manager = auth.resolve(token)
    if not manager:
        raise HTTPException(status_code=401, detail="登录已失效, 请重新登录",
                            headers=_UNAUTHORIZED_HEADERS)
    request.state.manager = manager
    return manager


def require_admin(request: Request,
                  manager: Dict[str, Any] = Depends(get_current_manager)) -> Dict[str, Any]:
    """管理类接口的权限闸门 (reload / sync / rollback / import).

    rollback 能把产品库倒回任意历史备份, import 能整库替换, reload 会重新嵌入全部产品 (产生调用费用)。必须限定有权限的人。
    """
    if not permissions_of(manager)["can_manage_products"]:
        _audit_deny(request, manager, "DENY_ADMIN_ACCESS",
                    request.url.path, "admin")
        log.warning("越权尝试: %s(role=%s, can_manage_products=0) 访问管理接口 %s",
                    manager.get("manager_id"), manager.get("role"), request.url.path)
        raise HTTPException(status_code=403, detail="该操作需要产品库管理权限")
    return manager


def require_rule_admin(request: Request,
                       manager: Dict[str, Any] = Depends(get_current_manager)
                       ) -> Dict[str, Any]:
    """**合规规则库**的编辑闸门 (新增 / 修改 / 删除 / 恢复默认).

    判定口径只有一个, 在 ``tools/auth.can_edit_rules``: ``role == admin``
    **且**权限位 ``can_manage_rules`` 为 1。
    """
    if not can_edit_rules(manager):
        _audit_deny(request, manager, "DENY_RULE_ADMIN",
                    request.url.path, "rule_admin")
        log.warning("越权尝试: %s(role=%s, can_manage_rules=%s) 试图编辑规则库 %s",
                    manager.get("manager_id"), manager.get("role"),
                    permissions_of(manager)["can_manage_rules"], request.url.path)
        raise HTTPException(status_code=403, detail="该操作需要管理员权限")
    return manager


# 客户数据权限                                                                   #
class CustomerNotFound(HTTPException):
    """客户不存在 / 不属于当前经理 —— **故意用同一个响应**."""

    def __init__(self, user_id: str):
        super().__init__(
            status_code=404,
            # 不区分"不存在"与"不是你的客户": 否则响应本身就成了一个
            # "这个客户号在我们行存在吗" 的探测器。
            detail=f"客户 {user_id} 不存在或不属于当前登录人",
        )


def manager_scope(manager: Dict[str, Any]) -> Optional[str]:
    """当前身份的数据范围: 返回工号 = 只看自己的客户; None = 全部客户
    """
    scope = str(manager.get("customer_scope") or "").strip().lower()
    if scope not in (SCOPE_SELF, SCOPE_ALL):
        scope = SCOPE_ALL if str(manager.get("role") or "") == ROLE_ADMIN else SCOPE_SELF
    if scope == SCOPE_ALL:
        return None
    # 没有工号却要求"只看自己" → 返回一个不可能匹配的值, 而不是空串
    # (空串会让过滤条件退化成"不过滤", 那就是越权)
    return str(manager.get("manager_id") or "").strip() or "\x00__no_manager__"


def load_customer_or_404(state, manager: Dict[str, Any], user_id: str) -> Dict:
    """取客户档案, 并**在取数阶段**完成归属校验。任何按客户号取数据的路由都必须先过这里。"""
    uid = (user_id or "").strip()
    if not uid:
        raise CustomerNotFound(user_id or "")
    profile = state.data_source.get_user_profile(uid)
    if not profile:
        raise CustomerNotFound(uid)
    scope = manager_scope(manager)
    if scope is not None and str(profile.get("manager_id") or "") != scope:
        log.warning("越权访问被拒: %s(role=%s) 试图访问客户 %s (归属 %s)",
                    manager.get("manager_id"), manager.get("role"), uid,
                    profile.get("manager_id"))
        raise CustomerNotFound(uid)
    return profile


def client_ip(request: Request) -> str:
    """客户端 IP — 审计展示 + **登录失败锁定键**的一部分"""
    from tools.audit import client_ip_of
    proxies = None
    try:
        state = getattr(request.app.state, "lc", None)
        cfg = getattr(state, "config", None)
        auth = getattr(cfg, "auth", None)
        if auth is not None:
            proxies = list(getattr(auth, "trusted_proxies", []) or [])
    except Exception:                                # noqa: BLE001 — 取不到就用默认(不采信)
        proxies = None
    return client_ip_of(request, trusted_proxies=proxies)
