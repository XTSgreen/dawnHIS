"""HL7 v2.5.1 解析器：MLLP、编码、分隔符、转义、树结构与限制。"""

from __future__ import annotations

import pytest

from apps.interop_research import facade
from apps.interop_research.services.hl7_parser import (
    HL7MessageError, find_segment, hl7_components, hl7_repetitions, hl7_value,
    parse_message, validate_supported,
)
from dawn_his.exceptions import DomainError

from .helpers import hl7_msg, pid_segment


def _err(fn, *args, **kwargs):
    with pytest.raises(HL7MessageError) as exc:
        fn(*args, **kwargs)
    return exc.value


def test_parse_message_tree_components_repetitions_escapes_and_null():
    msg = hl7_msg(
        "ADT^A08", "CTRL-PARSE-1",
        pid_segments=[
            'PID|1||MRN1^^^ISS^MR~ALT2^^^ISS2^SS||张^三^号||19900101|M',
            'PV1|1|O|ED||||||||||||||||ENC-UUID',
        ],
        extra_segments=["NTE|1||备注\\F\\竖线\\S\\组件"],
        charset="UTF-8", timestamp="20260101120000",
    )
    parsed = parse_message(msg.encode("utf-8"))
    assert parsed["message_code"] == "ADT^A08"
    assert parsed["message_type"] == "ADT" and parsed["trigger_event"] == "A08"
    assert parsed["control_id"] == "CTRL-PARSE-1"
    assert parsed["version"] == "2.5.1" and parsed["encoding"] == "UTF-8"
    assert parsed["sending_app"] == "LIS" and parsed["sending_facility"] == "LAB"
    assert parsed["charset"] == "UTF-8" and parsed["charset_raw"] == "UTF-8"
    assert parsed["message_datetime"] == "20260101120000"
    assert find_segment(parsed, "PID") is not None
    assert hl7_value(parsed, "PID", 3) == "MRN1"
    assert hl7_components(parsed, "PID", 5) == ["张", "三", "号"]
    reps = hl7_repetitions(parsed, "PID", 3)
    assert len(reps) == 2
    assert hl7_value(parsed, "PID", 3, rep=1) == "ALT2"
    assert hl7_value(parsed, "PID", 3, rep=1, comp=4) == "SS"
    assert hl7_components(parsed, "PID", 3, rep=1)[3] == "ISS2"
    assert hl7_value(parsed, "NTE", 3) == "备注|竖线^组件"

    # MSH 特殊偏移与 MLLP 帧
    framed = b"\x0b" + msg.encode("utf-8") + b"\x1c\x0d"
    framed_parsed = parse_message(framed)
    assert framed_parsed["control_id"] == "CTRL-PARSE-1"
    assert hl7_value(framed_parsed, "MSH", 1) == "|"
    assert hl7_value(framed_parsed, "MSH", 2) == "^~\\&"
    assert hl7_value(framed_parsed, "MSH", 9) == "ADT"
    assert hl7_components(framed_parsed, "MSH", 9) == ["ADT", "A08"]
    assert hl7_value(framed_parsed, "MSH", 12) == "2.5.1"
    # LF 归一化
    assert parse_message(msg.replace("\r", "\n"))["control_id"] == "CTRL-PARSE-1"


def test_parse_escapes_null_and_subcomponents():
    raw_field = (
        r"A\F\1\S\2\T\3\R\4\E\5\X4142\6\Zlocal" + "\\"
        + "^"
        + r'""'
        + "&sub"
        + "^third"
    )
    pid = f"PID|1||M1||{raw_field}|\"\"|F"
    msg = hl7_msg("ADT^A08", "CTRL-ESC-1", pid_segments=[pid])
    parsed = parse_message(msg)
    pid_seg = find_segment(parsed, "PID")
    field5 = pid_seg["fields"]["5"]
    expected = "A|1^2&3~4\\5AB6local"
    assert field5["value"] == expected
    comps = hl7_components(parsed, "PID", 5)
    assert comps == [expected, None, "third"]
    field6 = pid_seg["fields"]["6"]
    assert field6["raw"] == '""' and field6["value"] is None
    tree = pid_seg["fields"]["5"]["repetitions"][0]
    assert tree[0] == [expected]
    assert tree[1] == [None, "sub"]
    assert tree[2] == ["third"]
    assert pid_seg["fields"]["5"]["raw"].startswith("A\\F\\1")

    for bad_field in ("bad\\Q\\escape\\", "bad\\F", "bad\\\\F\\\\", "bad\\X4\\hex\\", "bad\\XZZ\\hex\\"):
        bad = hl7_msg("ADT^A08", "CTRL-BADESC", pid_segments=[f"PID|1||M||{bad_field}"])
        err = _err(parse_message, bad)
        assert err.code == "HL7_PARSE_ERROR" and err.ack_code == "AE"


