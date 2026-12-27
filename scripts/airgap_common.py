#!/usr/bin/env python3
"""Dawn HIS v3.1 气隙离线包公共工具（规范化摘要、签名编码、fsync）。"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path

TRACKS = ("base", "app", "ai_knowledge", "model_weights")
ACTION_INCLUDE = "include"
ACTION_REUSE = "reuse_from_baseline"
MANIFEST_SCHEMA = "airgap_manifest_v1"
ROLLBACK_TOKEN_SCHEMA = "dawn_rollback_token_v1"
TRACK_DEPENDENCIES = {"base": [], "app": ["base"], "ai_knowledge": ["base"], "model_weights": ["base"]}
HEX64 = set("0123456789abcdef")


class AirgapError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code, self.message = code, message


def safe_rel_path(rel_path: object, track: str | None = None) -> str:
    if (not isinstance(rel_path, str) or not rel_path or rel_path.startswith("/")
            or "\\" in rel_path or ":" in rel_path or "\x00" in rel_path):
        raise AirgapError("AIRGAP_PATH_TRAVERSAL", f"非法制品路径: {rel_path!r}")
    parts = rel_path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise AirgapError("AIRGAP_PATH_TRAVERSAL", f"路径穿越被拒绝: {rel_path!r}")
    if track is not None and parts[0] != track:
        raise AirgapError("AIRGAP_MANIFEST_INVALID", f"制品轨道与路径不一致: {rel_path!r}")
    return rel_path


def checked_path(root: Path, rel_path: str) -> Path:
    """确认 rel_path 解析后位于 root 内且路径链上不存在符号链接。"""
    rel = safe_rel_path(rel_path)
    base, cur = root.resolve(), root
    for part in rel.split("/"):
        cur = cur / part
        if cur.is_symlink():
            raise AirgapError("AIRGAP_PATH_TRAVERSAL", f"拒绝符号链接逃逸: {rel}")
    target = (root / rel).resolve(strict=False)
    if target != base and base not in target.parents:
        raise AirgapError("AIRGAP_PATH_TRAVERSAL", f"路径越界: {rel}")
    return root / rel


def remove_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        shutil.rmtree(path)


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def canonical_json_bytes(obj: object) -> bytes:
    """规范化 JSON（sort_keys/无空白/UTF-8），签名前剔除 signature 字段。"""
    if isinstance(obj, dict) and "signature" in obj:
        obj = {k: v for k, v in obj.items() if k != "signature"}
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def manifest_digest(manifest: dict) -> str:
    """已签名清单规范化 JSON 的 SHA-256（差分基线绑定同一真相源）。"""
    return hashlib.sha256(canonical_json_bytes(manifest)).hexdigest()


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode((text + "=" * (-len(text) % 4)).encode("ascii"))


def parse_utc(text: object) -> datetime:
    if not isinstance(text, str) or not text.endswith("Z") or len(text) < 20:
        raise ValueError("时间戳必须为 UTC ISO-8601 Z 格式")
    parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("时间戳缺少时区")
    return parsed.astimezone(timezone.utc)


def fsync_dir(path: Path) -> None:
    fd = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def fsync_tree(root: Path) -> None:
    """将暂存目录内全部文件与目录 fsync 落盘后再发布。"""
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            path = Path(dirpath) / name
            if path.is_symlink():
                continue
            fd = os.open(str(path), os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        fsync_dir(Path(dirpath))
