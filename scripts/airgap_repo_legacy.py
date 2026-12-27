#!/usr/bin/env python3
"""Dawn HIS v3.1 气隙仓库旧版实体 current 安全迁移与指针恢复辅助。"""
from __future__ import annotations
import json
import os
import shutil
from pathlib import Path
from airgap_common import (
    HEX64, AirgapError, fsync_dir, fsync_tree, manifest_digest, remove_path,
)


def dir_meta(path: Path) -> dict | None:
    if path.is_symlink() or not path.is_dir():
        return None
    meta_path = path / "release_meta.json"
    if meta_path.is_symlink() or not meta_path.is_file():
        return None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(meta, dict):
        return None
    seq, digest = meta.get("release_seq"), meta.get("manifest_digest")
    if isinstance(seq, bool) or not isinstance(seq, int) or seq <= 0:
        return None
    if not isinstance(digest, str) or len(digest) != 64 or any(c not in HEX64 for c in digest):
        return None
    return meta


def _write_json_fsync(path: Path, obj: object) -> None:
    with path.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps(obj, ensure_ascii=False, indent=2) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def migrate_legacy_current(store, *, dry_run: bool = False) -> None:
    current = store.repo / "current"
    if not current.exists() or current.is_symlink():
        return
    if not current.is_dir():
        raise AirgapError("AIRGAP_STATE_INVALID", "current 必须为目录或符号链接")
    meta: dict = {}
    meta_path, manifest_path = current / "release_meta.json", current / "manifest.json"
    try:
        if meta_path.is_file() and not meta_path.is_symlink():
            loaded = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                meta = loaded
    except Exception as exc:  # noqa: BLE001
        raise AirgapError("AIRGAP_STATE_INVALID", f"旧版 release_meta.json 损坏: {exc}") from exc
    manifest = None
    try:
        if manifest_path.is_file() and not manifest_path.is_symlink():
            loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                manifest = loaded
    except Exception:  # noqa: BLE001
        manifest = None
    seq, digest = meta.get("release_seq"), meta.get("manifest_digest")
    if isinstance(manifest, dict):
        if isinstance(seq, bool) or not isinstance(seq, int) or seq <= 0:
            seq = manifest.get("release_seq")
        if not isinstance(digest, str) or len(digest) != 64 or any(c not in HEX64 for c in digest):
            try:
                digest = manifest_digest(manifest)
            except Exception:  # noqa: BLE001
                digest = None
    if isinstance(seq, bool) or not isinstance(seq, int) or seq <= 0 or not isinstance(digest, str) or len(digest) != 64 or any(c not in HEX64 for c in digest):
        try:
            fallback = store._normalize_state(store._load_state_file())
        except AirgapError:
            fallback = {}
        if isinstance(seq, bool) or not isinstance(seq, int) or seq <= 0:
            seq = fallback.get("active_release_seq") or fallback.get("last_release_seq")
        if not isinstance(digest, str) or len(digest) != 64 or any(c not in HEX64 for c in digest):
            digest = fallback.get("last_release_digest")
    if isinstance(seq, bool) or not isinstance(seq, int) or seq <= 0 or not isinstance(digest, str) or len(digest) != 64 or any(c not in HEX64 for c in digest):
        raise AirgapError("AIRGAP_STATE_INVALID", "旧版 current 缺少合法 release_seq/manifest_digest")
    legacy_meta = {**meta, "release_seq": seq, "manifest_digest": digest}
    legacy_meta.setdefault("schema_version", "airgap_release_meta_v1")
    legacy_meta.setdefault("release_version", (manifest or {}).get("release_version", ""))
    releases = store.repo / "releases"
    if releases.is_symlink() or (releases.exists() and not releases.is_dir()):
        raise AirgapError("AIRGAP_PATH_TRAVERSAL", "releases 必须为普通目录")
    legacy_name = f"legacy-seq-{seq}-{digest[:12]}"
    dest = releases / legacy_name
    dest_meta = dir_meta(dest) if (dest.exists() or dest.is_symlink()) else None
    dest_ready = (dest_meta is not None and dest_meta.get("release_seq") == seq
                  and dest_meta.get("manifest_digest") == digest
                  and (dest / "manifest.json").is_file())
    if (dest.exists() or dest.is_symlink()) and not dest_ready:
        raise AirgapError("AIRGAP_STATE_INVALID", f"旧版迁移目标已存在: {legacy_name}")
    if dry_run:
        return
    releases.mkdir(parents=True, exist_ok=True)
    if not dest_ready:
        tmp = store.repo / f".legacy_copy_{os.getpid()}"
        remove_path(tmp)
        try:
            shutil.copytree(current, tmp)
            _write_json_fsync(tmp / "release_meta.json", legacy_meta)
            fsync_tree(tmp)
            fsync_dir(store.repo)
            os.rename(tmp, dest)
            fsync_dir(releases)
        except Exception:
            try:
                remove_path(tmp)
            except OSError:
                pass
            raise
    else:
        fsync_tree(dest)
        fsync_dir(releases)
    retired = store.repo / f".legacy_retired_{os.getpid()}"
    remove_path(retired)
    os.rename(current, retired)
    try:
        store._swap_current_symlink(f"releases/{legacy_name}")
    except Exception:
        if not current.exists() and not current.is_symlink() and retired.exists():
            os.rename(retired, current)
            fsync_dir(store.repo)
        raise
    remove_path(retired)
    fsync_dir(store.repo)


