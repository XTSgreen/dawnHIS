"""全院唯一行锁入口：L0→L12 严格单调锁序守卫（仅经 facade.lock_rows 进入）。"""

from __future__ import annotations

import itertools
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import IntEnum
from functools import wraps
from typing import Any, Sequence

from django.db import transaction
from django.db.models import Model

from dawn_his.exceptions import DomainError

class LockLevel(IntEnum):
    L0 = 0
    L1 = 1
    L2 = 2
    L3 = 3
    L4 = 4
    L5 = 5
    L6 = 6
    L7 = 7
    L8 = 8
    L9 = 9
    L10 = 10
    L11 = 11
    L12 = 12


LOCK_TABLE_ORDER: dict[LockLevel, tuple[str, ...]] = {
    LockLevel.L0: ("kernel.staffuser",),
    LockLevel.L1: ("billing.cashiershift", "patient_resource.patient"),
    LockLevel.L2: ("patient_resource.encounter",),
    LockLevel.L3: ("patient_resource.bed", "patient_resource.doctorschedule"),
    LockLevel.L4: (
        "patient_resource.activebedoccupancy",
        "patient_resource.queueticket",
    ),
    LockLevel.L5: (
        "emr.clinicalnote",
        "emr.consultationrecord",
        "emr.consultinvite",
        "emr.consultgrant",
    ),
    LockLevel.L6: ("orders_med.clinicalorder",),
    LockLevel.L7: (
        "orders_med.orderexecutionplan",
        "orders_med.clinicaloverrideapproval",
        "orders_med.skintestrecord",
        "orders_med.prnadministrationguard",
    ),
    LockLevel.L8: ("orders_med.druginventorybatch", "diagnostics.specimen"),
    LockLevel.L9: (
        "orders_med.pharmacydispense",
        "orders_med.drugrecallorder",
        "diagnostics.labreport",
        "diagnostics.imagingreport",
    ),
    LockLevel.L10: (
        "billing.chargeitem",
        "billing.depositledger",
        "orders_med.medicationadministration",
    ),
    LockLevel.L11: (
        "billing.insurancesettlement",
        "billing.refundtransaction",
    ),
    LockLevel.L12: (
        "kernel.streamhead",
        "kernel.eventlog",
        "kernel.outboxevent",
        "kernel.auditlog",
    ),
}

TABLE_RANKS: dict[str, tuple[LockLevel, int]] = {}
for _level, _tables in LOCK_TABLE_ORDER.items():
    for _idx, _table in enumerate(_tables, start=1):
        TABLE_RANKS[_table] = (_level, _idx)

LOCK_BATCH_LIMIT = 200

class LockOrderViolationError(DomainError):
    """锁序违例 / 未登记表 / 非法层级统一异常。"""

    def __init__(
        self,
        code: str = "lock_order_violation",
        message: str | None = None,
        status_code: int = 500,
        detail: Any | None = None,
    ) -> None:
        text = message or {
            "lock_order_violation": "检测到锁序逆序或水位下降，事务已毒化",
            "unregistered_lock_table": "表未在 L0→L12 锁序表登记或层级不匹配",
            "invalid_lock_level": "非法锁层级",
        }.get(code, "锁序违例")
        self.reason_code = code
        super().__init__(code, text, status_code, detail)

@dataclass(frozen=True)
class LockWatermark:
    level: int
    table_rank: int
    pk_repr: str
    tx_token: str

    def sort_key(self):
        return (self.level, self.table_rank, self.pk_repr)


@dataclass
class _TxFrame:
    frame_id: int
    watermark: LockWatermark | None = None
    held_tables: set[str] = field(default_factory=set)
    held_keys: set[tuple[int, int, str]] = field(default_factory=set)
    poisoned: bool = False


@dataclass
class _GuardState:
    tx_frames: list[_TxFrame] = field(default_factory=list)

    def reset(self) -> None:
        self.tx_frames = []


_state = threading.local()
_frame_ids = itertools.count(1)


def _get_state() -> _GuardState:
    state = getattr(_state, "guard", None)
    if state is None:
        state = _GuardState()
        _state.guard = state
    return state


