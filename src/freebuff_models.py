"""Freebuff 模型定义与解析。

提供 freebuff 上游支持的全部 11 个模型的定义，以及模型解析、列表查询功能。
模型数据来源于上游 codebuff API 的实际模型列表（2026-08-11 生成）。

免费 tier 的可用模型会随上游变动，因此在静态表之外还支持
``register_dynamic_models()`` 动态注册上游发现的模型。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Iterable, Optional

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class FreebuffModel:
    """Freebuff 上游模型定义。

    Attributes:
        id: 对外暴露的模型 ID（用于 OpenAI 兼容接口）。
        agent_id: 上游 agent 标识符。
        owned_by: 模型所有者（默认 "freebuff"）。
        upstream_model_id: 上游实际模型 ID（用于 chat 请求 payload 的 model 字段）。
        session_model_id: 会话模型 ID（用于创建 session 时的 x-freebuff-model 头）。
        parent_agent_id: 父 agent ID（用于 agent 验证）。
    """
    id: str
    agent_id: str
    owned_by: str = "freebuff"
    upstream_model_id: str | None = None
    session_model_id: str | None = None
    parent_agent_id: str | None = None

    @property
    def upstream_id(self) -> str:
        """返回上游模型 ID，若未指定则使用 id。"""
        return self.upstream_model_id or self.id

    @property
    def session_id(self) -> str:
        """返回会话模型 ID，若未指定则使用 upstream_id。"""
        return self.session_model_id or self.upstream_id


# 11 个 Freebuff 模型定义（按上游 JSON 顺序排列）
FREEBUFF_MODELS: tuple[FreebuffModel, ...] = (
    FreebuffModel(
        id="mimo/mimo-v2.5",
        agent_id="base2-free-mimo",
    ),
    FreebuffModel(
        id="minimax/minimax-m3",
        agent_id="base2-free-minimax-m3",
    ),
    FreebuffModel(
        id="openai/gpt-5.6-luna",
        agent_id="base2-free-luna",
    ),
    FreebuffModel(
        id="deepseek/deepseek-v4-pro",
        agent_id="base2-free-deepseek",
    ),
    FreebuffModel(
        id="deepseek/deepseek-v4-flash",
        agent_id="base2-free-deepseek-flash",
    ),
    FreebuffModel(
        id="z-ai/glm-5.2",
        agent_id="base2-free-glm",
    ),
    FreebuffModel(
        id="poolside/laguna-s-2.1",
        agent_id="base2-free-laguna-s-2-1",
    ),
    FreebuffModel(
        id="openrouter/poolside/laguna-s-2.1",
        agent_id="base2-free-laguna-s-2-1-openrouter",
    ),
    FreebuffModel(
        id="crof/kimi-k3-eco",
        agent_id="base2-free-kimi-k3-eco",
    ),
    FreebuffModel(
        id="anthropic/claude-fable-5",
        agent_id="base2-free-fable",
    ),
    FreebuffModel(
        id="meta/muse-spark-1.2-contributor",
        agent_id="base2-free-muse-spark",
    ),
)

# 默认模型（免费模型）
DEFAULT_MODEL: FreebuffModel = FREEBUFF_MODELS[4]  # deepseek/deepseek-v4-flash

# 始终可用模型（无论配额如何）
ALWAYS_AVAILABLE_MODEL_IDS: frozenset[str] = frozenset(
    {"deepseek/deepseek-v4-flash", "mimo/mimo-v2.5"}
)

# 上游配额 ID 与模型 ID 的映射（当不一致时使用）
_UPSTREAM_ID_TO_CATALOG_ID: dict[str, str] = {
    "crof/glm-5.2": "z-ai/glm-5.2",
}


# ============================================================
# 动态模型注册（上游发现）
# ============================================================

# 动态注册的模型（model_id -> FreebuffModel），启动后由 discover 模块填充
_DYNAMIC_MODELS: dict[str, FreebuffModel] = {}


def register_dynamic_models(
    model_ids: Iterable[str],
    default_agent_id: str = "base2-free",
) -> int:
    """注册上游动态发现的、静态表中缺失的模型。

    Args:
        model_ids: 上游发现的模型 ID 列表。
        default_agent_id: 新模型的通用 agent_id。

    Returns:
        实际新增的模型数量。
    """
    known: set[str] = {m.id for m in FREEBUFF_MODELS} | set(_DYNAMIC_MODELS.keys())
    added = 0
    for model_id in model_ids:
        model_id = str(model_id or "").strip()
        if not model_id or model_id in known:
            continue
        _DYNAMIC_MODELS[model_id] = FreebuffModel(
            id=model_id,
            agent_id=default_agent_id,
            owned_by="freebuff",
        )
        known.add(model_id)
        added += 1
    if added:
        logger.info("注册 %d 个动态 freebuff 模型: %s", added, list(_DYNAMIC_MODELS.keys()))
    return added


def _all_freebuff_models() -> tuple[FreebuffModel, ...]:
    """静态 + 动态模型的合集（静态优先）。"""
    return FREEBUFF_MODELS + tuple(_DYNAMIC_MODELS.values())


def resolve_model(requested: Optional[str]) -> FreebuffModel:
    """解析模型名称，返回对应的 FreebuffModel。

    支持以下匹配方式：
    1. 精确匹配模型 ID（如 "deepseek/deepseek-v4-flash"）
    2. 归一化匹配：去除厂商前缀（如 "glm-5.2" -> "z-ai/glm-5.2"）
    3. 默认返回 DEFAULT_MODEL（当 requested 为 None 或空字符串）

    Args:
        requested: 请求的模型名称（可选）。

    Returns:
        匹配的 FreebuffModel 实例。

    Raises:
        ValueError: 当找不到匹配的模型时抛出。
    """
    if not requested:
        return DEFAULT_MODEL

    all_models = _all_freebuff_models()

    # 精确匹配
    for model in all_models:
        if model.id == requested:
            return model

    # 归一化匹配：去除厂商前缀，只保留模型名称部分
    # 例如 "glm-5.2" 匹配 "z-ai/glm-5.2"，"deepseek-v4-flash" 匹配 "deepseek/deepseek-v4-flash"
    requested_lower = requested.lower().strip()
    for model in all_models:
        # 获取模型名称部分（最后一个 "/" 之后的部分）
        model_name = model.id.split("/")[-1].lower()
        if requested_lower == model_name:
            return model

    # 检查是否是上游 ID 映射
    if requested in _UPSTREAM_ID_TO_CATALOG_ID:
        mapped_id = _UPSTREAM_ID_TO_CATALOG_ID[requested]
        for model in all_models:
            if model.id == mapped_id:
                return model

    raise ValueError(f"不支持的 Freebuff 模型: {requested}")


def list_model_ids() -> list[str]:
    """返回所有可用模型（静态 + 动态）的 ID 列表。

    Returns:
        模型 ID 字符串列表。
    """
    return [model.id for model in _all_freebuff_models()]


def get_model_by_agent_id(agent_id: str) -> Optional[FreebuffModel]:
    """根据 agent_id 查找模型。

    Args:
        agent_id: 上游 agent 标识符。

    Returns:
        匹配的 FreebuffModel，若未找到则返回 None。
    """
    for model in FREEBUFF_MODELS:
        if model.agent_id == agent_id:
            return model
    return None


def models_response() -> dict[str, object]:
    """生成 OpenAI 兼容的模型列表响应。

    Returns:
        符合 OpenAI API 格式的模型列表字典。
    """
    return {
        "object": "list",
        "data": [
            {
                "id": model.id,
                "object": "model",
                "created": 0,
                "owned_by": model.owned_by,
            }
            for model in _all_freebuff_models()
        ],
    }


def agent_validation_payload() -> dict[str, object]:
    """生成 agent 验证请求体。

    Returns:
        包含 agentDefinitions 的字典。
    """
    models_by_agent: dict[str, FreebuffModel] = {}
    spawnable_by_agent: dict[str, set[str]] = {}

    for model in FREEBUFF_MODELS:
        models_by_agent.setdefault(model.agent_id, model)
        # 所有 agent 都可以生成 context-pruner
        spawnable_by_agent.setdefault(model.agent_id, set()).add("context-pruner")
        # 如果有父 agent，父 agent 可以生成当前 agent
        if model.parent_agent_id:
            spawnable_by_agent.setdefault(model.parent_agent_id, set()).add(model.agent_id)

    definitions = [
        _agent_definition(
            agent_id=model.agent_id,
            model_id=model.upstream_id,
            display_name=f"Freebuff {model.upstream_id}",
            spawnable_agents=sorted(spawnable_by_agent.get(model.agent_id, set())),
        )
        for model in models_by_agent.values()
    ]

    # 添加 context-pruner agent
    definitions.append(
        _agent_definition(
            agent_id="context-pruner",
            model_id=DEFAULT_MODEL.id,
            display_name="Context Pruner",
            spawnable_agents=[],
        )
    )

    return {"agentDefinitions": definitions}


def _agent_definition(
    *,
    agent_id: str,
    model_id: str,
    display_name: str,
    spawnable_agents: list[str],
) -> dict[str, object]:
    """生成单个 agent 定义。

    Args:
        agent_id: agent 标识符。
        model_id: 模型 ID。
        display_name: 显示名称。
        spawnable_agents: 可生成的 agent 列表。

    Returns:
        agent 定义字典。
    """
    return {
        "id": agent_id,
        "publisher": "codebuff",
        "model": model_id,
        "displayName": display_name,
        "spawnerPrompt": "Freebuff OpenAI-compatible orchestrator",
        "inputSchema": {
            "prompt": {
                "type": "string",
                "description": "A coding task to complete",
            },
            "params": {"type": "object", "properties": {}, "required": []},
        },
        "outputMode": "last_message",
        "includeMessageHistory": True,
        "toolNames": ["spawn_agents"] if spawnable_agents else [],
        "spawnableAgents": spawnable_agents,
        "systemPrompt": "Act as a helpful coding assistant.",
    }