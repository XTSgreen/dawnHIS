"""声明式微插件安全 DSL：白名单校验、注入扫描与无 eval 的 AST 沙箱求值。"""
from __future__ import annotations
import ast, copy, math, re, time
from dawn_his.exceptions import DomainError
from ..dto import canonical_json
PLUGIN_DSL_SCHEMA_VERSION = "micro_plugin_dsl_v1"; MAX_AST_DEPTH = 8; MAX_EVAL_STEPS = 200
MAX_COLLECTION_LEN = 100; MAX_STRING_LEN = 2048; MAX_NUMBER_ABS = 1e15
MAX_METRIC_LIST_LEN = 20; MAX_OUTPUT_BYTES = 65536
MAX_EXECUTION_MS = 50.0; MAX_DSL_BYTES = 64 * 1024
INPUT_NAMES = set("patient_context lab_trends active_orders allergies".split()); WIDGET_TYPES = set("metric_card trend_table alert_banner draft_action".split()); DRAFT_ACTION_TYPES = set("note_draft order_prefill".split())
TOP_KEYS = set("schema_version title summary department_scope inputs metrics alerts widgets draft_templates".split()); METRIC_KEYS = set("id key code name title label description expr unit precision decimals format aggregate agg thresholds ref_low ref_high range severity color visible".split())
ALERT_KEYS = set("id key code name title label message description when expr condition severity level advice suggestion suggested_action action metric metric_key threshold color visible".split()); DRAFT_KEYS = set("id key code name title label description action_type action content template body text fields params prefill summary reason notes requires_confirmation risk_level department_code destination priority tags params_ref command".split())
WIDGET_KEYS = set("type id key title label description metric metric_key metric_ref value_ref metrics codes code expr source series columns rows items data alert alert_key alerts when severity message text content action actions action_type action_ref draft draft_ref draft_template template template_ref command params_ref format unit precision order span width height variant level refs fields header footer empty_text placeholder destination target requires_confirmation visible icon tone".split())
NESTED_KEYS = METRIC_KEYS | ALERT_KEYS | WIDGET_KEYS | DRAFT_KEYS | set("value values low high min max required type name label field header align placeholder item range unit message color tone icon severity status code id key title description points observed_at collected_at flag abnormal_flag ref_low ref_high rows columns series data params prefill fields content text conditions thresholds default order visible format precision normal warning critical".split())
SAFE_FUNCTIONS = set("min max abs round count latest exists coalesce avg sum get".split())
DANGEROUS_NAMES = set("eval exec compile open __import__ globals locals vars dir getattr setattr delattr type object super input print breakpoint help memoryview classmethod staticmethod property lambda import from os sys subprocess".split())
INJECTION_PATTERNS = tuple(re.compile(p, re.IGNORECASE) for p in (r"<\s*script", r"javascript\s*:", r"\bonerror\s*=", r"\bonload\s*=", r"\bonclick\s*=", r"<\s*iframe", r"<\s*object", r"<\s*embed", r"<\s*svg", r"__import__", r"__class__", r"__subclasses__", r"__globals__", r"__builtins__", r"__dict__", r"__mro__", r"__proto__", r"\beval\s*\(", r"\bexec\s*\(", r"\bcompile\s*\(", r"\.\./", r"\.\.\\", r"document\.cookie"))
BIN_OPS = (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod); UNARY_OPS = (ast.UAdd, ast.USub, ast.Not); CMP_OPS = (ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.In, ast.NotIn)
CMP_FUNCS = {ast.Eq: lambda a, b: a == b, ast.NotEq: lambda a, b: a != b, ast.Lt: lambda a, b: a < b, ast.LtE: lambda a, b: a <= b, ast.Gt: lambda a, b: a > b, ast.GtE: lambda a, b: a >= b, ast.In: lambda a, b: a in b, ast.NotIn: lambda a, b: a not in b}
def _err(code, message, detail=None): raise DomainError(code, message, 400, detail)
def _try(fn):
    try: return fn()
    except Exception: return None
def _scan_text(text, path="$"):
    for pattern in INJECTION_PATTERNS:
        if pattern.search(text): _err("PLUGIN_DSL_INVALID", f"{path} 含禁用注入内容", {"pattern": pattern.pattern})
