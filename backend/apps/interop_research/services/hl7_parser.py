"""HL7 v2.5.1 确定性解析器：MLLP 帧、编码、分隔符、转义与段/字段树。"""

from __future__ import annotations

import re

MAX_BYTES = 1024 * 1024
MAX_SEGMENTS = 2000
MAX_FIELD_LENGTH = 4096
MAX_REPETITIONS = 100
MAX_COMPONENTS = 50
MAX_SUBCOMPONENTS = 20
SUPPORTED_MESSAGES = {"ADT^A01", "ADT^A04", "ADT^A08", "ADT^A02", "ORM^O01", "ORU^R01"}
KNOWN_SEGMENTS = {
    "MSH", "EVN", "PID", "PD1", "NK1", "PV1", "PV2", "ORC", "OBR", "OBX",
    "NTE", "SPM", "ODS", "AL1", "DG1", "IN1", "GT1",
}
SEGMENT_NAME_RE = re.compile(r"^[A-Z][A-Z0-9]{2}$")
HEX_RE = re.compile(r"^[0-9A-Fa-f]+$")
LOCAL_ESCAPE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,32}$")
_PREFIXES = ("ge", "le", "gt", "lt", "eq", "ne")


class HL7MessageError(Exception):
    def __init__(self, code, message, *, ack_code="AE", status_hint="QUARANTINED", detail=None):
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)
        self.ack_code = ack_code
        self.status_hint = status_hint
        self.detail = detail or {}


def _fail(code="HL7_PARSE_ERROR", message="HL7 报文解析失败", *, ack_code="AE",
          status_hint="QUARANTINED", detail=None):
    raise HL7MessageError(code, message, ack_code=ack_code, status_hint=status_hint, detail=detail)


def _deframe(raw):
    if isinstance(raw, memoryview):
        raw = raw.tobytes()
    if isinstance(raw, bytearray):
        raw = bytes(raw)
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    if not isinstance(raw, (bytes, bytearray)):
        _fail(message="报文必须为字节或文本")
    if len(raw) > MAX_BYTES:
        _fail(message="报文超过 1 MiB 上限", detail={"limit": MAX_BYTES})
    data = bytes(raw)
    if data.startswith(b"\x0b"):
        inner = data[1:]
        if inner.endswith(b"\x1c\x0d"):
            inner = inner[:-2]
        else:
            _fail(message="MLLP 帧截断，缺少结束符")
        if b"\x1c" in inner:
            _fail(message="MLLP 帧内存在非法控制字符")
        data = inner
    elif b"\x0b" in data or b"\x1c" in data:
        _fail(message="MLLP 帧格式非法")
    if not data:
        _fail(message="空报文")
    for byte in data:
        if byte in (0x0D, 0x0A):
            continue
        if byte < 0x20 or byte == 0x7F:
            _fail(message="报文包含非法控制字符")
    return data


def _declared_charset(data):
    segment = re.split(rb"\r|\n", data, maxsplit=1)[0]
    if not segment.startswith(b"MSH") or len(segment) < 5:
        _fail(message="首段必须为 MSH")
    sep = segment[3:4].decode("latin-1")
    parts = segment.decode("latin-1").split(sep)
    raw = parts[17] if len(parts) > 17 else ""
    raw = raw.split("~", 1)[0].split("^", 1)[0].strip()
    return raw, sep


def _decode(data):
    raw_charset, sep = _declared_charset(data)
    upper = raw_charset.upper()
    if upper in ("", "UTF-8", "UTF8", "UNICODE UTF-8"):
        codec, label = "utf-8", "UTF-8"
    elif upper in ("ASCII", "US-ASCII"):
        codec, label = "ascii", "ASCII"
    elif upper in ("ISO-8859-1", "ISO8859/1", "8859/1", "LATIN1", "LATIN-1"):
        codec, label = "latin-1", "ISO-8859-1"
    else:
        _fail(message=f"不支持的字符集声明: {raw_charset[:32]}")
    try:
        text = data.decode(codec, errors="strict")
    except UnicodeDecodeError:
        _fail(message="报文字节编码与字符集声明不符")
    return text, label, sep


