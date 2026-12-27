"""四轨离线差分包 Ed25519 验签导入与防降级单元测试。"""
from __future__ import annotations
import base64
import json
import os
import sys
from pathlib import Path
import pytest
from cryptography.hazmat.primitives import serialization
ROOT = Path(__file__).resolve().parents[4]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
import airgap_pack as pack  # noqa: E402
import dawn_repo_import as repo_importer  # noqa: E402
from dawn_repo_import import AirgapError, DawnRepoImporter  # noqa: E402
V1 = {
    "base/runtime.bin": b"BASE" + b"b" * 4096,
    "app/backend/app.py": b"APP-V1" + b"a" * 4096,
    "ai_knowledge/rules.pkg": b"KNOW-V1" + b"k" * 2048,
    "model_weights/model.bin": b"MODEL" + b"m" * 6144,
}
def _write_source(root: Path, spec: dict[str, bytes]) -> None:
    for rel, data in spec.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
def _setup(tmp_path: Path, *, import_b2: bool = True):
    priv, pub = pack.generate_keypair(tmp_path / "keys/priv.pem", tmp_path / "keys/pub.pem")
    src, repo = tmp_path / "src", tmp_path / "repo"
    _write_source(src, V1)
    b1 = tmp_path / "bundle1"
    pack.pack_bundle(src, b1, priv, 1, "3.1.0")
    DawnRepoImporter(repo, pubkey=pub).import_bundle(b1)
    v2 = dict(V1)
    v2["app/backend/app.py"] = b"APP-V2" + b"x" * 4096
    v2["ai_knowledge/rules.pkg"] = b"KNOW-V2" + b"y" * 2048
    _write_source(src, v2)
    b2 = tmp_path / "bundle2"
    pack.pack_bundle(src, b2, priv, 2, "3.1.1", baseline_manifest=b1 / "manifest.json")
    if import_b2:
        DawnRepoImporter(repo, pubkey=pub).import_bundle(b2)
    return priv, pub, src, repo, b1, b2, v2
def _expect_code(code: str, fn) -> None:
    with pytest.raises(AirgapError) as exc:
        fn()
    assert exc.value.code == code
def _make_b3(tmp_path: Path, src: Path, priv: Path, base: dict, baseline: Path,
             name: str = "bundle3"):
    v3 = dict(base); v3["app/backend/app.py"] = b"APP-V3" + b"z" * 4096
    _write_source(src, v3); b3 = tmp_path / name
    pack.pack_bundle(src, b3, priv, 3, "3.1.2", baseline_manifest=baseline / "manifest.json")
    return b3, v3
