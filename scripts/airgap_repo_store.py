#!/usr/bin/env python3
"""Dawn HIS v3.1 气隙仓库持久化存储层：跨进程锁内状态恢复、不可变版本目录与原子指针发布。"""
from __future__ import annotations
import json
import os
import shutil
from pathlib import Path
from airgap_common import (
    ACTION_INCLUDE, HEX64, AirgapError, checked_path, fsync_dir, fsync_tree,
    remove_path, sha256_file, utc_now,
)
from airgap_repo_legacy import dir_meta as _dir_meta, migrate_legacy_current as _migrate, recover_current_if_missing as _recover
def _write_json_fsync(path: Path, obj: object) -> None:
    with path.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps(obj, ensure_ascii=False, indent=2) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
class RepoStore:
    def __init__(self, repo_dir: str | Path) -> None:
        self.repo = Path(repo_dir)
        self.repo_state_path = self.repo / "repo_state.json"
        self.ledger_path = self.repo / "ledger.jsonl"
    def _load_state_file(self) -> dict:
        if not self.repo_state_path.exists():
            return {}
        if self.repo_state_path.is_symlink() or not self.repo_state_path.is_file():
            raise AirgapError("AIRGAP_PATH_TRAVERSAL", "repo_state.json 不能为符号链接")
        try:
            state = json.loads(self.repo_state_path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise AirgapError("AIRGAP_STATE_INVALID", f"repo_state.json 损坏: {exc}") from exc
        if not isinstance(state, dict):
            raise AirgapError("AIRGAP_STATE_INVALID", "repo_state.json 必须为对象")
        return state
    def _read_ledger(self) -> list[dict]:
        path = self.ledger_path
        if not path.exists() and not path.is_symlink():
            return []
        if path.is_symlink() or not path.is_file():
            raise AirgapError("AIRGAP_PATH_TRAVERSAL", "ledger.jsonl 必须为普通文件")
        entries: list[dict] = []
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except Exception as exc:  # noqa: BLE001
            raise AirgapError("AIRGAP_STATE_INVALID", f"ledger.jsonl 读取失败: {exc}") from exc
        for line in lines:
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except Exception as exc:  # noqa: BLE001
                raise AirgapError("AIRGAP_STATE_INVALID", f"ledger.jsonl 损坏: {exc}") from exc
            if not isinstance(item, dict):
                raise AirgapError("AIRGAP_STATE_INVALID", "ledger.jsonl 条目必须为对象")
            entries.append(item)
        return entries
    def append_ledger(self, entry: dict) -> None:
        self.repo.mkdir(parents=True, exist_ok=True)
        path = self.ledger_path
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise AirgapError("AIRGAP_PATH_TRAVERSAL", "ledger.jsonl 路径非法")
        raw = (json.dumps(entry, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            view = memoryview(raw)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise AirgapError("AIRGAP_STATE_INVALID", "ledger.jsonl 写入失败")
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
        fsync_dir(self.repo)
    def _ledger_scan(self) -> tuple[set[str], int]:
        nonces: set[str] = set()
        highest = 0
        for entry in self._read_ledger():
            if entry.get("type") in ("ROLLBACK_CONSUME", "STATE_SNAPSHOT"):
                nonce = entry.get("nonce")
                if isinstance(nonce, str) and nonce:
                    nonces.add(nonce)
                consumed = entry.get("consumed_rollback_nonces")
                if isinstance(consumed, list):
                    nonces.update(x for x in consumed if isinstance(x, str) and x)
            for key in ("release_seq", "highest_release_seq",
                        "from_release_seq", "target_release_seq"):
                value = entry.get(key)
                if isinstance(value, int) and not isinstance(value, bool) and value > highest:
                    highest = value
        return nonces, highest
    def ensure_ledger_state_snapshot(self, state: dict) -> bool:
        ledger_nonces, ledger_highest = self._ledger_scan()
        highest = state.get("highest_release_seq", 0)
        if isinstance(highest, bool) or not isinstance(highest, int) or highest < 0:
            highest = 0
        consumed = state.get("consumed_rollback_nonces", [])
        consumed_list = [x for x in consumed if isinstance(x, str) and x] if isinstance(consumed, list) else []
        if highest <= ledger_highest and all(x in ledger_nonces for x in consumed_list):
            return False
        self.append_ledger({
            "type": "STATE_SNAPSHOT",
            "highest_release_seq": max(highest, ledger_highest),
            "consumed_rollback_nonces": sorted(set(consumed_list) | ledger_nonces),
            "at": utc_now(),
        })
        return True
    def _scan_release_metas(self) -> int:
        releases = self.repo / "releases"
        if releases.is_symlink() or not releases.is_dir():
            return 0
        highest = 0
        for child in releases.iterdir():
            meta = _dir_meta(child)
            if meta and meta["release_seq"] > highest:
                highest = meta["release_seq"]
        return highest
    def _swap_current_symlink(self, target: str, *, tmp_prefix: str = ".current.next") -> None:
        current = self.repo / "current"
        if current.exists() and not current.is_symlink():
            raise AirgapError("AIRGAP_STATE_INVALID", "current 必须为符号链接")
        tmp_link = self.repo / f"{tmp_prefix}.{os.getpid()}"
        remove_path(tmp_link)
        os.symlink(target, tmp_link)
        try:
            os.replace(tmp_link, current)
        except Exception:
            remove_path(tmp_link)
            raise
        fsync_dir(self.repo)
    def migrate_legacy_current(self, *, dry_run: bool = False) -> None:
        _migrate(self, dry_run=dry_run)
    def _recover_current_if_missing(self, *, repair: bool, expected_seq: int | None = None,
                                    expected_digest: str | None = None) -> dict | None:
        return _recover(self, repair=repair, expected_seq=expected_seq,
                        expected_digest=expected_digest)
    def _ledger_expected_active(self) -> tuple[int, str] | None:
        for entry in reversed(self._read_ledger()):
            kind = entry.get("type")
            if kind == "ROLLBACK_CONSUME":
                raise AirgapError("AIRGAP_STATE_AMBIGUOUS", "存在未提交的回退记录，拒绝自动恢复 current")
            if kind != "RELEASE":
                continue
            seq, digest = entry.get("release_seq"), entry.get("manifest_digest")
            if (isinstance(seq, bool) or not isinstance(seq, int) or seq <= 0
                    or not isinstance(digest, str) or len(digest) != 64
                    or any(c not in HEX64 for c in digest)):
                raise AirgapError("AIRGAP_STATE_AMBIGUOUS", "账本末条发布记录不完整")
            return seq, digest
        return None
    @staticmethod
    def _normalize_state(raw: dict) -> dict:
        active = raw.get("active_release_seq", raw.get("last_release_seq", 0))
        if isinstance(active, bool) or not isinstance(active, int) or active < 0:
            raise AirgapError("AIRGAP_STATE_INVALID", "active_release_seq 非法")
        highest = raw.get("highest_release_seq", active)
        if isinstance(highest, bool) or not isinstance(highest, int) or highest < 0:
            raise AirgapError("AIRGAP_STATE_INVALID", "highest_release_seq 非法")
        digest = raw.get("last_release_digest")
        if digest is not None and (not isinstance(digest, str) or len(digest) != 64
                                   or any(c not in HEX64 for c in digest)):
            raise AirgapError("AIRGAP_STATE_INVALID", "last_release_digest 非法")
        consumed = raw.get("consumed_rollback_nonces", [])
        if not isinstance(consumed, list) or any(not isinstance(x, str) for x in consumed):
            raise AirgapError("AIRGAP_STATE_INVALID", "consumed_rollback_nonces 非法")
        return {
            "active_release_seq": active, "highest_release_seq": max(highest, active),
            "last_release_seq": active, "last_release_digest": digest,
            "last_release_version": raw.get("last_release_version"),
            "ai_knowledge_hot_reload": raw.get("ai_knowledge_hot_reload"),
            "consumed_rollback_nonces": list(dict.fromkeys(consumed)),
            "rollback": raw.get("rollback", {"used": False}),
            "migrations_forward_compatible": raw.get("migrations_forward_compatible", True),
            "from_release_seq": raw.get("from_release_seq"),
            "baseline_digest": raw.get("baseline_digest"),
        }
    def _read_current_meta(self) -> dict | None:
        current = self.repo / "current"
        if not current.exists() and not current.is_symlink():
            return None
        if current.is_symlink():
            raw_target = os.readlink(current)
            target = Path(raw_target) if os.path.isabs(raw_target) else self.repo / raw_target
            try:
                resolved = target.resolve(strict=True)
            except OSError as exc:
                raise AirgapError("AIRGAP_STATE_INVALID", f"current 指向无效: {exc}") from exc
            releases_res = (self.repo / "releases").resolve()
            if resolved.parent != releases_res:
                raise AirgapError("AIRGAP_PATH_TRAVERSAL", "current 指向上级 releases 目录之外")
            meta_path = resolved / "release_meta.json"
            if not meta_path.is_file() or meta_path.is_symlink():
                raise AirgapError("AIRGAP_STATE_INVALID", "活动版本缺少 release_meta.json")
        else:
            if not current.is_dir():
                raise AirgapError("AIRGAP_STATE_INVALID", "current 必须为符号链接")
            resolved, meta_path = current.resolve(), current / "release_meta.json"
            if not meta_path.is_file():
                return None
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise AirgapError("AIRGAP_STATE_INVALID", f"release_meta.json 损坏: {exc}") from exc
        if not isinstance(meta, dict):
            raise AirgapError("AIRGAP_STATE_INVALID", "release_meta.json 必须为对象")
        seq, digest = meta.get("release_seq"), meta.get("manifest_digest")
        if isinstance(seq, bool) or not isinstance(seq, int) or seq <= 0:
            raise AirgapError("AIRGAP_STATE_INVALID", "release_meta.release_seq 非法")
        if not isinstance(digest, str) or len(digest) != 64 or any(c not in HEX64 for c in digest):
            raise AirgapError("AIRGAP_STATE_INVALID", "release_meta.manifest_digest 非法")
        if current.is_symlink() and resolved.name not in {
                f"seq-{seq}-{digest[:12]}", f"legacy-seq-{seq}-{digest[:12]}"}:
            raise AirgapError("AIRGAP_STATE_INVALID", "current 指针与 release_meta 序号/摘要不一致")
        return meta
    def load_effective_state(self, *, repair: bool = True) -> dict:
        state_error, meta, recovered_meta, raw_state = None, None, None, None
        try:
            raw_state = self._load_state_file()
            state = self._normalize_state(raw_state)
            state_valid = True
        except AirgapError as exc:
            state, state_error, state_valid = self._normalize_state({}), exc, False
        expected_seq, expected_digest = None, None
        current = self.repo / "current"
        if not current.exists() and not current.is_symlink():
            state_pair = None
            if state_valid and state["active_release_seq"] > 0:
                digest = state["last_release_digest"]
                if (not isinstance(digest, str) or len(digest) != 64
                        or any(c not in HEX64 for c in digest)):
                    raise AirgapError("AIRGAP_STATE_AMBIGUOUS", "repo_state.json 活动版本缺少合法摘要")
                state_pair = (state["active_release_seq"], digest)
            elif not state_valid and isinstance(raw_state, dict):
                raw_seq = raw_state.get("active_release_seq", raw_state.get("last_release_seq", 0))
                raw_digest = raw_state.get("last_release_digest")
                if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) and raw_seq > 0:
                    if not (isinstance(raw_digest, str) and len(raw_digest) == 64
                            and all(c in HEX64 for c in raw_digest)):
                        raise AirgapError("AIRGAP_STATE_AMBIGUOUS", "repo_state.json 活动版本缺少合法摘要")
                    state_pair = (raw_seq, raw_digest)
            ledger_pair = self._ledger_expected_active()
            if state_pair is not None and ledger_pair is not None and state_pair != ledger_pair:
                raise AirgapError("AIRGAP_STATE_AMBIGUOUS", "repo_state.json 与账本活动版本冲突")
            chosen = state_pair if state_pair is not None else ledger_pair
            if chosen is not None:
                expected_seq, expected_digest = chosen
        try:
            recovered_meta = self._recover_current_if_missing(
                repair=repair, expected_seq=expected_seq, expected_digest=expected_digest)
            meta = self._read_current_meta()
        except AirgapError:
            if state_error:
                raise state_error
            raise
        if meta is None and recovered_meta is not None:
            meta = recovered_meta
        if meta is None:
            if state_error:
                raise state_error
            state["current_release_meta"] = None
        else:
            if (state["active_release_seq"] != meta["release_seq"]
                    or state["last_release_digest"] != meta["manifest_digest"]):
                state["active_release_seq"] = meta["release_seq"]
                state["last_release_seq"] = meta["release_seq"]
                state["last_release_digest"] = meta["manifest_digest"]
                state["last_release_version"] = meta.get("release_version")
                state["ai_knowledge_hot_reload"] = meta.get(
                    "ai_knowledge_hot_reload", state.get("ai_knowledge_hot_reload"))
                state["migrations_forward_compatible"] = meta.get(
                    "migrations_forward_compatible", state.get("migrations_forward_compatible"))
                state["recovered_from_pointer"] = True
            if state_error is not None or recovered_meta is not None:
                state["recovered_from_pointer"] = True
            state["highest_release_seq"] = max(state["highest_release_seq"], meta["release_seq"])
            state["current_release_meta"] = meta
        ledger_nonces, ledger_highest = self._ledger_scan()
        state["consumed_rollback_nonces"] = list(dict.fromkeys(
            [*state.get("consumed_rollback_nonces", []), *sorted(ledger_nonces)]))
        state["highest_release_seq"] = max(
            state["highest_release_seq"], ledger_highest, self._scan_release_metas())
        return state
    def write_state_atomic(self, state: dict) -> None:
        tmp = self.repo / f".repo_state.{os.getpid()}.tmp"
        _write_json_fsync(tmp, state)
        os.replace(tmp, self.repo_state_path)
        fsync_dir(self.repo)
    @staticmethod
    def build_release_meta(manifest: dict, digest: str, hot_meta: dict) -> dict:
        min_seq = manifest.get("rollback_min_release_seq")
        return {
            "schema_version": "airgap_release_meta_v1",
            "release_seq": manifest["release_seq"],
            "manifest_digest": digest,
            "release_version": manifest["release_version"],
            "from_release_seq": manifest.get("from_release_seq"),
            "baseline_digest": manifest.get("baseline_digest"),
            "migrations_forward_compatible": bool(manifest.get("migrations_forward_compatible")),
            "rollback_min_release_seq": (min_seq if isinstance(min_seq, int)
                                         and not isinstance(min_seq, bool) else None),
            "ai_knowledge_hot_reload": hot_meta,
            "created_at": utc_now(),
        }
    def cleanup_residue(self, keep_seq: int, keep_digest: str) -> None:
        for pattern in (".current.next.*", ".current.prev.*", ".current.legacy.*",
                        ".current.recover.*", ".legacy_copy.*", ".legacy_retired.*",
                        ".repo_state.*.tmp"):
            for path in list(self.repo.glob(pattern)):
                remove_path(path)
        staging = self.repo / "staging"
        if not staging.exists() and not staging.is_symlink():
            return
        if staging.is_symlink() or not staging.is_dir():
            raise AirgapError("AIRGAP_PATH_TRAVERSAL", "staging 必须为普通目录")
        for child in list(staging.iterdir()):
            keep = False
            if child.name == str(keep_seq) and child.is_dir() and not child.is_symlink():
                try:
                    journal = json.loads((child / "stage_journal.json").read_text(encoding="utf-8"))
                    keep = (journal.get("release_seq") == keep_seq
                            and journal.get("bundle_digest") == keep_digest)
                except Exception:  # noqa: BLE001
                    keep = False
            if not keep:
                remove_path(child)
    @staticmethod
    def release_ready(release_dir: Path, manifest: dict, digest: str) -> bool:
        if release_dir.is_symlink() or not release_dir.is_dir():
            return False
        meta_path = release_dir / "release_meta.json"
        if not meta_path.is_file() or meta_path.is_symlink():
            return False
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return False
        if (not isinstance(meta, dict) or meta.get("release_seq") != manifest["release_seq"]
                or meta.get("manifest_digest") != digest):
            return False
        if not (release_dir / "manifest.json").is_file():
            return False
        if not (release_dir / "manifest.sig.json").is_file():
            return False
        for art in manifest["artifacts"]:
            path = release_dir / art["rel_path"]
            if path.is_symlink() or not path.is_file():
                return False
            if (path.stat().st_size != art["size_bytes"]
                    or sha256_file(path) != art["sha256"]):
                return False
        return True
    def stage_and_publish(self, bundle: Path, manifest: dict, digest: str,
                          release_meta: dict, *, highest_release_seq: int | None = None,
                          rollback_nonce: str | None = None,
                          rollback_from_seq: int | None = None) -> bool:
        seq = manifest["release_seq"]
        release_name = f"seq-{seq}-{digest[:12]}"
        releases = self.repo / "releases"
        if releases.is_symlink() or (releases.exists() and not releases.is_dir()):
            raise AirgapError("AIRGAP_PATH_TRAVERSAL", "releases 必须为普通目录")
        releases.mkdir(parents=True, exist_ok=True)
        release_dir = releases / release_name
        resumed = False
        if release_dir.exists() or release_dir.is_symlink():
            if self.release_ready(release_dir, manifest, digest):
                resumed = True
            else:
                remove_path(release_dir)
                fsync_dir(releases)
        if not release_dir.exists():
            staging_root = self.repo / "staging"
            if staging_root.is_symlink() or (staging_root.exists() and not staging_root.is_dir()):
                raise AirgapError("AIRGAP_PATH_TRAVERSAL", "staging 必须为普通目录")
            staging_root.mkdir(parents=True, exist_ok=True)
            sdir = staging_root / str(seq)
            if sdir.is_symlink() or (sdir.exists() and not sdir.is_dir()):
                raise AirgapError("AIRGAP_PATH_TRAVERSAL", "staging/<seq> 必须为普通目录")
            journal_path = sdir / "stage_journal.json"
            if journal_path.is_file() and not journal_path.is_symlink():
                try:
                    old = json.loads(journal_path.read_text(encoding="utf-8"))
                    resumed = (old.get("bundle_digest") == digest
                               and old.get("release_seq") == seq)
                except Exception:  # noqa: BLE001
                    resumed = False
            if not resumed and sdir.exists():
                remove_path(sdir)
            sdir.mkdir(parents=True, exist_ok=True)
            def write_journal(stage: str) -> None:
                _write_json_fsync(journal_path, {
                    "release_seq": seq, "release_version": manifest["release_version"],
                    "bundle_digest": digest, "stage": stage, "updated_at": utc_now(),
                })
            write_journal("resuming" if resumed else "staging")
            for art in manifest["artifacts"]:
                rel = art["rel_path"]
                dest = checked_path(sdir, rel)
                if (resumed and dest.is_file() and not dest.is_symlink()
                        and dest.stat().st_size == art["size_bytes"]
                        and sha256_file(dest) == art["sha256"]):
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                root = bundle / "payload" if art["action"] == ACTION_INCLUDE else self.repo / "current"
                shutil.copyfile(checked_path(root, rel), dest)
            for art in manifest["artifacts"]:
                dest = sdir / art["rel_path"]
                if (not dest.is_file() or dest.is_symlink()
                        or dest.stat().st_size != art["size_bytes"]
                        or sha256_file(dest) != art["sha256"]):
                    raise AirgapError("AIRGAP_ARTIFACT_HASH_MISMATCH",
                                      f"暂存校验失败: {art['rel_path']}")
            for name in ("manifest.json", "manifest.sig.json"):
                target = sdir / name
                if target.is_symlink() or target.is_dir():
                    raise AirgapError("AIRGAP_PATH_TRAVERSAL", f"暂存文件非法: {name}")
                shutil.copyfile(bundle / name, target)
            _write_json_fsync(sdir / "release_meta.json", release_meta)
            write_journal("ready")
            if os.environ.get("DAWN_AIRGAP_TEST_FAILPOINT") == "before_switch":
                write_journal("before_switch")
                raise AirgapError("AIRGAP_INTERRUPTED", "暂存完成但切换前中断，可重跑续传")
            journal_path.unlink(missing_ok=True)
            fsync_tree(sdir)
            os.rename(sdir, release_dir)
            fsync_dir(releases)
        highest = max(int(highest_release_seq or seq), seq)
        if rollback_nonce:
            self.append_ledger({
                "type": "ROLLBACK_CONSUME", "nonce": rollback_nonce,
                "from_release_seq": int(rollback_from_seq or 0),
                "target_release_seq": seq, "target_manifest_digest": digest,
                "highest_release_seq": highest, "manifest_digest": digest, "at": utc_now(),
            })
        self._swap_current_symlink(f"releases/{release_name}")
        self.append_ledger({
            "type": "RELEASE", "release_seq": seq,
            "highest_release_seq": highest, "manifest_digest": digest,
            "is_rollback": bool(rollback_nonce), "at": utc_now(),
        })
        if os.environ.get("DAWN_AIRGAP_TEST_FAILPOINT") == "after_pointer_switch":
            raise AirgapError("AIRGAP_INTERRUPTED", "活动指针已切换但状态未落盘，可重跑恢复")
        return resumed