def _scan_value(value, path="$"):
    if isinstance(value, str): _scan_text(value, path); return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str): _err("PLUGIN_DSL_INVALID", f"{path} 字段名必须为字符串")
            _scan_text(key, path); _scan_value(item, f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value): _scan_value(item, f"{path}[{index}]")
def _require_keys(obj, allowed, path):
    if not isinstance(obj, dict): _err("PLUGIN_DSL_INVALID", f"{path} 必须为 object")
    for key in obj:
        if not isinstance(key, str) or key not in allowed: _err("PLUGIN_DSL_INVALID", f"{path} 含未知字段 {key}")
def _validate_nested(value, path):
    if isinstance(value, dict):
        _require_keys(value, NESTED_KEYS, path)
        for key, item in value.items(): _validate_nested(item, f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value): _validate_nested(item, f"{path}[{index}]")
def _check_name(name):
    if not isinstance(name, str) or not name or name.startswith("_") or "__" in name or name in DANGEROUS_NAMES: _err("PLUGIN_DSL_INVALID", f"表达式标识符非法: {name}")
def _validate_node(node, depth, max_depth):
    if isinstance(node, ast.Expression): return _validate_node(node.body, depth, max_depth)
    if depth > max_depth: _err("PLUGIN_DSL_AST_DEPTH_EXCEEDED", "表达式 AST 深度超限")
    if isinstance(node, ast.Constant):
        if not isinstance(node.value, (int, float, str, bool, type(None))): _err("PLUGIN_DSL_INVALID", "表达式字面量类型不允许")
        if isinstance(node.value, str) and len(node.value) > MAX_STRING_LEN: _err("PLUGIN_DSL_INVALID", "表达式字符串过长")
        if isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            if (isinstance(node.value, float) and not math.isfinite(node.value)) or abs(node.value) > MAX_NUMBER_ABS:
                _err("PLUGIN_DSL_INVALID", "表达式数值超出安全范围")
        return
    if isinstance(node, ast.Name): return _check_name(node.id)
    nd = depth + 1
    compound = (ast.Call, ast.BinOp, ast.UnaryOp, ast.BoolOp, ast.Compare, ast.IfExp, ast.List, ast.Tuple, ast.Subscript)
    if not isinstance(node, compound): _err("PLUGIN_DSL_INVALID", f"表达式节点不允许: {type(node).__name__}")
    if nd > max_depth: _err("PLUGIN_DSL_AST_DEPTH_EXCEEDED", "表达式 AST 深度超限")
    if isinstance(node, ast.Call):
        children = node.args if isinstance(node.func, ast.Name) and node.func.id in SAFE_FUNCTIONS and not node.keywords else _err("PLUGIN_DSL_INVALID", "表达式函数或参数不允许")
    elif isinstance(node, ast.BinOp): children = (node.left, node.right) if isinstance(node.op, BIN_OPS) else _err("PLUGIN_DSL_INVALID", "二元运算符不允许")
    elif isinstance(node, ast.UnaryOp): children = (node.operand,) if isinstance(node.op, UNARY_OPS) else _err("PLUGIN_DSL_INVALID", "一元运算符不允许")
    elif isinstance(node, ast.BoolOp): children = node.values if isinstance(node.op, (ast.And, ast.Or)) else _err("PLUGIN_DSL_INVALID", "布尔运算符不允许")
    elif isinstance(node, ast.Compare): children = (node.left, *node.comparators) if all(isinstance(op, CMP_OPS) for op in node.ops) else _err("PLUGIN_DSL_INVALID", "比较运算符不允许")
    elif isinstance(node, ast.IfExp): children = (node.test, node.body, node.orelse)
    elif isinstance(node, ast.Subscript): children = (node.value, node.slice) if not isinstance(node.slice, ast.Slice) else _err("PLUGIN_DSL_INVALID", "不允许切片表达式")
    else: children = node.elts
    for child in children: _validate_node(child, nd, max_depth)
