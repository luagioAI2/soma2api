"""FreeBuff 模型动态发现。

启动时（或首次请求时）用 freebuff 凭证创建临时 session，
从响应的 ``rateLimitsByModel`` 字段提取当前 tier 实际支持的模型列表。
未知模型使用 ``base2-free`` 作为通用 agent fallback。

核心洞察：
- ``POST /api/v1/freebuff/session`` 返回的 ``rateLimitsByModel`` 告诉我们
  该 tier **实际**支持哪些模型（免费 tier 通常只有 2-3 个）。
- 新模型可能在上游变动后出现/消失，硬编码无法追踪。
- ``base2-free`` 是通用 agent_id，可用于任何已知或未知模型。
"""
from __future__ import annotations

import logging
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Optional

import httpx

from config import get_freebuff_api_base_url, get_upstream_timeout_seconds

logger = logging.getLogger(__name__)

# 静态 agent_id 映射（已知模型 → 专用 agent）
_STATIC_AGENT_MAP: dict[str, str] = {
    "deepseek/deepseek-v4-flash": "base2-free-deepseek-flash",
    "deepseek/deepseek-v4-pro": "base2-free-deepseek",
    "moonshotai/kimi-k2.6": "base2-free-kimi",
    "minimax/minimax-m2.7": "base2-free",
    "minimax/minimax-m3": "base2-free-minimax-m3",
    "mimo/mimo-v2.5": "base2-free-mimo",
    "mimo/mimo-v2.5-pro": "base2-free-mimo-pro",
}

# 通用 agent fallback
DEFAULT_AGENT_ID = "base2-free"


@dataclass
class DiscoveredModel:
    """从上游动态发现的模型。"""

    model_id: str
    agent_id: str
    daily_limit: int = 0
    recent_count: int = 0


@dataclass
class DiscoveryResult:
    """模型发现结果。"""

    models: list[DiscoveredModel] = field(default_factory=list)
    access_tier: str = ""
    country_code: str = ""
    discovered_at: float = 0.0
    error: Optional[str] = None


async def discover_freebuff_models(
    bearer_token: str,
    *,
    timeout: float | None = None,
) -> DiscoveryResult:
    """用 freebuff 凭证创建 session，从 rateLimitsByModel 发现可用模型。

    Args:
        bearer_token: FreeBuff 凭证的 Bearer Token。
        timeout: HTTP 超时秒数（默认使用配置值）。

    Returns:
        DiscoveryResult 包含发现的模型列表及元数据。
    """
    effective_timeout = timeout or get_upstream_timeout_seconds()
    api_base = get_freebuff_api_base_url()
    fingerprint_id = f"fb-disc-{secrets.token_hex(6)}"

    # 先获取 fingerprint hash
    fingerprint_hash: str | None = None
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(effective_timeout),
            trust_env=False,
            verify=False,
        ) as client:
            code_resp = await client.post(
                f"{api_base}/api/auth/cli/code",
                json={"fingerprintId": fingerprint_id},
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "User-Agent": "Mozilla/5.0",
                },
            )
            code_resp.raise_for_status()
            fingerprint_hash = code_resp.json().get("fingerprintHash")
    except Exception as error:
        logger.warning("freebuff 指纹获取失败（%s），跳过模型发现", type(error).__name__)
        return DiscoveryResult(error=f"fingerprint: {error}")

    # 创建 session 以获取 rateLimitsByModel
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(effective_timeout),
            trust_env=False,
            verify=False,
        ) as client:
            session_resp = await client.post(
                f"{api_base}/api/v1/freebuff/session",
                json={},
                headers={
                    "x-freebuff-model": "mimo/mimo-v2.5",
                    "Authorization": f"Bearer {bearer_token}",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "User-Agent": "Mozilla/5.0",
                },
            )
            session_resp.raise_for_status()
            data = session_resp.json()
    except Exception as error:
        logger.warning("freebuff session 创建失败（%s），跳过模型发现", type(error).__name__)
        return DiscoveryResult(error=f"session: {error}")

    access_tier = data.get("accessTier", "")
    country_code = data.get("countryCode", "")
    rate_limits_by_model = data.get("rateLimitsByModel", {})

    models: list[DiscoveredModel] = []
    for model_id, rl_info in rate_limits_by_model.items():
        if not isinstance(rl_info, dict) or not model_id:
            continue
        agent_id = _STATIC_AGENT_MAP.get(model_id, DEFAULT_AGENT_ID)
        models.append(
            DiscoveredModel(
                model_id=model_id,
                agent_id=agent_id,
                daily_limit=rl_info.get("limit", 0),
                recent_count=rl_info.get("recentCount", 0),
            )
        )

    # 关闭 session（异步，不阻塞）
    # session 会在 expiresAt 后自动过期，无需显式删除

    logger.info(
        "freebuff 模型发现完成：tier=%s, country=%s, models=%d (%s)",
        access_tier,
        country_code,
        len(models),
        ", ".join(m.model_id for m in models),
    )
    return DiscoveryResult(
        models=models,
        access_tier=access_tier,
        country_code=country_code,
        discovered_at=time.time(),
    )
