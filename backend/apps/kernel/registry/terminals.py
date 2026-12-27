"""角色终端模板、允许类型与默认终端唯一真相源（修复 E2E-08 / C01）。"""

from __future__ import annotations

# 每个角色的默认模板终端编码（前端派生动态终端以该编码为前缀）。
ROLE_TERMINAL_TEMPLATES: dict[str, str] = {
    "sys_admin": "ADMIN-01",
    "sec_auditor": "ADMIN-02",
    "front_desk": "CASH-01",
    "outpatient_doc": "OPD-01",
    "inpatient_doc": "IPD-01",
    "nurse": "NURSE-01",
    "pharmacist": "PHARM-01",
    "technician": "LIS-01",
    "ops_director": "OPS-01",
    "researcher": "RES-01",
}

# 角色可绑定终端类型：统一收敛到 realtime WorkstationTerminal 受控类型词表。
ROLE_ALLOWED_TERMINAL_TYPES: dict[str, tuple[str, ...]] = {
    "sys_admin": ("ADMIN", "OPS_DIRECTOR"),
    "sec_auditor": ("ADMIN",),
    "front_desk": ("CASHIER",),
    "outpatient_doc": ("OPD_DOC",),
    "inpatient_doc": ("IPD_DOC",),
    "nurse": ("NURSE_STATION",),
    "pharmacist": ("PHARMACY",),
    "technician": ("LIS_TECH", "PACS_TECH"),
    "ops_director": ("OPS_DIRECTOR", "ADMIN"),
    "researcher": ("ADMIN",),
}

ROLE_WORKSTATION_TYPES: dict[str, str] = {
    role: types[0] for role, types in ROLE_ALLOWED_TERMINAL_TYPES.items()
}

# 兼容旧文档/外部接入的类型别名，统一归一化到受控 terminal_type。
TERMINAL_TYPE_ALIASES: dict[str, str] = {
    "OPD_DOCTOR": "OPD_DOC",
    "IPD_DOCTOR": "IPD_DOC",
    "LIS": "LIS_TECH",
    "PACS": "PACS_TECH",
    "OPS": "OPS_DIRECTOR",
    "RESEARCH": "ADMIN",
    "QUEUE_DISPLAY": "QUEUE_SCREEN",
    "PHARMACY_DISPLAY": "PHARMACY_SCREEN",
    "QUEUE_BOARD": "QUEUE_SCREEN",
    "PHARMACY_BOARD": "PHARMACY_SCREEN",
}

# (terminal_code, name, terminal_type, department_code)
DEFAULT_TERMINALS: tuple[tuple[str, str, str, str], ...] = (
    ("ADMIN-01", "管理终端", "ADMIN", ""),
    ("ADMIN-02", "安全审计终端", "ADMIN", ""),
    ("RES-01", "科研工作站", "ADMIN", ""),
    ("AUDIT-01", "审计工作站", "ADMIN", ""),
    ("KIOSK-01", "自助机", "KIOSK", ""),
    ("QUEUE-01", "候诊大屏", "QUEUE_SCREEN", "ED"),
    ("PHARM-DISP-01", "药房取药屏", "PHARMACY_SCREEN", "OPD_PHARM"),
    ("OPD-01", "门诊医生站", "OPD_DOC", "OPD"),
    ("IPD-01", "住院医生站", "IPD_DOC", "IPD"),
    ("NURSE-01", "护士站", "NURSE_STATION", "IPD"),
    ("PHARM-01", "药房工作站", "PHARMACY", "PHARM"),
    ("LIS-01", "检验技师站", "LIS_TECH", "LAB"),
    ("PACS-01", "影像技师站", "PACS_TECH", "RAD"),
    ("CASH-01", "收费工作站", "CASHIER", "FIN"),
    ("OPS-01", "运营指挥台", "OPS_DIRECTOR", "OPS"),
)

PUBLIC_TERMINALS: tuple[tuple[str, str, str, str], ...] = tuple(
    item for item in DEFAULT_TERMINALS if item[2] in {"KIOSK", "QUEUE_SCREEN", "PHARMACY_SCREEN"}
)


def normalize_terminal_type(value) -> str:
    text = str(value or "").strip().upper()
    return TERMINAL_TYPE_ALIASES.get(text, text)


def default_terminal_code(role: str) -> str:
    return ROLE_TERMINAL_TEMPLATES[str(role)]


def allowed_terminal_types(role: str) -> tuple[str, ...]:
    return ROLE_ALLOWED_TERMINAL_TYPES.get(str(role), ())


def terminal_registry_catalog() -> dict:
    return {
        "role_terminal_templates": dict(ROLE_TERMINAL_TEMPLATES),
        "role_allowed_terminal_types": {
            role: list(types) for role, types in ROLE_ALLOWED_TERMINAL_TYPES.items()
        },
        "terminal_type_aliases": dict(TERMINAL_TYPE_ALIASES),
        "default_terminals": [
            {
                "terminal_code": code,
                "name": name,
                "terminal_type": terminal_type,
                "department_code": department,
            }
            for code, name, terminal_type, department in DEFAULT_TERMINALS
        ],
    }
