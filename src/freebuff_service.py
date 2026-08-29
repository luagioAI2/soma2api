"""freebuff 上游聊天服务。

freebuff 的一次聊天需要先建立会话、开启 agent run，再发出 chat 流式请求，
最后补记步骤并结束 run。本模块负责编排这一生命周期，并把上游 SSE 转成与
codebuddy 路径完全一致的 OpenAI 兼容输出，从而复用同一套流式中转与统计。
"""
import asyncio
import logging
import time
import uuid
from typing import Any, AsyncIterator, Dict, Optional

from fastapi.responses import StreamingResponse

from .freebuff_api_client import FreebuffAPIClient, FreebuffError, FreebuffSession
from .freebuff_chat import build_upstream_payload, sanitize_stream_chunk
from .freebuff_models import resolve_model
from .openai_compat import (
    CompletionResponseContext,
    ToolCallIndexState,
    add_openai_tool_call_indexes,
    normalize_openai_stream_chunk_envelope,
)
from .sse import SSE_DONE, format_sse_done, format_sse_event, parse_sse_event
from .stream_service import (
    SSE_HEADERS,
    OpenAIStreamNormalizer,
    StreamResponseAggregator,
    UpstreamAPIError,
)

logger = logging.getLogger(__name__)

# freebuff 会话建立后至少还能用多久（毫秒）才值得复用。
_SESSION_REUSE_THRESHOLD_MS = 60_000


