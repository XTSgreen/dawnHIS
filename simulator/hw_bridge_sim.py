#!/usr/bin/env python3
"""Dawn HIS v3.1 本地外设桥参考模拟器（hw_bridge_v1，纯标准库，可单测 HwBridgeEngine）。"""
from __future__ import annotations
import argparse
import copy
import hashlib
import json
import os
import secrets
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
BRIDGE_VERSION = "hw_bridge_v1"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 18432
DEFAULT_PAIRING_CODE = "DAWN-DEMO-PAIR"
DEFAULT_ALLOWED_ORIGINS = (
    "http://localhost:8080", "http://127.0.0.1:8080",
    "http://localhost:5173", "http://127.0.0.1:5173",
)
ALL_ACTIONS = (
    "card.read_id", "card.read_medicare", "barcode.scan", "printer.print_receipt",
    "printer.print_label", "tts.speak", "ukey.sign",
)
SIDE_EFFECT_ACTIONS = frozenset({"printer.print_receipt", "printer.print_label", "ukey.sign"})
MAX_BODY_BYTES = 1024 * 1024
MAX_TOKENS = 1000
MAX_IDEMPOTENCY_ENTRIES = 2000
PAIR_FIELDS = frozenset({"pairing_code", "actions", "client_instance_id"})
INVOKE_FIELDS = frozenset({"bridge_version", "request_id", "action", "params", "ts"})
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
class _DuplicateKeyError(ValueError):
    pass
def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise _DuplicateKeyError(key)
        obj[key] = value
    return obj
def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
def _allowed_origins(extra: Any = None) -> set[str]:
    origins = set(DEFAULT_ALLOWED_ORIGINS)
    raw = os.environ.get("DAWN_HW_ALLOWED_ORIGINS", "")
    origins.update(item.strip() for item in raw.split(",") if item.strip())
    if extra:
        origins.update(item.strip() for item in extra if isinstance(item, str) and item.strip())
    return origins
