"""Freebuff API 客户端。

封装与 freebuff 上游 API 的全部 HTTP 交互，包括：
- 会话管理（创建、获取、删除）
- Agent 运行管理（启动、记录步骤、完成）
- 聊天流式 SSE 事件
- 额度探测
- 统一的错误处理
"""
import asyncio
import logging
import time
import uuid
from typing import Any, AsyncIterator, Optional
from urllib.parse import urlparse

import httpx

logger = logging.getLogger(__name__)

# 请求 User-Agent 常量
CODEBUFF_JSON_USER_AGENT = "Bun/1.3.11"
CHAT_COMPLETIONS_USER_AGENT = (
    "ai-sdk/openai-compatible/0.0.0-test/codebuff "
    "ai-sdk/provider-utils/3.0.25 runtime/browser"
)
CODEBUFF_ACCEPT_ENCODING = "gzip, deflate"


class FreebuffError(RuntimeError):
    """Freebuff API 错误基类。"""

    def __init__(self, message: str, status_code: int = 502) -> None:
        """初始化错误。

        Args:
            message: 错误消息。
            status_code: HTTP 状态码。
        """
        super().__init__(message)
        self.status_code = status_code


class FreebuffSessionError(FreebuffError):
    """Freebuff 会话相关错误。"""
    pass


class FreebuffRateLimitError(FreebuffError):
    """Freebuff 频率限制错误。"""
    pass


class FreebuffAuthError(FreebuffError):
    """Freebuff 认证错误。"""
    pass


class FreebuffAPIError(FreebuffError):
    """Freebuff API 通用错误。"""
    pass


class FreebuffNetworkError(FreebuffError):
    """Freebuff 网络错误。"""
    pass


class FreebuffSession:
    """Freebuff 会话数据类。"""

    def __init__(
        self,
        instance_id: str,
        model: str,
        expires_at: str | None = None,
        remaining_ms: int | None = None,
    ) -> None:
        """初始化会话。

        Args:
            instance_id: 会话实例 ID。
            model: 模型名称。
            expires_at: 过期时间（ISO 格式）。
            remaining_ms: 剩余毫秒数。
        """
        self.instance_id = instance_id
        self.model = model
        self.expires_at = expires_at
        self.remaining_ms = remaining_ms

    @property
    def is_fresh(self) -> bool:
        """检查会话是否仍然有效（剩余时间 > 60 秒）。"""
        return self.remaining_ms is None or self.remaining_ms > 60_000