def _unescape(value, esc):
    if value == '""':
        return None
    if not esc or esc not in value:
        return value
    out = []
    i = 0
    length = len(value)
    while i < length:
        ch = value[i]
        if ch != esc:
            out.append(ch)
            i += 1
            continue
        end = value.find(esc, i + 1)
        if end < 0:
            _fail(message="非法转义序列：缺少结束转义符")
        token = value[i + 1:end]
        if not token:
            _fail(message="非法空转义序列")
        if token == "F":
            out.append("|")
        elif token == "S":
            out.append("^")
        elif token == "T":
            out.append("&")
        elif token == "R":
            out.append("~")
        elif token == "E":
            out.append(esc)
        elif token.startswith("X"):
            digits = token[1:]
            if not digits or len(digits) > 40 or len(digits) % 2 or not HEX_RE.match(digits):
                _fail(message="非法十六进制转义序列")
            out.append(bytes.fromhex(digits).decode("latin-1"))
        elif token.startswith("Z"):
            local = token[1:]
            if not local or not LOCAL_ESCAPE_RE.match(local):
                _fail(message="非法本地转义序列")
            out.append(local)
        else:
            _fail(message="不支持的转义序列")
        i = end + 1
    return "".join(out)


def _split_parts(raw, seps, level, esc):
    if level == 0:
        return _unescape(raw, esc)
    sep = seps[level - 1]
    items = raw.split(sep)
    limit = (MAX_REPETITIONS, MAX_COMPONENTS, MAX_SUBCOMPONENTS)[level - 1]
    if len(items) > limit:
        _fail(message="字段重复/组件深度超过上限", detail={"level": level, "limit": limit})
    return [_split_parts(item, seps, level - 1, esc) for item in items]


def _parse_field(raw, seps, esc):
    if len(raw) > MAX_FIELD_LENGTH:
        _fail(message="字段长度超过上限", detail={"limit": MAX_FIELD_LENGTH})
    reps = raw.split(seps[0]) if seps else [raw]
    if len(reps) > MAX_REPETITIONS:
        _fail(message="字段重复次数超过上限")
    parsed_reps = []
    for rep in reps:
        comps = rep.split(seps[1]) if len(seps) > 1 else [rep]
        if len(comps) > MAX_COMPONENTS:
            _fail(message="组件数量超过上限")
        parsed_comps = []
        for comp in comps:
            subs = comp.split(seps[2]) if len(seps) > 2 else [comp]
            if len(subs) > MAX_SUBCOMPONENTS:
                _fail(message="子组件数量超过上限")
            parsed_comps.append([_unescape(sub, esc) for sub in subs])
        parsed_reps.append(parsed_comps)
    first_comp = parsed_reps[0][0] if parsed_reps and parsed_reps[0] else [None]
    return {
        "raw": raw,
        "value": first_comp[0] if first_comp else None,
        "repetitions": parsed_reps,
    }


def _extract_encoding(msh_text, sep):
    parts = msh_text.split(sep)
    if len(parts) < 2:
        _fail(message="MSH 缺少编码字符段（MSH-2）")
    encoding = parts[1]
    if len(encoding) < 4:
        _fail(message="MSH-2 编码字符不足")
    comp, rep, esc, sub = encoding[0], encoding[1], encoding[2], encoding[3]
    chars = [sep, comp, rep, esc, sub]
    if len(set(chars)) != len(chars) or any(c in "\r\n" for c in chars):
        _fail(message="MSH 分隔符配置非法")
    return parts, {"component": comp, "repetition": rep, "escape": esc, "subcomponent": sub,
                   "field": sep, "raw": encoding}