def recover_current_if_missing(store, *, repair: bool,
                               expected_seq: int | None = None,
                               expected_digest: str | None = None) -> dict | None:
    current = store.repo / "current"
    if current.exists() or current.is_symlink():
        return None
    releases = store.repo / "releases"
    candidates: list[tuple[int, str, dict, Path | None]] = []
    if releases.is_dir() and not releases.is_symlink():
        for child in releases.iterdir():
            meta = dir_meta(child)
            if not meta:
                continue
            seq, short = meta["release_seq"], meta["manifest_digest"][:12]
            if child.name in (f"seq-{seq}-{short}", f"legacy-seq-{seq}-{short}"):
                candidates.append((seq, child.name, meta, None))
    for retired in store.repo.glob(".legacy_retired_*"):
        meta = dir_meta(retired)
        if meta:
            name = f"legacy-seq-{meta['release_seq']}-{meta['manifest_digest'][:12]}"
            candidates.append((meta["release_seq"], name, meta, retired))
    if expected_seq is not None:
        if (not isinstance(expected_digest, str) or len(expected_digest) != 64
                or any(c not in HEX64 for c in expected_digest)):
            raise AirgapError(
                "AIRGAP_STATE_AMBIGUOUS",
                f"current 缺失且缺少合法摘要 seq={expected_seq}")
        matches = [item for item in candidates
                   if item[0] == expected_seq
                   and item[2]["manifest_digest"] == expected_digest]
        if not matches:
            raise AirgapError(
                "AIRGAP_STATE_AMBIGUOUS",
                f"current 缺失且找不到匹配活动版本 seq={expected_seq} digest={expected_digest}")
    else:
        matches = candidates
    if not matches:
        if repair:
            dirs = sorted((p for p in store.repo.glob(".legacy_retired_*")
                           if not p.is_symlink() and p.is_dir()), key=lambda p: p.name)
            if len(dirs) > 1:
                raise AirgapError("AIRGAP_STATE_AMBIGUOUS", "存在多个无法确认的旧版恢复目录")
            if dirs:
                os.rename(dirs[0], current)
                fsync_dir(store.repo)
        return None
    identities = {(item[0], item[2]["manifest_digest"]) for item in matches}
    if len(identities) > 1:
        raise AirgapError(
            "AIRGAP_STATE_AMBIGUOUS",
            f"current 缺失且存在多个候选活动版本: {sorted(identities)}")
    seq, name, meta, retired = max(
        matches, key=lambda item: (item[0], item[3] is None, item[1]))
    if not repair:
        return meta
    if retired is not None:
        if releases.is_symlink() or (releases.exists() and not releases.is_dir()):
            raise AirgapError("AIRGAP_PATH_TRAVERSAL", "releases 必须为普通目录")
        releases.mkdir(parents=True, exist_ok=True)
        dest = releases / name
        if not dest.exists() and not dest.is_symlink():
            os.rename(retired, dest)
            fsync_dir(store.repo)
            fsync_dir(releases)
        else:
            existing = dir_meta(dest)
            if (not existing or existing.get("release_seq") != seq
                    or existing.get("manifest_digest") != meta["manifest_digest"]):
                raise AirgapError("AIRGAP_STATE_INVALID", f"恢复目标已存在且无效: {name}")
            remove_path(retired)
            fsync_dir(store.repo)
    store._swap_current_symlink(f"releases/{name}", tmp_prefix=".current.recover")
    return meta