def install_atomic_hooks() -> None:
    """幂等挂载 Atomic.__enter__/__exit__ 事务帧栈钩子。"""
    atomic_cls = transaction.Atomic
    if getattr(atomic_cls.__enter__, "_dawn_tx_frames", False):
        return
    orig_enter = atomic_cls.__enter__
    orig_exit = atomic_cls.__exit__

    def _frame_enter(self):
        result = orig_enter(self)
        state = _get_state()
        parent = state.tx_frames[-1] if state.tx_frames else None
        state.tx_frames.append(
            _TxFrame(
                frame_id=next(_frame_ids),
                watermark=parent.watermark if parent else None,
                held_tables=set(parent.held_tables) if parent else set(),
                held_keys=set(parent.held_keys) if parent else set(),
            )
        )
        return result

    def _frame_exit(self, exc_type, exc_value, traceback):
        state = _get_state()
        frames = state.tx_frames
        frame = frames[-1] if frames else None
        try:
            conn = transaction.get_connection(getattr(self, "using", None))
            rolled_back = (
                exc_type is not None
                or bool(getattr(conn, "needs_rollback", False))
                or bool(getattr(conn, "closed_in_transaction", False))
            )
        except Exception:
            rolled_back = exc_type is not None
        try:
            result = orig_exit(self, exc_type, exc_value, traceback)
        except BaseException:
            if frame is not None and frames and frames[-1] is frame:
                frames.pop()
            raise
        if frame is not None and frames and frames[-1] is frame:
            frames.pop()
            if not rolled_back and frames:
                parent = frames[-1]
                if frame.watermark is not None and (
                    parent.watermark is None
                    or frame.watermark.sort_key() > parent.watermark.sort_key()
                ):
                    parent.watermark = frame.watermark
                parent.held_tables.update(frame.held_tables)
                parent.held_keys.update(frame.held_keys)
                parent.poisoned = parent.poisoned or frame.poisoned
        return result

    _frame_enter._dawn_tx_frames = True
    _frame_exit._dawn_tx_frames = True
    atomic_cls.__enter__ = _frame_enter
    atomic_cls.__exit__ = _frame_exit

def _canonical_pk(pk: Any) -> tuple[Any, str]:
    if isinstance(pk, uuid.UUID):
        return pk, pk.hex
    if isinstance(pk, int) and not isinstance(pk, bool):
        return pk, f"i{int(pk):020d}"
    if isinstance(pk, str):
        text = pk.strip()
        try:
            parsed = uuid.UUID(text)
            return parsed, parsed.hex
        except (ValueError, AttributeError):
            if text.lstrip("-").isdigit():
                value = int(text)
                return value, f"i{value:020d}"
            return text, f"s{text}"
    raise DomainError(
        "lock_key_invalid", f"不支持的主键类型: {type(pk).__name__}", 409
    )


def _normalize_pks(model_cls: type[Model], pks: Sequence[Any]):
    raw = [] if pks is None else list(pks)
    if not raw:
        raise DomainError("lock_empty_pks", "锁定主键列表不能为空", 422)
    if len(raw) > LOCK_BATCH_LIMIT:
        raise DomainError("lock_batch_too_large", "单次锁定主键数不得超过 200", 422)

    pk_field = model_cls._meta.pk
    if pk_field is None:
        raise LockOrderViolationError("unregistered_lock_table")

    normalized: list[tuple[Any, str]] = []
    kinds = set()
    for item in raw:
        if pk_field.get_internal_type() == "UUIDField":
            if isinstance(item, uuid.UUID):
                value = item
            else:
                try:
                    value = uuid.UUID(str(item))
                except (ValueError, TypeError) as exc:
                    raise DomainError(
                        "lock_key_duplicate_conflict", "主键类型混合或非法", 409
                    ) from exc
            kinds.add("uuid")
            normalized.append(_canonical_pk(value))
        elif pk_field.get_internal_type() in {
            "BigAutoField",
            "BigIntegerField",
            "AutoField",
            "IntegerField",
            "SmallIntegerField",
        }:
            if isinstance(item, bool) or not isinstance(item, int):
                raise DomainError(
                    "lock_key_duplicate_conflict", "主键类型混合或非法", 409
                )
            kinds.add("int")
            normalized.append(_canonical_pk(item))
        else:
            kinds.add("other")
            normalized.append(_canonical_pk(item))

    if len(kinds) > 1:
        raise DomainError("lock_key_duplicate_conflict", "主键类型混合或非法", 409)

    unique: dict[str, tuple[Any, str]] = {}
    for value, canon in normalized:
        unique.setdefault(canon, (value, canon))
    ordered = sorted(unique.values(), key=lambda pair: pair[0])
    return [value for value, _canon in ordered], [canon for _value, canon in ordered]


def _meta_key(model_cls: type[Model]) -> str:
    meta = getattr(model_cls, "_meta", None)
    if meta is None:
        raise LockOrderViolationError("unregistered_lock_table")
    return f"{meta.app_label}.{meta.model_name}".lower()

def poison_tx(reason_code: str) -> None:
    """毒化当前事务，禁止调用方吞异常继续提交。"""
    connection = transaction.get_connection()
    state = _get_state()
    if state.tx_frames:
        state.tx_frames[-1].poisoned = True
    try:
        connection.needs_rollback = True
    except Exception:
        pass
    raise LockOrderViolationError(reason_code or "lock_order_violation")


