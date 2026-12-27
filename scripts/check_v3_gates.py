#!/usr/bin/env python3
"""Dawn HIS 架构与安全硬门禁（5 项）：450 行红线、单向 DAG/Facade、
根目录 LICENSE 与医疗免责声明、Core/Enterprise 隔离、微插件 DSL 安全扫描。"""

from __future__ import annotations

import ast, json, os, re, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BACKEND = ROOT / "backend"
FRONTEND_SRC = ROOT / "frontend" / "src"
LINE_LIMIT = 450

# ARCH-00 第 7 节：A -> B 表示 A 只允许直接依赖 B（唯一入口为 B 的 facade/dto/exceptions）
ALLOWED_DEPENDENCIES: dict[str, set[str]] = {
    "kernel": set(),
    "realtime": {"kernel"},
    "patient_resource": {"kernel"},
    "emr": {"kernel", "patient_resource"},
    "orders_med": {"kernel", "patient_resource", "emr"},
    "diagnostics": {"kernel", "patient_resource", "emr", "orders_med"},
    "billing": {"kernel", "patient_resource", "orders_med", "diagnostics"},
    "ai_twin": {"kernel", "patient_resource", "orders_med"},
    "interop_research": {"kernel", "patient_resource", "emr", "orders_med", "diagnostics"},
}
EXEMPT_SOURCE_MODULES = {"gateway"}
ALLOWED_CROSS_SEGMENTS = {"facade", "dto", "exceptions"}
COMMERCIAL_SEGMENTS = {"enterprise", "commercial", "dawn_enterprise", "insurance_national", "gm_hsm"}
FRONTEND_IMPORT_RES = (
    re.compile(r"""\bimport\s+["']([^"']+)["']"""),
    re.compile(r"""\b(?:import|export)\s+(?:type\s+)?[^;]*?\bfrom\s+["']([^"']+)["']"""),
    re.compile(r"""\bimport\s*\(\s*["']([^"']+)["']"""),
    re.compile(r"""\brequire\s*\(\s*["']([^"']+)["']"""),
)
FRONTEND_COMMENT_RE = re.compile(r"//[^\n]*|/\*[\s\S]*?\*/|<!--[\s\S]*?-->")


def _iter_line_limit_files():
    sources = (
        (BACKEND / "apps", {".py"}),
        (BACKEND / "dawn_his", {".py"}),
        (FRONTEND_SRC, {".ts", ".vue"}),
    )
    for base, suffixes in sources:
        if not base.exists():
            continue
        for path in sorted(base.rglob("*")):
            if not path.is_file() or path.suffix not in suffixes:
                continue
            rel_parts = path.relative_to(base).parts
            if "migrations" in rel_parts or "node_modules" in rel_parts:
                continue
            yield path


def check_line_limit() -> list[str]:
    failures: list[str] = []
    for path in _iter_line_limit_files():
        try:
            line_count = len(path.read_text(encoding="utf-8").splitlines())
        except OSError as exc:
            failures.append(f"[LINE_LIMIT] 无法读取 {path.relative_to(ROOT)}: {exc}")
            continue
        if line_count > LINE_LIMIT:
            failures.append(
                f"[LINE_LIMIT] {path.relative_to(ROOT)} 共 {line_count} 行 "
                f"(超过 {LINE_LIMIT} 行红线)"
            )
    return failures


def _parse(path: Path) -> ast.AST:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _relative_module_parts(
    file_parts: list[str], is_package: bool, level: int, module: str | None
) -> list[str]:
    if level == 0:
        return module.split(".") if module else []
    package_parts = list(file_parts) if is_package else list(file_parts[:-1])
    ascend = level - 1
    if ascend > len(package_parts):
        return []
    if ascend:
        package_parts = package_parts[:-ascend]
    if module:
        package_parts.extend(module.split("."))
    return package_parts


