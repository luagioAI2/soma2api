"""Freebuff 聊天请求构建与响应清洗。

提供以下功能：
- 构建上游 chat 请求 payload（注入 Buffy prompt、stop、provider 等）
- 清洗上游 SSE chunk（处理 reasoning_content、tool_calls、usage-only chunk）
- 消息归一化（developer→system、content 列表处理）
"""
import time
import uuid
from typing import Any

from .freebuff_models import resolve_model
from .freebuff_prompt import buffy_system_prompt


# 允许透传到上游的 OpenAI chat 请求键
_UPSTREAM_CHAT_KEYS: frozenset[str] = frozenset(
    {
        "frequency_penalty",
        "logit_bias",
        "logprobs",
        "max_completion_tokens",
        "max_tokens",
        "metadata",
        "modalities",
        "parallel_tool_calls",
        "presence_penalty",
        "reasoning_effort",
        "response_format",
        "seed",
        "service_tier",
        "stop",
        "store",
        "stream_options",
        "temperature",
        "tool_choice",
        "tools",
        "top_logprobs",
        "top_p",
        "top_k",
        "user",
    }
)


def model_id(requested: str | None = None) -> str:
    """解析模型名称并返回上游模型 ID。

    Args:
        requested: 请求的模型名称（可选）。

    Returns:
        上游模型 ID。
    """
    return resolve_model(requested).upstream_id


def normalize_chat_messages(
    messages: Any,
    *,
    system_prompt: str | None = None,
) -> list[dict[str, Any]]:
    """归一化聊天消息。

    上游 API 会校验第一条 system 消息是否以 Buffy prompt 开头，
    否则返回 403 free_mode_cli_required。因此我们始终注入真实的
    Buffy prompt 到任何用户提供的 system 内容之前。

    Args:
        messages: 原始消息列表。
        system_prompt: 额外的系统提示（可选，会追加到 Buffy prompt 之后）。

    Returns:
        归一化后的消息列表。
    """
    if not isinstance(messages, list):
        return []

    buffy_full = buffy_system_prompt()
    user_override = system_prompt or None

    normalized: list[dict[str, Any]] = []
    has_system = False

    for message in messages:
        if not isinstance(message, dict):
            continue
        item = dict(message)

        # developer → system
        if item.get("role") == "developer":
            item["role"] = "system"

        if item.get("role") == "system":
            has_system = True
            item.setdefault("cache_control", {"type": "ephemeral"})
            content = item.get("content", "")

            if isinstance(content, str):
                # 如果内容不以 Buffy prompt 开头，则注入
                base = content if content.startswith("You are Buffy") else (
                    buffy_full + "\n\n" + content
                )
                if user_override:
                    base = base + "\n\n" + user_override
                item["content"] = base
            elif isinstance(content, list):
                # 处理 content 列表（如 multimodal）
                text_parts = [
                    part
                    for part in content
                    if isinstance(part, dict) and part.get("type") == "text"
                ]
                if not text_parts or not text_parts[0].get("text", "").startswith(
                    "You are Buffy"
                ):
                    content.insert(0, {"type": "text", "text": buffy_full})
                if user_override:
                    content.append({"type": "text", "text": user_override})
                item["content"] = content

        normalized.append(item)

    # 如果没有 system 消息，添加一个
    if not has_system:
        content = buffy_full
        if user_override:
            content = content + "\n\n" + user_override
        normalized.insert(
            0,
            {
                "role": "system",
                "content": content,
                "cache_control": {"type": "ephemeral"},
            },
        )

    return normalized


def build_upstream_payload(
    body: dict[str, Any],
    *,
    session_instance_id: str,
    run_id: str,
    client_id: str,
    trace_session_id: str | None = None,
    upstream_model_id: str | None = None,
    system_prompt: str | None = None,
) -> dict[str, Any]:
    """构建上游 chat 请求 payload。

    从 OpenAI 兼容的请求体中提取参数，构建符合 freebuff 上游协议的 payload。

    Args:
        body: 原始 OpenAI 兼容请求体。
        session_instance_id: freebuff 会话实例 ID。
        run_id: agent 运行 ID。
        client_id: 客户端 ID。
        trace_session_id: 追踪会话 ID（可选）。
        upstream_model_id: 上游模型 ID（可选，若未提供则从 body.model 解析）。
        system_prompt: 额外系统提示（可选）。

    Returns:
        上游请求 payload 字典。
    """
    # 透传允许的参数
    payload: dict[str, Any] = {
        key: body[key]
        for key in _UPSTREAM_CHAT_KEYS
        if key in body and body[key] is not None
    }

    # freebuff 免费档上游不支持函数调用：请求带 tools 时上游会返回
    # 404 "No endpoints found for <model>"（找不到支持该模型+工具的端点）。
    # 为保证免费档可用，剥离 tools 相关参数，客户端仍能正常对话。
    for key in ("tools", "tool_choice", "parallel_tool_calls"):
        payload.pop(key, None)

    # 模型
    payload["model"] = upstream_model_id or model_id(body.get("model"))

    # 消息（必须注入 Buffy prompt）
    payload["messages"] = normalize_chat_messages(
        body.get("messages"), system_prompt=system_prompt
    )

    # 强制流式
    payload["stream"] = True

    # 停止词
    payload.setdefault("stop", ['"cb_easp"'])

    # Provider 配置（禁用数据收集）
    payload["provider"] = {"data_collection": "deny"}

    # freebuff 元数据
    payload["codebuff_metadata"] = {
        "freebuff_instance_id": session_instance_id,
        "trace_session_id": trace_session_id or str(uuid.uuid4()),
        "run_id": run_id,
        "client_id": client_id,
        "cost_mode": "free",
    }

    return payload


