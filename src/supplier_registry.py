"""供应商注册表与模型归一化匹配。

本网关可同时接入多个上游供应商（当前为 codebuddy 与 freebuff）。每个供应商
拥有独立的模型命名空间，凭证通过 ``supplier`` 字段标记归属。本模块负责：

- 供应商标识的合法化与优先级排序；
- 模型名的归一化匹配（把客户端请求的模型名映射到具体供应商的上游模型 ID）。
"""
import logging
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

CODEBUDDY = "codebuddy"
FREEBUFF = "freebuff"

SUPPLIERS: Tuple[str, ...] = (CODEBUDDY, FREEBUFF)

DEFAULT_SUPPLIER = CODEBUDDY

# 凭证里 supplier 字段缺失或非法时的兜底值。历史凭证没有该字段，统一视为
# codebuddy，因为网关最初只支持这一个供应商。
LEGACY_SUPPLIER = CODEBUDDY


def normalize_supplier(value: Any) -> str:
    """规范化凭证上的供应商标识。

    仅接受已知供应商；缺失或未知值一律回退到 ``LEGACY_SUPPLIER``，绝不抛错，
    以支持改造前落盘的历史凭证继续可用。
    """
    if not isinstance(value, str):
        return LEGACY_SUPPLIER
    candidate = value.strip().lower()
    if candidate in SUPPLIERS:
        return candidate
    return LEGACY_SUPPLIER


def parse_supplier_priority(raw_value: Any) -> List[str]:
    """解析并校验供应商优先级列表。

    只接受已知供应商名，忽略空项与重复项。结果至少包含默认供应商，保证调度
    永远有可用的兜底目标。
    """
    if raw_value is None:
        return [DEFAULT_SUPPLIER]

    if isinstance(raw_value, (list, tuple)):
        items = [str(item) for item in raw_value]
    else:
        items = str(raw_value).split(",")

    ordered: List[str] = []
    for item in items:
        candidate = item.strip().lower()
        if not candidate:
            continue
        if candidate not in SUPPLIERS:
            raise ValueError(f"未知的供应商: {candidate}")
        if candidate not in ordered:
            ordered.append(candidate)

    if not ordered:
        return [DEFAULT_SUPPLIER]
    return ordered


def _model_aliases(model_id: str) -> List[str]:
    """生成模型名的候选归一化键，按优先级从具体到宽泛。"""
    if not isinstance(model_id, str):
        return []
    candidate = model_id.strip().lower()
    if not candidate:
        return []

    aliases = [candidate]
    if "/" in candidate:
        # 去掉供应商命名空间前缀：z-ai/glm-5.2 -> glm-5.2
        tail = candidate.rsplit("/", 1)[1]
        if tail and tail not in aliases:
            aliases.append(tail)
    return aliases


def match_model_for_supplier(
        requested_model: Optional[str],
        supplier_models: List[str],
) -> Optional[str]:
    """在指定供应商的模型列表里归一化匹配请求的模型名。

    先做精确匹配，再按「剥离命名空间后的短名」匹配，最后按规范化形式比较，
    从而让 ``glm-5.2`` 能命中 freebuff 的 ``z-ai/glm-5.2``。
    """
    if not requested_model or not isinstance(requested_model, str):
        return None
    if not supplier_models:
        return None

    requested = requested_model.strip()
    if not requested:
        return None

    for model_id in supplier_models:
        if model_id == requested:
            return model_id

    requested_lower = requested.lower()
    for model_id in supplier_models:
        if model_id.lower() == requested_lower:
            return model_id

    requested_aliases = _model_aliases(requested)
    for model_id in supplier_models:
        model_aliases = _model_aliases(model_id)
        for alias in requested_aliases:
            if alias in model_aliases:
                return model_id
    return None


def build_supplier_model_index(supplier_models: Dict[str, List[str]]) -> Dict[str, Dict[str, str]]:
    """构建「请求模型名 -> 供应商 -> 上游模型 ID」的归一化索引。"""
    index: Dict[str, Dict[str, str]] = {}
    for supplier, models in supplier_models.items():
        for model_id in models:
            for alias in _model_aliases(model_id):
                index.setdefault(alias, {}).setdefault(supplier, model_id)
    return index
