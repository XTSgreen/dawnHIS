#!/usr/bin/env python3
"""Dawn HIS v3.1 四轨离线差分打包与 Ed25519 签名工具（airgap_manifest_v1）。

子命令：
  gen-key --private-out <priv.pem> --public-out <pub.pem>
  pack --source-dir <dir> --out-dir <bundle_dir> --private-key <priv.pem>
       --release-seq <int> --release-version <ver>
       [--baseline-manifest <path>] [--tracks base,app,ai_knowledge,model_weights]
  --verify-self-test
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import shutil
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from airgap_common import (
    ACTION_INCLUDE, ACTION_REUSE, HEX64, MANIFEST_SCHEMA, ROLLBACK_TOKEN_SCHEMA, TRACKS,
    TRACK_DEPENDENCIES, b64, b64url, canonical_json_bytes, manifest_digest, parse_utc,
    sha256_file, utc_now,
)
_PEM = serialization.Encoding.PEM
_PRIV_FMT = serialization.PrivateFormat.PKCS8
_PUB_FMT = serialization.PublicFormat.SubjectPublicKeyInfo


def generate_keypair(private_out: str | Path, public_out: str | Path) -> tuple[Path, Path]:
    priv_path, pub_path = Path(private_out), Path(public_out)
    priv_path.parent.mkdir(parents=True, exist_ok=True)
    pub_path.parent.mkdir(parents=True, exist_ok=True)
    private = Ed25519PrivateKey.generate()
    priv_pem = private.private_bytes(_PEM, _PRIV_FMT, serialization.NoEncryption())
    pub_pem = private.public_key().public_bytes(_PEM, _PUB_FMT)
    priv_path.write_bytes(priv_pem)
    pub_path.write_bytes(pub_pem)
    try:
        os.chmod(priv_path, 0o600)
    except OSError:
        pass
    return priv_path, pub_path


def _load_private(path: str | Path) -> Ed25519PrivateKey:
    key = serialization.load_pem_private_key(Path(path).read_bytes(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError("私钥类型必须为 Ed25519")
    return key


def _key_id_for(private: Ed25519PrivateKey) -> str:
    spki = private.public_key().public_bytes(_PEM, _PUB_FMT)
    return "release-key-" + hashlib.sha256(spki).hexdigest()[:16]


def _classify_auto(rel_parts: tuple[str, ...]) -> str:
    top = rel_parts[0].lower() if rel_parts else ""
    name = rel_parts[-1].lower() if rel_parts else ""
    if top in {"knowledge", "ai_knowledge"}:
        return "ai_knowledge"
    if top in {"models", "model_weights"} or name.endswith((".safetensors", ".gguf", ".onnx", ".pt", ".bin")):
        return "model_weights"
    if top in {"base", "images", "runtime", "system"}:
        return "base"
    return "app"


def _discover_files(
    source_dir: Path, selected: list[str], out_dir: Path | None = None
) -> list[tuple[str, str, Path]]:
    source_dir = source_dir.resolve()
    out_resolved = out_dir.resolve() if out_dir else None
    has_track_dirs = any((source_dir / t).is_dir() for t in TRACKS)
    found: list[tuple[str, str, Path]] = []
    if has_track_dirs:
        for track in selected:
            track_dir = source_dir / track
            if not track_dir.is_dir():
                continue
            for path in sorted(track_dir.rglob("*")):
                if not path.is_file() or path.is_symlink():
                    continue
                resolved = path.resolve()
                if out_resolved and (resolved == out_resolved or out_resolved in resolved.parents):
                    continue
                found.append((track, path.relative_to(track_dir).as_posix(), path))
    else:
        for path in sorted(source_dir.rglob("*")):
            if not path.is_file() or path.is_symlink():
                continue
            resolved = path.resolve()
            if out_resolved and (resolved == out_resolved or out_resolved in resolved.parents):
                continue
            rel = path.relative_to(source_dir)
            if any(part.startswith(".") for part in rel.parts):
                continue
            track = _classify_auto(rel.parts)
            if track in selected:
                found.append((track, rel.as_posix(), path))
    found.sort(key=lambda item: (item[0], item[1]))
    return found


def _load_baseline(path: str | Path | None) -> tuple[dict[str, dict], int | None, str | None]:
    if not path:
        return {}, None, None
    base = Path(path)
    if base.is_dir():
        if (base / "manifest.json").is_file():
            base = base / "manifest.json"
        elif (base / "current" / "manifest.json").is_file():
            base = base / "current" / "manifest.json"
        else:
            raise ValueError(f"基线目录中未找到 manifest.json: {path}")
    doc = json.loads(base.read_text(encoding="utf-8"))
    if not isinstance(doc, dict):
        raise ValueError("基线清单必须为 JSON 对象")
    seq = doc.get("release_seq")
    if isinstance(seq, bool) or not isinstance(seq, int) or seq <= 0:
        raise ValueError("基线清单缺少合法 release_seq")
    artifacts: dict[str, dict] = {}
    for art in doc.get("artifacts", []):
        if isinstance(art, dict) and isinstance(art.get("rel_path"), str):
            artifacts[art["rel_path"]] = {
                "track": art.get("track"),
                "name": art.get("name"),
                "rel_path": art["rel_path"],
                "sha256": art.get("sha256"),
                "size_bytes": art.get("size_bytes"),
            }
    return artifacts, seq, manifest_digest(doc)


def pack_bundle(
    source_dir: str | Path,
    out_dir: str | Path,
    private_key: str | Path,
    release_seq: int,
    release_version: str,
    *,
    baseline_manifest: str | Path | None = None,
    tracks: list[str] | None = None,
    signing_key_id: str | None = None,
    migrations_forward_compatible: bool = True,
) -> dict:
    if isinstance(release_seq, bool) or not isinstance(release_seq, int) or release_seq <= 0:
        raise ValueError("release_seq 必须为正整数")
    if not isinstance(release_version, str) or not release_version.strip():
        raise ValueError("release_version 不能为空")
    selected = list(TRACKS) if not tracks else [t.strip() for t in tracks if t.strip()]
    bad = [t for t in selected if t not in TRACKS]
    if bad:
        raise ValueError(f"非法轨道: {bad}")
    source = Path(source_dir).resolve()
    if not source.is_dir():
        raise ValueError(f"source-dir 不存在: {source_dir}")
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    if any(out.iterdir()):
        raise ValueError(f"out-dir 必须为空: {out_dir}")
    priv = _load_private(private_key)
    key_id = signing_key_id or _key_id_for(priv)
    baseline_artifacts, baseline_seq, baseline_manifest_digest = _load_baseline(baseline_manifest)
    discovered = _discover_files(source, selected, out)
    artifacts = []
    for track, name, path in discovered:
        rel_path = f"{track}/{name}"
        digest = sha256_file(path)
        size = path.stat().st_size
        base = baseline_artifacts.get(rel_path)
        reuse = bool(base and base.get("sha256") == digest and base.get("size_bytes") == size)
        artifacts.append({
            "track": track, "name": name, "rel_path": rel_path, "sha256": digest,
            "size_bytes": size, "action": ACTION_REUSE if reuse else ACTION_INCLUDE,
            "_source": path,
        })
    payload_root = out / "payload"
    payload_root.mkdir(parents=True, exist_ok=True)
    manifest_artifacts = []
    track_meta: dict[str, dict] = {}
    for track in TRACKS:
        track_arts = [a for a in artifacts if a["track"] == track]
        current_rels = {a["rel_path"] for a in artifacts}
        deleted = sorted(rel for rel, info in baseline_artifacts.items()
                         if info.get("track") == track and rel not in current_rels)
        track_meta[track] = {
            "version": release_version,
            "from_release_seq": baseline_seq,
            "supports_hot_reload": track == "ai_knowledge",
            "hot_reload_target": "ai_twin_shadow_validation" if track == "ai_knowledge" else None,
            "files": [
                {"name": a["name"], "rel_path": a["rel_path"], "sha256": a["sha256"],
                 "size_bytes": a["size_bytes"], "action": a["action"]}
                for a in track_arts
            ],
            "deleted": deleted,
        }
        for a in track_arts:
            if a["action"] == ACTION_INCLUDE:
                dest = payload_root / a["rel_path"]
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(a["_source"], dest)
            manifest_artifacts.append({
                "track": a["track"], "name": a["name"], "rel_path": a["rel_path"],
                "sha256": a["sha256"], "size_bytes": a["size_bytes"], "action": a["action"],
            })
    manifest = {
        "schema_version": MANIFEST_SCHEMA,
        "manifest_version": MANIFEST_SCHEMA,
        "release_seq": release_seq,
        "release_version": release_version,
        "created_at": utc_now(),
        "signing_key_id": key_id,
        "tracks": track_meta,
        "track_dependencies": TRACK_DEPENDENCIES,
        "migrations_forward_compatible": bool(migrations_forward_compatible),
        "baseline_digest": baseline_manifest_digest,
        "from_release_seq": baseline_seq,
        "artifacts": manifest_artifacts,
    }
    sig = priv.sign(canonical_json_bytes(manifest))
    sig_doc = {"alg": "Ed25519", "signing_key_id": key_id, "sig": b64(sig)}
    (out / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (out / "manifest.sig.json").write_text(
        json.dumps(sig_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    reused = sum(1 for a in manifest_artifacts if a["action"] == ACTION_REUSE)
    return {
        "out_dir": str(out), "release_seq": release_seq,
        "release_version": release_version, "signing_key_id": key_id,
        "artifact_count": len(manifest_artifacts),
        "included_count": len(manifest_artifacts) - reused,
        "reused_count": reused,
        "payload_bytes": sum(a["size_bytes"] for a in manifest_artifacts
                             if a["action"] == ACTION_INCLUDE),
        "manifest": manifest,
    }


def make_rollback_token(
    private_key: str | Path, target_release_seq: int, reason: str = "controlled-rollback", *,
    from_release_seq: int,
    repo_id: str | None = None,
    target_manifest_digest: str | None = None, expires_at: str | None = None,
    nonce: str | None = None, ttl_seconds: int = 3600,
) -> str:
    """生成由发布私钥签名的受控回退令牌（绑定仓库/源序号/目标序号与摘要/过期时间/nonce）。"""
    priv = _load_private(private_key)
    if isinstance(target_release_seq, bool) or not isinstance(target_release_seq, int) or target_release_seq <= 0:
        raise ValueError("target_release_seq 必须为正整数")
    if isinstance(from_release_seq, bool) or not isinstance(from_release_seq, int) or from_release_seq <= 0:
        raise ValueError("from_release_seq 必须为正整数且精确绑定源版本")
    now = datetime.now(timezone.utc).replace(microsecond=0)
    expiry = expires_at or (now + timedelta(seconds=int(ttl_seconds))).isoformat().replace("+00:00", "Z")
    parse_utc(expiry)
    payload = {
        "schema": ROLLBACK_TOKEN_SCHEMA,
        "repo_id": "*" if repo_id is None else str(repo_id),
        "from_release_seq": int(from_release_seq),
        "target_release_seq": int(target_release_seq),
        "target_manifest_digest": "*" if target_manifest_digest is None else str(target_manifest_digest),
        "expires_at": str(expiry),
        "nonce": str(nonce) if nonce else secrets.token_hex(16),
        "reason": str(reason or "controlled-rollback"),
        "issued_at": now.isoformat().replace("+00:00", "Z"),
    }
    raw = canonical_json_bytes(payload)
    return f"{b64url(raw)}.{b64url(priv.sign(raw))}"


def verify_self_test() -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import airgap_selftest  # noqa: PLC0415
    airgap_selftest.run_self_test()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Dawn HIS 四轨离线差分打包与离线签名")
    parser.add_argument("--verify-self-test", action="store_true", help="运行端到端自测")
    sub = parser.add_subparsers(dest="command")
    gen = sub.add_parser("gen-key", help="生成 Ed25519 离线签发密钥对")
    gen.add_argument("--private-out", required=True)
    gen.add_argument("--public-out", required=True)
    pack = sub.add_parser("pack", help="扫描四轨目录并生成签名清单/差分离线包")
    pack.add_argument("--source-dir", required=True)
    pack.add_argument("--out-dir", required=True)
    pack.add_argument("--private-key", required=True)
    pack.add_argument("--release-seq", required=True, type=int)
    pack.add_argument("--release-version", required=True)
    pack.add_argument("--baseline-manifest", default=None)
    pack.add_argument("--tracks", default=",".join(TRACKS))
    pack.add_argument("--signing-key-id", default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.verify_self_test:
        verify_self_test()
        return 0
    if args.command == "gen-key":
        priv, pub = generate_keypair(args.private_out, args.public_out)
        print(f"[OK] Ed25519 密钥对已生成：private={priv} public={pub}")
        return 0
    if args.command == "pack":
        tracks = [t.strip() for t in args.tracks.split(",") if t.strip()]
        result = pack_bundle(
            args.source_dir, args.out_dir, args.private_key, args.release_seq,
            args.release_version, baseline_manifest=args.baseline_manifest,
            tracks=tracks, signing_key_id=args.signing_key_id)
        summary = {k: v for k, v in result.items() if k != "manifest"}
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    _build_parser().print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