def _validate_expr_text(expr, max_depth=MAX_AST_DEPTH):
    if not isinstance(expr, str) or not expr.strip(): _err("PLUGIN_DSL_INVALID", "表达式必须为非空字符串")
    if len(expr) > 4096: _err("PLUGIN_DSL_INVALID", "表达式过长")
    _scan_text(expr, "expression")
    try: tree = ast.parse(expr, mode="eval")
    except Exception as exc: _err("PLUGIN_DSL_INVALID", "表达式语法错误", {"error": str(exc)})
    _validate_node(tree, 0, int(max_depth))
    return tree
class _EvalState:
    def __init__(self, context, max_depth, max_steps, max_collection, deadline):
        self.context = context if isinstance(context, dict) else {}; self.max_depth = int(max_depth); self.max_steps = int(max_steps); self.max_collection = int(max_collection)
        self.deadline = deadline; self.steps = 0
    def enter(self):
        self.steps += 1
        if self.steps > self.max_steps: _err("PLUGIN_DSL_STEP_LIMIT_EXCEEDED", "表达式求值步数超限")
        self.check_time()
    def check_time(self):
        if self.deadline is not None and time.perf_counter() > self.deadline: _err("PLUGIN_DSL_TIMEOUT", "表达式求值超时")
    def collection(self, value):
        if isinstance(value, (list, tuple, dict, set)) and len(value) > self.max_collection: _err("PLUGIN_DSL_COLLECTION_LIMIT_EXCEEDED", "集合长度超限")
        return value
    def checked(self, value):
        if isinstance(value, str):
            if len(value) > MAX_STRING_LEN: _err("PLUGIN_DSL_UNSAFE_OP", "字符串长度超出安全上限", 400)
            return value
        if value is None or isinstance(value, bool): return value
        if isinstance(value, (int, float)):
            if (isinstance(value, float) and not math.isfinite(value)) or abs(value) > MAX_NUMBER_ABS:
                _err("PLUGIN_DSL_UNSAFE_OP", "数值超出安全范围", 400)
            return value
        return self.collection(value)
def _is_num(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)
def _num(value):
    if not _is_num(value): _err("PLUGIN_DSL_UNSAFE_OP", "仅允许数值运算", 400)
    return value
def _num_result(value):
    if isinstance(value, float) and not math.isfinite(value): _err("PLUGIN_DSL_UNSAFE_OP", "数值结果非法", 400)
    if abs(value) > MAX_NUMBER_ABS: _err("PLUGIN_DSL_UNSAFE_OP", "数值结果超出安全上限", 400)
    return value
def _resolve_name(name, state):
    _check_name(name)
    if name == "context": return state.checked(state.context)
    value = state.context.get(name)
    return state.checked(value) if value is not None else None