class FreebuffAPIClient:
    """Freebuff API 客户端。

    封装与 freebuff 上游 API 的全部 HTTP 交互。
    """

    def __init__(
        self,
        api_base_url: str,
        timeout: float,
        proxy_url: str | None = None,
    ) -> None:
        """初始化客户端。

        Args:
            api_base_url: Freebuff API 基础 URL（如 "https://www.codebuff.com"）。
            timeout: 请求超时时间（秒）。
            proxy_url: 代理 URL（可选）。
        """
        self.api_base_url = api_base_url.rstrip("/")
        self.timeout = timeout
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout, read=None),
            follow_redirects=True,
            proxy=proxy_url,
            trust_env=False,  # 避免 SOCKS 代理破坏启动
        )

    async def aclose(self) -> None:
        """关闭 HTTP 客户端。"""
        await self._client.aclose()

    def _headers(
        self,
        *,
        json_body: bool = False,
        user_agent: str = CODEBUFF_JSON_USER_AGENT,
        require_auth: bool = True,
        token: str | None = None,
        extra: dict[str, str] | None = None,
    ) -> dict[str, str]:
        """构建请求头。

        Args:
            json_body: 是否为 JSON 请求体（自动添加 Content-Type）。
            user_agent: User-Agent 字符串。
            require_auth: 是否需要 Authorization 头。
            token: Bearer token（可选，若未提供则不添加 Authorization）。
            extra: 额外的请求头。

        Returns:
            请求头字典。
        """
        headers = {
            "Accept": "*/*",
            "Accept-Encoding": CODEBUFF_ACCEPT_ENCODING,
            "Connection": "keep-alive",
            "Host": _host_header(self.api_base_url),
            "User-Agent": user_agent,
        }
        if require_auth and token:
            headers["Authorization"] = f"Bearer {token}"
        if json_body:
            headers["Content-Type"] = "application/json"
        if extra:
            headers.update(extra)
        return headers

    async def _json(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        token: str | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """发送 JSON 请求并返回响应。

        Args:
            method: HTTP 方法。
            path: API 路径（相对于 api_base_url）。
            body: 请求体（可选）。
            headers: 自定义请求头（可选）。
            token: Bearer token（可选）。
            extra_headers: 追加请求头（可选），会覆盖默认头。

        Returns:
            响应 JSON 数据。

        Raises:
            FreebuffError: 请求失败时抛出。
        """
        url = f"{self.api_base_url}{path}"
        request_headers = headers or self._headers(json_body=body is not None, token=token)
        if extra_headers:
            request_headers = {**request_headers, **extra_headers}

        try:
            response = await self._client.request(
                method,
                url,
                json=body,
                headers=request_headers,
            )
        except httpx.RequestError as error:
            raise _network_error(method, url, error) from error

        if response.status_code >= 400:
            raise _upstream_error(response)

        if not response.content:
            return {}
        return response.json()

    async def create_session(
        self,
        model: str,
        token: str,
    ) -> FreebuffSession:
        """创建 freebuff 会话。

        Args:
            model: 模型名称。
            token: Bearer token。

        Returns:
            创建的 FreebuffSession 实例。

        Raises:
            FreebuffSessionError: 会话创建失败。
        """
        logger.info("创建 freebuff 会话，请求模型: %s", model)
        data = await self._json(
            "POST",
            "/api/v1/freebuff/session",
            token=token,
            extra_headers={"x-freebuff-model": model},
        )

        if data.get("status") == "queued":
            return await self._wait_for_active_session(data, model, token)

        return self._session_from_data(data, model)

    async def _wait_for_active_session(
        self,
        data: dict[str, Any],
        model: str,
        token: str,
    ) -> FreebuffSession:
        """等待排队中的会话变为活跃状态。

        Args:
            data: 初始会话数据。
            model: 模型名称。
            token: Bearer token。

        Returns:
            活跃的 FreebuffSession 实例。

        Raises:
            FreebuffSessionError: 等待超时或会话失败。
        """
        instance_id = data.get("instanceId")
        if not instance_id:
            raise FreebuffSessionError(f"Freebuff 排队会话缺少 instance_id: {data}")

        deadline = time.monotonic() + self.timeout
        attempts = 0
        while data.get("status") == "queued":
            logger.info(
                "freebuff 会话排队中，模型: %s, 实例ID: %s, 位置: %s, 预计等待: %s",
                model,
                instance_id,
                data.get("position"),
                data.get("estimatedWaitMs"),
            )
            if time.monotonic() >= deadline:
                raise FreebuffSessionError(
                    f"Freebuff 会话等待超时: {data}"
                )
            if attempts:
                await asyncio.sleep(_queue_poll_delay(data.get("estimatedWaitMs")))
            data = await self.get_session(instance_id, token)
            attempts += 1

        return self._session_from_data(data, model, instance_id=instance_id)

    def _session_from_data(
        self,
        data: dict[str, Any],
        model: str,
        instance_id: str | None = None,
    ) -> FreebuffSession:
        """从 API 响应数据构建 FreebuffSession。

        Args:
            data: API 响应数据。
            model: 模型名称。
            instance_id: 实例 ID（可选）。

        Returns:
            FreebuffSession 实例。

        Raises:
            FreebuffSessionError: 会话状态无效。
        """
        resolved_instance_id = data.get("instanceId") or instance_id
        if data.get("status") != "active" or not resolved_instance_id:
            raise FreebuffSessionError(f"Freebuff 会话状态无效: {data}")
        return FreebuffSession(
            instance_id=resolved_instance_id,
            model=data.get("model") or model,
            expires_at=data.get("expiresAt"),
            remaining_ms=data.get("remainingMs"),
        )

    async def get_session(
        self,
        instance_id: str | None = None,
        token: str | None = None,
    ) -> dict[str, Any]:
        """获取会话信息。

        Args:
            instance_id: 实例 ID（可选，若未提供则获取当前会话）。
            token: Bearer token（可选）。

        Returns:
            会话信息字典。
        """
        headers_extra = {}
        if instance_id:
            headers_extra["x-freebuff-instance-id"] = instance_id
        return await self._json(
            "GET",
            "/api/v1/freebuff/session",
            token=token,
            extra_headers=headers_extra,
        )

    async def delete_session(self, token: str) -> None:
        """删除当前会话。

        Args:
            token: Bearer token。
        """
        await self._json(
            "DELETE",
            "/api/v1/freebuff/session",
            token=token,
        )
        logger.info("已删除当前 freebuff 会话")

    async def start_run(
        self,
        agent_id: str,
        token: str,
        ancestor_run_ids: list[str] | None = None,
    ) -> str:
        """启动 agent 运行。

        Args:
            agent_id: Agent ID。
            token: Bearer token。
            ancestor_run_ids: 祖先运行 ID 列表（可选）。

        Returns:
            run_id 字符串。

        Raises:
            FreebuffAPIError: 启动失败。
        """
        data = await self._json(
            "POST",
            "/api/v1/agent-runs",
            token=token,
            body={
                "action": "START",
                "agentId": agent_id,
                "ancestorRunIds": ancestor_run_ids or [],
            },
        )
        run_id = data.get("runId")
        if not run_id:
            raise FreebuffAPIError(f"Codebuff run id 缺失: {data}")
        logger.info(
            "agent 运行已启动，agent_id=%s, run_id=%s, 祖先=%s",
            agent_id,
            run_id,
            ancestor_run_ids or [],
        )
        return run_id

    async def record_run_step(
        self,
        run_id: str,
        *,
        step_number: int,
        message_id: str | None,
        start_time: str,
        child_run_ids: list[str] | None = None,
        token: str,
    ) -> None:
        """记录运行步骤。

        Args:
            run_id: 运行 ID。
            step_number: 步骤编号。
            message_id: 消息 ID。
            start_time: 开始时间（ISO 格式）。
            child_run_ids: 子运行 ID 列表（可选）。
            token: Bearer token。
        """
        await self._json(
            "POST",
            f"/api/v1/agent-runs/{run_id}/steps",
            token=token,
            body={
                "stepNumber": step_number,
                "credits": 0,
                "childRunIds": child_run_ids or [],
                "messageId": message_id,
                "status": "completed",
                "startTime": start_time,
            },
        )
        logger.info(
            "agent 运行步骤已记录，run_id=%s, step=%s, message_id=%s, children=%s",
            run_id,
            step_number,
            message_id,
            child_run_ids or [],
        )

    async def finish_run(
        self,
        run_id: str,
        *,
        total_steps: int,
        token: str,
    ) -> None:
        """完成运行。

        Args:
            run_id: 运行 ID。
            total_steps: 总步骤数。
            token: Bearer token。
        """
        await self._json(
            "POST",
            "/api/v1/agent-runs",
            token=token,
            body={
                "action": "FINISH",
                "runId": run_id,
                "status": "completed",
                "totalSteps": total_steps,
                "directCredits": 0,
                "totalCredits": 0,
            },
        )
        logger.info("agent 运行已完成，run_id=%s, total_steps=%s", run_id, total_steps)

    async def chat_events(
        self,
        payload: dict[str, Any],
        token: str,
    ) -> AsyncIterator[str]:
        """发送聊天请求并返回 SSE 事件流。

        Args:
            payload: 请求体。
            token: Bearer token。

        Yields:
            SSE 行字符串。

        Raises:
            FreebuffAPIError: 请求失败。
            FreebuffNetworkError: 网络错误。
        """
        url = f"{self.api_base_url}/api/v1/chat/completions"
        request_headers = self._headers(
            json_body=True,
            user_agent=CHAT_COMPLETIONS_USER_AGENT,
            token=token,
        )

        try:
            async with self._client.stream(
                "POST",
                url,
                json=payload,
                headers=request_headers,
            ) as response:
                if response.status_code >= 400:
                    text = await response.aread()
                    raise _upstream_error(
                        response,
                        body=text,
                        prefix="Freebuff chat failed",
                    )
                async for line in response.aiter_lines():
                    yield line
        except httpx.RequestError as error:
            raise _network_error("POST", url, error) from error

    async def fetch_quota(self, token: str) -> dict[str, Any]:
        """探测额度信息。

        Args:
            token: Bearer token。

        Returns:
            额度信息字典。
        """
        headers_extra = {"x-freebuff-include-unused-rate-limits": "1"}
        return await self._json(
            "GET",
            "/api/v1/freebuff/session",
            token=token,
            extra_headers=headers_extra,
        )


def _host_header(url: str) -> str:
    """从 URL 提取 Host 头值。

    Args:
        url: 完整 URL。

    Returns:
        Host 头值。
    """
    parsed = urlparse(url)
    return parsed.netloc or "www.codebuff.com"


def _queue_poll_delay(estimated_wait_ms: Any) -> float:
    """计算排队轮询延迟。

    Args:
        estimated_wait_ms: 预计等待毫秒数。

    Returns:
        延迟秒数（0.25 ~ 2.0）。
    """
    if isinstance(estimated_wait_ms, int | float) and estimated_wait_ms > 0:
        return min(max(float(estimated_wait_ms) / 1000.0, 0.25), 2.0)
    return 0.25


def _network_error(method: str, url: str, error: httpx.RequestError) -> FreebuffNetworkError:
    """构建网络错误。

    Args:
        method: HTTP 方法。
        url: 请求 URL。
        error: httpx 错误。

    Returns:
        FreebuffNetworkError 实例。
    """
    detail = str(error).strip()
    suffix = f": {detail}" if detail else ""
    return FreebuffNetworkError(
        f"Freebuff 请求失败: {method} {url} 网络错误 "
        f"({type(error).__name__}){suffix}",
        502,
    )


def _upstream_error(
    response: httpx.Response,
    *,
    body: bytes | None = None,
    prefix: str = "Freebuff request failed",
) -> FreebuffAPIError:
    """构建上游错误。

    Args:
        response: httpx 响应。
        body: 响应体字节（可选）。
        prefix: 错误消息前缀。

    Returns:
        FreebuffAPIError 实例。
    """
    raw_text = (
        body.decode("utf-8", errors="replace")
        if body is not None
        else response.text
    )
    text = raw_text[:500]

    # 特殊处理 409 错误
    if response.status_code == 409:
        try:
            data = (
                response.json()
                if body is None
                else httpx.Response(
                    response.status_code,
                    content=body,
                    headers=response.headers,
                ).json()
            )
        except ValueError:
            data = {}
        if data.get("error") == "session_model_mismatch":
            upstream_message = data.get("message") or text
            return FreebuffAPIError(
                f"Freebuff 409 session_model_mismatch: {upstream_message}",
                409,
            )

    # 根据状态码分类错误
    if response.status_code == 401:
        return FreebuffAuthError(
            f"Freebuff 认证失败: {response.status_code} {text}",
            401,
        )
    if response.status_code == 403 and "banned" in text:
        return FreebuffAPIError(
            "FreeBuff 账号已被上游封禁（banned）。请在管理后台删除该凭证后，"
            "重新用新的 FreeBuff 账号走「开始认证」流程。",
            403,
        )
    if response.status_code == 429:
        return FreebuffRateLimitError(
            f"Freebuff 频率限制: {response.status_code} {text}",
            429,
        )

    return FreebuffAPIError(
        f"{prefix}: {response.status_code} {text}",
        502,
    )