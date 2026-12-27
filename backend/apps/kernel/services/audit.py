"""不可篡改审计哈希链写入、校验与导出。"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any

from django.db import transaction
from django.utils import timezone

from apps.kernel.locking import LockLevel, lock_rows, service_scope
from apps.kernel.middleware import get_request_id
from apps.kernel.models import AuditLog, StreamHead
from dawn_his.exceptions import DomainError

GENESIS_HASH = "GENESIS"
AUDIT_HEAD_STREAM_TYPE = "SYSTEM"
AUDIT_HEAD_PREFIX = "AUDIT_CHAIN:"
@dataclass
class AuditReceiptDTO:
    id: str
    chain_id: str
    seq: int
    prev_hash: str
    entry_hash: str
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
@dataclass
class AuditVerifyDTO:
    valid: bool
    checked_count: int
    total_count: int
    broken_seq: int | None
    broken_reason: str | None
    first_seq: int | None
    last_seq: int | None
    full_chain_checked: bool
    checked_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

def canonical_json(obj: Any) -> str:
    return json.dumps(
        obj,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        default=str,
    )

def _norm_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value)


def ensure_audit_head(chain_id: str) -> StreamHead:
    stream_id = f"{AUDIT_HEAD_PREFIX}{chain_id}"
    head, _created = StreamHead.objects.get_or_create(
        stream_type=AUDIT_HEAD_STREAM_TYPE,
        stream_id=stream_id,
        defaults={"last_seq": 0, "version": 0},
    )
    return head


def _verify_failure(
    *, checked: int, total_count: int, broken_seq: int | None, broken_reason: str,
    first_seq: int | None, last_seq: int | None, full_chain_checked: bool = False,
) -> AuditVerifyDTO:
    return AuditVerifyDTO(
        valid=False, checked_count=checked, total_count=total_count,
        broken_seq=broken_seq, broken_reason=broken_reason, first_seq=first_seq,
        last_seq=last_seq, full_chain_checked=full_chain_checked,
        checked_at=timezone.now().isoformat(),
    )


def audit_fields_hash_source(
    *,
    actor_id: Any = "",
    actor_name: str = "",
    actor_role: str = "",
    action: str = "",
    resource_type: str = "",
    resource_id: str = "",
    result: str = "SUCCESS",
    purpose_of_use: str = "",
    break_glass: bool = False,
    break_glass_reason: str = "",
    ip_address: Any = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "actor_id": _norm_str(actor_id),
        "actor_name": _norm_str(actor_name),
        "actor_role": _norm_str(actor_role),
        "action": _norm_str(action),
        "resource_type": _norm_str(resource_type),
        "resource_id": _norm_str(resource_id),
        "result": _norm_str(result or "SUCCESS"),
        "purpose_of_use": _norm_str(purpose_of_use),
        "break_glass": bool(break_glass),
        "break_glass_reason": _norm_str(break_glass_reason),
        "ip_address": _norm_str(ip_address),
        "detail": detail if isinstance(detail, dict) else {},
    }


def compute_entry_hash(prev_hash: str, source: dict[str, Any]) -> str:
    material = f"{prev_hash}|{canonical_json(source)}".encode("utf-8")
    return hashlib.sha256(material).hexdigest()


def _coerce_cmd(cmd: Any, kwargs: dict[str, Any]) -> dict[str, Any]:
    if cmd is not None:
        if isinstance(cmd, dict):
            data = dict(cmd)
            data.update(kwargs)
            return data
        data = {
            name: getattr(cmd, name)
            for name in (
                "actor_id",
                "actor_name",
                "actor_role",
                "action",
                "resource_type",
                "resource_id",
                "result",
                "purpose_of_use",
                "break_glass",
                "break_glass_reason",
                "ip_address",
                "detail",
                "chain_id",
            )
            if hasattr(cmd, name)
        }
        data.update(kwargs)
        return data
    return dict(kwargs)


@service_scope
def record_audit(cmd: Any = None, **kwargs: Any) -> AuditReceiptDTO:
    """串行追加审计链：L12 锁 StreamHead(AUDIT_CHAIN) → 计算 SHA-256 → 写 AuditLog。"""
    data = _coerce_cmd(cmd, kwargs)
    actor_id = data.get("actor_id")
    actor_name = data.get("actor_name", "") or ""
    actor_role = data.get("actor_role", "") or ""
    if not str(actor_id or "").strip() and not str(actor_name).strip():
        raise DomainError("AUDIT_ACTOR_REQUIRED", "审计必须提供有效操作者身份", 401)

    action = str(data.get("action") or "").strip()
    if not action:
        raise DomainError("AUDIT_WRITE_FAILED", "审计 action 不能为空", 500)

    chain_id = str(data.get("chain_id") or "DEFAULT")
    detail = data.get("detail")
    if detail is None:
        detail = data.get("detail_json")
    if detail is None:
        detail = {}
    if not isinstance(detail, dict):
        raise DomainError("AUDIT_WRITE_FAILED", "detail 必须为 JSON object", 500)
    request_id = get_request_id()
    if request_id and "request_id" not in detail and "correlation_id" not in detail:
        detail = {**detail, "request_id": request_id}

    source = audit_fields_hash_source(
        actor_id=actor_id,
        actor_name=actor_name,
        actor_role=actor_role,
        action=action,
        resource_type=data.get("resource_type", ""),
        resource_id=data.get("resource_id", ""),
        result=data.get("result", "SUCCESS"),
        purpose_of_use=data.get("purpose_of_use", ""),
        break_glass=bool(data.get("break_glass", False)),
        break_glass_reason=data.get("break_glass_reason", ""),
        ip_address=data.get("ip_address"),
        detail=detail,
    )
    bg = bool(source["break_glass"])
    if bg and len(str(source["break_glass_reason"]).strip()) < 8:
        raise DomainError(
            "AUDIT_WRITE_FAILED", "破窗审计必须携带不少于 8 字符的理由", 500
        )

    try:
        with transaction.atomic():
            head = ensure_audit_head(chain_id)
            locked = lock_rows(StreamHead, [head.pk], level=LockLevel.L12)[0]
            seq = int(locked.last_seq) + 1
            if seq <= 1:
                prev_hash = GENESIS_HASH
            else:
                latest = (
                    AuditLog.objects.filter(chain_id=chain_id, seq=seq - 1)
                    .only("entry_hash")
                    .first()
                )
                if latest is None:
                    latest = (
                        AuditLog.objects.filter(chain_id=chain_id)
                        .order_by("-seq")
                        .only("entry_hash")
                        .first()
                    )
                prev_hash = latest.entry_hash if latest else GENESIS_HASH
            entry_hash = compute_entry_hash(prev_hash, source)
            log = AuditLog.objects.create(
                chain_id=chain_id,
                seq=seq,
                prev_hash=prev_hash,
                entry_hash=entry_hash,
                actor_id=source["actor_id"],
                actor_name=source["actor_name"],
                actor_role=source["actor_role"],
                action=action,
                resource_type=source["resource_type"],
                resource_id=source["resource_id"],
                result=source["result"],
                purpose_of_use=source["purpose_of_use"],
                break_glass=source["break_glass"],
                break_glass_reason=source["break_glass_reason"],
                ip_address=source["ip_address"],
                detail_json=detail,
                created_at=timezone.now(),
            )
            locked.last_seq = seq
            locked.version = int(locked.version or 0) + 1
            locked.updated_at = timezone.now()
            locked.save(update_fields=["last_seq", "version", "updated_at"])
            return AuditReceiptDTO(
                id=str(log.id),
                chain_id=chain_id,
                seq=seq,
                prev_hash=prev_hash,
                entry_hash=entry_hash,
                created_at=log.created_at.isoformat(),
            )
    except DomainError:
        raise
    except Exception as exc:
        raise DomainError(
            "AUDIT_WRITE_FAILED", f"审计写入失败: {exc}", 500
        ) from exc


@service_scope
def verify_audit_chain(
    chain_id: str = "DEFAULT",
    *,
    from_seq: int = 1,
    to_seq: int | None = None,
    limit: int | None = None,
) -> AuditVerifyDTO:
    if from_seq < 1:
        raise DomainError("AUDIT_RANGE_INVALID", "from_seq 必须 >= 1", 422)
    if to_seq is not None and to_seq < from_seq:
        raise DomainError("AUDIT_RANGE_INVALID", "to_seq 不得小于 from_seq", 422)
    if limit is not None and limit < 0:
        raise DomainError("AUDIT_RANGE_INVALID", "limit 不得为负数", 422)

    queryset = AuditLog.objects.filter(chain_id=chain_id)
    total_count = queryset.count()
    first_seq = None
    last_seq = None
    if total_count:
        first = queryset.order_by("seq").only("seq").first()
        last = queryset.order_by("-seq").only("seq").first()
        first_seq = first.seq if first else None
        last_seq = last.seq if last else None

    head = StreamHead.objects.filter(
        stream_type=AUDIT_HEAD_STREAM_TYPE, stream_id=f"{AUDIT_HEAD_PREFIX}{chain_id}",
    ).only("last_seq").first()
    head_last_seq = int(head.last_seq) if head is not None else 0
    if total_count == 0 and head_last_seq > 0:
        return _verify_failure(
            checked=0, total_count=0, broken_seq=1,
            broken_reason="audit_chain_truncated_all", first_seq=None, last_seq=None,
        )

    qs = queryset.filter(seq__gte=from_seq).order_by("seq")
    if to_seq is not None:
        qs = qs.filter(seq__lte=to_seq)
    if limit is not None:
        qs = qs[:limit]
    rows = list(qs)

    if from_seq == 1:
        prev = GENESIS_HASH
    else:
        prior = (
            queryset.filter(seq=from_seq - 1).only("entry_hash").first()
        )
        if prior is None:
            return _verify_failure(
                checked=0, total_count=total_count, broken_seq=from_seq,
                broken_reason="missing_previous_seq", first_seq=first_seq, last_seq=last_seq,
            )
        prev = prior.entry_hash

    expected_seq = from_seq
    checked = 0
    for row in rows:
        if int(row.seq) != expected_seq:
            return _verify_failure(
                checked=checked, total_count=total_count, broken_seq=expected_seq,
                broken_reason="sequence_gap", first_seq=first_seq, last_seq=last_seq,
            )
        if row.prev_hash != prev:
            return _verify_failure(
                checked=checked, total_count=total_count, broken_seq=int(row.seq),
                broken_reason="prev_hash_mismatch", first_seq=first_seq, last_seq=last_seq,
            )
        source = audit_fields_hash_source(
            actor_id=row.actor_id, actor_name=row.actor_name, actor_role=row.actor_role,
            action=row.action, resource_type=row.resource_type,
            resource_id=row.resource_id, result=row.result,
            purpose_of_use=row.purpose_of_use, break_glass=row.break_glass,
            break_glass_reason=row.break_glass_reason, ip_address=row.ip_address,
            detail=row.detail_json,
        )
        expected_hash = compute_entry_hash(prev, source)
        if row.entry_hash != expected_hash:
            return _verify_failure(
                checked=checked, total_count=total_count, broken_seq=int(row.seq),
                broken_reason="entry_hash_mismatch", first_seq=first_seq, last_seq=last_seq,
            )
        prev = row.entry_hash
        expected_seq += 1
        checked += 1

    full_range = (
        from_seq == 1
        and limit is None
        and (to_seq is None or to_seq >= head_last_seq)
    )
    if full_range and head_last_seq > expected_seq - 1:
        return _verify_failure(
            checked=checked, total_count=total_count, broken_seq=expected_seq,
            broken_reason="audit_chain_truncated", first_seq=first_seq, last_seq=last_seq,
        )
    if total_count != head_last_seq:
        return _verify_failure(
            checked=checked, total_count=total_count,
            broken_seq=max(1, head_last_seq + 1),
            broken_reason="audit_chain_head_mismatch",
            first_seq=first_seq, last_seq=last_seq,
        )

    covers_end = (
        limit is None
        and rows
        and (to_seq is None or (last_seq is not None and to_seq >= last_seq))
    )
    full = (
        from_seq == 1
        and checked == total_count
        and (limit is None)
        and covers_end
        and (total_count > 0)
    )
    if total_count == 0:
        full = True
    return AuditVerifyDTO(
        valid=True,
        checked_count=checked,
        total_count=total_count,
        broken_seq=None,
        broken_reason=None,
        first_seq=first_seq,
        last_seq=last_seq,
        full_chain_checked=full,
        checked_at=timezone.now().isoformat(),
    )


def audit_chain_head(chain_id: str = "DEFAULT") -> dict[str, Any]:
    latest = (
        AuditLog.objects.filter(chain_id=chain_id)
        .order_by("-seq")
        .only("seq", "entry_hash", "created_at")
        .first()
    )
    count = AuditLog.objects.filter(chain_id=chain_id).count()
    return {
        "chain_id": chain_id,
        "last_seq": latest.seq if latest else 0,
        "last_hash": latest.entry_hash if latest else GENESIS_HASH,
        "count": count,
    }


def export_audit_slice(
    *,
    actor: Any,
    chain_id: str = "DEFAULT",
    from_seq: int = 1,
    to_seq: int | None = None,
    purpose: str = "",
) -> dict[str, Any]:
    from apps.kernel.permissions import require_permission

    require_permission(actor, "audit.export")
    if not str(purpose or "").strip():
        raise DomainError("AUDIT_FORBIDDEN_EXPORT", "导出审计必须说明用途", 403)
    if from_seq < 1 or (to_seq is not None and to_seq < from_seq):
        raise DomainError("AUDIT_RANGE_INVALID", "审计导出区间非法", 422)
    qs = AuditLog.objects.filter(chain_id=chain_id, seq__gte=from_seq).order_by("seq")
    if to_seq is not None:
        qs = qs.filter(seq__lte=to_seq)
    qs = qs[:10000]
    rows = [
        {
            "seq": row.seq,
            "prev_hash": row.prev_hash,
            "entry_hash": row.entry_hash,
            "actor_id": row.actor_id,
            "actor_role": row.actor_role,
            "action": row.action,
            "resource_type": row.resource_type,
            "resource_id": row.resource_id,
            "break_glass": row.break_glass,
            "created_at": row.created_at.isoformat(),
            "detail_json": row.detail_json,
        }
        for row in qs
    ]
    record_audit(
        actor_id=getattr(actor, "id", ""),
        actor_name=getattr(actor, "username", ""),
        actor_role=getattr(actor, "role", ""),
        action="AUDIT_EXPORT",
        resource_type="audit_chain",
        resource_id=chain_id,
        purpose_of_use=purpose,
        detail={"from_seq": from_seq, "to_seq": to_seq, "count": len(rows)},
    )
    return {"chain_id": chain_id, "rows": rows, "count": len(rows)}