def _build_segment(name, parts, sep, chars):
    fields = {}
    if name == "MSH":
        fields["1"] = {"raw": sep, "value": sep, "repetitions": [[[sep]]]}
        fields["2"] = {"raw": chars["raw"], "value": chars["raw"],
                       "repetitions": [[[chars["raw"]]]]}
        for index, raw in enumerate(parts[2:], start=3):
            fields[str(index)] = _parse_field(raw, (chars["repetition"], chars["component"],
                                                    chars["subcomponent"]), chars["escape"])
    else:
        for index, raw in enumerate(parts[1:], start=1):
            fields[str(index)] = _parse_field(raw, (chars["repetition"], chars["component"],
                                                    chars["subcomponent"]), chars["escape"])
    return {"name": name, "fields": fields}


def parse_message(raw, *, received_at=None):
    """解析原始报文（bytes/str，允许或不允许 MLLP 帧），返回最小解析树与头字段。"""
    data = _deframe(raw)
    text, label, sep = _decode(data)
    normalized = text.replace("\r\n", "\r").replace("\n", "\r")
    if "\r\r" in normalized.strip("\r"):
        _fail(message="存在空段")
    segment_texts = [seg for seg in normalized.split("\r") if seg != ""]
    if not segment_texts:
        _fail(message="报文缺少段")
    if len(segment_texts) > MAX_SEGMENTS:
        _fail(message="段数超过上限", detail={"limit": MAX_SEGMENTS})
    if not segment_texts[0].startswith("MSH") or len(segment_texts[0]) < 4:
        _fail(message="首段必须为 MSH")
    if segment_texts[0][3] != sep:
        _fail(message="MSH-1 字段分隔符不一致")
    msh_parts, chars = _extract_encoding(segment_texts[0], sep)
    fields_seps = (chars["repetition"], chars["component"], chars["subcomponent"])
    segments = []
    warnings = []
    for index, seg_text in enumerate(segment_texts):
        name = seg_text[:3]
        if len(seg_text) < 3 or not SEGMENT_NAME_RE.match(name):
            _fail(message="段名非法", detail={"segment_index": index})
        if len(seg_text) > 3 and seg_text[3] != sep:
            _fail(message="段字段分隔符非法", detail={"segment": name})
        parts = seg_text.split(sep)
        if parts[0] != name:
            _fail(message="段头非法", detail={"segment_index": index})
        if name == "MSH":
            if index != 0:
                _fail(message="MSH 只能出现在首段")
            segments.append(_build_segment("MSH", msh_parts, sep, chars))
        else:
            segments.append(_build_segment(name, parts, sep, chars))
        if name not in KNOWN_SEGMENTS:
            warnings.append(f"unknown_segment:{name}")
    parsed = {"segments": segments, "warnings": warnings, "encoding": label,
              "encoding_chars": chars, "parser_version": "hl7v251-1"}
    msh = segments[0]
    msh9 = _field_value(msh, "9")
    msh9_comps = _field_components(msh, "9")
    message_type = (msh9_comps[0] if len(msh9_comps) > 0 else "") or ""
    trigger = (msh9_comps[1] if len(msh9_comps) > 1 else "") or ""
    structure = (msh9_comps[2] if len(msh9_comps) > 2 else "") or ""
    control_id = _field_value(msh, "10") or ""
    version = _field_value(msh, "12") or ""
    if not message_type or " " in message_type or len(message_type) > 8:
        _fail(message="MSH-9 消息类型缺失或非法")
    if not control_id or len(control_id) > 128:
        _fail(message="MSH-10 控制号缺失或超长")
    if not version:
        _fail(message="MSH-12 版本缺失")
    parsed.update({
        "message_type": message_type.upper(),
        "trigger_event": trigger.upper(),
        "structure": structure.upper(),
        "message_code": f"{message_type.upper()}^{trigger.upper()}",
        "control_id": control_id,
        "version": version,
        "charset": label,
        "sending_app": _field_value(msh, "3") or "",
        "sending_facility": _field_value(msh, "4") or "",
        "receiving_app": _field_value(msh, "5") or "",
        "receiving_facility": _field_value(msh, "6") or "",
        "message_datetime": _field_value(msh, "7") or "",
        "security": _field_value(msh, "8") or "",
        "processing_id": _field_value(msh, "11") or "",
        "version_id": _field_value(msh, "12") or "",
        "sequence_number": _field_value(msh, "13") or "",
        "continuation_pointer": _field_value(msh, "14") or "",
        "accept_ack_type": _field_value(msh, "15") or "",
        "application_ack_type": _field_value(msh, "16") or "",
        "country_code": _field_value(msh, "17") or "",
        "charset_raw": _field_value(msh, "18") or "",
        "received_at": str(received_at) if received_at else None,
    })
    if trigger and structure and not structure.startswith(message_type):
        warnings.append("structure_prefix_mismatch")
    return parsed


