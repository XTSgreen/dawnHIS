"""架构与安全硬门禁负例自测（Core 反向导入与恶意微插件 DSL）。"""

from __future__ import annotations

import copy
import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]


def _load_gates():
    spec = importlib.util.spec_from_file_location(
        "dawn_v31_gates", ROOT / "scripts" / "check_v3_gates.py",
    )
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


GATES = _load_gates()


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def test_check4_detects_core_commercial_imports(tmp_path):
    apps = tmp_path / "backend" / "apps"
    fe = tmp_path / "frontend" / "src"
    _write(apps / "kernel" / "good.py", "from apps.patient_resource.facade import x\n")
    _write(apps / "kernel" / "bad_import.py", "import apps.enterprise.billing\n")
    _write(apps / "emr" / "bad_from.py", "from commercial.hsm import sign\n")
    _write(
        apps / "emr" / "bad_dynamic.py",
        "import importlib\nimportlib.import_module('dawn_enterprise.plugin')\n",
    )
    _write(apps / "orders_med" / "bad_vendor.py", "import vendor_pacs_bridge\n")
    _write(fe / "good.ts", "import api from './api'\nexport { api }\n")
    _write(fe / "bad.ts", "import ui from '@dawn/enterprise/ui'\n")
    _write(fe / "bad.vue", "<script>import x from 'dawn_enterprise/client'</script>\n")

    failures = GATES.check_core_enterprise_isolation(apps, fe)
    assert len(failures) == 6
    assert all("[CORE_BOUNDARY]" in item for item in failures)
    joined = "\n".join(failures)
    for token in (
        "apps.enterprise.billing", "commercial.hsm",
        "dawn_enterprise.plugin", "vendor_pacs_bridge", "@dawn/enterprise/ui",
    ):
        assert token in joined
    assert "bad.vue" in joined


def test_check4_passes_clean_core_tree(tmp_path):
    apps = tmp_path / "backend" / "apps"
    fe = tmp_path / "frontend" / "src"
    _write(apps / "kernel" / "facade.py", "from .models import StaffUser\n")
    _write(fe / "main.ts", "import { createApp } from 'vue'\nexport default createApp\n")
    assert GATES.check_core_enterprise_isolation(apps, fe) == []


def test_check5_detects_malicious_plugin_dsl(tmp_path):
    from apps.ai_twin.services.plugin_dsl import DEMO_CARDIOLOGY_PLUGIN_DSL

    unknown = copy.deepcopy(DEMO_CARDIOLOGY_PLUGIN_DSL)
    unknown["evil_field"] = "x"
    injected = copy.deepcopy(DEMO_CARDIOLOGY_PLUGIN_DSL)
    injected["title"] = "<script>alert(1)</script>"
    eval_dsl = copy.deepcopy(DEMO_CARDIOLOGY_PLUGIN_DSL)
    eval_dsl["metrics"] = [{"key": "p", "title": "p", "expr": "eval(1)"}]
    depth_dsl = copy.deepcopy(DEMO_CARDIOLOGY_PLUGIN_DSL)
    depth_dsl["metrics"] = [{"key": "p", "title": "p", "expr": "1+" * 12 + "1"}]
    attr_dsl = copy.deepcopy(DEMO_CARDIOLOGY_PLUGIN_DSL)
    attr_dsl["alerts"] = [{
        "key": "a", "title": "a", "when": "(1).real == 1", "severity": "WARN",
    }]
    for name, payload in (
        ("unknown_plugin.dsl.json", unknown),
        ("inject_plugin.dsl.json", injected),
        ("eval_plugin.dsl.json", eval_dsl),
        ("depth_plugin.dsl.json", depth_dsl),
        ("attr_plugin.dsl.json", attr_dsl),
    ):
        _write(tmp_path / name, json.dumps(payload, ensure_ascii=False))

    failures = GATES.check_plugin_dsl_security(tmp_path)
    assert len(failures) == 5
    assert all("[PLUGIN_DSL]" in item for item in failures)
    joined = "\n".join(failures)
    for name in (
        "unknown_plugin.dsl.json", "inject_plugin.dsl.json",
        "eval_plugin.dsl.json", "depth_plugin.dsl.json", "attr_plugin.dsl.json",
    ):
        assert name in joined


def test_check5_accepts_valid_demo_and_repo_baseline(tmp_path):
    from apps.ai_twin.services.plugin_dsl import DEMO_CARDIOLOGY_PLUGIN_DSL

    _write(
        tmp_path / "sample_plugin.dsl.json",
        json.dumps(DEMO_CARDIOLOGY_PLUGIN_DSL, ensure_ascii=False),
    )
    assert GATES.check_plugin_dsl_security(tmp_path) == []
    assert GATES.check_core_enterprise_isolation() == []
    assert GATES.check_plugin_dsl_security() == []


def test_check2_detects_business_module_importing_gateway(tmp_path, monkeypatch):
    backend = tmp_path / "backend"
    _write(
        backend / "apps" / "kernel" / "bad_gateway.py",
        "from apps.gateway.services.outbox_projector import x\n",
    )
    monkeypatch.setattr(GATES, "ROOT", tmp_path)
    monkeypatch.setattr(GATES, "BACKEND", backend)
    failures = GATES.check_module_boundaries()
    assert failures
    assert any("[DAG]" in item and "apps.gateway" in item for item in failures)


def test_check4_detects_multiline_frontend_commercial_import(tmp_path):
    apps = tmp_path / "backend" / "apps"
    fe = tmp_path / "frontend" / "src"
    _write(apps / "kernel" / "facade.py", "from .models import StaffUser\n")
    _write(
        fe / "multiline.ts",
        '// import {"\n  ignored\n} from "../enterprise/ignored"\n'
        'import {\n  x\n} from "../enterprise/billing"\n',
    )
    failures = GATES.check_core_enterprise_isolation(apps, fe)
    assert len(failures) == 1
    assert "[CORE_BOUNDARY]" in failures[0]
    assert "multiline.ts" in failures[0]
    assert "../enterprise/billing" in failures[0]


def test_check4_detects_adjacent_side_effect_and_from_commercial_import(tmp_path):
    apps = tmp_path / "backend" / "apps"
    fe = tmp_path / "frontend" / "src"
    _write(apps / "kernel" / "facade.py", "from .models import StaffUser\n")
    _write(
        fe / "adjacent.ts",
        'import "@dawn/enterprise/ui"\nimport x from "vue"\n'
        "const y = import('@dawn/enterprise/client')\n",
    )
    failures = GATES.check_core_enterprise_isolation(apps, fe)
    joined = "\n".join(failures)
    assert len(failures) == 2
    assert "adjacent.ts:1" in joined and "@dawn/enterprise/ui" in joined
    assert "adjacent.ts:3" in joined and "@dawn/enterprise/client" in joined
    assert '"vue"' not in joined and "@/api" not in joined


def test_check5_detects_runtime_dsl_resource_abuse(tmp_path):
    from apps.ai_twin.services.plugin_dsl import DEMO_CARDIOLOGY_PLUGIN_DSL

    evil = copy.deepcopy(DEMO_CARDIOLOGY_PLUGIN_DSL)
    evil["metrics"] = [{"key": "bomb", "title": "bomb", "expr": '"abc" * 10000'}]
    _write(
        tmp_path / "runtime_plugin.dsl.json",
        json.dumps(evil, ensure_ascii=False),
    )
    failures = GATES.check_plugin_dsl_security(tmp_path)
    assert len(failures) == 1
    assert "[PLUGIN_DSL]" in failures[0]
    assert "PLUGIN_DSL_UNSAFE_OP" in failures[0]