def _check_import_node(
    node: ast.Import | ast.ImportFrom,
    *,
    source_module: str,
    file_parts: list[str],
    is_package: bool,
    relative_path: str,
) -> list[str]:
    failures: list[str] = []
    if isinstance(node, ast.Import):
        for alias in node.names:
            parts = alias.name.split(".")
            if len(parts) < 2 or parts[0] != "apps":
                continue
            target = parts[1]
            sub_parts = parts[2:]
            failures.extend(
                _validate_cross_module(
                    target=target,
                    sub_parts=sub_parts,
                    imported_names=[],
                    source_module=source_module,
                    lineno=node.lineno,
                    relative_path=relative_path,
                    root_import=not sub_parts,
                )
            )
        return failures

    module_name = node.module or ""
    base_parts = _relative_module_parts(file_parts, is_package, node.level, module_name)
    imported_names = [alias.name for alias in node.names]
    if len(base_parts) >= 2 and base_parts[0] == "apps":
        failures.extend(
            _validate_cross_module(
                target=base_parts[1],
                sub_parts=base_parts[2:],
                imported_names=imported_names,
                source_module=source_module,
                lineno=node.lineno,
                relative_path=relative_path,
            )
        )
    elif base_parts == ["apps"]:
        for name in imported_names:
            failures.extend(
                _validate_cross_module(
                    target=name,
                    sub_parts=[],
                    imported_names=[],
                    source_module=source_module,
                    lineno=node.lineno,
                    relative_path=relative_path,
                    root_import=True,
                )
            )
    return failures


def _validate_cross_module(
    *,
    target: str,
    sub_parts: list[str],
    imported_names: list[str],
    source_module: str,
    lineno: int,
    relative_path: str,
    root_import: bool = False,
) -> list[str]:
    if target == source_module:
        return []
    if target not in ALLOWED_DEPENDENCIES:
        return [
            f"[DAG] {relative_path}:{lineno} 导入了未登记模块 apps.{target}"
        ]

    failures: list[str] = []
    allowed = ALLOWED_DEPENDENCIES[source_module]
    if target not in allowed:
        failures.append(
            f"[DAG] {relative_path}:{lineno} 模块 {source_module} 禁止依赖 "
            f"apps.{target}（允许上游：{sorted(allowed) or '无'}）"
        )

    if sub_parts:
        first_segment = sub_parts[0]
        if first_segment not in ALLOWED_CROSS_SEGMENTS:
            failures.append(
                f"[FACADE] {relative_path}:{lineno} 跨模块导入 "
                f"apps.{target}.{'.'.join(sub_parts)} 越界；"
                f"仅允许 facade/dto/exceptions"
            )
    elif root_import:
        failures.append(
            f"[FACADE] {relative_path}:{lineno} 禁止直接导入模块根 apps.{target}；"
            f"仅允许 facade/dto/exceptions"
        )
    else:
        # from apps.<target> import <names>：仅允许 facade/dto/exceptions 名称
        invalid_names = [
            name for name in imported_names if name not in ALLOWED_CROSS_SEGMENTS
        ]
        if invalid_names:
            failures.append(
                f"[FACADE] {relative_path}:{lineno} 从 apps.{target} 导入 "
                f"{invalid_names} 越界；仅允许 facade/dto/exceptions"
            )
    return failures


def check_module_boundaries() -> list[str]:
    failures: list[str] = []
    apps_dir = BACKEND / "apps"
    if not apps_dir.exists():
        return failures

    for module_dir in sorted(p for p in apps_dir.iterdir() if p.is_dir()):
        if module_dir.name == "__pycache__":
            continue
        source_module = module_dir.name
        if source_module not in EXEMPT_SOURCE_MODULES and (
            source_module not in ALLOWED_DEPENDENCIES
        ):
            failures.append(
                f"[DAG] 发现未登记模块目录 backend/apps/{source_module}"
            )
            continue
        if source_module in EXEMPT_SOURCE_MODULES:
            continue

        for path in sorted(module_dir.rglob("*.py")):
            rel_to_module = path.relative_to(module_dir)
            if "__pycache__" in rel_to_module.parts:
                continue
            if "tests" in rel_to_module.parts:
                continue
            relative_path = str(path.relative_to(ROOT))
            try:
                tree = _parse(path)
            except (OSError, SyntaxError) as exc:
                failures.append(f"[DAG] 无法解析 {relative_path}: {exc}")
                continue

            backend_rel = path.relative_to(BACKEND)
            is_package = path.name == "__init__.py"
            file_parts = list(backend_rel.with_suffix("").parts)
            if is_package:
                file_parts = file_parts[:-1]

            for node in ast.walk(tree):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    failures.extend(
                        _check_import_node(
                            node,
                            source_module=source_module,
                            file_parts=file_parts,
                            is_package=is_package,
                            relative_path=relative_path,
                        )
                    )
    return failures


