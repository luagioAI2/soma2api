"""FreeBuff / CodeBuff CLI 网页认证流程。

认证端点位于 freebuff.com 或 codebuff.com：
1. POST /api/auth/cli/code  → 返回 loginUrl + 轮询参数
2. 浏览器打开 loginUrl → 用户登录
3. GET  /api/auth/cli/status → 轮询直到用户完成登录 → 返回 authToken

参考实现：https://github.com/nyvoradev/freebuff2apiNew/blob/main/tool/get_token.py
"""

from __future__ import annotations

import asyncio
import secrets
import time
import urllib.parse
from typing import Any, Dict, Optional

import httpx
from fastapi import HTTPException

from config import get_freebuff_auth_base_url, get_upstream_timeout_seconds
from .supplier_registry import FREEBUFF

import logging

logger = logging.getLogger(__name__)

# ─── 常量 ────────────────────────────────────────────────────────────────────

POLL_INTERVAL_SECONDS: float = 2.0
POLL_TIMEOUT_SECONDS: float = 5 * 60  # 5 分钟
VERIFY_URL: str = "https://www.codebuff.com/api/v1/freebuff/session"


# ─── 异常 ────────────────────────────────────────────────────────────────────


class FreebuffAuthError(RuntimeError):
    """FreeBuff 认证过程中的通用错误。"""


class FreebuffAuthStartLimitError(FreebuffAuthError):
    """认证启动请求过于频繁。"""


# ─── HTTP 客户端工具 ──────────────────────────────────────────────────────────


def _cli_headers() -> Dict[str, str]:
    """FreeBuff CLI 认证端点所需的请求头。"""
    return {
        "Accept": "application/json",
        "User-Agent": "Bun/1.3.11",
        "Content-Type": "application/json",
    }


# ─── 认证状态存储 ────────────────────────────────────────────────────────────


class FreebuffAuthStateStore:
    """内存中的 FreeBuff 认证状态存储，按系统用户隔离。

    每个用户同时只允许有一个未完成的认证流程。
    """

    def __init__(self) -> None:
        self._states: Dict[str, Dict[str, Any]] = {}

    def start(
        self,
        username: str,
        fingerprint_id: str,
        fingerprint_hash: str,
        expires_at: int,
        login_url: str,
    ) -> Dict[str, Any]:
        """登记一次新的认证状态。"""
        state: Dict[str, Any] = {
            "username": username,
            "fingerprint_id": fingerprint_id,
            "fingerprint_hash": fingerprint_hash,
            "expires_at": expires_at,
            "login_url": login_url,
            "created_at": time.time(),
        }
        self._states[username] = state
        return state

    def get(self, username: str) -> Optional[Dict[str, Any]]:
        """获取指定用户当前的认证状态（若存在且未过期）。"""
        state = self._states.get(username)
        if state is None:
            return None
        # 清理过期状态
        if time.time() > state["expires_at"]:
            self._states.pop(username, None)
            return None
        return state

    def consume(self, username: str) -> Optional[Dict[str, Any]]:
        """消费（取出并删除）指定用户的认证状态。"""
        state = self._states.pop(username, None)
        if state is not None and time.time() > state["expires_at"]:
            return None
        return state


freebuff_auth_state_store = FreebuffAuthStateStore()


# ─── 认证流程 ────────────────────────────────────────────────────────────────


async def start_freebuff_auth(username: str) -> Dict[str, Any]:
    """发起 FreeBuff CLI 认证：请求 auth code 并返回浏览器登录 URL。

    返回::

        {
            "login_url": "https://freebuff.com/...",
            "fingerprint_id": "fb-...",
            "expires_at": 1234567890,
        }
    """
    fingerprint_id = f"fb-{secrets.token_hex(8)}"
    code_url = f"{get_freebuff_auth_base_url()}/api/auth/cli/code"

    logger.info("开始 FreeBuff 认证流程，fingerprint_id=%s", fingerprint_id)
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(get_upstream_timeout_seconds()),
        verify=False,
        trust_env=False,
    ) as client:
        try:
            response = await client.post(
                code_url,
                json={"fingerprintId": fingerprint_id},
                headers=_cli_headers(),
            )
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 429:
                raise FreebuffAuthStartLimitError(
                    "认证请求过于频繁，请稍后再试"
                ) from exc
            raise FreebuffAuthError(
                f"FreeBuff auth code 请求失败: HTTP {exc.response.status_code}"
            ) from exc
        except httpx.RequestError as exc:
            raise FreebuffAuthError(
                f"FreeBuff auth code 网络错误: {exc}"
            ) from exc

        data: Dict[str, Any] = response.json()
        login_url = data.get("loginUrl", "")
        fingerprint_hash = data.get("fingerprintHash", "")
        expires_at = data.get("expiresAt", int(time.time()) + 300)

        if not login_url or not fingerprint_hash:
            raise FreebuffAuthError(
                f"FreeBuff auth code 响应格式异常: {data}"
            )

        # 安全校验：login_url 必须是同源 HTTP(S) 绝对 URL
        from .codebuddy_oauth import is_safe_external_auth_url

        if not is_safe_external_auth_url(login_url):
            raise FreebuffAuthError(
                f"FreeBuff 返回的登录 URL 不安全: {login_url}"
            )

        freebuff_auth_state_store.start(
            username=username,
            fingerprint_id=fingerprint_id,
            fingerprint_hash=fingerprint_hash,
            expires_at=expires_at,
            login_url=login_url,
        )

        return {
            "login_url": login_url,
            "fingerprint_id": fingerprint_id,
            "expires_at": expires_at,
        }


