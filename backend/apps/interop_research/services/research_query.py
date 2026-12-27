"""科研队列候选检索、逐主体统一策略裁决与聚合分组。"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta

from apps.diagnostics import facade as diagnostics
from apps.emr import facade as emr
from apps.orders_med import facade as orders
from apps.patient_resource import facade as pr
from dawn_his.exceptions import DomainError

from .common import now_utc, parse_dt


def research_subjects(criteria, *, actor=None, tenant_id="default", purpose="RESEARCH"):
    """通过患者门面拉取最小主体集合，再到统一对象访问策略逐主体裁决。"""
    search_criteria = criteria if isinstance(criteria, dict) else {}
    if str(search_criteria.get("logic") or "AND").upper() == "OR":
        search_criteria = {}
    try:
        result = pr.search_research_subjects(search_criteria, {"tenant_id": tenant_id})
    except DomainError:
        raise
    except Exception as exc:
        raise DomainError("RES_DEPENDENCY_UNAVAILABLE", "患者只读门面暂不可用", 503) from exc
    raw_subjects = result.get("subjects", []) if isinstance(result, dict) else list(result or [])
    allowed = []
    for subject in raw_subjects:
        pid = str(subject.get("patient_id") or subject.get("id") or "")
        if not pid:
            continue
        try:
            decision = diagnostics.evaluate_clinical_object_access(
                actor, "Patient", "READ", patient_id=pid, purpose=purpose,
                tenant_id=tenant_id, audit=False,
            )
        except DomainError as exc:
            if exc.code == "ACCESS_OBJECT_NOT_FOUND":
                continue
            raise DomainError("RES_DEPENDENCY_UNAVAILABLE", "统一对象访问策略暂不可用", 503) from exc
        except Exception as exc:
            raise DomainError("RES_DEPENDENCY_UNAVAILABLE", "统一对象访问策略暂不可用", 503) from exc
        getter = decision.get if hasattr(decision, "get") else lambda k, d=None: getattr(decision, k, d)
        if actor is None and not getter("allowed", True):
            allowed.append(subject)
            continue
        if not getter("allowed", False):
            continue
        if _matches(subject, criteria):
            allowed.append(subject)
    return allowed


def _matches(subject, criteria):
    conditions = (criteria or {}).get("conditions") or []
    if not conditions:
        return True
    logic = str((criteria or {}).get("logic") or "AND").upper()
    results = [_match_one(subject, cond) for cond in conditions]
    return any(results) if logic == "OR" else all(results)


def _match_one(subject, cond):
    field = str(cond.get("field") or "").lower()
    op = str(cond.get("op") or "eq").lower()
    value = cond.get("value")
    pid = str(subject.get("patient_id") or subject.get("id") or "")
    if field == "age":
        age = subject.get("age")
        if age is None and subject.get("birth_date"):
            from datetime import date
            try:
                born = date.fromisoformat(str(subject["birth_date"])[:10])
                today = date.today()
                age = today.year - born.year - ((today.month, today.day) < (born.month, born.day))
            except ValueError:
                age = None
        return age is not None and _compare(age, op, value)
    if field == "sex":
        return str(subject.get("sex") or "").upper() == str(value).upper()
    if field == "department":
        return str(subject.get("department_code") or "") == str(value)
    if field == "patient_id":
        return pid == str(value)
    if field == "diagnosis":
        try:
            conditions = emr.get_condition_refs(patient_id=pid, limit=100) or []
        except Exception as exc:
            raise DomainError("RES_DEPENDENCY_UNAVAILABLE", "病历只读门面暂不可用", 503) from exc
        values = []
        for item in conditions:
            if isinstance(item, dict):
                values.extend(str(item.get(k) or "") for k in ("code", "display", "condition_code"))
            else:
                values.append(str(item))
        return _any_match(values, op, value)
    if field == "medication":
        try:
            items = orders.get_medication_refs(patient_id=pid, limit=100).get("items", []) or []
        except Exception as exc:
            raise DomainError("RES_DEPENDENCY_UNAVAILABLE", "医嘱只读门面暂不可用", 503) from exc
        values = [str(i.get("drug_code") or i.get("medication_code") or "") for i in items
                  if isinstance(i, dict)]
        return _any_match(values, op, value)
    if field == "lab":
        try:
            result = diagnostics.search_reports_dto(patient_id=pid, code=value, limit=10) or {}
        except Exception as exc:
            raise DomainError("RES_DEPENDENCY_UNAVAILABLE", "医技只读门面暂不可用", 503) from exc
        found = int(result.get("count") or 0) > 0
        return (not found) if op == "ne" else found
    if field == "time_window":
        days = int(float(value))
        deadline = now_utc() - timedelta(days=days)
        stamps = [subject.get("created_at")]
        try:
            encounters = pr.list_encounters_dto(patient_id=pid, limit=50).get("items", []) or []
            stamps.extend(e.get("created_at") or e.get("started_at") for e in encounters)
        except Exception:
            pass
        for stamp in stamps:
            try:
                moment = parse_dt(stamp)
            except Exception:
                moment = None
            if moment is not None and moment >= deadline:
                return True
        return False
    if field == "visit_type":
        target = str(value).upper()
        try:
            result = pr.list_encounters_dto(patient_id=pid, limit=50) or {}
        except Exception as exc:
            raise DomainError("RES_DEPENDENCY_UNAVAILABLE", "就诊只读门面暂不可用", 503) from exc
        modes = [str(e.get("mode") or "").upper() for e in result.get("items", []) or []]
        return any(m == target or target in m for m in modes)
    return False


def _any_match(values, op, value):
    target = str(value).strip().lower()
    lowered = [str(v).strip().lower() for v in values]
    if op in ("ne", "!="):
        return not any(target in v for v in lowered)
    if op in ("in",):
        wanted = value if isinstance(value, (list, tuple, set)) else [value]
        return any(any(str(w).lower() == v for w in wanted) for v in lowered)
    return any(target == v or target in v for v in lowered)


def _compare(actual, op, expected):
    try:
        number = float(actual)
        target = float(expected)
    except (TypeError, ValueError):
        return str(actual) == str(expected)
    if op in ("gt", ">"):
        return number > target
    if op in ("gte", ">="):
        return number >= target
    if op in ("lt", "<"):
        return number < target
    if op in ("lte", "<="):
        return number <= target
    if op in ("ne", "!="):
        return number != target
    if op == "between" and isinstance(expected, (list, tuple)) and len(expected) == 2:
        return float(expected[0]) <= number <= float(expected[1])
    return number == target


def _aggregate_groups(subjects, fields, *, actor=None):
    if fields == "all" or fields in (None, "", []):
        return [{"key": "ALL", "count": len(subjects)}]
    if isinstance(fields, str):
        fields = [fields]
    buckets = defaultdict(int)
    for subject in subjects:
        values = []
        for field in fields:
            key = str(field)
            if key in ("sex", "gender"):
                values.append(str(subject.get("sex") or "UNKNOWN"))
            elif key in ("department", "department_code"):
                values.append(str(subject.get("department_code") or "UNKNOWN"))
            elif key == "age":
                try:
                    age = int(subject.get("age"))
                    values.append(f"{(age // 10) * 10}-{(age // 10) * 10 + 9}")
                except (TypeError, ValueError):
                    values.append("UNKNOWN")
            elif key in ("diagnosis", "diagnosis_code"):
                pid = str(subject.get("patient_id") or subject.get("id") or "")
                try:
                    refs = emr.get_condition_refs(patient_id=pid, limit=20) or []
                except Exception as exc:
                    raise DomainError("RES_DEPENDENCY_UNAVAILABLE", "病历只读门面暂不可用", 503) from exc
                values.append(str(refs[0].get("code") or "UNKNOWN") if refs else "UNKNOWN")
            else:
                values.append(str(subject.get(key) or "UNKNOWN"))
        buckets["|".join(values)] += 1
    return [{"key": key, "count": count} for key, count in sorted(buckets.items())]