class HwBridgeEngine:
    """核心引擎：handle() 直接返回 (status, headers, payload)，便于单元测试。"""
    def __init__(self, *, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT,
                 pairing_code: str | None = None, allowed_origins: Any = None,
                 token_ttl: float = 60.0, idem_ttl: float = 300.0,
                 clock: Callable[[], float] | None = None) -> None:
        self.host = host
        self.port = int(port)
        self.pairing_code = pairing_code if pairing_code is not None else os.environ.get(
            "DAWN_HW_PAIRING_CODE", DEFAULT_PAIRING_CODE)
        self.allowed_origins = _allowed_origins(allowed_origins)
        self.token_ttl = float(token_ttl)
        self.idem_ttl = float(idem_ttl)
        self._clock = clock or time.time
        self._lock = threading.RLock()
        self._tokens: dict[str, dict[str, Any]] = {}
        self._idempotency_cache: dict[str, dict[str, Any]] = {}
        self._idempotency = self._idempotency_cache
        self.action_counts: dict[str, int] = {}
        self.print_count = 0
    def _prune_store_expired(self, store: dict[str, dict[str, Any]]) -> None:
        now = self._clock()
        for key in [k for k, record in store.items() if record.get("expires_at", 0) <= now]:
            store.pop(key, None)
    def _enforce_capacity(self, store: dict[str, dict[str, Any]], limit: int) -> None:
        if limit <= 0:
            store.clear()
            return
        overflow = len(store) - limit
        if overflow <= 0:
            return
        victims = sorted(store.items(), key=lambda item: item[1].get("expires_at", 0))
        for key, _record in victims[:overflow]:
            store.pop(key, None)
    def _prune_expired(self) -> None:
        """定期回收过期令牌与幂等响应缓存，并强制容量上限防止内存无限增长。"""
        self._prune_store_expired(self._tokens)
        self._prune_store_expired(self._idempotency_cache)
        self._enforce_capacity(self._tokens, MAX_TOKENS)
        self._enforce_capacity(self._idempotency_cache, MAX_IDEMPOTENCY_ENTRIES)
    def _json(self, status: int, payload: dict[str, Any], origin: str | None = None,
              extra: dict[str, str] | None = None) -> tuple[int, dict[str, str], dict[str, Any]]:
        headers = {"Cache-Control": "no-store", "Content-Type": "application/json; charset=utf-8",
                   "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer"}
        if origin and origin in self.allowed_origins:
            # 仅精确回显白名单 Origin，绝不输出 Access-Control-Allow-Origin: *
            headers["Access-Control-Allow-Origin"] = origin
            headers["Vary"] = "Origin"
        if extra:
            headers.update(extra)
        return status, headers, payload
    def _error(self, status: int, code: str, message: str, origin: str | None = None):
        payload = {"bridge_version": BRIDGE_VERSION, "ok": False, "code": code,
                   "message": message, "error": {"code": code, "message": message}}
        return self._json(status, payload, origin=origin)
    def handle(self, method: str, path: str, headers: dict[str, str] | None = None,
               body: bytes = b"") -> tuple[int, dict[str, str], dict[str, Any]]:
        with self._lock:
            return self._handle(method, path, headers or {}, body)
    def _handle(self, method: str, path: str, headers: dict[str, str], body: bytes):
        norm = {str(k).lower(): str(v) for k, v in headers.items()}
        host, origin = norm.get("host", ""), norm.get("origin", "")
        if host.strip().lower() not in {f"127.0.0.1:{self.port}", f"localhost:{self.port}"}:
            return self._error(403, "HW_HOST_REJECTED", "Host 头不在本地回环白名单内", origin or None)
        if not origin or origin not in self.allowed_origins:
            return self._error(403, "HW_ORIGIN_REJECTED", "Origin 不在白名单内")
        route, verb = path.split("?", 1)[0], method.upper()
        if verb == "OPTIONS":
            return self._json(204, {}, origin=origin, extra={
                "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
                "Access-Control-Allow-Headers": "Content-Type, Authorization",
                "Access-Control-Max-Age": "600"})
        if verb == "GET" and route == "/bridge/v1/health":
            return self._json(200, {
                "bridge_version": BRIDGE_VERSION, "protocol_version": BRIDGE_VERSION,
                "service": "dawn-hw-bridge-sim", "status": "ok", "bound_host": self.host,
                "bound_port": self.port, "bind_address": f"{self.host}:{self.port}",
                "actions": list(ALL_ACTIONS), "side_effect_actions": sorted(SIDE_EFFECT_ACTIONS),
                "ts": _now_iso()}, origin=origin)
        if verb == "POST" and route in {"/bridge/v1/pair", "/bridge/v1/invoke"}:
            if norm.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
                return self._error(415, "HW_CONTENT_TYPE_REJECTED",
                                   "Content-Type 必须为 application/json", origin)
            data, err = self._parse_json(body, origin)
            if err is not None:
                return err
            return self._pair(data, origin) if route.endswith("/pair") else self._invoke(data, origin, norm)
        if route in {"/bridge/v1/health", "/bridge/v1/pair", "/bridge/v1/invoke"}:
            return self._error(405, "HW_METHOD_NOT_ALLOWED", "请求方法不被允许", origin)
        return self._error(404, "HW_ROUTE_NOT_FOUND", "未知外设桥路由", origin)
    def _parse_json(self, body: bytes, origin: str):
        if len(body) > MAX_BODY_BYTES:
            return None, self._error(413, "HW_BODY_TOO_LARGE", "请求体超过 1 MiB 上限", origin)
        try:
            data = json.loads(body.decode("utf-8"), object_pairs_hook=_reject_duplicate_keys)
        except (UnicodeDecodeError, json.JSONDecodeError, _DuplicateKeyError, ValueError):
            return None, self._error(400, "HW_INVALID_JSON", "请求体必须为严格 UTF-8 JSON", origin)
        if not isinstance(data, dict):
            return None, self._error(400, "HW_INVALID_JSON", "请求体必须为 JSON 对象", origin)
        return data, None
    def _pair(self, data: dict[str, Any], origin: str):
        if set(data) - PAIR_FIELDS:
            return self._error(400, "HW_UNKNOWN_FIELD", "配对请求包含未知字段", origin)
        self._prune_expired()
        code, actions = data.get("pairing_code"), data.get("actions")
        if not isinstance(code, str) or not secrets.compare_digest(code, self.pairing_code):
            return self._error(403, "HW_PAIRING_CODE_REJECTED", "配对码无效", origin)
        if not isinstance(actions, list) or not actions:
            return self._error(400, "HW_ACTIONS_REQUIRED", "actions 必须为非空数组", origin)
        normalized: list[str] = []
        for action in actions:
            if not isinstance(action, str) or action not in ALL_ACTIONS:
                return self._error(400, "HW_ACTION_UNSUPPORTED", "申请了不支持的设备动作", origin)
            if action not in normalized:
                normalized.append(action)
        token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        self._tokens[token_hash] = {
            "origin": origin, "allowed_actions": set(normalized),
            "client_instance_id": str(data.get("client_instance_id") or ""),
            "expires_at": self._clock() + self.token_ttl, "used": False}
        self._enforce_capacity(self._tokens, MAX_TOKENS)
        return self._json(200, {
            "bridge_version": BRIDGE_VERSION, "ok": True, "pair_token": token,
            "token_type": "Bearer", "expires_in": int(self.token_ttl),
            "allowed_actions": normalized, "ts": _now_iso()}, origin=origin)
    def _invoke(self, data: dict[str, Any], origin: str, headers: dict[str, str]):
        self._prune_store_expired(self._idempotency_cache)
        self._enforce_capacity(self._idempotency_cache, MAX_IDEMPOTENCY_ENTRIES)
        if set(data) - INVOKE_FIELDS:
            return self._error(400, "HW_UNKNOWN_FIELD", "调用请求包含未知字段", origin)
        version = data.get("bridge_version")
        if version is not None and version != BRIDGE_VERSION:
            return self._error(400, "HW_VERSION_UNSUPPORTED", "bridge_version 必须为 hw_bridge_v1", origin)
        action = data.get("action")
        if not isinstance(action, str) or not action:
            return self._error(400, "HW_ACTION_REQUIRED", "缺少 action", origin)
        if action not in ALL_ACTIONS:
            return self._error(501, "HW_ACTION_UNSUPPORTED", "未实现的外设动作", origin)
        params = data.get("params", {})
        if not isinstance(params, dict):
            return self._error(400, "HW_PARAMS_INVALID", "params 必须为 JSON 对象", origin)
        request_id = data.get("request_id")
        if action in SIDE_EFFECT_ACTIONS and (not isinstance(request_id, str) or not request_id.strip()):
            return self._error(400, "HW_REQUEST_ID_REQUIRED", "写类动作必须携带 request_id", origin)
        auth = headers.get("authorization", "").strip().split(None, 1)
        if len(auth) != 2 or auth[0].lower() != "bearer" or not auth[1].strip():
            return self._error(401, "HW_TOKEN_INVALID",
                               "缺少或非法 Authorization: Bearer 配对令牌", origin)
        token_hash = hashlib.sha256(auth[1].strip().encode("utf-8")).hexdigest()
        record = self._tokens.get(token_hash)
        if record is None:
            return self._error(401, "HW_TOKEN_INVALID", "配对令牌无效", origin)
        if record["used"]:
            return self._error(401, "HW_TOKEN_USED", "配对令牌已被消费（防重放）", origin)
        if record["expires_at"] <= self._clock():
            self._tokens.pop(token_hash, None)
            return self._error(401, "HW_TOKEN_EXPIRED", "配对令牌已过期", origin)
        if record["origin"] != origin:
            return self._error(403, "HW_ORIGIN_MISMATCH", "令牌与当前 Origin 不匹配", origin)
        if action not in record["allowed_actions"]:
            return self._error(403, "HW_ACTION_NOT_ALLOWED", "动作超出令牌授权范围", origin)
        record["used"] = True
        rid = request_id.strip() if isinstance(request_id, str) and request_id.strip() else None
        idem_key = f"{origin}|{rid}" if rid else None
        digest = hashlib.sha256(json.dumps({"action": action, "params": params}, sort_keys=True,
                                            ensure_ascii=False).encode("utf-8")).hexdigest()
        if idem_key:
            cached = self._idempotency_cache.get(idem_key)
            if cached and cached["expires_at"] > self._clock():
                if cached["digest"] != digest:
                    return self._error(409, "HW_REQUEST_ID_CONFLICT", "相同 request_id 参数不一致", origin)
                replay = copy.deepcopy(cached["response"])
                replay["idempotent_replay"] = True
                return self._json(200, replay, origin=origin)
        payload = {"bridge_version": BRIDGE_VERSION, "ok": True, "request_id": rid,
                   "action": action, "simulated": True, "result": self._execute(action, params),
                   "idempotent_replay": False, "ts": _now_iso()}
        if idem_key:
            self._idempotency_cache[idem_key] = {"digest": digest, "response": copy.deepcopy(payload),
                                                 "expires_at": self._clock() + self.idem_ttl}
            self._enforce_capacity(self._idempotency_cache, MAX_IDEMPOTENCY_ENTRIES)
        return self._json(200, payload, origin=origin)
    def _execute(self, action: str, params: dict[str, Any]) -> dict[str, Any]:
        if action == "card.read_id":
            result = {"reader": "sim-id-card-reader", "card_type": "NATIONAL_ID",
                      "id_type": "NATIONAL_ID", "issuer": "CN", "name": "张*三",
                      "id_no": "110101********1234", "birth_date": "1990-01-01", "sex": "M",
                      "nation": "汉", "address": "北京市东城区***", "valid_until": "2035-12-31",
                      "masked": True, "simulated": True}
        elif action == "card.read_medicare":
            result = {"reader": "sim-medicare-card-reader", "card_type": "MEDICARE", "name": "张*三",
                      "social_security_no": "110101********1234", "insurance_no": "YB**********88",
                      "insurance_type": "城镇职工基本医疗保险", "region": "北京市",
                      "masked": True, "simulated": True}
        elif action == "barcode.scan":
            result = {"barcode": str(params.get("barcode") or "SP-20261227-0001")[:128],
                      "format": "CODE128", "reader": "sim-barcode-scanner", "simulated": True}
        elif action == "printer.print_receipt":
            self.print_count += 1
            result = {"job_id": f"rcpt-{secrets.token_hex(6)}", "printer": "sim-receipt-printer",
                      "status": "PRINTED", "copies": int(params.get("copies") or 1), "simulated": True}
        elif action == "printer.print_label":
            result = {"job_id": f"lbl-{secrets.token_hex(6)}", "printer": "sim-label-printer",
                      "template_id": str(params.get("template_id") or "LABEL_V1")[:64],
                      "status": "PRINTED", "simulated": True}
        elif action == "tts.speak":
            result = {"spoken": True, "voice": "zh-CN-Xiaoyi",
                      "text": str(params.get("text") or "请取号并注意候诊叫号")[:256], "simulated": True}
        else:
            raw = params.get("payload", params.get("data", ""))
            digest = hashlib.sha256(json.dumps(raw, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
            result = {"signed": True, "key_id": "sim-ukey-01", "cert_subject": "CN=DAWN-DEMO-UK",
                      "signature_alg": "SM2-SM3-SIM", "signature_digest": f"sha256:{digest}", "simulated": True}
        self.action_counts[action] = self.action_counts.get(action, 0) + 1
        return result
class HwBridgeRequestHandler(BaseHTTPRequestHandler):
    server_version = "DawnHwBridge/3.1"
    def _dispatch(self) -> None:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length > MAX_BODY_BYTES:
            body = b"\x00" * (MAX_BODY_BYTES + 1)
            self.close_connection = True
        else:
            body = self.rfile.read(length) if length > 0 else b""
        status, resp_headers, payload = self.server.engine.handle(
            self.command, self.path, dict(self.headers.items()), body)
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if status != 204 else b""
        self.send_response(status)
        for key, value in resp_headers.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if data:
            self.wfile.write(data)
    do_GET = do_POST = do_OPTIONS = _dispatch
    def log_message(self, fmt: str, *args: Any) -> None:
        sys.stderr.write("[hw-bridge] %s - %s\n" % (self.address_string(), fmt % args))
class HwBridgeHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    def __init__(self, address: tuple[str, int], engine: HwBridgeEngine) -> None:
        super().__init__(address, HwBridgeRequestHandler)
        self.engine = engine
def create_server(host: str, port: int, engine: HwBridgeEngine | None = None) -> HwBridgeHTTPServer:
    if host not in LOOPBACK_HOSTS and os.environ.get("DAWN_HW_ALLOW_NON_LOOPBACK") != "1":
        raise ValueError("拒绝绑定非回环地址；调试请显式设置 DAWN_HW_ALLOW_NON_LOOPBACK=1")
    eng = engine or HwBridgeEngine(host=host, port=port)
    server = HwBridgeHTTPServer((host, int(port)), eng)
    eng.host, eng.port = host, int(server.server_address[1])
    return server
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Dawn HIS hw_bridge_v1 本地模拟外设桥")
    parser.add_argument("--host", default=DEFAULT_HOST, help="默认仅 127.0.0.1")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--pairing-code", default=None)
    args = parser.parse_args(argv)
    if not 0 <= args.port <= 65535:
        parser.error("port 必须在 0..65535 之间")
    if args.host not in LOOPBACK_HOSTS and os.environ.get("DAWN_HW_ALLOW_NON_LOOPBACK") != "1":
        print("拒绝启动：仅允许绑定 127.0.0.1/localhost/::1；调试请设置 DAWN_HW_ALLOW_NON_LOOPBACK=1",
              file=sys.stderr)
        return 2
    engine = HwBridgeEngine(host=args.host, port=args.port, pairing_code=args.pairing_code)
    server = create_server(args.host, args.port, engine)
    print(f"dawn-hw-bridge-sim listening on {args.host}:{engine.port} ({BRIDGE_VERSION})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0
if __name__ == "__main__":
    raise SystemExit(main())