def check_license_and_disclaimer(root: Path | None = None) -> list[str]:
    base = root or ROOT
    failures: list[str] = []
    try:
        text = (base / "LICENSE").read_text(encoding="utf-8")
        if "Apache License" not in text or "Version 2.0" not in text:
            failures.append("[LICENSE] LICENSE 必须包含 Apache License Version 2.0")
    except OSError as exc:
        failures.append(f"[LICENSE] 无法读取 LICENSE: {exc}")
    try:
        if not (base / "MEDICAL_DISCLAIMER.md").read_text(encoding="utf-8").strip():
            failures.append("[MEDICAL_DISCLAIMER] MEDICAL_DISCLAIMER.md 不能为空")
    except OSError as exc:
        failures.append(f"[MEDICAL_DISCLAIMER] 无法读取 MEDICAL_DISCLAIMER.md: {exc}")
    return failures


def _commercial_match(dotted: str) -> str | None:
    parts = [p for p in re.split(r"[./@\\-]+", dotted) if p]
    for index, part in enumerate(parts):
        if part in COMMERCIAL_SEGMENTS or part.startswith("vendor_"):
            return ".".join(parts[max(0, index - 1): index + 1])
    return None


def _display_path(path: Path) -> str:
    return str(path.relative_to(ROOT)) if path.is_relative_to(ROOT) else str(path)


def check_core_enterprise_isolation(
    backend_apps: Path | None = None, frontend_src: Path | None = None,
) -> list[str]:
    failures: list[str] = []
    apps_dir = backend_apps or (BACKEND / "apps")
    fe_dir = frontend_src or FRONTEND_SRC
    if apps_dir.exists():
        for path in sorted(apps_dir.rglob("*.py")):
            rel_parts = path.relative_to(apps_dir).parts
            if "__pycache__" in rel_parts or "migrations" in rel_parts:
                continue
            rel = _display_path(path)
            try:
                tree = _parse(path)
            except (OSError, SyntaxError) as exc:
                failures.append(f"[CORE_BOUNDARY] 无法解析 {rel}: {exc}")
                continue
            base_path = path.relative_to(BACKEND) if path.is_relative_to(BACKEND) else path
            file_parts = list(base_path.with_suffix("").parts)
            is_package = path.name == "__init__.py"
            if is_package:
                file_parts = file_parts[:-1]
            for node in ast.walk(tree):
                names: list[str] = []
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    base = _relative_module_parts(file_parts, is_package, node.level, node.module or "")
                    if base:
                        base_name = ".".join(base)
                        names = [base_name] if _commercial_match(base_name) else [
                            ".".join(base + [a.name]) for a in node.names if a.name != "*"
                        ]
                elif isinstance(node, ast.Call):
                    func = node.func
                    is_dynamic = ((isinstance(func, ast.Name) and func.id == "__import__")
                                  or (isinstance(func, ast.Attribute) and func.attr == "import_module"))
                    arg = node.args[0] if node.args else None
                    if is_dynamic and isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        names = [arg.value]
                for name in names:
                    hit = _commercial_match(name)
                    if hit:
                        failures.append(
                            f"[CORE_BOUNDARY] {rel}:{node.lineno} Core 禁止导入/"
                            f"探测商业扩展路径 {name}（命中 {hit}）"
                        )
    if fe_dir.exists():
        for path in sorted(fe_dir.rglob("*")):
            if (not path.is_file()
                    or path.suffix not in {".ts", ".vue", ".js", ".tsx", ".jsx"}
                    or "node_modules" in path.parts):
                continue
            rel = _display_path(path)
            try:
                text = path.read_text(encoding="utf-8")
            except OSError as exc:
                failures.append(f"[CORE_BOUNDARY] 无法读取 {rel}: {exc}")
                continue
            cleaned = FRONTEND_COMMENT_RE.sub(
                lambda match: re.sub(r"[^\n]", " ", match.group(0)), text
            )
            imports: dict[tuple[int, str], None] = {}
            for pattern in FRONTEND_IMPORT_RES:
                for match in pattern.finditer(cleaned):
                    spec = match.group(1)
                    imports[(cleaned.count("\n", 0, match.start()) + 1, spec)] = None
            for (lineno, spec) in imports:
                hit = _commercial_match(spec)
                if hit:
                    failures.append(
                        f"[CORE_BOUNDARY] {rel}:{lineno} 前端 Core 禁止导入/"
                        f"探测商业扩展路径 {spec}（命中 {hit}）"
                    )
    return failures


