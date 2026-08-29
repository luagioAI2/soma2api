"""多供应商凭证调度。

按「供应商优先级 + 供应商内轮换」选择凭证：先用优先级最高的供应商，在该
供应商的凭证集合内按轮换策略挑选；该供应商没有可用凭证时才回退到下一个
供应商。每个供应商维护彼此独立的轮换游标，避免跨供应商互相干扰。
"""
import logging
import os
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from .credential_rotation import CredentialRotationPolicy, TokenExpiry
from .credential_store import CredentialRecord
from .supplier_registry import (
    DEFAULT_SUPPLIER,
    LEGACY_SUPPLIER,
    match_model_for_supplier,
    normalize_supplier,
    parse_supplier_priority,
)

logger = logging.getLogger(__name__)


@dataclass
class SupplierSelection:
    """一次调度选中的凭证及其供应商上下文。"""

    credential_id: str
    credential: Dict[str, Any]
    generation: int
    supplier: str
    upstream_model: str
    filename: Optional[str] = None


class SupplierScheduler:
    """按供应商分组调度凭证，并在供应商内部独立轮换。"""

    def __init__(self, token_manager: Any, rotation_policy: Optional[CredentialRotationPolicy] = None):
        self._token_manager = token_manager
        self._rotation_policy = rotation_policy or CredentialRotationPolicy(TokenExpiry())
        # 每个供应商独立的轮换游标：supplier -> (current_index, usage_count)
        self._cursors: Dict[str, Tuple[int, int]] = {}

    def _group_by_supplier(self) -> Dict[str, List[Tuple[int, CredentialRecord]]]:
        """把凭证按供应商分组，保留在总列表中的原始下标。"""
        grouped: Dict[str, List[Tuple[int, CredentialRecord]]] = {}
        for index, record in enumerate(self._token_manager.credentials):
            supplier = normalize_supplier(record["data"].get("supplier"))
            grouped.setdefault(supplier, []).append((index, record))
        return grouped

    def available_suppliers(self) -> List[str]:
        """返回当前实际持有凭证的供应商列表（按已知顺序）。"""
        grouped = self._group_by_supplier()
        ordered = []
        for supplier in (DEFAULT_SUPPLIER,) + tuple(
                s for s in grouped if s != DEFAULT_SUPPLIER
        ):
            if supplier in grouped and supplier not in ordered:
                ordered.append(supplier)
        for supplier in sorted(grouped):
            if supplier not in ordered:
                ordered.append(supplier)
        return ordered

    def _select_within_supplier(
            self,
            supplier: str,
            entries: List[Tuple[int, CredentialRecord]],
            rotation_count: int,
            auto_rotation_enabled: bool,
    ) -> Optional[Tuple[str, Dict[str, Any], int, Optional[str]]]:
        """在单个供应商内按轮换策略选择凭证。"""
        credentials = [record for _, record in entries]
        current_index, usage_count = self._cursors.get(supplier, (0, 0))

        selection = self._rotation_policy.select(
            credentials=credentials,
            current_index=current_index,
            usage_count=usage_count,
            auto_rotation_enabled=auto_rotation_enabled,
            rotation_count=rotation_count,
        )
        self._cursors[supplier] = (selection.current_index, selection.usage_count)

        if not selection.credential_record:
            return None

        if selection.log_message:
            logger.info("[%s] %s", supplier, selection.log_message)

        filename = os.path.basename(selection.credential_record["file_path"])
        credential_id = self._token_manager._credential_id_from_filename(filename)
        generation = self._token_manager._quota_generations.get(credential_id, 0)
        return credential_id, selection.credential_record["data"], generation, filename

    def select(
            self,
            requested_model: Optional[str] = None,
            supplier_models: Optional[Dict[str, List[str]]] = None,
            supplier_priority: Any = None,
            rotation_count: int = 1,
            auto_rotation_enabled: bool = True,
    ) -> Optional[SupplierSelection]:
        """按优先级与模型匹配选择凭证。

        ``supplier_models`` 提供每个供应商支持的模型列表；当请求的模型在某
        个供应商里匹配不到时，该供应商会被跳过，从而实现按模型能力路由。
        """
        grouped = self._group_by_supplier()
        if not grouped:
            return None

        priority = parse_supplier_priority(supplier_priority)
        # 未在优先级里显式列出的供应商排在末尾，保证新增供应商不会丢流量。
        for supplier in grouped:
            if supplier not in priority:
                priority.append(supplier)

        for supplier in priority:
            entries = grouped.get(supplier)
            if not entries:
                continue

            upstream_model = requested_model
            if supplier_models:
                supported = supplier_models.get(supplier) or []
                upstream_model = match_model_for_supplier(requested_model, supported)
                if upstream_model is None:
                    logger.info(
                        "供应商 %s 不支持模型 %s，尝试下一个供应商。",
                        supplier,
                        requested_model,
                    )
                    continue

            selected = self._select_within_supplier(
                supplier,
                entries,
                rotation_count=rotation_count,
                auto_rotation_enabled=auto_rotation_enabled,
            )
            if selected is None:
                logger.warning("供应商 %s 没有可用凭证，尝试下一个供应商。", supplier)
                continue

            credential_id, credential, generation, filename = selected
            return SupplierSelection(
                credential_id=credential_id,
                credential=credential,
                generation=generation,
                supplier=supplier,
                upstream_model=upstream_model or requested_model or "",
                filename=filename,
            )
        return None

    def get_supplier_credentials(self) -> Dict[str, List[Dict[str, Any]]]:
        """返回按供应商分组的凭证数据，供管理台分组展示。"""
        grouped = self._group_by_supplier()
        return {
            supplier: [record["data"] for _, record in entries]
            for supplier, entries in grouped.items()
        }