async def poll_freebuff_auth_status(
    username: str,
) -> Optional[Dict[str, Any]]:
    """轮询一次 FreeBuff 认证状态。

    返回 ``{"user": {...}, "token": "..."}`` 若登录已完成，否则 ``None``（仍在等待）。
    超时后也返回 ``None``。
    """
    state = freebuff_auth_state_store.get(username)
    if state is None:
        return None

    status_url = f"{get_freebuff_auth_base_url()}/api/auth/cli/status"
    qs = urllib.parse.urlencode(
        {
            "fingerprintId": state["fingerprint_id"],
            "fingerprintHash": state["fingerprint_hash"],
            "expiresAt": str(state["expires_at"]),
        }
    )
    url = f"{status_url}?{qs}"

    async with httpx.AsyncClient(
        timeout=httpx.Timeout(15.0),
        verify=False,
        trust_env=False,
    ) as client:
        try:
            response = await client.get(url, headers=_cli_headers())
            if response.status_code == 401:
                return None
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            logger.warning(
                "FreeBuff status 轮询 HTTP %s", exc.response.status_code
            )
            return None
        except httpx.RequestError as exc:
            logger.warning("FreeBuff status 轮询网络错误: %s", exc)
            return None

        data: Dict[str, Any] = response.json()
        user = data.get("user")
        if user and user.get("authToken"):
            # 验证 token
            ok = await _verify_freebuff_token(user["authToken"])
            if not ok:
                logger.warning("FreeBuff authToken 验证失败，拒绝使用")
                return None

            freebuff_auth_state_store.consume(username)
            return {
                "user": user,
                "token": user["authToken"],
            }

    return None


async def _verify_freebuff_token(token: str) -> bool:
    """用 codebuff.com 验证 freebuff token 是否有效。"""
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(15.0),
        verify=False,
        trust_env=False,
    ) as client:
        try:
            response = await client.get(
                VERIFY_URL,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "*/*",
                    "User-Agent": "Bun/1.3.11",
                },
            )
            return response.status_code not in (401, 403)
        except httpx.RequestError:
            return False


async def save_freebuff_token(
    token: str,
    user_data: Dict[str, Any],
    owner_user: Any,
) -> bool:
    """将 FreeBuff 认证获得的 token 保存为凭证。"""
    from .codebuddy_token_manager import get_token_manager_for_user

    user_id = user_data.get("id") or user_data.get("email") or "freebuff_user"

    credential_data: Dict[str, Any] = {
        "bearer_token": token,
        "user_id": user_id,
        "supplier": FREEBUFF,
        "auth_source": "oauth",
        "token_type": "Bearer",
        "scope": "freebuff",
        "created_at": int(time.time()),
        "user_info": {
            "email": user_data.get("email"),
            "name": user_data.get("name"),
            "id": user_data.get("id"),
        },
    }

    token_manager = get_token_manager_for_user(owner_user)
    filename = f"freebuff_{user_id}_{secrets.token_hex(4)}.json"
    success = token_manager.add_credential_with_data(
        credential_data=credential_data,
        filename=filename,
    )
    if success:
        logger.info("成功保存 FreeBuff token，用户: %s，文件: %s", user_id, filename)
    else:
        logger.error("保存 FreeBuff token 失败，用户: %s", user_id)
    return success


def consume_freebuff_auth_state(username: str) -> Optional[Dict[str, Any]]:
    """消费（取出并删除）指定用户的 FreeBuff 认证状态。"""
    return freebuff_auth_state_store.consume(username)