def _resign(bundle: Path, priv: Path, manifest: dict) -> None:
    key = serialization.load_pem_private_key(priv.read_bytes(), password=None)
    (bundle / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    sig = key.sign(pack.canonical_json_bytes(manifest))
    sig_doc = {"alg": "Ed25519", "signing_key_id": manifest["signing_key_id"],
               "sig": base64.b64encode(sig).decode("ascii")}
    (bundle / "manifest.sig.json").write_text(json.dumps(sig_doc), encoding="utf-8")
def test_full_pack_import_and_ai_knowledge_metadata(tmp_path: Path) -> None:
    priv, pub, _src, repo, b1, b2, v2 = _setup(tmp_path, import_b2=False)
    state = json.loads((repo / "repo_state.json").read_text(encoding="utf-8"))
    assert state["last_release_seq"] == 1
    assert state["ai_knowledge_hot_reload"]["supported"] is True
    assert state["ai_knowledge_hot_reload"]["target"] == "ai_twin_shadow_validation"
    assert state["ai_knowledge_hot_reload"]["reload_mode"] == "shadow_validation_only"
    assert "ai_knowledge/rules.pkg" in state["ai_knowledge_hot_reload"]["files"]
    assert state["multi_instance_rolling_switch"] is False
    assert (repo / "current/app/backend/app.py").read_bytes() == V1["app/backend/app.py"]
    result = DawnRepoImporter(repo, pubkey=pub).import_bundle(b2)
    assert result["release_seq"] == 2 and result["resumed"] is False
    state = json.loads((repo / "repo_state.json").read_text(encoding="utf-8"))
    assert state["ai_knowledge_hot_reload"]["version"] == "3.1.1"
    assert (repo / "current/ai_knowledge/rules.pkg").read_bytes() == v2["ai_knowledge/rules.pkg"]
    assert (repo / "current/model_weights/model.bin").read_bytes() == V1["model_weights/model.bin"]
    assert (repo / "current/app/backend/app.py").read_bytes() == v2["app/backend/app.py"]
    again = DawnRepoImporter(repo, pubkey=pub).import_bundle(b2)
    assert again["idempotent"] is True and again["release_seq"] == 2
def test_diff_bundle_reuses_artifacts_and_shrinks_payload(tmp_path: Path) -> None:
    _priv, pub, _src, repo, b1, b2, _v2 = _setup(tmp_path)
    m2 = json.loads((b2 / "manifest.json").read_text(encoding="utf-8"))
    reused = [a["rel_path"] for a in m2["artifacts"] if a["action"] == "reuse_from_baseline"]
    included = [a["rel_path"] for a in m2["artifacts"] if a["action"] == "include"]
    assert sorted(reused) == ["base/runtime.bin", "model_weights/model.bin"]
    assert sorted(included) == ["ai_knowledge/rules.pkg", "app/backend/app.py"]
    size = lambda b: sum(p.stat().st_size for p in (b / "payload").rglob("*") if p.is_file())
    assert size(b2) < size(b1) * 0.5
    assert DawnRepoImporter(repo, pubkey=pub).import_bundle(b2)["release_seq"] == 2
def test_ed25519_manifest_tamper_blocked_without_touching_repo(tmp_path: Path) -> None:
    priv, pub, src, repo, b1, b2, _v2 = _setup(tmp_path)
    b3, _v3 = _make_b3(tmp_path, src, priv, V1, b2)
    mpath = b3 / "manifest.json"
    mdoc = json.loads(mpath.read_text(encoding="utf-8"))
    mdoc["release_version"] += "-tamper"
    mpath.write_text(json.dumps(mdoc, indent=2), encoding="utf-8")
    _expect_code("AIRGAP_SIGNATURE_INVALID",
                 lambda: DawnRepoImporter(repo, pubkey=pub).import_bundle(b3))
    assert json.loads((repo / "repo_state.json").read_text())["last_release_seq"] == 2
    assert not (repo / "staging/3").exists()
def test_artifact_one_byte_tamper_blocked(tmp_path: Path) -> None:
    priv, pub, src, repo, _b1, b2, _v2 = _setup(tmp_path)
    b3, _v3 = _make_b3(tmp_path, src, priv, V1, b2)
    target = b3 / "payload/app/backend/app.py"
    raw = bytearray(target.read_bytes())
    raw[0] ^= 0x01
    target.write_bytes(bytes(raw))
    _expect_code("AIRGAP_ARTIFACT_HASH_MISMATCH",
                 lambda: DawnRepoImporter(repo, pubkey=pub).import_bundle(b3))
    assert json.loads((repo / "repo_state.json").read_text())["last_release_seq"] == 2
    assert not (repo / "staging/3").exists()
def test_path_traversal_rejected_even_with_valid_signature(tmp_path: Path) -> None:
    priv, pub, _src, repo, _b1, b2, _v2 = _setup(tmp_path)
    evil = tmp_path / "bundle_evil"
    evil.parent.mkdir(parents=True, exist_ok=True)
    import shutil
    shutil.copytree(b2, evil)
    manifest = json.loads((evil / "manifest.json").read_text(encoding="utf-8"))
    manifest["release_seq"] = 3
    manifest["artifacts"][0]["rel_path"] = "../../escape.bin"
    manifest["artifacts"][0]["name"] = "../../escape.bin"
    _resign(evil, priv, manifest)
    _expect_code("AIRGAP_PATH_TRAVERSAL",
                 lambda: DawnRepoImporter(repo, pubkey=pub).import_bundle(evil))
    assert not (tmp_path / "escape.bin").exists()
def test_rollback_replay_blocked_and_resume_and_controlled_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    priv, pub, src, repo, b1, b2, _v2 = _setup(tmp_path)
    b2_full = tmp_path / "bundle2_full"
    pack.pack_bundle(src, b2_full, priv, 2, "3.1.1")
    b3, v3 = _make_b3(tmp_path, src, priv, V1, b2)
    _expect_code("AIRGAP_ROLLBACK_BLOCKED",
                 lambda: DawnRepoImporter(repo, pubkey=pub).import_bundle(b1))
    assert json.loads((repo / "repo_state.json").read_text())["last_release_seq"] == 2
    monkeypatch.setenv("DAWN_AIRGAP_TEST_FAILPOINT", "before_switch")
    _expect_code("AIRGAP_INTERRUPTED",
                 lambda: DawnRepoImporter(repo, pubkey=pub).import_bundle(b3))
    journal = repo / "staging/3/stage_journal.json"
    assert journal.is_file()
    assert json.loads(journal.read_text(encoding="utf-8"))["stage"] == "before_switch"
    assert json.loads((repo / "repo_state.json").read_text())["last_release_seq"] == 2
    assert (repo / "current/app/backend/app.py").read_bytes() != v3["app/backend/app.py"]
    monkeypatch.delenv("DAWN_AIRGAP_TEST_FAILPOINT")
    resumed = DawnRepoImporter(repo, pubkey=pub).import_bundle(b3)
    assert resumed["release_seq"] == 3 and resumed["resumed"] is True
    assert not (repo / "staging/3").exists()
    state3 = json.loads((repo / "repo_state.json").read_text())
    assert state3["last_release_seq"] == 3 and state3["active_release_seq"] == 3
    assert state3["highest_release_seq"] == 3
    assert (repo / "current").is_symlink()
    assert (repo / "current/app/backend/app.py").read_bytes() == v3["app/backend/app.py"]
    _expect_code(
        "AIRGAP_ROLLBACK_TOKEN_INVALID",
        lambda: DawnRepoImporter(repo, pubkey=pub, allow_rollback_token="bad-token"
                                 ).import_bundle(b2_full))
    digest2 = pack.manifest_digest(json.loads((b2_full / "manifest.json").read_text()))
    token = pack.make_rollback_token(
        priv, 2, reason="controlled", repo_id=str(repo.resolve()),
        from_release_seq=3, target_manifest_digest=digest2, nonce="rollback-nonce-1")
    rolled = DawnRepoImporter(repo, pubkey=pub, allow_rollback_token=token).import_bundle(b2_full)
    assert rolled["release_seq"] == 2 and rolled["rollback"] is True
    state = json.loads((repo / "repo_state.json").read_text(encoding="utf-8"))
    assert state["last_release_seq"] == 2 and state["active_release_seq"] == 2
    assert state["highest_release_seq"] == 3 and state["rollback"]["used"] is True
    assert state["rollback"]["from_release_seq"] == 3
    assert "rollback-nonce-1" in state["consumed_rollback_nonces"]
    assert (repo / "current/app/backend/app.py").read_bytes() == _v2["app/backend/app.py"]
    _expect_code(
        "AIRGAP_ROLLBACK_TOKEN_REPLAYED",
        lambda: DawnRepoImporter(repo, pubkey=pub, allow_rollback_token=token
                                 ).import_bundle(b2_full))
    _expect_code("AIRGAP_ROLLBACK_BLOCKED",
                 lambda: DawnRepoImporter(repo, pubkey=pub).import_bundle(b3))
    final_state = json.loads((repo / "repo_state.json").read_text(encoding="utf-8"))
    assert final_state["active_release_seq"] == 2 and final_state["highest_release_seq"] == 3
    assert repo_importer.AirgapError is AirgapError
def test_diff_baseline_mismatch_rejected_even_when_payload_hashes_match(tmp_path: Path) -> None:
    priv, pub, src, repo, b1, b2, v2 = _setup(tmp_path)
    stale, _v3 = _make_b3(tmp_path, src, priv, v2, b1, "bundle3_stale_baseline")
    manifest = json.loads((stale / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["from_release_seq"] == 1
    assert manifest["baseline_digest"] == pack.manifest_digest(
        json.loads((b1 / "manifest.json").read_text(encoding="utf-8")))
    _expect_code("AIRGAP_BASELINE_MISMATCH",
                 lambda: DawnRepoImporter(repo, pubkey=pub).import_bundle(stale))
    state = json.loads((repo / "repo_state.json").read_text(encoding="utf-8"))
    assert state["active_release_seq"] == 2 and state["highest_release_seq"] == 2
def test_rollback_token_binding_and_expiry_rejected(tmp_path: Path) -> None:
    priv, pub, src, repo, b1, b2, v2 = _setup(tmp_path)
    b2_full = tmp_path / "bundle2_full"
    pack.pack_bundle(src, b2_full, priv, 2, "3.1.1")
    b3, _v3 = _make_b3(tmp_path, src, priv, v2, b2)
    DawnRepoImporter(repo, pubkey=pub).import_bundle(b3)
    digest2 = pack.manifest_digest(json.loads((b2_full / "manifest.json").read_text()))
    common = {
        "repo_id": str(repo.resolve()), "from_release_seq": 3,
        "target_manifest_digest": digest2,
    }
    bad_variants = (
        {**common, "repo_id": "/some/other/repo"},
        {**common, "from_release_seq": 2},
        {**common, "target_manifest_digest": "0" * 64},
        {**common, "expires_at": "2000-01-01T00:00:00Z"},
    )
    for index, kwargs in enumerate(bad_variants):
        token = pack.make_rollback_token(
            priv, 2, reason="bad", nonce=f"binding-nonce-{index}", **kwargs)
        _expect_code(
            "AIRGAP_ROLLBACK_TOKEN_INVALID",
            lambda tok=token: DawnRepoImporter(
                repo, pubkey=pub, allow_rollback_token=tok).import_bundle(b2_full))
    state = json.loads((repo / "repo_state.json").read_text(encoding="utf-8"))
    assert state["active_release_seq"] == 3 and state["highest_release_seq"] == 3
    assert state["consumed_rollback_nonces"] == []
def test_power_loss_state_records_recovered_from_current_release_meta(tmp_path: Path) -> None:
    priv, pub, src, repo, b1, b2, v2 = _setup(tmp_path)
    b3, _v3 = _make_b3(tmp_path, src, priv, v2, b2)
    DawnRepoImporter(repo, pubkey=pub).import_bundle(b3)
    meta = json.loads((repo / "current/release_meta.json").read_text(encoding="utf-8"))
    assert meta["release_seq"] == 3
    stale = {
        "last_release_seq": 2,
        "last_release_digest": pack.manifest_digest(
            json.loads((b2 / "manifest.json").read_text(encoding="utf-8"))),
        "highest_release_seq": 2, "consumed_rollback_nonces": ["old-nonce"],
    }
    (repo / "repo_state.json").write_text(json.dumps(stale), encoding="utf-8")
    again = DawnRepoImporter(repo, pubkey=pub).import_bundle(b3)
    assert again["idempotent"] is True
    state = json.loads((repo / "repo_state.json").read_text(encoding="utf-8"))
    assert state["active_release_seq"] == 3 and state["highest_release_seq"] == 3
    assert state["last_release_seq"] == 3 and "old-nonce" in state["consumed_rollback_nonces"]
    (repo / "repo_state.json").write_text("{truncated", encoding="utf-8")
    again2 = DawnRepoImporter(repo, pubkey=pub).import_bundle(b3)
    assert again2["idempotent"] is True
    state2 = json.loads((repo / "repo_state.json").read_text(encoding="utf-8"))
    assert state2["active_release_seq"] == 3 and state2["highest_release_seq"] == 3
def test_after_pointer_switch_failpoint_recovers_and_cleans_residue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    priv, pub, src, repo, b1, b2, v2 = _setup(tmp_path)
    b3, v3 = _make_b3(tmp_path, src, priv, v2, b2)
    (repo / "staging" / "7").mkdir(parents=True, exist_ok=True)
    (repo / "staging" / "7" / "junk").write_text("junk", encoding="utf-8")
    os.symlink("releases/seq-7-000000000000", repo / ".current.next.12345")
    monkeypatch.setenv("DAWN_AIRGAP_TEST_FAILPOINT", "after_pointer_switch")
    _expect_code("AIRGAP_INTERRUPTED",
                 lambda: DawnRepoImporter(repo, pubkey=pub).import_bundle(b3))
    monkeypatch.delenv("DAWN_AIRGAP_TEST_FAILPOINT")
    state = json.loads((repo / "repo_state.json").read_text(encoding="utf-8"))
    assert state["active_release_seq"] == 2 and state["highest_release_seq"] == 2
    meta = json.loads((repo / "current/release_meta.json").read_text(encoding="utf-8"))
    assert meta["release_seq"] == 3
    assert (repo / "current/app/backend/app.py").read_bytes() == v3["app/backend/app.py"]
    assert not (repo / "staging" / "7").exists()
    assert not (repo / ".current.next.12345").is_symlink()
    recovered = DawnRepoImporter(repo, pubkey=pub).import_bundle(b3)
    assert recovered["idempotent"] is True
    state2 = json.loads((repo / "repo_state.json").read_text(encoding="utf-8"))
    assert state2["active_release_seq"] == 3 and state2["highest_release_seq"] == 3
def test_legacy_directory_current_migrates_then_publishes_new_release(tmp_path: Path) -> None:
    priv, pub, _src, _repo, b1, b2, v2 = _setup(tmp_path, import_b2=False)
    legacy_repo = tmp_path / "legacy_repo"
    current = legacy_repo / "current"
    import shutil
    shutil.copytree(b1 / "payload", current)
    shutil.copyfile(b1 / "manifest.json", current / "manifest.json")
    digest1 = pack.manifest_digest(json.loads((b1 / "manifest.json").read_text(encoding="utf-8")))
    (legacy_repo / "repo_state.json").write_text(json.dumps({
        "active_release_seq": 1, "last_release_seq": 1, "last_release_digest": digest1,
        "highest_release_seq": 1,
    }), encoding="utf-8")
    assert not current.is_symlink() and current.is_dir()
    upgraded = DawnRepoImporter(legacy_repo, pubkey=pub).import_bundle(b2)
    assert upgraded["release_seq"] == 2 and upgraded["rollback"] is False
    assert (legacy_repo / "current").is_symlink()
    legacy_dir = legacy_repo / "releases" / f"legacy-seq-1-{digest1[:12]}"
    meta = json.loads((legacy_dir / "release_meta.json").read_text(encoding="utf-8"))
    assert meta["release_seq"] == 1 and meta["manifest_digest"] == digest1
    assert (legacy_repo / "current/app/backend/app.py").read_bytes() == v2["app/backend/app.py"]
    assert os.readlink(legacy_repo / "current").startswith("releases/seq-2-")
def test_rollback_interrupted_after_pointer_switch_replays_token_blocked_and_state_loss_keeps_highest(tmp_path: Path) -> None:
    priv, pub, src, repo, _b1, b2, v2 = _setup(tmp_path)
    b2_full = tmp_path / "bundle2_full"
    pack.pack_bundle(src, b2_full, priv, 2, "3.1.1")
    b3, _v3 = _make_b3(tmp_path, src, priv, v2, b2)
    DawnRepoImporter(repo, pubkey=pub).import_bundle(b3)
    digest2 = pack.manifest_digest(json.loads((b2_full / "manifest.json").read_text(encoding="utf-8")))
    token = pack.make_rollback_token(
        priv, 2, reason="interrupted-rollback", repo_id=str(repo.resolve()),
        from_release_seq=3, target_manifest_digest=digest2, nonce="intr-rollback-nonce")
    os.environ["DAWN_AIRGAP_TEST_FAILPOINT"] = "after_pointer_switch"
    try:
        _expect_code("AIRGAP_INTERRUPTED",
                     lambda: DawnRepoImporter(repo, pubkey=pub,
                                              allow_rollback_token=token).import_bundle(b2_full))
    finally:
        os.environ.pop("DAWN_AIRGAP_TEST_FAILPOINT", None)
    assert (repo / "current/app/backend/app.py").read_bytes() == v2["app/backend/app.py"]
    ledger_rows = [json.loads(line) for line in (repo / "ledger.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(row.get("type") == "ROLLBACK_CONSUME" and row.get("nonce") == "intr-rollback-nonce" for row in ledger_rows)
    _expect_code("AIRGAP_ROLLBACK_TOKEN_REPLAYED",
                 lambda: DawnRepoImporter(repo, pubkey=pub,
                                          allow_rollback_token=token).import_bundle(b2_full))
    for corrupt in ("{truncated", None):
        state_path = repo / "repo_state.json"
        if corrupt is None:
            state_path.unlink(missing_ok=True)
        else:
            state_path.write_text(corrupt, encoding="utf-8")
        recovered = DawnRepoImporter(repo, pubkey=pub).import_bundle(b2_full)
        assert recovered["idempotent"] is True
        state = json.loads(state_path.read_text(encoding="utf-8"))
        assert state["active_release_seq"] == 2 and state["highest_release_seq"] == 3
        assert "intr-rollback-nonce" in state["consumed_rollback_nonces"]
    _expect_code("AIRGAP_ROLLBACK_BLOCKED",
                 lambda: DawnRepoImporter(repo, pubkey=pub).import_bundle(b3))
    with pytest.raises(ValueError):
        pack.make_rollback_token(priv, 2, from_release_seq="*")
def _make_legacy_repo(repo: Path, bundle: Path, seq: int, digest: str, extra: dict | None = None) -> Path:
    import shutil
    current = repo / "current"; shutil.copytree(bundle / "payload", current)
    shutil.copyfile(bundle / "manifest.json", current / "manifest.json")
    state = {"active_release_seq": seq, "last_release_seq": seq, "last_release_digest": digest, "highest_release_seq": seq}
    (repo / "repo_state.json").write_text(json.dumps({**state, **(extra or {})}), encoding="utf-8")
    return current
def test_legacy_state_snapshot_survives_state_loss_and_blocks_downgrade(tmp_path: Path) -> None:
    priv, pub, src, _repo, _b1, b2, v2 = _setup(tmp_path)
    digest2 = pack.manifest_digest(json.loads((b2 / "manifest.json").read_text(encoding="utf-8")))
    legacy = tmp_path / "legacy_snapshot"
    _make_legacy_repo(legacy, b2, 2, digest2, {"highest_release_seq": 5, "consumed_rollback_nonces": ["old"]})
    assert DawnRepoImporter(legacy, pubkey=pub).import_bundle(b2)["idempotent"] is True
    rows = [json.loads(x) for x in (legacy / "ledger.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
    assert any(r.get("type") == "STATE_SNAPSHOT" and r.get("highest_release_seq") == 5 and "old" in r.get("consumed_rollback_nonces", []) for r in rows)
    (legacy / "repo_state.json").unlink()
    recovered = repo_importer.RepoStore(legacy).load_effective_state()
    assert recovered["highest_release_seq"] == 5 and "old" in recovered["consumed_rollback_nonces"]
    assert DawnRepoImporter(legacy, pubkey=pub).import_bundle(b2)["idempotent"] is True
    state = json.loads((legacy / "repo_state.json").read_text(encoding="utf-8"))
    assert state["highest_release_seq"] == 5 and "old" in state["consumed_rollback_nonces"]
    v3 = dict(v2); v3["app/backend/app.py"] = b"APP-V3" + b"z" * 4096
    _write_source(src, v3); b3 = tmp_path / "bundle3"; pack.pack_bundle(src, b3, priv, 3, "3.1.2")
    _expect_code("AIRGAP_ROLLBACK_BLOCKED", lambda: DawnRepoImporter(legacy, pubkey=pub).import_bundle(b3))
def test_legacy_dry_run_is_strictly_read_only(tmp_path: Path) -> None:
    _priv, pub, _src, _repo, b1, b2, _v2 = _setup(tmp_path, import_b2=False)
    digest1 = pack.manifest_digest(json.loads((b1 / "manifest.json").read_text(encoding="utf-8")))
    legacy = tmp_path / "legacy_dry"; current = _make_legacy_repo(legacy, b1, 1, digest1)
    before = sorted(str(p.relative_to(legacy)) for p in legacy.rglob("*"))
    state_before = (legacy / "repo_state.json").read_bytes()
    result = DawnRepoImporter(legacy, pubkey=pub).import_bundle(b2, dry_run=True)
    assert result["dry_run"] is True and result["release_seq"] == 2
    assert current.is_dir() and not current.is_symlink()
    assert not (legacy / "releases").exists() and not (legacy / "ledger.jsonl").exists() and not (legacy / ".repo.lock").exists()
    assert sorted(str(p.relative_to(legacy)) for p in legacy.rglob("*")) == before
    assert (legacy / "repo_state.json").read_bytes() == state_before
def test_legacy_migration_failure_leaves_current_intact_and_resume_works(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import shutil
    import airgap_repo_legacy as legacy_mod
    _priv, pub, _src, _repo, b1, b2, v2 = _setup(tmp_path, import_b2=False)
    digest1 = pack.manifest_digest(json.loads((b1 / "manifest.json").read_text(encoding="utf-8")))
    legacy = tmp_path / "legacy_fail"; current = _make_legacy_repo(legacy, b1, 1, digest1)
    original = (current / "app/backend/app.py").read_bytes()
    orig_copy, orig_write = shutil.copytree, legacy_mod._write_json_fsync
    monkeypatch.setattr(legacy_mod.shutil, "copytree", lambda _s, _d: (_ for _ in ()).throw(OSError("copy disk full")))
    with pytest.raises(OSError): DawnRepoImporter(legacy, pubkey=pub).import_bundle(b2)
    assert current.is_dir() and not current.is_symlink() and (current / "app/backend/app.py").read_bytes() == original
    assert not list(legacy.glob(".legacy_copy_*"))
    monkeypatch.setattr(legacy_mod.shutil, "copytree", orig_copy)
    monkeypatch.setattr(legacy_mod, "_write_json_fsync", lambda _p, _o: (_ for _ in ()).throw(OSError("meta disk full")))
    with pytest.raises(OSError): DawnRepoImporter(legacy, pubkey=pub).import_bundle(b2)
    assert current.is_dir() and not current.is_symlink() and (current / "app/backend/app.py").read_bytes() == original
    assert not list(legacy.glob(".legacy_copy_*"))
    monkeypatch.setattr(legacy_mod, "_write_json_fsync", orig_write)
    resumed = DawnRepoImporter(legacy, pubkey=pub).import_bundle(b2)
    assert resumed["release_seq"] == 2 and (legacy / "current").is_symlink()
    assert (legacy / "current/app/backend/app.py").read_bytes() == v2["app/backend/app.py"]
def test_missing_current_after_rollback_recovers_expected_target_not_highest(tmp_path: Path) -> None:
    priv, pub, src, repo, _b1, b2, v2 = _setup(tmp_path)
    b2_full = tmp_path / "bundle2_full"
    pack.pack_bundle(src, b2_full, priv, 2, "3.1.1")
    b3, _v3 = _make_b3(tmp_path, src, priv, v2, b2)
    DawnRepoImporter(repo, pubkey=pub).import_bundle(b3)
    digest2 = pack.manifest_digest(json.loads((b2_full / "manifest.json").read_text()))
    token = pack.make_rollback_token(
        priv, 2, reason="context-loss", repo_id=str(repo.resolve()),
        from_release_seq=3, target_manifest_digest=digest2, nonce="missing-current-nonce")
    DawnRepoImporter(repo, pubkey=pub, allow_rollback_token=token).import_bundle(b2_full)
    (repo / "current").unlink()
    state = repo_importer.RepoStore(repo).load_effective_state()
    assert state["active_release_seq"] == 2
    expected_link = f"releases/seq-2-{digest2[:12]}"
    assert os.readlink(repo / "current") == expected_link
    assert (repo / "current/app/backend/app.py").read_bytes() == v2["app/backend/app.py"]
    _expect_code("AIRGAP_ROLLBACK_BLOCKED",
                 lambda: DawnRepoImporter(repo, pubkey=pub).import_bundle(b3))
    assert os.readlink(repo / "current") == expected_link
def test_missing_current_without_state_or_ledger_rejected_as_ambiguous(tmp_path: Path) -> None:
    priv, pub, src, repo, _b1, b2, v2 = _setup(tmp_path)
    b3, _v3 = _make_b3(tmp_path, src, priv, v2, b2)
    DawnRepoImporter(repo, pubkey=pub).import_bundle(b3)
    (repo / "current").unlink()
    (repo / "repo_state.json").unlink()
    (repo / "ledger.jsonl").unlink()
    _expect_code("AIRGAP_STATE_AMBIGUOUS",
                 lambda: repo_importer.RepoStore(repo).load_effective_state())
    assert not (repo / "current").exists() and not (repo / "current").is_symlink()
    _expect_code("AIRGAP_STATE_AMBIGUOUS",
                 lambda: DawnRepoImporter(repo, pubkey=pub).import_bundle(b2))
    assert not (repo / "current").exists() and not (repo / "current").is_symlink()
def test_recovery_rejects_uncommitted_rollback_and_never_activates_old_version(tmp_path: Path) -> None:
    priv, pub, src, repo, _b1, b2, v2 = _setup(tmp_path)
    digest2 = pack.manifest_digest(json.loads((b2 / "manifest.json").read_text()))
    b3, _v3 = _make_b3(tmp_path, src, priv, v2, b2)
    DawnRepoImporter(repo, pubkey=pub).import_bundle(b3)
    with (repo / "ledger.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "ROLLBACK_CONSUME", "target_release_seq": 2,
                             "target_manifest_digest": digest2}) + "\n")
    (repo / "current").unlink()
    assert json.loads((repo / "repo_state.json").read_text())["active_release_seq"] == 3
    _expect_code("AIRGAP_STATE_AMBIGUOUS",
                 lambda: repo_importer.RepoStore(repo).load_effective_state())
    assert not (repo / "current").exists() and not (repo / "current").is_symlink()
def test_missing_current_repo_state_without_digest_rejected_as_ambiguous(tmp_path: Path) -> None:
    _priv, _pub, _src, repo, _b1, _b2, _v2 = _setup(tmp_path)
    (repo / "repo_state.json").write_text(json.dumps(
        {"active_release_seq": 2, "highest_release_seq": 2}), encoding="utf-8")
    (repo / "current").unlink()
    _expect_code("AIRGAP_STATE_AMBIGUOUS",
                 lambda: repo_importer.RepoStore(repo).load_effective_state())
    assert not (repo / "current").exists() and not (repo / "current").is_symlink()
def test_ledger_last_invalid_rollback_not_skipped_rejected_as_ambiguous(tmp_path: Path) -> None:
    priv, pub, src, repo, _b1, b2, v2 = _setup(tmp_path)
    b3, _v3 = _make_b3(tmp_path, src, priv, v2, b2)
    DawnRepoImporter(repo, pubkey=pub).import_bundle(b3)
    with (repo / "ledger.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "ROLLBACK_CONSUME", "target_release_seq": None}) + "\n")
    (repo / "current").unlink(); (repo / "repo_state.json").unlink()
    _expect_code("AIRGAP_STATE_AMBIGUOUS",
                 lambda: repo_importer.RepoStore(repo).load_effective_state())
    assert not (repo / "current").exists() and not (repo / "current").is_symlink()
def test_missing_current_corrupt_highest_valid_raw_pair_conflict_blocks(tmp_path: Path) -> None:
    priv, pub, src, repo, _b1, b2, v2 = _setup(tmp_path)
    b3, _ = _make_b3(tmp_path, src, priv, v2, b2); DawnRepoImporter(repo, pubkey=pub).import_bundle(b3)
    digest2 = pack.manifest_digest(json.loads((b2 / "manifest.json").read_text()))
    (repo / "repo_state.json").write_text(json.dumps({"active_release_seq": 2, "last_release_digest": digest2, "highest_release_seq": None}), encoding="utf-8")
    (repo / "current").unlink()
    for repair in (True, False):
        _expect_code("AIRGAP_STATE_AMBIGUOUS", lambda r=repair: repo_importer.RepoStore(repo).load_effective_state(repair=r))
        assert not (repo / "current").exists() and not (repo / "current").is_symlink()
