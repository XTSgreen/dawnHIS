"""统一临床对象访问策略模块入口（供模块内与下游经门面复用）。"""

from .access_guard import (
    AccessDecision, enforce_decision, evaluate_clinical_object_access,
)
from .access_query import (
    get_detail, get_trend, list_dispatch, list_objects, list_specimens,
)
from .fhir_service import fhir_read, fhir_write, map_fhir_resource

__all__ = [
    "AccessDecision", "enforce_decision", "evaluate_clinical_object_access",
    "fhir_read", "fhir_write", "get_detail", "get_trend", "list_dispatch",
    "list_objects", "list_specimens", "map_fhir_resource",
]
