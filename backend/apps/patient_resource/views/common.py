"""患者资源 REST 视图公共鉴权与请求解析工具。"""

from dawn_his.exceptions import DomainError

from .. import facade


def body(request):
    data = getattr(request, "data", None)
    return data if data is not None else {}


def idem_key(request):
    data = body(request)
    value = request.headers.get("Idempotency-Key") or data.get("idempotency_key") or ""
    return str(value)


def if_match(request, data=None):
    data = data if data is not None else body(request)
    raw = request.headers.get("If-Match")
    if raw is None:
        raw = data.get("expected_version")
    if raw is None or raw == "":
        return None
    text = str(raw).strip()
    if text.startswith("W/"):
        raise DomainError("IF_MATCH_WEAK_422", "不接受弱 ETag If-Match", 422)
    if len(text) >= 2 and text[0] == text[-1] == '"':
        text = text[1:-1]
    try:
        value = int(text)
    except (TypeError, ValueError) as exc:
        raise DomainError("INVALID_REQUEST_422", "If-Match 版本格式无效", 422) from exc
    if value < 0:
        raise DomainError("INVALID_REQUEST_422", "If-Match 版本格式无效", 422)
    return value


def session_id(request, data=None):
    data = data if data is not None else body(request)
    header = (
        request.headers.get("X-Session-Id")
        or request.headers.get("X-Workstation-Session")
        or ""
    )
    bound = ""
    try:
        bound = str(request.session.get("workstation_session_id") or request.session.get("session_id") or "")
    except Exception:
        bound = ""
    value = header or bound or data.get("session_id") or data.get("session_code") or ""
    return str(value).strip()


def _identity_token(request, data):
    return str(
        request.headers.get("X-Identity-Token")
        or data.get("identity_token")
        or ""
    )


def _device_fingerprint(request, data):
    return str(
        request.headers.get("X-Device-Fingerprint")
        or data.get("device_fingerprint")
        or data.get("device_hash")
        or ""
    )


def require_user(request):
    user = getattr(request, "user", None)
    if not user or not getattr(user, "is_authenticated", False):
        raise DomainError("AUTH_REQUIRED", "需要有效员工身份", 401)
    return user


def resolve_actor(request, data=None, *, allow_identity=False, required=True):
    data = data if data is not None else body(request)
    user = getattr(request, "user", None)
    if user and getattr(user, "is_authenticated", False):
        return user
    if allow_identity:
        token = _identity_token(request, data)
        if token:
            return facade.verify_identity_token(token, _device_fingerprint(request, data))
    if required:
        raise DomainError("AUTH_REQUIRED", "需要有效身份", 401)
    return None


def query_params(request):
    return getattr(request, "query_params", request.GET)


def int_value(value, default=None, *, field="数值"):
    if value is None or value == "":
        if default is None:
            raise DomainError("INVALID_REQUEST_422", f"{field}无效", 422)
        return default
    if isinstance(value, bool):
        raise DomainError("INVALID_REQUEST_422", f"{field}无效", 422)
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise DomainError("INVALID_REQUEST_422", f"{field}无效", 422) from exc


def device_fingerprint(request, data=None):
    data = data if data is not None else body(request)
    return str(
        request.headers.get("X-Device-Fingerprint")
        or data.get("device_fingerprint")
        or data.get("device_hash")
        or ""
    )
