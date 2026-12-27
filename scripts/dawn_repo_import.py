#!/usr/bin/env python3
"""Dawn HIS v3.1 院内 dawn-repo 验签防降级四轨导入器（airgap_manifest_v1）。"""

from __future__ import annotations

import argparse
import base64
import fcntl
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from airgap_common import (
    ACTION_INCLUDE, ACTION_REUSE, HEX64, MANIFEST_SCHEMA, ROLLBACK_TOKEN_SCHEMA, TRACKS,
    AirgapError, b64url_decode, canonical_json_bytes, checked_path, manifest_digest, parse_utc,
    safe_rel_path, sha256_file, utc_now,
)
from airgap_repo_store import RepoStore


def _load_pubkey(pubkey: str | Path | Ed25519PublicKey) -> Ed25519PublicKey:
    try:
        if isinstance(pubkey, Ed25519PublicKey):
            return pubkey
        key = serialization.load_pem_public_key(Path(pubkey).read_bytes())
        if not isinstance(key, Ed25519PublicKey):
            raise ValueError("公钥类型必须为 Ed25519")
        return key
    except Exception as exc:  # noqa: BLE001
        raise AirgapError("AIRGAP_PUBKEY_INVALID", f"预置公钥无效: {exc}") from exc


def _validate_manifest(manifest: object) -> dict:
    def bad(msg: str) -> AirgapError:
        return AirgapError("AIRGAP_MANIFEST_INVALID", msg)

    if not isinstance(manifest, dict):
        raise bad("manifest 必须为 JSON 对象")
    if (manifest.get("schema_version") != MANIFEST_SCHEMA
            or manifest.get("manifest_version") != MANIFEST_SCHEMA):
        raise bad("不支持的清单版本")
    seq = manifest.get("release_seq")
    if isinstance(seq, bool) or not isinstance(seq, int) or seq <= 0:
        raise bad("release_seq 必须为正整数")
    ver = manifest.get("release_version")
    if not isinstance(ver, str) or not ver.strip():
        raise bad("release_version 不能为空")
    from_seq = manifest.get("from_release_seq")
    if from_seq not in (None, ""):
        if isinstance(from_seq, bool) or not isinstance(from_seq, int) or from_seq <= 0:
            raise bad("from_release_seq 必须为正整数或 null")
    base_digest = manifest.get("baseline_digest")
    if base_digest not in (None, ""):
        if (not isinstance(base_digest, str) or len(base_digest) != 64
                or any(c not in HEX64 for c in base_digest)):
            raise bad("baseline_digest 必须为 64 位 hex 或 null")
    tracks, artifacts = manifest.get("tracks"), manifest.get("artifacts")
    if not isinstance(tracks, dict) or not isinstance(artifacts, list):
        raise bad("tracks 或 artifacts 字段缺失")
    for track in TRACKS:
        if not isinstance(tracks.get(track), dict):
            raise bad(f"缺少必需轨道: {track}")
    seen: set[str] = set()
    per_track: dict[str, list[str]] = {t: [] for t in TRACKS}
    for art in artifacts:
        if not isinstance(art, dict):
            raise bad("artifacts 条目必须为对象")
        track = art.get("track")
        if track not in TRACKS:
            raise bad(f"非法轨道: {track!r}")
        rel = safe_rel_path(art.get("rel_path"), track)
        if not isinstance(art.get("name"), str) or rel != f"{track}/{art['name']}":
            raise bad(f"制品名称不匹配: {rel}")
        if rel in seen:
            raise bad(f"制品重复: {rel}")
        seen.add(rel)
        if art.get("action") not in (ACTION_INCLUDE, ACTION_REUSE):
            raise bad(f"非法动作: {art.get('action')!r}")
        digest, size = art.get("sha256"), art.get("size_bytes")
        if not isinstance(digest, str) or len(digest) != 64 or any(c not in HEX64 for c in digest):
            raise bad(f"非法 SHA-256: {rel}")
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise bad(f"非法文件大小: {rel}")
        per_track[track].append(rel)
    for track in TRACKS:
        meta_files = tracks[track].get("files")
        if not isinstance(meta_files, list):
            raise bad(f"轨道 {track} 缺少 files")
        listed = sorted(f.get("rel_path") for f in meta_files
                        if isinstance(f, dict) and isinstance(f.get("rel_path"), str))
        if listed != sorted(per_track[track]):
            raise bad(f"轨道 {track} 文件清单不一致")
    return manifest