def current_watermark() -> LockWatermark | None:
    state = _get_state()
    if not state.tx_frames:
        return None
    return state.tx_frames[-1].watermark


def reset_guard_for_tests(connection=None) -> None:
    state = _get_state()
    try:
        conn = connection or transaction.get_connection()
        if hasattr(conn, "_dawn_lock_watermark"):
            delattr(conn, "_dawn_lock_watermark")
        if getattr(conn, "in_atomic_block", False) and state.tx_frames:
            for frame in state.tx_frames:
                frame.watermark, frame.poisoned = None, False
                frame.held_tables.clear(); frame.held_keys.clear()
            return
    except Exception: pass
    state.reset()

@contextmanager
def lock_scope():
    """测试/指标用途的上下文，不改变水位语义。"""
    yield current_watermark()


def service_scope(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        with service_tx_scope():
            return fn(*args, **kwargs)

    return wrapper


@contextmanager
def service_tx_scope():
    """服务事务边界不改变水位；事务帧栈负责 savepoint 合并/回滚恢复。"""
    yield


def lock_rows(
    model_cls: type[Model],
    pks: Sequence[Any],
    *,
    level: LockLevel | None = None,
    nowait: bool = False,
    require_all: bool = True,
) -> list[Model]:
    """按全局锁序锁定模型行；返回按主键升序的锁定对象列表。"""
    connection = transaction.get_connection()
    state = _get_state()
    if not connection.in_atomic_block:
        state.reset()
        raise DomainError(
            "transaction_required",
            "lock_rows 必须在 transaction.atomic() 内调用",
            500,
            {"legacy_code": "LOCK_OUTSIDE_TRANSACTION"},
        )
    if not state.tx_frames:
        state.reset()
        raise DomainError(
            "transaction_required",
            "lock_rows 必须在 transaction.atomic() 内调用",
            500,
            {"legacy_code": "LOCK_OUTSIDE_TRANSACTION"},
        )
    frame = state.tx_frames[-1]
    if frame.poisoned:
        raise LockOrderViolationError("lock_order_violation")

    meta_key = _meta_key(model_cls)
    registered = TABLE_RANKS.get(meta_key)
    if registered is None:
        raise LockOrderViolationError(
            "unregistered_lock_table", f"表 {meta_key} 未登记", 500
        )
    if level is None:
        level = registered[0]
    if not isinstance(level, LockLevel):
        try:
            level = LockLevel(int(level))
        except (ValueError, TypeError) as exc:
            raise LockOrderViolationError("invalid_lock_level") from exc
    if registered[0] != level:
        raise LockOrderViolationError(
            "unregistered_lock_table",
            f"表 {meta_key} 未在 {level.name} 登记",
            500,
            {"table": meta_key, "level": int(level)},
        )
    rank = registered[1]

    tx_token = f"{id(connection)}:{frame.frame_id}"
    values, canons = _normalize_pks(model_cls, pks)
    keys = [(int(level), rank, canon) for canon in canons]

    watermark = frame.watermark
    for key_sort in keys:
        if key_sort in frame.held_keys:
            continue
        if watermark is not None and key_sort < watermark.sort_key():
            poison_tx("lock_order_violation")

    queryset = model_cls.objects.select_for_update(of=("self",), nowait=nowait)
    rows = list(queryset.filter(pk__in=values).order_by("pk"))
    if require_all and len(rows) != len(values):
        missing = set(values) - {row.pk for row in rows}
        raise DomainError(
            "lock_row_not_found",
            "锁定目标行不存在或不可见",
            404,
            {"missing_count": len(missing)},
        )

    found_keys = []
    for row in rows:
        _val, canon = _canonical_pk(row.pk)
        found_keys.append((int(level), rank, canon))

    new_watermark = watermark
    if found_keys:
        max_key = max(found_keys)
        candidate = LockWatermark(max_key[0], max_key[1], max_key[2], tx_token)
        if new_watermark is None or candidate.sort_key() > new_watermark.sort_key():
            new_watermark = candidate
        frame.held_tables.add(meta_key)
        frame.held_keys.update(found_keys)
    if new_watermark is not None:
        frame.watermark = new_watermark

    try:
        connection._dawn_lock_watermark = new_watermark
    except Exception:
        pass
    return rows


def lock_one(
    model_cls: type[Model],
    pk: Any,
    *,
    level: LockLevel | None = None,
    nowait: bool = False,
) -> Model:
    return lock_rows(
        model_cls, [pk], level=level, nowait=nowait, require_all=True
    )[0]


install_atomic_hooks()