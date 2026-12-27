#!/usr/bin/env python3
"""Dawn HIS v3.1 气隙端到端自测：差分基线、单调防降级、断电指针恢复与回退令牌防重放。"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path


def _write_source(root: Path, spec: dict[str, bytes]) -> None:
    for rel, data in spec.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def _expect_reject(fn, expected_code: str) -> None:
    try:
        fn()
    except Exception as exc:  # noqa: BLE001
        code = getattr(exc, "code", "")
        if code != expected_code:
            raise AssertionError(f"期望 {expected_code}，实际 {code}: {exc}") from exc
        return
    raise AssertionError(f"期望拒绝 {expected_code}，但操作成功")


def _manifest_digest(path: Path, common) -> str:
    return common.manifest_digest(json.loads(path.read_text(encoding="utf-8")))


def run_self_test() -> None:
    import airgap_common as common  # noqa: PLC0415
    import airgap_pack as pack  # noqa: PLC0415
    import dawn_repo_import as imp  # noqa: PLC0415

    with tempfile.TemporaryDirectory(prefix="dawn-airgap-selftest-") as tmp:
        root = Path(tmp)
        priv, pub = pack.generate_keypair(root / "keys" / "priv.pem", root / "keys" / "pub.pem")
        src = root / "src"
        v1 = {
            "base/runtime.bin": b"BASE" + b"b" * 4096,
            "app/backend/app.py": b"APP-V1" + b"a" * 4096,
            "ai_knowledge/rules.pkg": b"KNOW-V1" + b"k" * 2048,
            "model_weights/model.bin": b"MODEL" + b"m" * 6144,
        }
        _write_source(src, v1)
        b1 = root / "bundle1"
        p1 = pack.pack_bundle(src, b1, priv, 1, "3.1.0")
        assert p1["manifest"]["from_release_seq"] is None
        assert p1["manifest"]["baseline_digest"] is None
        repo = root / "repo"
        r1 = imp.DawnRepoImporter(repo, pubkey=pub).import_bundle(b1)
        assert r1["release_seq"] == 1 and r1["resumed"] is False
        state = json.loads((repo / "repo_state.json").read_text(encoding="utf-8"))
        assert state["last_release_seq"] == 1
        assert state["active_release_seq"] == 1 and state["highest_release_seq"] == 1
        assert state["ai_knowledge_hot_reload"]["supported"] is True
        assert state["ai_knowledge_hot_reload"]["target"] == "ai_twin_shadow_validation"
        assert state["multi_instance_rolling_switch"] is False
        assert (repo / "current" / "app" / "backend" / "app.py").read_bytes() == v1["app/backend/app.py"]
        assert (repo / "current").is_symlink()
        assert (repo / "current" / "release_meta.json").is_file()

        v2 = dict(v1)
        v2["app/backend/app.py"] = b"APP-V2" + b"x" * 4096
        v2["ai_knowledge/rules.pkg"] = b"KNOW-V2" + b"y" * 2048
        _write_source(src, v2)
        b2 = root / "bundle2"
        p2 = pack.pack_bundle(src, b2, priv, 2, "3.1.1", baseline_manifest=b1 / "manifest.json")
        digest1 = _manifest_digest(b1 / "manifest.json", common)
        assert p2["manifest"]["from_release_seq"] == 1
        assert p2["manifest"]["baseline_digest"] == digest1
        assert p2["reused_count"] == 2 and p2["included_count"] == 2
        payload1 = sum(p.stat().st_size for p in (b1 / "payload").rglob("*") if p.is_file())
        payload2 = sum(p.stat().st_size for p in (b2 / "payload").rglob("*") if p.is_file())
        assert payload2 < payload1 * 0.5, (payload2, payload1)
        r2 = imp.DawnRepoImporter(repo, pubkey=pub).import_bundle(b2)
        assert r2["release_seq"] == 2
        assert (repo / "current" / "ai_knowledge" / "rules.pkg").read_bytes() == v2["ai_knowledge/rules.pkg"]
        assert (repo / "current" / "model_weights" / "model.bin").read_bytes() == v1["model_weights/model.bin"]
        b2_full = root / "bundle2_full"
        pack.pack_bundle(src, b2_full, priv, 2, "3.1.1")

        v3 = dict(v2)
        v3["app/backend/app.py"] = b"APP-V3" + b"z" * 4096
        _write_source(src, v3)
        b3 = root / "bundle3"
        pack.pack_bundle(src, b3, priv, 3, "3.1.2", baseline_manifest=b2 / "manifest.json")
        b3_bad = root / "bundle3_tamper_artifact"
        shutil.copytree(b3, b3_bad)
        target = b3_bad / "payload" / "app" / "backend" / "app.py"
        raw = bytearray(target.read_bytes())
        raw[0] ^= 0x01
        target.write_bytes(bytes(raw))
        _expect_reject(lambda: imp.DawnRepoImporter(repo, pubkey=pub).import_bundle(b3_bad),
                       "AIRGAP_ARTIFACT_HASH_MISMATCH")
        b3_sig = root / "bundle3_tamper_manifest"
        shutil.copytree(b3, b3_sig)
        mpath = b3_sig / "manifest.json"
        mdoc = json.loads(mpath.read_text(encoding="utf-8"))
        mdoc["release_version"] += "-tamper"
        mpath.write_text(json.dumps(mdoc, indent=2), encoding="utf-8")
        _expect_reject(lambda: imp.DawnRepoImporter(repo, pubkey=pub).import_bundle(b3_sig),
                       "AIRGAP_SIGNATURE_INVALID")
        _expect_reject(lambda: imp.DawnRepoImporter(repo, pubkey=pub).import_bundle(b1),
                       "AIRGAP_ROLLBACK_BLOCKED")
        b4_bad_base = root / "bundle4_bad_baseline"
        pack.pack_bundle(src, b4_bad_base, priv, 4, "3.1.3", baseline_manifest=b1 / "manifest.json")
        _expect_reject(lambda: imp.DawnRepoImporter(repo, pubkey=pub).import_bundle(b4_bad_base),
                       "AIRGAP_BASELINE_MISMATCH")
        assert json.loads((repo / "repo_state.json").read_text())["active_release_seq"] == 2

        stale_state = (repo / "repo_state.json").read_text(encoding="utf-8")
        (repo / "staging" / "99").mkdir(parents=True, exist_ok=True)
        (repo / "staging" / "99" / "junk").write_text("x", encoding="utf-8")
        os.symlink("releases/seq-99-deadbeef0000", repo / ".current.next.999")
        os.environ["DAWN_AIRGAP_TEST_FAILPOINT"] = "before_switch"
        try:
            _expect_reject(lambda: imp.DawnRepoImporter(repo, pubkey=pub).import_bundle(b3),
                           "AIRGAP_INTERRUPTED")
        finally:
            os.environ.pop("DAWN_AIRGAP_TEST_FAILPOINT", None)
        assert (repo / "staging" / "3" / "stage_journal.json").is_file()
        assert not (repo / "staging" / "99").exists()
        assert not (repo / ".current.next.999").is_symlink()
        assert json.loads((repo / "repo_state.json").read_text())["last_release_seq"] == 2
        r3 = imp.DawnRepoImporter(repo, pubkey=pub).import_bundle(b3)
        assert r3["release_seq"] == 3 and r3["resumed"] is True
        assert not (repo / "staging" / "3").exists()
        assert json.loads((repo / "repo_state.json").read_text())["last_release_seq"] == 3

        (repo / "repo_state.json").write_text(stale_state, encoding="utf-8")
        recovered = imp.DawnRepoImporter(repo, pubkey=pub).import_bundle(b3)
        assert recovered["idempotent"] is True
        rec_state = json.loads((repo / "repo_state.json").read_text(encoding="utf-8"))
        assert rec_state["active_release_seq"] == 3
        assert rec_state["highest_release_seq"] == 3

        replay_bad = "not-a-valid-rollback-token"
        _expect_reject(lambda: imp.DawnRepoImporter(
            repo, pubkey=pub, allow_rollback_token=replay_bad).import_bundle(b2_full),
            "AIRGAP_ROLLBACK_TOKEN_INVALID")
        digest2_full = _manifest_digest(b2_full / "manifest.json", common)
        expired = pack.make_rollback_token(
            priv, 2, reason="expired", repo_id=str(repo.resolve()), from_release_seq=3,
            target_manifest_digest=digest2_full, expires_at="2000-01-01T00:00:00Z",
            nonce="selftest-expired")
        _expect_reject(lambda: imp.DawnRepoImporter(
            repo, pubkey=pub, allow_rollback_token=expired).import_bundle(b2_full),
            "AIRGAP_ROLLBACK_TOKEN_INVALID")
        token = pack.make_rollback_token(
            priv, 2, reason="selftest-rollback", repo_id=str(repo.resolve()),
            from_release_seq=3, target_manifest_digest=digest2_full,
            nonce="selftest-rollback-nonce")
        r4 = imp.DawnRepoImporter(repo, pubkey=pub, allow_rollback_token=token).import_bundle(b2_full)
        assert r4["release_seq"] == 2 and r4["rollback"] is True
        final_state = json.loads((repo / "repo_state.json").read_text(encoding="utf-8"))
        assert final_state["last_release_seq"] == 2
        assert final_state["active_release_seq"] == 2
        assert final_state["highest_release_seq"] == 3
        assert final_state["rollback"]["used"] is True
        assert "selftest-rollback-nonce" in final_state["consumed_rollback_nonces"]
        _expect_reject(lambda: imp.DawnRepoImporter(
            repo, pubkey=pub, allow_rollback_token=token).import_bundle(b2_full),
            "AIRGAP_ROLLBACK_TOKEN_REPLAYED")
        _expect_reject(lambda: imp.DawnRepoImporter(repo, pubkey=pub).import_bundle(b3),
                       "AIRGAP_ROLLBACK_BLOCKED")

        def _fresh_repo(name: str) -> Path:
            target = root / name
            for bundle in (b1, b2, b3):
                imp.DawnRepoImporter(target, pubkey=pub).import_bundle(bundle)
            return target

        repo_a = _fresh_repo("repo_a")
        intr_token = pack.make_rollback_token(
            priv, 2, reason="selftest-interrupted", repo_id=str(repo_a.resolve()),
            from_release_seq=3, target_manifest_digest=digest2_full,
            nonce="selftest-intr-nonce")
        os.environ["DAWN_AIRGAP_TEST_FAILPOINT"] = "after_pointer_switch"
        try:
            _expect_reject(lambda: imp.DawnRepoImporter(
                repo_a, pubkey=pub, allow_rollback_token=intr_token).import_bundle(b2_full),
                "AIRGAP_INTERRUPTED")
        finally:
            os.environ.pop("DAWN_AIRGAP_TEST_FAILPOINT", None)
        assert (repo_a / "current/app/backend/app.py").read_bytes() == v2["app/backend/app.py"]
        _expect_reject(lambda: imp.DawnRepoImporter(
            repo_a, pubkey=pub, allow_rollback_token=intr_token).import_bundle(b2_full),
            "AIRGAP_ROLLBACK_TOKEN_REPLAYED")

        repo_b = _fresh_repo("repo_b")
        ok_token = pack.make_rollback_token(
            priv, 2, reason="selftest-loss", repo_id=str(repo_b.resolve()),
            from_release_seq=3, target_manifest_digest=digest2_full,
            nonce="selftest-loss-nonce")
        rolled_b = imp.DawnRepoImporter(
            repo_b, pubkey=pub, allow_rollback_token=ok_token).import_bundle(b2_full)
        assert rolled_b["rollback"] is True
        rows = [json.loads(line) for line in (repo_b / "ledger.jsonl").read_text(
            encoding="utf-8").splitlines() if line.strip()]
        assert any(r.get("type") == "RELEASE" and r.get("release_seq") == 3
                   and r.get("highest_release_seq") == 3 and r.get("manifest_digest") ==
                   _manifest_digest(b3 / "manifest.json", common) for r in rows)
        assert any(r.get("type") == "ROLLBACK_CONSUME"
                   and r.get("nonce") == "selftest-loss-nonce"
                   and r.get("from_release_seq") == 3
                   and r.get("target_release_seq") == 2 for r in rows)
        for mode in ("corrupt", "delete"):
            state_path = repo_b / "repo_state.json"
            if mode == "corrupt":
                state_path.write_text("{truncated", encoding="utf-8")
            else:
                state_path.unlink(missing_ok=True)
            again_b = imp.DawnRepoImporter(repo_b, pubkey=pub).import_bundle(b2_full)
            assert again_b["idempotent"] is True
            recovered_b = json.loads(state_path.read_text(encoding="utf-8"))
            assert recovered_b["active_release_seq"] == 2
            assert recovered_b["highest_release_seq"] == 3
        _expect_reject(lambda: imp.DawnRepoImporter(repo_b, pubkey=pub).import_bundle(b3),
                       "AIRGAP_ROLLBACK_BLOCKED")
    print("[PASS] airgap self-test passed!")