def test_parse_custom_delimiters_encoding_and_unknown_segment_warning():
    custom = (
        "MSH*^~\\&*LIS*LAB*DAWN*HIS*20260101120000**ADT^A08*C-CUSTOM*P*2.5.1\r"
        "PID*1**M-1**Name*Name\r"
        "ZZZ*1*x\r"
    )
    parsed = parse_message(custom)
    assert parsed["control_id"] == "C-CUSTOM"
    assert parsed["encoding_chars"]["field"] == "*"
    assert hl7_value(parsed, "PID", 3) == "M-1"
    assert any(w.startswith("unknown_segment:ZZZ") for w in parsed["warnings"])

    latin_msg = hl7_msg(
        "ADT^A08", "CTRL-LATIN", pid_segments=['PID|1||M||café||19900101|F'],
        charset="ISO-8859-1",
    ).encode("latin-1")
    latin = parse_message(latin_msg)
    assert latin["encoding"] == "ISO-8859-1"
    assert hl7_components(latin, "PID", 5)[0] == "café"

    ascii_bad = hl7_msg(
        "ADT^A08", "CTRL-ASC", pid_segments=['PID|1||M||café||19900101|F'],
        charset="US-ASCII",
    ).encode("utf-8")
    assert _err(parse_message, ascii_bad).code == "HL7_PARSE_ERROR"

    unsupported_cs = hl7_msg("ADT^A08", "CTRL-CS", pid_segments=[pid_segment({}, pid3="M")],
                             charset="UTF-16")
    assert _err(parse_message, unsupported_cs).code == "HL7_PARSE_ERROR"


def test_parse_limits_frames_control_chars_and_required_headers():
    base = hl7_msg("ADT^A08", "CTRL-LIMIT", pid_segments=["PID|1||M||Name||19900101|M"])
    assert _err(parse_message, b"\x0b" + base.encode() + b"\x1c").code == "HL7_PARSE_ERROR"
    assert _err(parse_message, b"\x1c\x0d" + base.encode()).code == "HL7_PARSE_ERROR"
    assert _err(parse_message, base.replace("Name", "Na\x01me")).code == "HL7_PARSE_ERROR"
    assert _err(parse_message, b"").code == "HL7_PARSE_ERROR"
    assert _err(parse_message, b"A" * (1024 * 1024 + 1)).code == "HL7_PARSE_ERROR"
    many = base + "NTE|1||x\r" * 2000
    assert _err(parse_message, many).code == "HL7_PARSE_ERROR"
    long_field = hl7_msg("ADT^A08", "CTRL-LONG", pid_segments=["PID|1||M||" + "X" * 4097])
    assert _err(parse_message, long_field).code == "HL7_PARSE_ERROR"
    reps = "~".join(["R"] * 101)
    too_many_reps = hl7_msg("ADT^A08", "CTRL-REP", pid_segments=[f"PID|1||{reps}"])
    assert _err(parse_message, too_many_reps).code == "HL7_PARSE_ERROR"

    # 首段/段名/MSH 重复/MSH 必填字段
    assert _err(parse_message, "PID|1||M\r").code == "HL7_PARSE_ERROR"
    no_control = base.replace("|CTRL-LIMIT|", "||")
    assert _err(parse_message, no_control).code == "HL7_PARSE_ERROR"
    no_type = base.replace(f"|ADT^A08|", "||")
    assert _err(parse_message, no_type).code == "HL7_PARSE_ERROR"
    dup_msh = base + base.split("\r")[0] + "\r"
    assert _err(parse_message, dup_msh).code == "HL7_PARSE_ERROR"
    bad_seg = base + "bad|1||x\r"
    assert _err(parse_message, bad_seg).code == "HL7_PARSE_ERROR"


def test_validate_supported_and_facade_parse_errors():
    good = parse_message(hl7_msg("ADT^A08", "CTRL-V1", pid_segments=["PID|1||M"]))
    assert validate_supported(good) is good
    assert validate_supported(good, ["ADT^A08"]) is good

    v24 = parse_message(hl7_msg("ADT^A08", "CTRL-V24", version="2.4",
                                pid_segments=["PID|1||M"]))
    err = _err(validate_supported, v24)
    assert err.code == "HL7_UNSUPPORTED_MESSAGE" and err.ack_code == "AR"
    assert err.status_hint == "REJECTED"

    bad_type = parse_message(hl7_msg("ADT^A03", "CTRL-VTYPE", pid_segments=["PID|1||M"]))
    err = _err(validate_supported, bad_type)
    assert err.code == "HL7_UNSUPPORTED_MESSAGE" and err.ack_code == "AR"

    err = _err(validate_supported, good, ["ORU^R01"])
    assert err.code == "HL7_UNSUPPORTED_MESSAGE" and err.ack_code == "AR"

    with pytest.raises(DomainError) as exc:
        facade.parse_hl7("not-a-hl7-message")
    assert exc.value.code == "HL7_PARSE_ERROR" and exc.value.status_code == 422
    with pytest.raises(DomainError) as exc:
        facade.parse_hl7(hl7_msg("ADT^A08", "CTRL-PV", version="2.4",
                                 pid_segments=["PID|1||M"]))
    assert exc.value.code == "HL7_UNSUPPORTED_MESSAGE" and exc.value.status_code == 422
    parsed = facade.parse_hl7(hl7_msg("ORM^O01", "CTRL-PV2"))
    assert parsed["message_code"] == "ORM^O01"