class DawnRepoImporter:
    """院内仓库验签导入器：跨进程锁内验签 -> 不可变版本目录 -> 原子符号链接切换。"""

    def __init__(self, repo_dir: str | Path, pubkey: str | Path | Ed25519PublicKey,
                 allow_rollback_token: str | None = None) -> None:
        self.repo = Path(repo_dir)
        self.store = RepoStore(self.repo)
        self._pub = _load_pubkey(pubkey)
        self.allow_rollback_token = allow_rollback_token
        self.repo_state_path = self.repo / "repo_state.json"

    def _acquire_lock(self) -> int:
        self.repo.mkdir(parents=True, exist_ok=True)
        lock_path = self.repo / ".repo.lock"
        if lock_path.is_symlink():
            raise AirgapError("AIRGAP_PATH_TRAVERSAL", ".repo.lock 不能为符号链接")
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            return fd
        except OSError as exc:
            raise AirgapError("AIRGAP_STATE_INVALID", f"无法获取仓库锁: {exc}") from exc

    def _verify_signature(self, bundle: Path) -> dict:
        mpath, spath = bundle / "manifest.json", bundle / "manifest.sig.json"
        if bundle.is_symlink() or not bundle.is_dir():
            raise AirgapError("AIRGAP_MANIFEST_INVALID", f"离线包目录不存在: {bundle}")
        if not mpath.is_file() or not spath.is_file():
            raise AirgapError("AIRGAP_SIGNATURE_INVALID", "缺少 manifest.json 或 manifest.sig.json")
        try:
            manifest = json.loads(mpath.read_text(encoding="utf-8"))
            sig_doc = json.loads(spath.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise AirgapError("AIRGAP_SIGNATURE_INVALID", f"清单/签名解析失败: {exc}") from exc
        try:
            if not isinstance(manifest, dict) or not isinstance(sig_doc, dict):
                raise ValueError("清单/签名必须为对象")
            if sig_doc.get("alg") != "Ed25519":
                raise ValueError("签名算法必须为 Ed25519")
            if sig_doc.get("signing_key_id") != manifest.get("signing_key_id"):
                raise ValueError("signing_key_id 不一致")
            sig = base64.b64decode(str(sig_doc.get("sig", "")), validate=True)
            self._pub.verify(sig, canonical_json_bytes(manifest))
        except (InvalidSignature, ValueError, TypeError, KeyError) as exc:
            raise AirgapError("AIRGAP_SIGNATURE_INVALID", f"Ed25519 验签失败: {exc}") from exc
        return _validate_manifest(manifest)

    def _verify_rollback_token(self, token: str, *, target_seq: int, target_digest: str,
                               active_seq: int, state: dict) -> dict:
        try:
            parts = str(token).split(".")
            if len(parts) != 2 or not parts[0] or not parts[1]:
                raise ValueError("令牌格式错误")
            raw, sig = b64url_decode(parts[0]), b64url_decode(parts[1])
            self._pub.verify(sig, raw)
            payload = json.loads(raw.decode("utf-8"))
            if not isinstance(payload, dict) or payload.get("schema") != ROLLBACK_TOKEN_SCHEMA:
                raise ValueError("schema 不匹配")
            nonce = payload.get("nonce")
            if not isinstance(nonce, str) or not nonce:
                raise ValueError("nonce 缺失")
            if payload.get("target_release_seq") != target_seq:
                raise ValueError("target_release_seq 不匹配")
            repo_id = payload.get("repo_id")
            if not isinstance(repo_id, str) or not repo_id:
                raise ValueError("repo_id 缺失")
            from_seq = payload.get("from_release_seq")
            if isinstance(from_seq, bool) or not isinstance(from_seq, int) or from_seq <= 0:
                raise ValueError("from_release_seq 必须为正整数")
            target_bind = payload.get("target_manifest_digest")
            if not isinstance(target_bind, str) or not target_bind:
                raise ValueError("target_manifest_digest 缺失")
            expires_dt = parse_utc(payload.get("expires_at"))
        except Exception as exc:  # noqa: BLE001
            raise AirgapError("AIRGAP_ROLLBACK_TOKEN_INVALID", f"回退令牌无效: {exc}") from exc
        if nonce in state.get("consumed_rollback_nonces", []):
            raise AirgapError("AIRGAP_ROLLBACK_TOKEN_REPLAYED", f"回退令牌已消费: {nonce}")
        if expires_dt <= datetime.now(timezone.utc):
            raise AirgapError("AIRGAP_ROLLBACK_TOKEN_INVALID", "回退令牌已过期")
        repo_ids = {str(self.repo.resolve()), str(self.repo)}
        if repo_id != "*" and repo_id not in repo_ids:
            raise AirgapError("AIRGAP_ROLLBACK_TOKEN_INVALID", "回退令牌 repo_id 不匹配")
        if from_seq != active_seq:
            raise AirgapError("AIRGAP_ROLLBACK_TOKEN_INVALID", "回退令牌 from_release_seq 不匹配")
        if target_bind != "*" and target_bind != target_digest:
            raise AirgapError("AIRGAP_ROLLBACK_TOKEN_INVALID", "回退令牌 target_manifest_digest 不匹配")
        return payload

    @staticmethod
    def _verify_baseline(manifest: dict, active_seq: int, active_digest: str | None) -> None:
        from_seq, base_digest = manifest.get("from_release_seq"), manifest.get("baseline_digest")
        needs = (from_seq not in (None, "") or base_digest not in (None, "")
                 or any(a.get("action") == ACTION_REUSE for a in manifest["artifacts"]))
        if not needs:
            return
        if (isinstance(from_seq, bool) or not isinstance(from_seq, int) or from_seq != active_seq
                or not isinstance(base_digest, str) or base_digest != active_digest):
            raise AirgapError(
                "AIRGAP_BASELINE_MISMATCH",
                f"差分基线不匹配: from={from_seq!r} digest={base_digest!r} "
                f"当前 active={active_seq} digest={active_digest!r}",
            )

    @staticmethod
    def _check_migration_compat(state: dict, manifest: dict, target_seq: int) -> None:
        if not bool(manifest.get("migrations_forward_compatible")):
            raise AirgapError("AIRGAP_ROLLBACK_BLOCKED", "目标清单 migrations_forward_compatible=false")
        current = state.get("current_release_meta") or {}
        if not bool(current.get("migrations_forward_compatible", True)):
            raise AirgapError("AIRGAP_ROLLBACK_BLOCKED", "当前活动版本禁止迁移回退")
        for label, doc in (("current", current), ("target", manifest)):
            min_seq = doc.get("rollback_min_release_seq")
            if (isinstance(min_seq, int) and not isinstance(min_seq, bool)
                    and target_seq < min_seq):
                raise AirgapError("AIRGAP_ROLLBACK_BLOCKED", f"{label} 允许回退范围不满足")

    def _verify_artifacts(self, bundle: Path, manifest: dict) -> None:
        payload_root = bundle / "payload"
        if payload_root.exists() and payload_root.is_symlink():
            raise AirgapError("AIRGAP_PATH_TRAVERSAL", "payload 不能为符号链接")
        for art in manifest["artifacts"]:
            rel, size, digest = art["rel_path"], art["size_bytes"], art["sha256"]
            root = payload_root if art["action"] == ACTION_INCLUDE else self.repo / "current"
            src = checked_path(root, rel)
            if not src.is_file():
                raise AirgapError("AIRGAP_ARTIFACT_HASH_MISMATCH", f"缺少制品: {rel}")
            if src.stat().st_size != size or sha256_file(src) != digest:
                raise AirgapError("AIRGAP_ARTIFACT_HASH_MISMATCH", f"SHA-256/大小不匹配: {rel}")

    def import_bundle(self, bundle_dir: str | Path, *, dry_run: bool = False) -> dict:
        if dry_run:
            return self._import_locked(Path(bundle_dir), dry_run=True)
        fd = self._acquire_lock()
        try:
            return self._import_locked(Path(bundle_dir), dry_run=False)
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def _import_locked(self, bundle: Path, *, dry_run: bool) -> dict:
        manifest = self._verify_signature(bundle)
        digest = manifest_digest(manifest)
        self.store.migrate_legacy_current(dry_run=dry_run)
        state = self.store.load_effective_state(repair=not dry_run)
        if not dry_run:
            self.store.ensure_ledger_state_snapshot(state)
        seq = manifest["release_seq"]
        active_seq = state["active_release_seq"]
        active_digest = state["last_release_digest"]
        highest = state["highest_release_seq"]
        token = str(self.allow_rollback_token or "").strip()
        token_payload = None
        if token:
            token_payload = self._verify_rollback_token(
                token, target_seq=seq, target_digest=digest,
                active_seq=active_seq, state=state)
        if seq == active_seq and active_digest == digest:
            if state.get("recovered_from_pointer") and not dry_run:
                state["updated_at"] = utc_now()
                self.store.write_state_atomic(state)
            return {"release_seq": seq, "release_version": manifest["release_version"],
                    "resumed": False, "rollback": False, "idempotent": True,
                    "dry_run": dry_run,
                    "ai_knowledge_hot_reload": state.get("ai_knowledge_hot_reload")}
        if seq == active_seq:
            raise AirgapError("AIRGAP_ROLLBACK_BLOCKED", "同 release_seq 但清单摘要不一致，拒绝覆盖")
        if seq > highest:
            rollback = False
        else:
            if not token_payload:
                raise AirgapError("AIRGAP_ROLLBACK_BLOCKED",
                                  f"检测到降级/重放: 当前 {active_seq} 最高 {highest} 目标 {seq}")
            rollback = True
        self._verify_baseline(manifest, active_seq, active_digest)
        if rollback:
            self._check_migration_compat(state, manifest, seq)
        self._verify_artifacts(bundle, manifest)
        ai_meta = manifest["tracks"].get("ai_knowledge", {})
        hot_meta = {
            "supported": bool(ai_meta.get("supports_hot_reload")),
            "target": ai_meta.get("hot_reload_target"), "version": ai_meta.get("version"),
            "reload_mode": "shadow_validation_only",
            "files": [f.get("rel_path") for f in ai_meta.get("files", [])
                      if isinstance(f, dict) and isinstance(f.get("rel_path"), str)],
        }
        if dry_run:
            return {"release_seq": seq, "release_version": manifest["release_version"],
                    "resumed": False, "rollback": rollback, "idempotent": False,
                    "dry_run": True, "ai_knowledge_hot_reload": hot_meta}
        self.store.cleanup_residue(seq, digest)
        release_meta = self.store.build_release_meta(manifest, digest, hot_meta)
        rollback_nonce = token_payload.get("nonce") if rollback and token_payload else None
        resumed = self.store.stage_and_publish(
            bundle, manifest, digest, release_meta,
            highest_release_seq=max(highest, seq), rollback_nonce=rollback_nonce,
            rollback_from_seq=active_seq if rollback else None)
        nonces = list(state.get("consumed_rollback_nonces", []))
        if token_payload and token_payload["nonce"] not in nonces:
            nonces.append(token_payload["nonce"])
        new_state = {
            "active_release_seq": seq,
            "highest_release_seq": max(highest, seq),
            "last_release_seq": seq, "last_release_digest": digest,
            "last_release_version": manifest["release_version"], "updated_at": utc_now(),
            "ai_knowledge_hot_reload": hot_meta, "multi_instance_rolling_switch": False,
            "migrations_forward_compatible": bool(manifest.get("migrations_forward_compatible")),
            "from_release_seq": manifest.get("from_release_seq"),
            "baseline_digest": manifest.get("baseline_digest"),
            "rollback": ({"used": True, "from_release_seq": active_seq,
                          "target_release_seq": seq, "nonce": token_payload.get("nonce"),
                          "reason": (token_payload or {}).get("reason"), "at": utc_now()}
                         if rollback else {"used": False}),
            "consumed_rollback_nonces": nonces,
            "current_release_meta": release_meta,
        }
        self.store.write_state_atomic(new_state)
        return {"release_seq": seq, "release_version": manifest["release_version"],
                "resumed": resumed, "rollback": rollback, "idempotent": False,
                "dry_run": False, "ai_knowledge_hot_reload": hot_meta}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Dawn HIS 院内离线包验签防降级导入器")
    parser.add_argument("--bundle", required=True, help="离线包目录（含 manifest.json / manifest.sig.json / payload）")
    parser.add_argument("--repo-dir", required=True, help="院内 dawn-repo 目录")
    parser.add_argument("--pubkey", required=True, help="预置 Ed25519 公钥 PEM 文件")
    parser.add_argument("--allow-rollback-token", default=None, help="受控回退签名令牌")
    parser.add_argument("--dry-run", action="store_true", help="仅验签与校验，不暂存不切换")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        result = DawnRepoImporter(args.repo_dir, pubkey=args.pubkey,
                                  allow_rollback_token=args.allow_rollback_token
                                  ).import_bundle(args.bundle, dry_run=args.dry_run)
    except AirgapError as exc:
        print(f"[REJECT] {exc.code}: {exc.message}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