class FreebuffStreamService:
    """编排 freebuff 生命周期，并输出 OpenAI 兼容响应。"""

    def __init__(
            self,
            client: FreebuffAPIClient,
            *,
            observer: Optional[Any] = None,
            first_chunk_timeout: float = 310.0,
    ):
        self.client = client
        self.observer = observer
        self.first_chunk_timeout = first_chunk_timeout

    def _observe_error(self, error_type: str, status_code: int = 500) -> None:
        if self.observer is None:
            return
        method = getattr(self.observer, "mark_failure", None)
        if callable(method):
            method(error_type, status_code)

    def _create_response_context(
            self,
            payload: Dict[str, Any],
            response_model: Optional[str],
    ) -> CompletionResponseContext:
        return CompletionResponseContext(
            response_id=f"chatcmpl-{uuid.uuid4().hex}",
            created=int(time.time()),
            model=response_model or payload.get("model") or "",
        )

    async def _resolve_upstream_model(self, payload: Dict[str, Any]) -> str:
        """把请求模型名解析成 freebuff 的上游模型 ID。"""
        requested = payload.get("model")
        try:
            return resolve_model(requested).upstream_id
        except Exception as error:
            logger.error("freebuff 模型解析失败: %s", error)
            raise UpstreamAPIError(
                status_code=400,
                message=f"freebuff unsupported model: {requested}",
                error_type="invalid_request_error",
            ) from error

    async def _open_session(self, model: FreebuffSession, token: str):
        """建立 freebuff 会话。"""
        try:
            return await self.client.create_session(model, token)
        except FreebuffError as error:
            self._observe_error("freebuff_session_error", error.status_code)
            raise UpstreamAPIError(
                status_code=error.status_code,
                message=f"freebuff session failed: {error}",
                error_type="upstream_error",
            ) from error

    async def _prepare_run(self, upstream_model_id: str, token: str) -> str:
        """开启 agent run，返回 run_id。"""
        agent_id = resolve_model(upstream_model_id).agent_id
        try:
            return await self.client.start_run(agent_id, token)
        except FreebuffError as error:
            self._observe_error("freebuff_run_error", error.status_code)
            raise UpstreamAPIError(
                status_code=error.status_code,
                message=f"freebuff agent run failed: {error}",
                error_type="upstream_error",
            ) from error

    async def _iter_upstream_chunks(
            self,
            payload: Dict[str, Any],
            token: str,
    ) -> AsyncIterator[Dict[str, Any]]:
        """迭代上游 SSE 行，产出已解析的 chunk 或 SSE_DONE。"""
        async for line in self.client.chat_events(payload, token):
            if not line:
                continue
            try:
                event = parse_sse_event(line)
            except ValueError:
                continue
            if event is SSE_DONE:
                return
            if isinstance(event, dict):
                yield event

    async def _finalize_run(self, run_id: str, token: str, message_id: Optional[str]) -> None:
        """补记步骤并结束 run；失败只记录日志，不影响已产出的回答。"""
        start_time = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
        try:
            await self.client.record_run_step(
                run_id,
                step_number=1,
                message_id=message_id,
                start_time=start_time,
                token=token,
            )
            await self.client.finish_run(run_id, total_steps=1, token=token)
        except FreebuffError as error:
            logger.warning("freebuff run 收尾失败 run_id=%s: %s", run_id, error)

    async def handle_stream_response(
            self,
            payload: Dict[str, Any],
            bearer_token: str,
            *,
            response_model: Optional[str] = None,
    ) -> StreamingResponse:
        """以 SSE 流式返回 freebuff 回答。"""
        context = self._create_response_context(payload, response_model)
        upstream_model_id = await self._resolve_upstream_model(payload)

        async def stream_core():
            model = resolve_model(upstream_model_id)
            session = await self._open_session(model.session_id, bearer_token)
            run_id = await self._prepare_run(upstream_model_id, bearer_token)
            upstream_payload = build_upstream_payload(
                payload,
                session_instance_id=session.instance_id,
                run_id=run_id,
                client_id=uuid.uuid4().hex[:11],
                upstream_model_id=upstream_model_id,
            )

            normalizer = OpenAIStreamNormalizer()
            tool_call_index_state = ToolCallIndexState()
            finish_reason_seen = False
            last_message_id: Optional[str] = None

            try:
                async for chunk in self._iter_upstream_chunks(upstream_payload, bearer_token):
                    cleaned = sanitize_stream_chunk(chunk)
                    if cleaned is None:
                        continue
                    last_message_id = cleaned.get("id") or last_message_id
                    event = _event_from_chunk(cleaned)
                    if event.finish_reason is not None:
                        finish_reason_seen = True
                    converted = add_openai_tool_call_indexes(event, tool_call_index_state)
                    converted = normalize_openai_stream_chunk_envelope(converted, context)
                    for outgoing in normalizer.normalize(converted):
                        yield format_sse_event(outgoing)
            finally:
                await self._finalize_run(run_id, bearer_token, last_message_id)

            if not finish_reason_seen:
                raise UpstreamAPIError(
                    status_code=502,
                    message="freebuff stream ended without finish reason",
                    error_type="upstream_error",
                )
            yield format_sse_done()

        async def response_body():
            generator = stream_core()
            try:
                try:
                    first_chunk = await asyncio.wait_for(
                        anext(generator),
                        timeout=self.first_chunk_timeout,
                    )
                    yield first_chunk
                except TimeoutError:
                    self._observe_error("upstream_timeout", 504)
                    yield format_sse_event(
                        {"error": {"message": "freebuff first chunk timeout", "type": "upstream_timeout"}}
                    )
                    return
                except UpstreamAPIError as error:
                    self._observe_error(error.error["type"], error.status_code)
                    yield format_sse_event({"error": error.error})
                    return
                except FreebuffError as error:
                    self._observe_error("upstream_error", error.status_code)
                    yield format_sse_event(
                        {"error": {"message": str(error), "type": "upstream_error"}}
                    )
                    return
                async for chunk in generator:
                    yield chunk
            finally:
                await generator.aclose()
                await self.client.aclose()

        return StreamingResponse(
            response_body(),
            media_type="text/event-stream",
            headers=SSE_HEADERS,
        )

    async def handle_non_stream_response(
            self,
            payload: Dict[str, Any],
            bearer_token: str,
            *,
            response_model: Optional[str] = None,
    ) -> Dict[str, Any]:
        """聚合 freebuff 流式回答，返回 OpenAI 非流式响应。"""
        context = self._create_response_context(payload, response_model)
        upstream_model_id = await self._resolve_upstream_model(payload)
        model = resolve_model(upstream_model_id)

        session = await self._open_session(model.session_id, bearer_token)
        run_id = await self._prepare_run(upstream_model_id, bearer_token)
        upstream_payload = build_upstream_payload(
            payload,
            session_instance_id=session.instance_id,
            run_id=run_id,
            client_id=uuid.uuid4().hex[:11],
            upstream_model_id=upstream_model_id,
        )

        aggregator = StreamResponseAggregator(context)
        last_message_id: Optional[str] = None
        try:
            async for chunk in self._iter_upstream_chunks(upstream_payload, bearer_token):
                cleaned = sanitize_stream_chunk(chunk)
                if cleaned is None:
                    continue
                last_message_id = cleaned.get("id") or last_message_id
                aggregator.process_event(_event_from_chunk(cleaned))
        finally:
            await self._finalize_run(run_id, bearer_token, last_message_id)

        return aggregator.finalize()


def _event_from_chunk(cleaned: Dict[str, Any]):
    """把清洗后的 chunk 转成共享的响应事件类型。"""
    from .openai_compat import CodeBuddyResponseEvent

    return CodeBuddyResponseEvent.parse(cleaned)