def _load_plugin_dsl_module():
    backend = str(BACKEND)
    if backend not in sys.path:
        sys.path.insert(0, backend)
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "dawn_his.settings")
    import django
    from django.apps import apps as django_apps
    if not django_apps.ready:
        django.setup()
    from apps.ai_twin.services import plugin_dsl
    return plugin_dsl


def check_plugin_dsl_security(root: Path | None = None, dsl_module=None) -> list[str]:
    failures: list[str] = []
    base = root or ROOT
    try:
        module = dsl_module or _load_plugin_dsl_module()
        validate = module.validate_plugin_dsl
        execute = module.execute_dsl
        sample = module.SYNTHETIC_PATIENT_SAMPLE
    except Exception as exc:  # noqa: BLE001
        return [f"[PLUGIN_DSL] 无法加载 plugin_dsl 校验器: {exc}"]

    def drill(label: str, payload) -> None:
        try:
            validated = validate(payload)
            execute(validated, sample)
        except Exception as exc:  # noqa: BLE001
            code = getattr(exc, "code", type(exc).__name__)
            failures.append(f"[PLUGIN_DSL] {label} 校验失败 ({code}): {exc}")

    demo = getattr(module, "DEMO_CARDIOLOGY_PLUGIN_DSL", None)
    if demo is None:
        failures.append("[PLUGIN_DSL] 缺少 DEMO_CARDIOLOGY_PLUGIN_DSL")
    else:
        drill("DEMO_CARDIOLOGY_PLUGIN_DSL", demo)
    if base.exists():
        for path in sorted(base.rglob("*plugin*.dsl.json")):
            if (not path.is_file() or any(
                    p in {"node_modules", ".git", "__pycache__"} for p in path.parts)):
                continue
            rel = _display_path(path)
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except Exception as exc:  # noqa: BLE001
                failures.append(f"[PLUGIN_DSL] {rel} 读取或 JSON 非法: {exc}")
                continue
            drill(rel, payload)
    return failures


def main() -> int:
    failures: list[str] = []
    failures.extend(check_line_limit())
    failures.extend(check_module_boundaries())
    failures.extend(check_license_and_disclaimer())
    failures.extend(check_core_enterprise_isolation())
    failures.extend(check_plugin_dsl_security())

    if failures:
        print("[FAIL] Dawn HIS v3.1 架构与安全硬门禁未通过：")
        for item in failures:
            print(f"  - {item}")
        return 1

    print("[PASS] Dawn HIS v3.1 架构与安全硬门禁全部通过（5 项）：")
    print("  - 检查 1：450 行红线（含空行，排除 migrations/）0 违规")
    print("  - 检查 2：严格单向 DAG 与 Facade 边界 AST 扫描 0 违规")
    print("  - 检查 3：LICENSE 与 MEDICAL_DISCLAIMER.md 完整性校验通过")
    print("  - 检查 4：Core -> Enterprise 反向导入扫描 0 违规")
    print("  - 检查 5：微插件示例与种子 DSL 安全扫描 0 违规")
    return 0


if __name__ == "__main__":
    sys.exit(main())
