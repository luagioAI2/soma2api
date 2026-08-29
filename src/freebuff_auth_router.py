"""FreeBuff 认证路由。

与 CodeBuddy OAuth 类似，提供「开始认证 → 轮询 → 保存凭证」的三步流程，
但流程更简单：无需 state 管理、无需账号列表/切换、无企业上下文。

前端可在凭证管理页展示"FreeBuff 开始认证"按钮。
"""

from __future__ import annotations

import logging
from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException

from .auth_router import require_session_user
from .auth_types import AuthenticatedUser
from .freebuff_auth import (
    FreebuffAuthError,
    FreebuffAuthStartLimitError,
    consume_freebuff_auth_state,
    poll_freebuff_auth_status,
    save_freebuff_token,
    start_freebuff_auth,
)
from .private_response import PrivateNoStoreRoute

logger = logging.getLogger(__name__)
router = APIRouter(route_class=PrivateNoStoreRoute)


@router.post("/auth/freebuff/start")
async def start_freebuff_auth_route(
    _user: AuthenticatedUser = Depends(require_session_user),
) -> Dict[str, Any]:
    """发起 FreeBuff 认证，返回浏览器登录 URL 与轮询元数据。"""
    try:
        result = await start_freebuff_auth(_user.username)
    except FreebuffAuthStartLimitError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except FreebuffAuthError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"FreeBuff 认证启动失败: {exc}",
        ) from exc
    return result


@router.post("/auth/freebuff/poll")
async def poll_freebuff_auth_route(
    _user: AuthenticatedUser = Depends(require_session_user),
) -> Dict[str, Any]:
    """轮询 FreeBuff 认证状态。

    返回::

        {"completed": false}            # 仍在等待
        {"completed": true, "user": {...}}  # 认证完成，凭证已保存
    """
    result = await poll_freebuff_auth_status(_user.username)
    if result is None:
        return {"completed": False}

    token = result["token"]
    user = result["user"]
    success = await save_freebuff_token(token, user, _user)
    if not success:
        raise HTTPException(status_code=500, detail="FreeBuff 凭证保存失败")
    return {"completed": True, "user": user}


@router.post("/auth/freebuff/cancel")
async def cancel_freebuff_auth_route(
    _user: AuthenticatedUser = Depends(require_session_user),
) -> Dict[str, Any]:
    """取消当前进行中的 FreeBuff 认证流程。"""
    consume_freebuff_auth_state(_user.username)
    return {"cancelled": True}