def sanitize_stream_chunk(chunk: dict[str, Any]) -> dict[str, Any] | None:
    """清洗上游 SSE chunk。

    处理以下情况：
    - reasoning_content 字段透传
    - 无 choices 的 usage-only chunk
    - 缺失字段的默认值填充
    - tool_calls 透传

    Args:
        chunk: 上游 SSE 原始 chunk 字典。

    Returns:
        清洗后的 chunk，或 None（如果 chunk 无效）。
    """
    # 构建基础结构
    clean: dict[str, Any] = {
        "id": chunk.get("id") or f"chatcmpl-{uuid.uuid4().hex}",
        "object": chunk.get("object") or "chat.completion.chunk",
        "created": chunk.get("created") or int(time.time()),
        "model": chunk.get("model"),
        "choices": [],
    }

    # system_fingerprint 透传
    if chunk.get("system_fingerprint"):
        clean["system_fingerprint"] = chunk["system_fingerprint"]

    # usage 透传（可能在最后一个 chunk）
    if chunk.get("usage") is not None:
        clean["usage"] = chunk["usage"]

    # 处理 choices
    for choice in chunk.get("choices") or []:
        item: dict[str, Any] = {
            "index": choice.get("index", 0),
            "delta": dict(choice.get("delta") or {}),
            "finish_reason": choice.get("finish_reason"),
        }

        # logprobs 透传
        if choice.get("logprobs") is not None:
            item["logprobs"] = choice["logprobs"]

        # reasoning_content 处理（从 delta 中提取并保持）
        reasoning_content = item["delta"].pop("reasoning_content", None)
        if item["delta"].get("content") is None:
            item["delta"].pop("content", None)
        if isinstance(reasoning_content, str):
            item["delta"]["reasoning_content"] = reasoning_content

        # tool_calls 透传
        if "tool_calls" in item["delta"]:
            # 确保 tool_calls 是列表
            if not isinstance(item["delta"]["tool_calls"], list):
                item["delta"]["tool_calls"] = [item["delta"]["tool_calls"]]

        clean["choices"].append(item)

    # 如果没有 choices 且没有 usage，返回 None
    if not clean["choices"] and clean.get("usage") is None:
        return None

    return clean


def extract_content_from_chunk(chunk: dict[str, Any]) -> str | None:
    """从 chunk 中提取 content 文本。

    Args:
        chunk: 清洗后的 SSE chunk。

    Returns:
        content 文本，若无则返回 None。
    """
    for choice in chunk.get("choices") or []:
        delta = choice.get("delta") or {}
        content = delta.get("content")
        if isinstance(content, str):
            return content
    return None


def extract_reasoning_content_from_chunk(chunk: dict[str, Any]) -> str | None:
    """从 chunk 中提取 reasoning_content 文本。

    Args:
        chunk: 清洗后的 SSE chunk。

    Returns:
        reasoning_content 文本，若无则返回 None。
    """
    for choice in chunk.get("choices") or []:
        delta = choice.get("delta") or {}
        reasoning_content = delta.get("reasoning_content")
        if isinstance(reasoning_content, str):
            return reasoning_content
    return None


def extract_finish_reason_from_chunk(chunk: dict[str, Any]) -> str | None:
    """从 chunk 中提取 finish_reason。

    Args:
        chunk: 清洗后的 SSE chunk。

    Returns:
        finish_reason 字符串，若无则返回 None。
    """
    for choice in chunk.get("choices") or []:
        finish_reason = choice.get("finish_reason")
        if finish_reason:
            return finish_reason
    return None


def extract_tool_calls_from_chunk(chunk: dict[str, Any]) -> list[dict[str, Any]] | None:
    """从 chunk 中提取 tool_calls。

    Args:
        chunk: 清洗后的 SSE chunk。

    Returns:
        tool_calls 列表，若无则返回 None。
    """
    all_tool_calls: list[dict[str, Any]] = []
    for choice in chunk.get("choices") or []:
        delta = choice.get("delta") or {}
        tool_calls = delta.get("tool_calls")
        if isinstance(tool_calls, list):
            all_tool_calls.extend(tool_calls)
    return all_tool_calls if all_tool_calls else None


def extract_usage_from_chunk(chunk: dict[str, Any]) -> dict[str, Any] | None:
    """从 chunk 中提取 usage。

    Args:
        chunk: 清洗后的 SSE chunk。

    Returns:
        usage 字典，若无则返回 None。
    """
    return chunk.get("usage")