def _field_value(segment, field_no, rep=0, comp=0, sub=0):
    field = (segment.get("fields") or {}).get(str(field_no))
    if not isinstance(field, dict):
        return None
    reps = field.get("repetitions") or []
    try:
        return reps[rep][comp][sub]
    except (IndexError, TypeError):
        return None


def _field_components(segment, field_no, rep=0):
    field = (segment.get("fields") or {}).get(str(field_no))
    if not isinstance(field, dict):
        return []
    try:
        comp = field["repetitions"][rep][0]
    except (IndexError, KeyError, TypeError):
        return []
    return [sub[0] if sub else "" for sub in (field["repetitions"][rep] or [])]


def find_segment(parsed, name, occurrence=0):
    target = str(name).upper()
    count = 0
    for segment in parsed.get("segments") or []:
        if segment.get("name") == target:
            if count == occurrence:
                return segment
            count += 1
    return None


def segments_by_name(parsed, name):
    target = str(name).upper()
    return [seg for seg in (parsed.get("segments") or []) if seg.get("name") == target]


def hl7_value(parsed, segment_name, field_no, *, rep=0, comp=0, sub=0,
              occurrence=0, default=None):
    segment = find_segment(parsed, segment_name, occurrence)
    if segment is None:
        return default
    value = _field_value(segment, field_no, rep, comp, sub)
    return default if value is None else value


def hl7_components(parsed, segment_name, field_no, *, rep=0, occurrence=0):
    segment = find_segment(parsed, segment_name, occurrence)
    if segment is None:
        return []
    return _field_components(segment, field_no, rep)


def hl7_repetitions(parsed, segment_name, field_no, *, occurrence=0):
    segment = find_segment(parsed, segment_name, occurrence)
    if segment is None:
        return []
    field = (segment.get("fields") or {}).get(str(field_no))
    if not isinstance(field, dict):
        return []
    return field.get("repetitions") or []


def validate_supported(parsed, allowed_types=None):
    version = str(parsed.get("version") or "")
    if version != "2.5.1":
        _fail("HL7_UNSUPPORTED_MESSAGE", f"不支持的 HL7 版本: {version[:16]}",
              ack_code="AR", status_hint="REJECTED")
    code = str(parsed.get("message_code") or "")
    if code not in SUPPORTED_MESSAGES:
        _fail("HL7_UNSUPPORTED_MESSAGE", f"不支持的消息类型: {code[:32]}",
              ack_code="AR", status_hint="REJECTED")
    if allowed_types:
        allowed = {str(item).strip().upper() for item in allowed_types if str(item).strip()}
        if allowed and "*" not in allowed:
            names = {code, parsed.get("message_type") or "", parsed.get("structure") or "",
                     f"{parsed.get('message_type')}_{parsed.get('trigger_event')}"}
            if not (allowed & names):
                _fail("HL7_UNSUPPORTED_MESSAGE", "发送方未被授权该消息类型",
                      ack_code="AR", status_hint="REJECTED")
    return parsed