def _eval_binop(op, left, right):
    if isinstance(op, ast.Add):
        if isinstance(left, str) and isinstance(right, str):
            if len(left) + len(right) > MAX_STRING_LEN: _err("PLUGIN_DSL_UNSAFE_OP", "字符串拼接超出安全上限", 400)
            return left + right
        if isinstance(left, (list, tuple)) and type(left) is type(right):
            if len(left) + len(right) > MAX_COLLECTION_LEN: _err("PLUGIN_DSL_UNSAFE_OP", "集合拼接超出安全上限", 400)
            return left + right
        return _num_result(_num(left) + _num(right))
    if isinstance(op, ast.Mult):
        if not (_is_num(left) and _is_num(right)):
            _err("PLUGIN_DSL_UNSAFE_OP", "禁止序列重复乘法以防内存耗尽", 400)
        _num(left); _num(right)
        if left != 0 and right != 0 and abs(left) > MAX_NUMBER_ABS / abs(right):
            _err("PLUGIN_DSL_UNSAFE_OP", "乘法结果超出安全上限", 400)
        return _num_result(left * right)
    _num(left); _num(right)
    if isinstance(op, ast.Sub): return _num_result(left - right)
    if right == 0: return None
    if isinstance(op, ast.Div): return _num_result(left / right)
    if isinstance(op, ast.FloorDiv): return _num_result(left // right)
    return _num_result(left % right)
def _compare(left, op, right, state):
    state.checked(left); state.checked(right)
    return bool(_try(lambda: CMP_FUNCS[type(op)](left, right)))
def _numeric_items(value, state):
    if isinstance(value, dict): state.collection(value); value = list(value.values())
    if isinstance(value, (list, tuple)): state.collection(value); items = list(value)
    else: items = [value]
    result = []
    for item in items:
        state.check_time(); item = item.get("value") if isinstance(item, dict) else item
        if isinstance(item, bool) or item is None: continue
        if isinstance(item, (int, float)) and not (isinstance(item, float) and not math.isfinite(item)): result.append(item)
        elif isinstance(item, str):
            number = _try(lambda: float(item))
            if number is not None and math.isfinite(number): result.append(number)
    return result
def _safe_values(value, state):
    if isinstance(value, dict): state.collection(value); return list(value.values())
    if isinstance(value, (list, tuple)): state.collection(value); return list(value)
    return [] if value is None else [value]
def _subscript(obj, key, state):
    if obj is None: return None
    state.checked(obj)
    if isinstance(key, str) and (key.startswith("_") or "__" in key or ".." in key): _err("PLUGIN_DSL_INVALID", "下标键非法")
    if isinstance(obj, dict): return state.checked(obj.get(key))
    if (isinstance(obj, (list, tuple, str)) and isinstance(key, int) and not isinstance(key, bool)
            and -len(obj) <= key < len(obj)): return state.checked(obj[key])
    return None
def _call_safe(name, args, state):
    state.check_time()
    if name in ("min", "max"):
        vals = _safe_values(args[0], state) if len(args) == 1 else list(args)
        return None if not vals else _try(lambda: min(vals) if name == "min" else max(vals))
    if name == "abs": return _try(lambda: abs(args[0]))
    if name == "round":
        return None if not args else _try(lambda: round(args[0]) if len(args) == 1 else round(args[0], int(args[1])))
    if name == "count":
        v = args[0] if args else None
        if v is None: return 0
        state.collection(v); return len(v) if isinstance(v, (list, tuple, dict, set, str)) else 1
    if name == "latest":
        if not args or args[0] is None: return None
        seq = args[0]; state.collection(seq)
        if isinstance(seq, (list, tuple)): return seq[-1] if seq else None
        if isinstance(seq, dict): seq = list(seq.values()); return seq[-1] if seq else None
        return seq
    if name == "exists":
        v = args[0] if args else None
        if v is None: return False
        state.collection(v); return bool(len(v)) if isinstance(v, (list, tuple, dict, set, str)) else True
    if name == "coalesce": return next((x for x in args if x is not None), None)
    if name in ("avg", "sum"):
        nums = _numeric_items(args[0], state) if len(args) == 1 else _numeric_items(list(args), state)
        return (sum(nums) / len(nums) if nums else None) if name == "avg" else (sum(nums) if nums else 0)
    if name == "get":
        if len(args) < 2: _err("PLUGIN_DSL_INVALID", "get 函数参数不足")
        obj, key = args[0], args[1]; default = args[2] if len(args) > 2 else None
        if obj is None: return default
        state.collection(obj)
        if isinstance(key, str) and (key.startswith("_") or "__" in key or ".." in key): _err("PLUGIN_DSL_INVALID", "get 键非法")
        if isinstance(obj, dict) and key in obj: return obj[key]
        if isinstance(obj, dict) and isinstance(key, str) and "." in key:
            cur = obj
            for part in key.split("."):
                if part.startswith("_") or part == "" or not isinstance(cur, dict) or part not in cur: return default
                cur = cur[part]
            return cur
        if isinstance(obj, dict): return default
        if isinstance(obj, (list, tuple, str)) and isinstance(key, int) and not isinstance(key, bool) and -len(obj) <= key < len(obj): return obj[key]
        return default
    _err("PLUGIN_DSL_INVALID", f"函数不在白名单: {name}")
def _eval_node(node, state):
    state.enter()
    if isinstance(node, ast.Expression): return _eval_node(node.body, state)
    if isinstance(node, ast.Constant): return node.value
    if isinstance(node, ast.Name): return _resolve_name(node.id, state)
    if isinstance(node, (ast.List, ast.Tuple)):
        if len(node.elts) > state.max_collection: _err("PLUGIN_DSL_COLLECTION_LIMIT_EXCEEDED", "集合长度超限")
        vals = [_eval_node(item, state) for item in node.elts]
        return state.checked(tuple(vals) if isinstance(node, ast.Tuple) else vals)
    if isinstance(node, ast.UnaryOp):
        value = _eval_node(node.operand, state)
        if isinstance(node.op, ast.Not): return not value
        _num(value)
        return state.checked(+value if isinstance(node.op, ast.UAdd) else -value)
    if isinstance(node, ast.BinOp):
        return state.checked(_eval_binop(node.op, _eval_node(node.left, state), _eval_node(node.right, state)))
    if isinstance(node, ast.BoolOp):
        is_and = isinstance(node.op, ast.And); result = True if is_and else False
        for value_node in node.values:
            result = _eval_node(value_node, state)
            if (is_and and not result) or (not is_and and result): return result
        return result
    if isinstance(node, ast.Compare):
        left = _eval_node(node.left, state)
        for op, comp_node in zip(node.ops, node.comparators):
            right = _eval_node(comp_node, state)
            if not _compare(left, op, right, state): return False
            left = right
        return True
    if isinstance(node, ast.IfExp):
        return _eval_node(node.body if _eval_node(node.test, state) else node.orelse, state)
    if isinstance(node, ast.Call):
        return state.checked(_call_safe(node.func.id, [_eval_node(arg, state) for arg in node.args], state))
    if isinstance(node, ast.Subscript):
        return state.checked(_subscript(_eval_node(node.value, state), _eval_node(node.slice, state), state))
    _err("PLUGIN_DSL_INVALID", f"表达式节点不允许: {type(node).__name__}")
def evaluate_safe_expression(expr, context, *, max_depth=MAX_AST_DEPTH, max_steps=MAX_EVAL_STEPS, max_collection=MAX_COLLECTION_LEN, deadline=None):
    tree = _validate_expr_text(expr, max_depth)
    return _eval_node(tree, _EvalState(context, max_depth, max_steps, max_collection, deadline))
def _list_field(dsl, key, limit):
    raw = dsl.get(key, []); raw = [] if raw is None else raw
    if not isinstance(raw, (list, tuple)): _err("PLUGIN_DSL_INVALID", f"{key} 必须为数组")
    if len(raw) > limit: _err("PLUGIN_DSL_INVALID", f"{key} 超过上限 {limit}")
    return list(raw)
def validate_plugin_dsl(dsl):
    if not isinstance(dsl, dict): _err("PLUGIN_DSL_INVALID", "微插件 DSL 必须为 object")
    _require_keys(dsl, TOP_KEYS, "$")
    if dsl.get("schema_version") != PLUGIN_DSL_SCHEMA_VERSION: _err("PLUGIN_DSL_INVALID", f"schema_version 必须为 {PLUGIN_DSL_SCHEMA_VERSION}")
    if len(repr(dsl).encode("utf-8")) > MAX_DSL_BYTES: _err("PLUGIN_DSL_INVALID", "微插件 DSL 体积超过 64 KiB")
    _scan_value(dsl)
    for key in ("title", "summary"):
        if key in dsl and not isinstance(dsl[key], str): _err("PLUGIN_DSL_INVALID", f"{key} 必须为字符串")
    scope = dsl.get("department_scope")
    if "department_scope" in dsl and not (isinstance(scope, str) or (isinstance(scope, (list, tuple)) and all(isinstance(i, str) for i in scope))): _err("PLUGIN_DSL_INVALID", "department_scope 必须为字符串或字符串数组")
    for index, item in enumerate(_list_field(dsl, "inputs", 4)):
        path = f"inputs[{index}]"
        if isinstance(item, str): name = item
        elif isinstance(item, dict):
            _require_keys(item, {"name", "type", "key", "required"}, path)
            name = item.get("name") or item.get("type") or item.get("key"); _validate_nested(item, path)
        else: _err("PLUGIN_DSL_INVALID", f"{path} 必须为字符串")
        if name not in INPUT_NAMES: _err("PLUGIN_DSL_INVALID", f"{path} 输入白名单非法: {name}")
    specs = (("metrics", 20, METRIC_KEYS, "expr", None, MAX_AST_DEPTH), ("alerts", 10, ALERT_KEYS, "when", None, MAX_AST_DEPTH), ("widgets", 12, WIDGET_KEYS, None, "type", WIDGET_TYPES), ("draft_templates", 5, DRAFT_KEYS, None, "action_type", DRAFT_ACTION_TYPES))
    for key, limit, allowed, expr_key, enum_key, extra in specs:
        for index, item in enumerate(_list_field(dsl, key, limit)):
            path = f"{key}[{index}]"; _require_keys(item, allowed, path)
            if expr_key:
                if not isinstance(item.get(expr_key), str) or not item[expr_key].strip(): _err("PLUGIN_DSL_INVALID", f"{path}.{expr_key} 必须为非空字符串")
                _validate_expr_text(item[expr_key], MAX_AST_DEPTH); _validate_nested({k: v for k, v in item.items() if k != expr_key}, path)
            elif enum_key:
                if item.get(enum_key) not in extra: _err("PLUGIN_DSL_INVALID", f"{path}.{enum_key} 白名单非法")
                _validate_nested(item, path)
    return copy.deepcopy(dsl)
def _metric_key(metric, index): return str(metric.get("key") or metric.get("id") or metric.get("code") or f"metric_{index + 1}")
def _lookup_metric(metrics, ref):
    if ref is None: return None
    return next((m for m in metrics if str(ref) in {str(m.get("key")), str(m.get("id")), str(m.get("code"))}), None)
def _declared_inputs(dsl):
    names = []
    raw = dsl.get("inputs") if isinstance(dsl, dict) else []
    for item in raw if isinstance(raw, (list, tuple)) else []:
        if isinstance(item, str): name = item
        elif isinstance(item, dict): name = item.get("name") or item.get("type") or item.get("key")
        else: name = None
        if name in INPUT_NAMES and name not in names: names.append(name)
    return names
def _metric_scalar(value):
    if value is None or isinstance(value, bool): return True
    if isinstance(value, (int, float)):
        return not ((isinstance(value, float) and not math.isfinite(value)) or abs(value) > MAX_NUMBER_ABS)
    if isinstance(value, str): return len(value) <= MAX_STRING_LEN
    return False
def _metric_value(value):
    if isinstance(value, (list, tuple)):
        if len(value) > MAX_METRIC_LIST_LEN: _err("PLUGIN_DSL_UNSAFE_OP", "指标列表输出超出安全上限", 400)
        if not all(_metric_scalar(item) for item in value): _err("PLUGIN_DSL_UNSAFE_OP", "指标列表仅允许扁平标量", 400)
        return list(value)
    if not _metric_scalar(value): _err("PLUGIN_DSL_UNSAFE_OP", "指标输出仅允许标量或扁平短列表", 400)
    return value
def execute_dsl(dsl, context):
    validated = validate_plugin_dsl(dsl); raw_ctx = context if isinstance(context, dict) else {}
    ctx = {name: raw_ctx[name] for name in _declared_inputs(validated) if name in raw_ctx}
    start = time.perf_counter(); deadline = start + MAX_EXECUTION_MS / 1000.0
    def run_expr(expr): return evaluate_safe_expression(expr, ctx, max_depth=MAX_AST_DEPTH, max_steps=MAX_EVAL_STEPS, max_collection=MAX_COLLECTION_LEN, deadline=deadline)
    metrics_out = []
    for index, metric in enumerate(validated.get("metrics") or []):
        key = _metric_key(metric, index); title = metric.get("title") or metric.get("name") or metric.get("label") or metric.get("description") or key
        value = _metric_value(run_expr(metric["expr"]))
        metrics_out.append({"key": key, "id": str(metric.get("id") or key), "code": str(metric.get("code") or key), "name": str(metric.get("name") or title), "title": str(title), "label": str(metric.get("label") or title), "value": value, "unit": str(metric.get("unit") or ""), "precision": metric.get("precision", metric.get("decimals")), "format": str(metric.get("format") or "")})
    alerts_out = []
    for index, alert in enumerate(validated.get("alerts") or []):
        condition = run_expr(alert["when"])
        if isinstance(condition, (dict, list, tuple, set)): _err("PLUGIN_DSL_UNSAFE_OP", "告警条件必须为标量", 400)
        if not condition: continue
        key = str(alert.get("key") or alert.get("id") or alert.get("code") or f"alert_{index + 1}"); title = alert.get("title") or alert.get("name") or alert.get("label") or key; level = str(alert.get("severity") or alert.get("level") or "WARN")
        alerts_out.append({"key": key, "id": str(alert.get("id") or key), "code": str(alert.get("code") or key), "name": str(title), "title": str(title), "message": str(alert.get("message") or alert.get("description") or title), "severity": level, "level": level, "triggered": True})
    lab_trends = ctx.get("lab_trends") if isinstance(ctx.get("lab_trends"), dict) else {}
    templates = validated.get("draft_templates") or []; widgets_out = []
    for widget in validated.get("widgets") or []:
        item = copy.deepcopy(widget); wtype = widget.get("type")
        if wtype == "metric_card":
            ref = widget.get("metric") or widget.get("metric_key") or widget.get("metric_ref") or widget.get("key"); resolved = _lookup_metric(metrics_out, ref)
            if resolved is not None:
                item["value"] = resolved["value"]
                if not item.get("unit"): item["unit"] = resolved.get("unit", "")
        elif wtype == "trend_table":
            codes = widget.get("metrics") or widget.get("codes"); codes = [codes] if isinstance(codes, str) else codes
            if isinstance(codes, (list, tuple)): item["series"] = {str(c): lab_trends.get(str(c), []) for c in codes if str(c) in lab_trends}
        elif wtype == "alert_banner":
            refs = {str(x) for x in (widget.get("alerts") or [widget.get("alert")]) if x}; item["active_alerts"] = [a for a in alerts_out if not refs or str(a["key"]) in refs]
            item["triggered"] = bool(item["active_alerts"]) or bool(alerts_out)
        elif wtype == "draft_action":
            ref = widget.get("draft") or widget.get("draft_ref") or widget.get("template") or widget.get("template_ref")
            if ref is not None and any(str(ref) in {str(t.get("id")), str(t.get("key")), str(t.get("code"))} for t in templates): item["resolved_template"] = str(ref)
        widgets_out.append(item)
    drafts_out = []
    for index, template in enumerate(templates):
        key = str(template.get("id") or template.get("key") or template.get("code") or f"draft_{index + 1}"); drafts_out.append({"id": str(template.get("id") or key), "key": key, "action_type": template["action_type"], "title": str(template.get("title") or template.get("name") or template.get("label") or key), "content": str(template.get("content") or template.get("body") or template.get("text") or template.get("template") or ""), "fields": template.get("fields") or [], "params": template.get("params") or template.get("prefill") or {}, "requires_confirmation": bool(template.get("requires_confirmation", True)), "status": "DRAFT_ONLY"})
    now = time.perf_counter()
    if now > deadline: _err("PLUGIN_DSL_TIMEOUT", "微插件 DSL 执行超时")
    result = {"metrics": metrics_out, "alerts": alerts_out, "widgets": widgets_out, "draft_suggestions": drafts_out, "duration_ms": round((now - start) * 1000.0, 3)}
    if len(canonical_json(result).encode("utf-8")) > MAX_OUTPUT_BYTES: _err("PLUGIN_DSL_OUTPUT_LIMIT_EXCEEDED", "微插件输出超过 64 KiB", 400)
    return result
def _series(code, name, unit, values, low, high, flags):
    return [{"code": code, "name": name, "value": value, "unit": unit, "ref_low": low, "ref_high": high, "abnormal_flag": flag, "collected_at": f"2026-12-{day:02d}T08:00:00Z"} for day, value, flag in zip((24, 25, 26), values, flags)]
SYNTHETIC_PATIENT_SAMPLE = {
    "patient": {"patient_id": "SYNTH-PAT-0001", "mrn": "SYNTH0001", "name": "合成患者甲", "sex": "M", "age": 62, "age_display": "62岁", "department_code": "CARDIO"},
    "encounter": {"encounter_id": "SYNTH-ENC-0001", "department_code": "CARDIO", "encounter_type": "INPATIENT", "status": "ACTIVE"},
    "lab_trends": {"K": _series("K", "血钾", "mmol/L", (4.1, 4.9, 5.8), 3.5, 5.0, ("", "H", "H")),
                   "BNP": _series("BNP", "B型利钠肽", "pg/mL", (210, 345, 420), 0, 100, ("H", "H", "H")),
                   "CR": _series("CR", "肌酐", "umol/L", (88, 102, 126), 57, 111, ("", "", "H"))},
    "active_orders": [{"order_id": "SYNTH-ORD-0001", "drug_code": "SYNTH_DRUG_A", "drug_name": "合成药物A", "dose": "10", "unit": "mg", "route": "PO", "status": "ACTIVE"}],
    "allergies": [{"allergen_code": "SYNTH_ALLERGEN_A", "allergen_name": "合成过敏原A", "severity": "MODERATE"}],
}
DEMO_CARDIOLOGY_PLUGIN_DSL = {
    "schema_version": PLUGIN_DSL_SCHEMA_VERSION, "title": "心内科检验趋势速览",
    "summary": "合成脱敏示范插件：汇总 K+/BNP/CR 趋势并生成候选草稿动作。",
    "department_scope": "CARDIO", "inputs": ["patient_context", "lab_trends", "active_orders", "allergies"],
    "metrics": [{"key": "k_latest", "title": "最新血钾", "expr": "get(latest(get(lab_trends, 'K', [])), 'value', 0)", "unit": "mmol/L", "precision": 1}, {"key": "k_avg", "title": "平均血钾", "expr": "round(avg(get(lab_trends, 'K', [])), 2)", "unit": "mmol/L"},
        {"key": "bnp_latest", "title": "最新 BNP", "expr": "get(latest(get(lab_trends, 'BNP', [])), 'value', 0)", "unit": "pg/mL", "precision": 0}, {"key": "cr_latest", "title": "最新肌酐", "expr": "get(latest(get(lab_trends, 'CR', [])), 'value', 0)", "unit": "umol/L", "precision": 0},
        {"key": "k_points", "title": "血钾记录数", "expr": "count(get(lab_trends, 'K', []))"}, {"key": "allergy_count", "title": "过敏记录数", "expr": "count(context['allergies'])"}],
    "alerts": [{"key": "hyperkalemia", "title": "血钾升高预警", "when": "get(latest(get(lab_trends, 'K', [])), 'value', 0) >= 5.5", "severity": "HIGH", "message": "最新血钾达到 5.5 mmol/L 及以上，需复核。"}, {"key": "bnp_elevated", "title": "BNP 升高提示", "when": "get(latest(get(lab_trends, 'BNP', [])), 'value', 0) > 300", "severity": "WARN", "message": "BNP 超过 300 pg/mL，建议结合心功能评估。"},
        {"key": "renal_watch", "title": "肾功能关注", "when": "get(latest(get(lab_trends, 'CR', [])), 'value', 0) > 120", "severity": "WARN", "message": "肌酐超过 120 umol/L，注意肾功能变化。"}],
    "widgets": [{"type": "metric_card", "id": "w_k", "title": "最新血钾", "metric": "k_latest"}, {"type": "metric_card", "id": "w_bnp", "title": "最新 BNP", "metric": "bnp_latest"},
        {"type": "trend_table", "id": "w_trend", "title": "检验趋势", "metrics": ["K", "BNP", "CR"]}, {"type": "alert_banner", "id": "w_alerts", "title": "安全预警", "alerts": ["hyperkalemia", "bnp_elevated", "renal_watch"]},
        {"type": "draft_action", "id": "w_draft", "title": "生成病程草稿", "action_type": "note_draft", "draft": "cardio_note"}],
    "draft_templates": [{"id": "cardio_note", "action_type": "note_draft", "title": "心内科病程草稿", "content": "合成草稿：复查血钾、BNP 与肌酐趋势，需医师人工确认。"}, {"id": "repeat_lab", "action_type": "order_prefill", "title": "复查检验预填", "fields": ["K", "BNP", "CR"], "content": "候选检验预填单（仅草稿，不直接写入医嘱）。"}],
}
