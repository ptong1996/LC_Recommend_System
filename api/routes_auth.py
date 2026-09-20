# _*_ coding : utf-8 _*_
"""登录 / 登出 / 当前身份 / 改口令.

这是 v0.9.0 新增的**唯一公开写接口**, 所以它自己必须防爆破:
    · 口令比对用 PBKDF2 + 常数时间比较;
    · 连续失败按 (工号+IP) 锁定 (``tools.auth.LoginThrottle``);
    · 失败响应**不区分**"工号不存在"与"口令错" —— 否则接口变成工号枚举器;
    · 成功/失败都写日志 (含 IP), 供安全审计追溯。

token 的两条出口
    · **HttpOnly Cookie** (``SameSite=Strict``) —— 浏览器用, XSS 偷不走;
    · **响应体里的 token** —— 命令行/联调/自动化用 ``Authorization: Bearer``。
    前端只用 Cookie, 不把 token 落到 localStorage。
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from api.deps import client_ip, get_authenticator, get_current_manager
from tools.auth import check_password_strength

log = logging.getLogger("lc_recommend_system.api.auth")

router = APIRouter(prefix="/auth", tags=["auth"])


def _audit(request: Request, manager, action: str, target: str = "",
           detail=None, ok: bool = True) -> None:
    """登录相关操作留痕 — 失败只告警, 绝不阻塞业务 (操作本身已成功/已拒绝)."""
    state = getattr(request.app.state, "lc", None)
    audit = getattr(state, "audit", None) if state is not None else None
    if audit is None:
        return
    try:
        audit.record(manager, action, target=target, detail=detail,
                     client_ip=client_ip(request), ok=ok)
    except Exception:                                        # noqa: BLE001
        log.exception("登录审计异常 (已忽略)")


class LoginRequest(BaseModel):
    manager_id: str = Field(..., description="理财经理工号")
    password: str = Field(..., description="口令")


class ChangePasswordRequest(BaseModel):
    old_password: str = Field(..., description="原口令")
    new_password: str = Field(..., description="新口令")


def _cookie_kwargs(cfg) -> dict:
    return {
        "key": getattr(cfg, "cookie_name", "lc_sid") or "lc_sid",
        "httponly": True,                 # JS 读不到 → XSS 偷不走
        "samesite": "strict",             # 跨站请求带不上 → 挡 CSRF
        "secure": bool(getattr(cfg, "cookie_secure", False)),
        "path": "/",
    }


def _set_session_cookie(response: Response, cfg, token: str) -> None:
    max_age = int(max(60.0, float(getattr(cfg, "token_ttl_hours", 12.0)) * 3600))
    response.set_cookie(value=token, max_age=max_age, **_cookie_kwargs(cfg))


def _clear_session_cookie(response: Response, cfg) -> None:
    kwargs = _cookie_kwargs(cfg)
    kwargs.pop("max_age", None)
    response.delete_cookie(**kwargs)


@router.post("/login")
def login(req: LoginRequest, request: Request, response: Response):
    """登录 — 成功后写入 HttpOnly 会话 Cookie, 并在响应体里回带 token."""
    auth = get_authenticator(request)
    if auth is None or not getattr(auth, "enabled", True):
        raise HTTPException(status_code=503,
                            detail="服务端未启用登录认证 (LC_AUTH_ENABLED=0), 无需登录")
    ip = client_ip(request)
    result = auth.login(req.manager_id, req.password, ip=ip)
    if not result.ok:
        _audit(request, {"manager_id": req.manager_id or ""}, "LOGIN_FAILED",
               target=req.manager_id or "",
               detail={"reason": result.reason,
                       "locked_seconds": int(result.locked_seconds or 0)},
               ok=False)
        # 429 而不是 401: 语义是"被限流了", 前端据此提示"稍后再试"而不是"口令错"
        code = 429 if result.locked_seconds else 401
        raise HTTPException(status_code=code, detail=result.reason,
                            headers={"Retry-After": str(result.locked_seconds)}
                            if result.locked_seconds else None)
    _audit(request, result.manager, "LOGIN",
           target=result.manager.get("manager_id") or req.manager_id or "",
           detail={"via": "password"}, ok=True)
    cfg = request.app.state.lc.config.auth
    _set_session_cookie(response, cfg, result.token)
    return {
        "ok": True,
        "manager": result.manager,
        # 浏览器不用它 (走 Cookie), 但脚本/联调需要 → 一并给出
        "token": result.token,
        "expires_at": result.expires_at,
        "permissions": _permissions(result.manager),
    }


@router.post("/logout")
def logout(request: Request, response: Response):
    """登出 — 撤销当前 token (jti 拉黑) 并清除 Cookie."""
    auth = get_authenticator(request)
    cfg = request.app.state.lc.config.auth
    token = ""
    try:
        from api.deps import _extract_token
        token = _extract_token(request)
    except Exception:                                        # noqa: BLE001
        token = ""
    manager = None
    if auth is not None and token:
        try:
            payload = auth.codec.verify(token)
            manager = auth.resolve(token)
            auth.logout(payload)
        except Exception:                                    # noqa: BLE001
            pass          # 已过期/已撤销的 token 再登出一次不算错误
    mid = (manager or {}).get("manager_id") or ""
    _audit(request, manager or {"manager_id": mid}, "LOGOUT",
           target=mid, detail={"had_token": bool(token)}, ok=True)
    _clear_session_cookie(response, cfg)
    return {"ok": True}


@router.get("/me")
def me(request: Request,
       manager: dict = Depends(get_current_manager)):
    """当前登录身份 + 数据范围 — 前端启动时用它判断"要不要显示登录页"."""
    cfg = request.app.state.lc.config.auth
    return {
        "ok": True,
        "manager": manager,
        "permissions": _permissions(manager),
        "session": {
            "cookie_name": cfg.cookie_name,
            "cookie_secure": cfg.cookie_secure,
            "ttl_hours": cfg.token_ttl_hours,
        },
    }


@router.post("/password")
def change_password(req: ChangePasswordRequest, request: Request,
                    response: Response,
                    manager: dict = Depends(get_current_manager)):
    """改口令 — 成功后该账号的**所有旧 token 立即失效** (token 里带口令指纹)."""
    auth = get_authenticator(request)
    if auth is None or not getattr(auth, "enabled", True):
        raise HTTPException(status_code=503, detail="服务端未启用登录认证")
    err = check_password_strength(req.new_password)
    if err:
        raise HTTPException(status_code=400, detail=err)
    result = auth.change_password(manager["manager_id"],
                                  req.old_password, req.new_password)
    mid = manager.get("manager_id") or ""
    if not result.ok:
        _audit(request, manager, "CHANGE_PASSWORD",
               target=mid, detail={"reason": result.reason}, ok=False)
        raise HTTPException(status_code=400, detail=result.reason)
    _audit(request, manager, "CHANGE_PASSWORD",
           target=mid, detail={"strength_ok": not bool(err)}, ok=True)
    _clear_session_cookie(response, request.app.state.lc.config.auth)
    return {"ok": True, "detail": result.reason}


def _permissions(manager: dict) -> dict:
    """当前身份的权限位 —— 前端按钮显隐 / 提示文案都读它.

    v0.9.1 起**直接回账号表里的权限位** (``tools.auth.permissions_of``), 不再按
    role 推: role 只是建号时的模板, 建完可以单独调整。
    前端隐藏**只是体验**, 真正的拦截在 ``api/deps.py``。
    """
    from tools.auth import permissions_of
    return permissions_of(manager)
