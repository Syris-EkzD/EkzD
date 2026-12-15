"""Native Git acceptance fixtures for standalone committed verification."""
from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

from ekzd.commit_check import _commit, _tree_entries, verify_commit
from ekzd.committed import EvidenceError, NativeGit, ObjectReader
from ekzd.candidate import capture_candidate, require_final
from ekzd.contract import canonical_bytes, compose_contract, contract_id, parse_project, parse_task
from ekzd.core import HarnessError
from ekzd.identity import runtime_identity
from ekzd.session import start_session
from ekzd.session import finish_session, write_state


class Fixture:
    def __init__(self, root: Path, *, sha256: bool = False) -> None:
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self.repo = root / "repo"
        self.repo.mkdir()
        self.git("init", "-q", *( ["--object-format=sha256"] if sha256 else []))
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        (self.repo / ".ekzd").mkdir()
        (self.repo / ".ekzd/project.toml").write_text(
            'schema_version = 4\nname = "Fixture"\nprotected = ["protected/"]\n'
            'exclude = ["excluded/"]\nguidance = ["Stay scoped."]\n')
        self.write("allowed/a.txt", "baseline")
        self.git("add", ".")
        self.git("commit", "-qm", "baseline")
        self.baseline = self.git("rev-parse", "HEAD")
        self.project = parse_project({"schema_version": 4, "name": "Fixture", "protected": ["protected/"],
                                      "exclude": ["excluded/"], "guidance": ["Stay scoped."]})
        self.task = parse_task({"schema_version": 3, "objective": "Test", "branch": "feat/task",
                                "include": ["allowed/", "protected/", "excluded/"], "exclude": [],
                                "sources": ["allowed/a.txt"], "acceptance": ["Tests pass"], "guidance": []})
        self.contract = compose_contract(self.project, self.task, self.baseline, runtime_identity())
        self.contract_path = root / "contract.json"
        self.save_contract()

    def git(self, *args: str) -> str:
        result = subprocess.run(["git", "-C", str(self.repo), *args], capture_output=True, text=True)
        if result.returncode:
            raise AssertionError(f"git {args}: {result.stderr}")
        return result.stdout.strip()

    def write(self, name: str, value: str) -> None:
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value)

    def commit(self, name: str = "allowed/a.txt", value: str = "change") -> tuple[str, str]:
        self.write(name, value)
        self.git("add", "-A")
        self.git("commit", "-qm", "change")
        return self.git("rev-parse", "HEAD"), self.git("rev-parse", "HEAD^{tree}")

    def save_contract(self) -> None:
        self.contract_path.write_bytes(canonical_bytes(self.contract))

    def verify(self, *, repo: Path | None = None, candidate: str | None = None,
               tree: str | None = None, ref: str | None = None, expected_id: str | None = None) -> dict:
        candidate = candidate or self.git("rev-parse", "HEAD")
        tree = tree or self.git("rev-parse", f"{candidate}^{{tree}}")
        return verify_commit(repo or self.repo, self.contract_path, expected_id or contract_id(self.contract),
                             candidate, tree, ref)


class CommittedNativeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.f = Fixture(Path(self.temp.name))

    def assert_code(self, receipt: dict, status: str, code: str) -> None:
        self.assertEqual(receipt["overall_status"], status, receipt["checks"])
        self.assertIn(code, [check["code"] for check in receipt["checks"]])
        self.assertEqual(len(receipt["checks"]), 16)
        self.assertEqual(len({c["name"] for c in receipt["checks"]}), 16)
        self.assertFalse(receipt["ready"])

    def test_committed_mode_rejects_git_below_minimum(self):
        for version in ("2.47.0", "2.55.9", "2.56.0"):
            with self.subTest(version=version), patch.object(
                NativeGit, "_plain", return_value=f"git version {version}\n".encode()
            ) as probe:
                receipt = self.f.verify()
                probe.assert_called_once_with("--version")
                self.assert_code(receipt, "UNAVAILABLE", "GIT_CAPABILITY_UNAVAILABLE")
                check = next(c for c in receipt["checks"] if c["code"] == "GIT_CAPABILITY_UNAVAILABLE")
                self.assertEqual(check["message"], "Committed verification requires Git 2.56.1 or newer.")

    def test_linear_baseline_bare_and_dirty_worktree(self):
        candidate, tree = self.f.commit()
        result = self.f.verify(candidate=candidate, tree=tree)
        self.assertTrue(result["ready"], result["checks"])
        self.assertEqual(result["git"]["commit_count"], 1)
        self.assertEqual(result["ref"]["status"], "NOT_REQUESTED")
        self.f.write("untracked.txt", "dirty")
        self.assertTrue(self.f.verify(candidate=candidate, tree=tree)["ready"])
        with self.assertRaises(HarnessError):
            require_final(capture_candidate(self.f.repo), "feat/task")
        local = self.f.repo / ".ekzd/local/session.json"
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_text('{"obsolete":true}')
        before = local.read_bytes()
        self.assertTrue(self.f.verify(candidate=candidate, tree=tree)["ready"])
        self.assertEqual(local.read_bytes(), before)
        bare = Path(self.temp.name) / "bare.git"
        subprocess.run(["git", "clone", "-q", "--bare", str(self.f.repo), str(bare)], check=True)
        self.assertTrue(self.f.verify(repo=bare, candidate=candidate, tree=tree)["ready"])

    def test_genuine_new_freeze_and_active_session_is_untouched(self):
        self.f.write(".gitignore", ".ekzd/local/\n")
        self.f.git("add", "-A")
        self.f.git("commit", "-qm", "ignore local state")
        self.f.baseline = self.f.git("rev-parse", "HEAD")
        draft = self.f.repo / ".ekzd/local/draft.toml"
        draft.parent.mkdir(parents=True, exist_ok=True)
        draft.write_text('schema_version = 3\nobjective = "Test"\nbranch = "feat/task"\n'
                         'include = ["allowed/"]\nexclude = []\nsources = ["allowed/a.txt"]\n'
                         'acceptance = ["Tests pass"]\nguidance = []\n')
        state = start_session(self.f.repo, draft)
        self.assertEqual(state["contract"]["baseline"], self.f.baseline)
        self.f.contract = state["contract"]
        self.f.save_contract()
        self.f.git("switch", "-qc", "feat/task")
        candidate, tree = self.f.commit()
        session_file = self.f.repo / ".ekzd/local/session.json"
        before = session_file.read_bytes()
        receipt = self.f.verify(candidate=candidate, tree=tree, ref="refs/heads/feat/task")
        self.assertTrue(receipt["ready"], receipt["checks"])
        self.assertEqual(session_file.read_bytes(), before)

    def test_baseline_and_direct_ref(self):
        self.assertTrue(self.f.verify(candidate=self.f.baseline)["ready"])
        candidate, tree = self.f.commit()
        self.f.git("branch", "feat/task", candidate)
        receipt = self.f.verify(candidate=candidate, tree=tree, ref="refs/heads/feat/task")
        self.assertTrue(receipt["ready"])
        self.assertEqual(receipt["ref"]["observed_start"], candidate)
        self.assertEqual(receipt["ref"]["observed_end"], candidate)
        self.assert_code(self.f.verify(candidate=candidate, tree=tree, ref="refs/heads/other"),
                         "FAIL", "REF_NAME_MISMATCH")
        self.f.git("branch", "-f", "feat/task", self.f.baseline)
        self.assert_code(self.f.verify(candidate=candidate, tree=tree, ref="refs/heads/feat/task"),
                         "FAIL", "REF_MISMATCH")

    def test_packed_direct_ref(self):
        candidate, tree = self.f.commit()
        self.f.git("branch", "feat/task", candidate)
        self.f.git("pack-refs", "--all")
        self.assertFalse((self.f.repo / ".git/refs/heads/feat/task").exists())
        receipt = self.f.verify(candidate=candidate, tree=tree, ref="refs/heads/feat/task")
        self.assertTrue(receipt["ready"], receipt["checks"])

    def test_detached_head_and_unrelated_index_do_not_define_candidate(self):
        candidate, tree = self.f.commit()
        self.f.git("checkout", "--detach", "-q", candidate)
        self.f.write("staged.txt", "unrelated staged content")
        self.f.git("add", "staged.txt")
        self.assertTrue(self.f.verify(candidate=candidate, tree=tree)["ready"])

    def test_noncommit_and_nonexact_candidate_identities(self):
        candidate, tree = self.f.commit()
        self.f.git("tag", "-a", "-m", "candidate", "candidate-tag", candidate)
        tag_oid = self.f.git("rev-parse", "candidate-tag^{object}")
        self.assert_code(self.f.verify(candidate=tree, tree=tree), "FAIL", "OBJECT_TYPE_MISMATCH")
        self.assert_code(self.f.verify(candidate=tag_oid, tree=tree), "FAIL", "OBJECT_TYPE_MISMATCH")
        for bad in (candidate[:12], "HEAD", candidate + "^", "0" * 40):
            with self.subTest(bad=bad):
                self.assert_code(self.f.verify(candidate=bad, tree=tree), "FAIL", "INVALID_IDENTITY")
        self.assert_code(self.f.verify(candidate="f" * 40, tree=tree), "UNAVAILABLE", "OBJECT_MISSING")

    def test_missing_intermediate_parent(self):
        intermediate, _ = self.f.commit(value="intermediate")
        candidate, tree = self.f.commit(value="final")
        (self.f.repo / ".git/objects" / intermediate[:2] / intermediate[2:]).unlink()
        self.assert_code(self.f.verify(candidate=candidate, tree=tree), "UNAVAILABLE", "OBJECT_MISSING")

    def test_confirmed_ref_violation_and_missing_object_both_remain(self):
        candidate, tree = self.f.commit()
        self.f.git("branch", "feat/task", self.f.baseline)
        blob = self.f.git("rev-parse", "HEAD:allowed/a.txt")
        (self.f.repo / ".git/objects" / blob[:2] / blob[2:]).unlink()
        result = self.f.verify(candidate=candidate, tree=tree, ref="refs/heads/feat/task")
        self.assertEqual(result["overall_status"], "FAIL")
        self.assertFalse(result["ready"])
        self.assertIn("REF_MISMATCH", [c["code"] for c in result["checks"]])
        self.assertIn("OBJECT_MISSING", [c["code"] for c in result["checks"]])

    def test_sha256_and_packed_objects(self):
        other = Fixture(Path(self.temp.name) / "sha", sha256=True)
        candidate, tree = other.commit()
        other.git("repack", "-ad")
        self.assertTrue(other.verify(candidate=candidate, tree=tree)["ready"])
        self.assertEqual(other.verify(candidate=candidate, tree=tree)["git"]["object_format"], "sha256")
        self.f.commit()
        for n in range(8):
            self.f.commit(value="same text " * 300 + str(n))
        self.f.git("repack", "-ad")
        indexes = list((self.f.repo / ".git/objects/pack").glob("*.idx"))
        self.assertTrue(indexes)
        packed = self.f.git("verify-pack", "-v", str(indexes[0]))
        self.assertTrue(any(len(line.split()) == 7 and line.split()[1] == "blob"
                            for line in packed.splitlines()), "fixture did not create a deltified blob")
        self.assertTrue(self.f.verify()["ready"])

    def test_authority_and_policy_composition(self):
        self.assert_code(self.f.verify(expected_id="0" * 64), "FAIL", "CONTRACT_ID_MISMATCH")
        for mutation in (
            lambda c: c["scope"]["protected"].remove("protected/"),
            lambda c: c["scope"]["exclude"].remove("excluded/"),
            lambda c: c["guidance"].clear(),
            lambda c: c["project"].update(name="Other"),
        ):
            with self.subTest(mutation=mutation):
                self.f.contract = compose_contract(self.f.project, self.f.task, self.f.baseline, runtime_identity())
                mutation(self.f.contract)
                self.f.save_contract()
                self.assert_code(self.f.verify(), "FAIL", "POLICY_COMPOSITION_MISMATCH")
        self.f.contract = compose_contract(self.f.project, self.f.task, self.f.baseline, runtime_identity())
        self.f.contract["project"]["config_sha256"] = "a" * 64
        self.f.save_contract()
        self.assert_code(self.f.verify(), "FAIL", "POLICY_DIGEST_MISMATCH")

    def test_replacement_authority_and_direct_schema_rejection(self):
        original_id = contract_id(self.f.contract)
        self.f.contract["acceptance"] = ["Different accepted task"]
        self.f.save_contract()
        self.assert_code(self.f.verify(expected_id=original_id), "FAIL", "CONTRACT_ID_MISMATCH")
        self.f.contract["contract_version"] = 999
        self.f.save_contract()
        self.assert_code(self.f.verify(), "UNAVAILABLE", "CONTRACT_SCHEMA_UNSUPPORTED")

    def test_historical_revert_and_scope(self):
        self.f.commit("forbidden.txt", "bad")
        (self.f.repo / "forbidden.txt").unlink()
        self.f.git("add", "-A")
        self.f.git("commit", "-qm", "revert")
        self.assert_code(self.f.verify(), "FAIL", "SCOPE_VIOLATION")
        violation = self.f.verify()["scope"]["violations"][0]
        self.assertEqual(violation["raw_base64"], "Zm9yYmlkZGVuLnR4dA==")

    def test_protected_temporary_change_and_rename_source(self):
        policy = self.f.repo / ".ekzd/project.toml"
        original = policy.read_bytes()
        policy.write_bytes(original + b"# temporary\n")
        self.f.git("add", "-A")
        self.f.git("commit", "-qm", "temporary policy edit")
        policy.write_bytes(original)
        self.f.git("add", "-A")
        self.f.git("commit", "-qm", "policy restored")
        self.assert_code(self.f.verify(), "FAIL", "SCOPE_VIOLATION")
        renamed = Fixture(Path(self.temp.name) / "rename")
        (renamed.repo / "allowed/a.txt").rename(renamed.repo / "new-name.txt")
        renamed.git("add", "-A")
        renamed.git("commit", "-qm", "rename out of scope")
        self.assert_code(renamed.verify(), "FAIL", "SCOPE_VIOLATION")
        source = Fixture(Path(self.temp.name) / "source")
        source.commit("forbidden.txt", "preexisting")
        source.baseline = source.git("rev-parse", "HEAD")
        source.contract = compose_contract(source.project, source.task, source.baseline, runtime_identity())
        source.save_contract()
        (source.repo / "forbidden.txt").rename(source.repo / "allowed/moved.txt")
        source.git("add", "-A")
        source.git("commit", "-qm", "rename from forbidden source")
        self.assert_code(source.verify(), "FAIL", "SCOPE_VIOLATION")
        allowed = Fixture(Path(self.temp.name) / "allowed-rename")
        (allowed.repo / "allowed/a.txt").rename(allowed.repo / "allowed/renamed.txt")
        allowed.git("add", "-A")
        allowed.git("commit", "-qm", "rename within authorized scope")
        self.assertTrue(allowed.verify()["ready"])

    def test_required_missing_blob_and_unrelated_old_blob(self):
        candidate, tree = self.f.commit()
        blob = self.f.git("rev-parse", "HEAD:allowed/a.txt")
        loose = self.f.repo / ".git/objects" / blob[:2] / blob[2:]
        loose.unlink()
        self.assert_code(self.f.verify(candidate=candidate, tree=tree), "UNAVAILABLE", "OBJECT_MISSING")

    def test_missing_baseline_commit(self):
        candidate, tree = self.f.commit()
        self.f.contract["baseline"] = "f" * 40
        self.f.save_contract()
        self.assert_code(self.f.verify(candidate=candidate, tree=tree), "UNAVAILABLE", "OBJECT_MISSING")

    def test_config_and_storage_rejection(self):
        self.f.commit()
        self.f.git("config", "include.path", "/tmp/unsupported")
        self.assert_code(self.f.verify(), "UNAVAILABLE", "REPOSITORY_CONFIG_UNSUPPORTED")
        self.f.git("config", "--unset", "include.path")
        (self.f.repo / ".git/objects/info/alternates").write_text("/tmp/objects\n")
        self.assert_code(self.f.verify(), "UNAVAILABLE", "REPOSITORY_UNSUPPORTED")

    def test_unsafe_include_and_helper_never_run(self):
        self.f.commit()
        marker = Path(self.temp.name) / "helper-ran"
        script = Path(self.temp.name) / "helper.sh"
        script.write_text("#!/bin/sh\ntouch " + str(marker) + "\n")
        script.chmod(0o755)
        included = Path(self.temp.name) / "included.conf"
        included.write_text('[core]\nsshCommand = "' + str(script) + '"\n')
        self.f.git("config", "include.path", str(included))
        self.assert_code(self.f.verify(), "UNAVAILABLE", "REPOSITORY_CONFIG_UNSUPPORTED")
        self.assertFalse(marker.exists())
        self.f.git("config", "--unset", "include.path")
        self.f.git("config", "core.sshCommand", str(script))
        self.assert_code(self.f.verify(), "UNAVAILABLE", "REPOSITORY_CONFIG_UNSUPPORTED")
        self.assertFalse(marker.exists())

    def test_unsafe_include_file_is_not_opened(self):
        candidate, tree = self.f.commit()
        included = Path(self.temp.name) / "blocking-include.conf"
        os.mkfifo(included)
        self.f.git("config", "include.path", str(included))
        env = {**os.environ, "PYTHONPATH": str(Path(__file__).parents[1] / "src")}
        args = [sys.executable, "-m", "ekzd.cli", "verify-commit", "--repo", str(self.f.repo),
                "--contract", str(self.f.contract_path), "--contract-id", contract_id(self.f.contract),
                "--commit", candidate, "--tree", tree, "--json"]
        result = subprocess.run(args, cwd="/", env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("REPOSITORY_CONFIG_UNSUPPORTED", result.stdout)

    def test_promisor_and_integrity_exception_rejected(self):
        self.f.commit()
        self.f.git("config", "remote.origin.promisor", "true")
        self.assert_code(self.f.verify(), "UNAVAILABLE", "REPOSITORY_CONFIG_UNSUPPORTED")
        self.f.git("config", "--unset", "remote.origin.promisor")
        blob = self.f.git("rev-parse", "HEAD:allowed/a.txt")
        loose = self.f.repo / ".git/objects" / blob[:2] / blob[2:]
        loose.chmod(0o644)
        loose.write_bytes(zlib.compress(b"blob 6\0broken"))
        self.f.git("config", "fsck.skipList", str(Path(self.temp.name) / "skip"))
        self.assert_code(self.f.verify(), "UNAVAILABLE", "REPOSITORY_CONFIG_UNSUPPORTED")
        self.f.git("config", "--unset", "fsck.skipList")
        result = self.f.verify()
        self.assertEqual(result["overall_status"], "UNAVAILABLE")
        self.assertFalse(result["ready"])

    def test_declared_source_can_be_deleted(self):
        (self.f.repo / "allowed/a.txt").unlink()
        self.f.git("add", "-A")
        self.f.git("commit", "-qm", "remove allowed source")
        self.assertTrue(self.f.verify()["ready"])

    def test_baseline_source_symlink_is_invalid(self):
        (self.f.repo / "allowed/link").symlink_to("a.txt")
        self.f.git("add", "-A")
        self.f.git("commit", "-qm", "baseline link")
        self.f.baseline = self.f.git("rev-parse", "HEAD")
        task = dict(self.f.task)
        task["sources"] = ["allowed/link"]
        self.f.contract = compose_contract(self.f.project, task, self.f.baseline, runtime_identity())
        self.f.save_contract()
        self.assert_code(self.f.verify(candidate=self.f.baseline), "FAIL", "BASELINE_SOURCE_INVALID")

    def test_mode_only_protected_violation(self):
        self.f.write("protected/item", "baseline")
        self.f.git("add", "-A")
        self.f.git("commit", "-qm", "pre-freeze protected item")
        self.f.baseline = self.f.git("rev-parse", "HEAD")
        self.f.contract = compose_contract(self.f.project, self.f.task, self.f.baseline, runtime_identity())
        self.f.save_contract()
        original_blob = self.f.git("rev-parse", "HEAD:protected/item")
        (self.f.repo / "protected/item").chmod(0o755)
        self.f.git("add", "-A")
        self.f.git("commit", "-qm", "mode only")
        self.assertEqual(self.f.git("rev-parse", "HEAD:protected/item"), original_blob)
        self.assert_code(self.f.verify(), "FAIL", "SCOPE_VIOLATION")

    def test_gitlink_rejected_in_required_tree(self):
        self.f.git("update-index", "--add", "--cacheinfo", f"160000,{self.f.baseline},allowed/submodule")
        self.f.git("commit", "-qm", "gitlink")
        self.assert_code(self.f.verify(), "UNAVAILABLE", "OBJECT_STRUCTURE_INVALID")

    def test_malformed_and_empty_subtree_rejected(self):
        def hash_raw(kind: str, payload: bytes) -> str:
            result = subprocess.run(["git", "-C", str(self.f.repo), "hash-object", "--literally",
                                     "-t", kind, "-w", "--stdin"], input=payload, capture_output=True, check=True)
            return result.stdout.decode().strip()
        def commit_raw(tree: str) -> str:
            payload = (f"tree {tree}\nparent {self.f.baseline}\n"
                       "author Fixture <fixture@example.invalid> 1 +0000\n"
                       "committer Fixture <fixture@example.invalid> 1 +0000\n\nmalformed\n").encode()
            return hash_raw("commit", payload)
        blob = self.f.git("rev-parse", "HEAD:allowed/a.txt")
        entry = b"100644 a.txt\0" + bytes.fromhex(blob)
        bad_tree = hash_raw("tree", entry + entry)
        self.assert_code(self.f.verify(candidate=commit_raw(bad_tree), tree=bad_tree),
                         "UNAVAILABLE", "OBJECT_STRUCTURE_INVALID")
        empty = hash_raw("tree", b"")
        root = hash_raw("tree", b"40000 allowed\0" + bytes.fromhex(empty))
        self.assert_code(self.f.verify(candidate=commit_raw(root), tree=root),
                         "UNAVAILABLE", "OBJECT_STRUCTURE_INVALID")

    def test_inherited_git_overrides_cannot_redirect(self):
        candidate, tree = self.f.commit()
        with patch.dict(os.environ, {"GIT_DIR": "/tmp/wrong", "GIT_OBJECT_DIRECTORY": "/tmp/wrong",
                                          "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.repositoryformatversion",
                                          "GIT_CONFIG_VALUE_0": "999"}):
            self.assertTrue(self.f.verify(candidate=candidate, tree=tree)["ready"])

    def test_wrong_tree_runtime_and_invalid_oid(self):
        candidate, _ = self.f.commit()
        self.assert_code(self.f.verify(candidate=candidate, tree="0" * 40), "FAIL", "INVALID_IDENTITY")
        self.assert_code(self.f.verify(candidate=candidate, tree=self.f.git("rev-parse", self.f.baseline + "^{tree}")),
                         "FAIL", "TREE_MISMATCH")
        self.f.contract["ekzd"]["build_sha256"] = "1" * 64
        self.f.save_contract()
        self.assert_code(self.f.verify(), "FAIL", "RUNTIME_MISMATCH")

    def test_fresh_reader_detects_persistent_disappearance_and_repack(self):
        candidate, tree = self.f.commit()
        blob = self.f.git("rev-parse", "HEAD:allowed/a.txt")
        original_close = ObjectReader.close
        calls = 0
        def disappear(reader):
            nonlocal calls
            original_close(reader)
            calls += 1
            if calls == 1:
                (self.f.repo / ".git/objects" / blob[:2] / blob[2:]).unlink()
        with patch.object(ObjectReader, "close", disappear):
            self.assert_code(self.f.verify(candidate=candidate, tree=tree), "UNAVAILABLE", "OBJECT_MISSING")
        # A physical repack preserves the logical evidence at the final boundary.
        self.f.write("allowed/a.txt", "change")
        self.assertEqual(self.f.git("hash-object", "-w", "allowed/a.txt"), blob)
        self.f.commit(value="third")
        calls = 0
        def repack(reader):
            nonlocal calls
            original_close(reader)
            calls += 1
            if calls == 1:
                self.f.git("repack", "-ad")
        with patch.object(ObjectReader, "close", repack):
            self.assertTrue(self.f.verify()["ready"])

    def test_read_only_repositories(self):
        candidate, tree = self.f.commit()
        admin = self.f.repo / ".git"
        contract_before = (self.f.contract_path.read_bytes(), self.f.contract_path.stat().st_mtime_ns)
        source = self.f.repo / "allowed/a.txt"
        source_before = (source.read_bytes(), source.stat().st_mtime_ns)
        before = {str(p.relative_to(self.f.repo)): (p.stat().st_mtime_ns, p.stat().st_size)
                  for p in admin.rglob("*") if p.is_file()}
        paths = list(admin.rglob("*"))
        modes = {path: path.stat().st_mode & 0o777 for path in (admin, *paths)}
        def restore() -> None:
            admin.chmod(modes[admin])
            for path in paths:
                path.chmod(modes[path])
        self.addCleanup(restore)
        for path in paths:
            if path.is_dir():
                path.chmod(0o555)
            elif path.is_file():
                path.chmod(0o444)
        admin.chmod(0o555)
        self.assertEqual(admin.stat().st_mode & 0o777, 0o555)
        if os.geteuid() != 0:
            self.assertFalse(os.access(admin, os.W_OK))
        self.assertTrue(self.f.verify(candidate=candidate, tree=tree)["ready"])
        after = {str(p.relative_to(self.f.repo)): (p.stat().st_mtime_ns, p.stat().st_size)
                 for p in admin.rglob("*") if p.is_file()}
        self.assertEqual(before, after)
        self.assertEqual(contract_before, (self.f.contract_path.read_bytes(), self.f.contract_path.stat().st_mtime_ns))
        self.assertEqual(source_before, (source.read_bytes(), source.stat().st_mtime_ns))

    def test_symbolic_missing_and_changed_ref(self):
        candidate, tree = self.f.commit()
        self.assert_code(self.f.verify(candidate=candidate, tree=tree, ref="refs/heads/feat/task"),
                         "UNAVAILABLE", "REF_MISSING")
        self.f.git("symbolic-ref", "refs/heads/feat/task", "refs/heads/master")
        self.assert_code(self.f.verify(candidate=candidate, tree=tree, ref="refs/heads/feat/task"),
                         "UNAVAILABLE", "REF_UNSUPPORTED")
        self.f.git("symbolic-ref", "--delete", "refs/heads/feat/task")
        self.f.git("branch", "feat/task", candidate)
        original_close = ObjectReader.close
        calls = 0
        def remove(reader):
            nonlocal calls
            original_close(reader)
            calls += 1
            if calls == 1:
                self.f.git("update-ref", "-d", "refs/heads/feat/task")
        with patch.object(ObjectReader, "close", remove):
            self.assert_code(self.f.verify(candidate=candidate, tree=tree, ref="refs/heads/feat/task"),
                             "FAIL", "STATE_CHANGED")
        self.f.git("branch", "feat/task", candidate)
        calls = 0
        def symbolize(reader):
            nonlocal calls
            original_close(reader)
            calls += 1
            if calls == 1:
                self.f.git("symbolic-ref", "refs/heads/feat/task", "refs/heads/master")
        with patch.object(ObjectReader, "close", symbolize):
            self.assert_code(self.f.verify(candidate=candidate, tree=tree, ref="refs/heads/feat/task"),
                             "FAIL", "STATE_CHANGED")

    def test_config_mutation_at_final_boundary(self):
        self.f.commit()
        original_close = ObjectReader.close
        calls = 0
        def change(reader):
            nonlocal calls
            original_close(reader)
            calls += 1
            if calls == 1:
                self.f.git("config", "core.filemode", "false")
        with patch.object(ObjectReader, "close", change):
            self.assert_code(self.f.verify(), "FAIL", "STATE_CHANGED")

    def test_config_path_is_validated_before_final_byte_read(self):
        self.f.commit()
        config = self.f.repo / ".git/config"
        moved = self.f.repo / ".git/config-saved"
        original_close = ObjectReader.close
        original_read = Path.read_bytes
        calls = 0
        def redirect(reader):
            nonlocal calls
            original_close(reader)
            calls += 1
            if calls == 1:
                config.rename(moved)
                config.symlink_to(moved)
        def guarded_read(path):
            if path == config and path.is_symlink():
                raise AssertionError("redirected configuration read before preflight")
            return original_read(path)
        with patch.object(ObjectReader, "close", redirect), patch.object(Path, "read_bytes", guarded_read):
            self.assert_code(self.f.verify(), "FAIL", "STATE_CHANGED")

    def test_contract_and_runtime_mutation_at_final_boundary(self):
        self.f.commit()
        original_close = ObjectReader.close
        calls = 0
        def change_contract(reader):
            nonlocal calls
            original_close(reader)
            calls += 1
            if calls == 1:
                self.f.contract_path.write_bytes(self.f.contract_path.read_bytes() + b" ")
        with patch.object(ObjectReader, "close", change_contract):
            self.assert_code(self.f.verify(), "FAIL", "STATE_CHANGED")
        self.f.save_contract()
        identity = runtime_identity()
        different = {**identity, "build_sha256": "a" * 64}
        with patch("ekzd.commit_check.runtime_identity", side_effect=[identity, different]):
            self.assert_code(self.f.verify(), "FAIL", "STATE_CHANGED")

    def test_packed_disappearance_at_final_boundary(self):
        self.f.commit()
        self.f.git("repack", "-ad")
        packs = list((self.f.repo / ".git/objects/pack").glob("*.pack"))
        self.assertTrue(packs)
        original_close = ObjectReader.close
        calls = 0
        def remove(reader):
            nonlocal calls
            original_close(reader)
            calls += 1
            if calls == 1:
                for path in packs:
                    path.unlink()
        with patch.object(ObjectReader, "close", remove):
            result = self.f.verify()
        self.assertEqual(result["overall_status"], "UNAVAILABLE")
        self.assertFalse(result["ready"])

    def test_corruption_at_fresh_final_boundary(self):
        self.f.commit()
        blob = self.f.git("rev-parse", "HEAD:allowed/a.txt")
        loose = self.f.repo / ".git/objects" / blob[:2] / blob[2:]
        original_close = ObjectReader.close
        calls = 0
        def corrupt(reader):
            nonlocal calls
            original_close(reader)
            calls += 1
            if calls == 1:
                loose.chmod(0o644)
                loose.write_bytes(zlib.compress(b"blob 6\0broken"))
        with patch.object(ObjectReader, "close", corrupt):
            result = self.f.verify()
        self.assertEqual(result["overall_status"], "UNAVAILABLE")
        self.assertFalse(result["ready"])

    def test_required_object_unreadable_without_writes(self):
        self.f.commit()
        blob = self.f.git("rev-parse", "HEAD:allowed/a.txt")
        loose = self.f.repo / ".git/objects" / blob[:2] / blob[2:]
        loose.chmod(0)
        self.addCleanup(lambda: loose.chmod(0o644))
        result = self.f.verify()
        self.assertEqual(result["overall_status"], "UNAVAILABLE")
        self.assertFalse(result["ready"])

    def test_same_tree_new_commit_has_distinct_identity(self):
        candidate, tree = self.f.commit()
        self.assertTrue(self.f.verify(candidate=candidate, tree=tree)["ready"])
        self.f.git("commit", "--allow-empty", "-qm", "same tree")
        newer = self.f.git("rev-parse", "HEAD")
        self.assertNotEqual(candidate, newer)
        self.assertEqual(self.f.git("rev-parse", "HEAD^{tree}"), tree)
        receipt = self.f.verify(candidate=newer, tree=tree)
        self.assertTrue(receipt["ready"])
        self.assertEqual(receipt["git"]["candidate_commit"], newer)
        self.assertEqual(receipt["git"]["commit_count"], 2)

    def test_irrelevant_older_blob_boundary(self):
        # The first baseline ancestor has a blob absent from every relevant tree.
        older = Fixture(Path(self.temp.name) / "older")
        old_blob = older.git("rev-parse", "HEAD:allowed/a.txt")
        older.commit(value="new baseline")
        older.baseline = older.git("rev-parse", "HEAD")
        older.contract = compose_contract(older.project, older.task, older.baseline, runtime_identity())
        older.save_contract()
        candidate, tree = older.commit(value="candidate")
        (older.repo / ".git/objects" / old_blob[:2] / old_blob[2:]).unlink()
        self.assertTrue(older.verify(candidate=candidate, tree=tree)["ready"])

    def test_shallow_and_replacement_storage(self):
        candidate, tree = self.f.commit()
        (self.f.repo / ".git/shallow").write_text(self.f.baseline + "\n")
        self.assert_code(self.f.verify(candidate=candidate, tree=tree), "UNAVAILABLE", "REPOSITORY_UNSUPPORTED")
        (self.f.repo / ".git/shallow").unlink()
        self.f.git("replace", self.f.baseline, candidate)
        self.assert_code(self.f.verify(candidate=candidate, tree=tree), "UNAVAILABLE", "REPOSITORY_UNSUPPORTED")
        self.f.git("replace", "-d", self.f.baseline)
        grafts = self.f.repo / ".git/info/grafts"
        grafts.write_text(candidate + "\n")
        self.assert_code(self.f.verify(candidate=candidate, tree=tree), "UNAVAILABLE", "REPOSITORY_UNSUPPORTED")

    def test_ceiling_exact_and_exceeded(self):
        for count in range(1, 52):
            self.f.commit(value=str(count))
            if count == 50:
                receipt = self.f.verify()
                self.assertTrue(receipt["ready"], receipt["checks"])
                self.assertEqual(receipt["git"]["commit_count"], 50)
        self.assert_code(self.f.verify(), "FAIL", "COMMIT_CEILING_EXCEEDED")

    def test_ceiling_counts_merged_side_history(self):
        main = self.f.git("branch", "--show-current")
        self.f.git("checkout", "-q", "-b", "side")
        for number in range(26):
            self.f.commit("allowed/side.txt", str(number))
        self.f.git("checkout", "-q", main)
        for number in range(25):
            self.f.commit(value=str(number))
        self.f.git("merge", "-q", "--no-ff", "-m", "merge side", "side")
        self.assert_code(self.f.verify(), "FAIL", "COMMIT_CEILING_EXCEEDED")

    def test_divergent_and_introduced_root(self):
        main = self.f.git("branch", "--show-current")
        self.f.git("checkout", "-q", "--orphan", "unrelated")
        self.f.write("forbidden.txt", "introduced root violation")
        self.f.git("add", "-A")
        self.f.git("commit", "-qm", "unrelated root")
        divergent = self.f.git("rev-parse", "HEAD")
        self.assert_code(self.f.verify(candidate=divergent), "FAIL", "BASELINE_DIVERGED")
        self.f.git("checkout", "-q", main)
        self.f.git("merge", "-q", "-s", "ours", "--allow-unrelated-histories", "unrelated")
        self.assert_code(self.f.verify(), "FAIL", "SCOPE_VIOLATION")

    def test_parent_tree_outside_introduced_history_is_required(self):
        older = Fixture(Path(self.temp.name) / "parent")
        older_commit = older.baseline
        older.commit(value="new baseline")
        older.baseline = older.git("rev-parse", "HEAD")
        older.contract = compose_contract(older.project, older.task, older.baseline, runtime_identity())
        older.save_contract()
        main = older.git("branch", "--show-current")
        older.git("checkout", "-q", "-b", "side", older_commit)
        older.commit("allowed/side.txt", "side")
        older.git("checkout", "-q", main)
        older.git("merge", "-q", "--no-ff", "-m", "merge side", "side")
        candidate = older.git("rev-parse", "HEAD")
        tree = older.git("rev-parse", "HEAD^{tree}")
        self.assertTrue(older.verify(candidate=candidate, tree=tree)["ready"])
        old_tree = older.git("rev-parse", older_commit + "^{tree}")
        (older.repo / ".git/objects" / old_tree[:2] / old_tree[2:]).unlink()
        self.assert_code(older.verify(candidate=candidate, tree=tree), "UNAVAILABLE", "OBJECT_MISSING")

    def test_forbidden_side_history_and_merge_only_resolution(self):
        main = self.f.git("branch", "--show-current")
        self.f.git("checkout", "-q", "-b", "side")
        self.f.commit("forbidden.txt", "side violation")
        (self.f.repo / "forbidden.txt").unlink()
        self.f.git("add", "-A")
        self.f.git("commit", "-qm", "remove side violation")
        self.f.git("checkout", "-q", main)
        self.f.git("merge", "-q", "-s", "ours", "--no-ff", "-m", "merge side", "side")
        self.assert_code(self.f.verify(), "FAIL", "SCOPE_VIOLATION")
        other = Fixture(Path(self.temp.name) / "merge")
        main2 = other.git("branch", "--show-current")
        other.git("checkout", "-q", "-b", "side")
        other.commit("allowed/side.txt", "side")
        other.git("checkout", "-q", main2)
        other.commit(value="main")
        other.git("merge", "-q", "--no-ff", "--no-commit", "side")
        other.write("forbidden.txt", "merge-only")
        other.git("add", "-A")
        other.git("commit", "-qm", "merge resolution")
        self.assert_code(other.verify(), "FAIL", "SCOPE_VIOLATION")

    def test_mode_symlink_and_unusual_path(self):
        path = self.f.repo / "allowed/a.txt"
        path.chmod(0o755)
        (self.f.repo / "allowed/link").symlink_to("a.txt")
        raw = b"allowed/bad-\xff-\n-name"
        fd = os.open(os.fsencode(self.f.repo) + b"/" + raw, os.O_WRONLY | os.O_CREAT, 0o644)
        os.write(fd, b"data")
        os.close(fd)
        self.f.git("add", "-A")
        self.f.git("commit", "-qm", "unusual supported paths")
        self.assertTrue(self.f.verify()["ready"])
        os.rename(os.fsencode(self.f.repo) + b"/" + raw,
                  os.fsencode(self.f.repo) + b"/forbidden-\xff-\n-name")
        self.f.git("add", "-A")
        self.f.git("commit", "-qm", "out of scope rename")
        result = self.f.verify()
        self.assert_code(result, "FAIL", "SCOPE_VIOLATION")
        self.assertIn(b"forbidden-\xff-\n-name", [base64.b64decode(item["raw_base64"])
                                                   for item in result["scope"]["violations"]])

    def test_tracked_local_state_and_sources(self):
        self.f.commit(".ekzd/local/session.json", "{}")
        self.assert_code(self.f.verify(), "FAIL", "TRACKED_LOCAL_STATE")
        self.f.contract["sources"] = ["missing.txt"]
        self.f.save_contract()
        self.assert_code(self.f.verify(), "FAIL", "BASELINE_SOURCE_INVALID")
        old = Fixture(Path(self.temp.name) / "old-local")
        old.commit(".ekzd/local/old.json", "{}")
        old.baseline = old.git("rev-parse", "HEAD")
        old.contract = compose_contract(old.project, old.task, old.baseline, runtime_identity())
        old.save_contract()
        self.assert_code(old.verify(candidate=old.baseline), "FAIL", "TRACKED_LOCAL_STATE")

    def test_project_exclusion_overrides_inclusion(self):
        self.f.commit("excluded/item", "forbidden by project policy")
        result = self.f.verify()
        self.assert_code(result, "FAIL", "SCOPE_VIOLATION")
        self.assertIn("matches-exclude", result["scope"]["violations"][0]["reasons"])

    def test_storage_substitution_at_final_boundary(self):
        self.f.commit()
        original_close = ObjectReader.close
        calls = 0
        def substitute(reader):
            nonlocal calls
            original_close(reader)
            calls += 1
            if calls == 1:
                directory = self.f.repo / ".git/objects"
                moved = self.f.repo / ".git/objects-old"
                directory.rename(moved)
                shutil.copytree(moved, directory)
        with patch.object(ObjectReader, "close", substitute):
            self.assert_code(self.f.verify(), "FAIL", "STATE_CHANGED")

    def test_final_ref_observed_after_fresh_reader_closes(self):
        candidate, tree = self.f.commit()
        self.f.git("branch", "feat/task", candidate)
        original_close = ObjectReader.close
        calls = 0
        def move(reader):
            nonlocal calls
            original_close(reader)
            calls += 1
            if calls == 2:
                self.f.git("branch", "-f", "feat/task", self.f.baseline)
        with patch.object(ObjectReader, "close", move):
            receipt = self.f.verify(candidate=candidate, tree=tree, ref="refs/heads/feat/task")
        self.assert_code(receipt, "FAIL", "STATE_CHANGED")
        self.assertEqual(receipt["ref"]["status"], "FAIL")
        self.assertEqual(receipt["ref"]["observed_end"], self.f.baseline)
        self.assertEqual(next(c for c in receipt["checks"] if c["name"] == "branch-ref")["status"], "FAIL")

    def test_material_change_during_fresh_reader_is_observed(self):
        self.f.commit()
        original_read = ObjectReader.read
        readers = 0
        original_init = ObjectReader.__init__
        def mark(reader, native):
            nonlocal readers
            original_init(reader, native)
            readers += 1
            reader.fresh_fixture = readers == 2
        changed = False
        def mutate(reader, *args, **kwargs):
            nonlocal changed
            result = original_read(reader, *args, **kwargs)
            if reader.fresh_fixture and not changed:
                changed = True
                self.f.git("config", "core.filemode", "false")
            return result
        with patch.object(ObjectReader, "__init__", mark), patch.object(ObjectReader, "read", mutate):
            self.assert_code(self.f.verify(), "FAIL", "STATE_CHANGED")
        self.assertTrue(changed)

    def test_same_inode_administration_symlink_substitution(self):
        self.f.commit()
        original_close = ObjectReader.close
        calls = 0
        def redirect(reader):
            nonlocal calls
            original_close(reader)
            calls += 1
            if calls == 1:
                objects = self.f.repo / ".git/objects"
                moved = self.f.repo / ".git/objects-saved"
                objects.rename(moved)
                objects.symlink_to(moved, target_is_directory=True)
        with patch.object(ObjectReader, "close", redirect):
            self.assert_code(self.f.verify(), "FAIL", "STATE_CHANGED")
        self.assertEqual((self.f.repo / ".git/objects").stat().st_ino,
                         (self.f.repo / ".git/objects-saved").stat().st_ino)

    def test_post_reader_contract_runtime_and_administration_changes(self):
        self.f.commit()
        original_close = ObjectReader.close
        for mutation in ("contract", "administration"):
            with self.subTest(mutation=mutation):
                calls = 0
                def change(reader):
                    nonlocal calls
                    original_close(reader)
                    calls += 1
                    if calls == 2:
                        if mutation == "contract":
                            self.f.contract_path.write_bytes(self.f.contract_path.read_bytes() + b" ")
                        else:
                            info = self.f.repo / ".git/info"
                            moved = self.f.repo / ".git/info-saved"
                            info.rename(moved)
                            info.symlink_to(moved, target_is_directory=True)
                with patch.object(ObjectReader, "close", change):
                    self.assert_code(self.f.verify(), "FAIL", "STATE_CHANGED")
                if mutation == "contract":
                    self.f.save_contract()
                else:
                    (self.f.repo / ".git/info").unlink()
                    (self.f.repo / ".git/info-saved").rename(self.f.repo / ".git/info")
        identity = runtime_identity()
        different = {**identity, "build_sha256": "a" * 64}
        with patch("ekzd.commit_check.runtime_identity", side_effect=[identity, identity, different]):
            self.assert_code(self.f.verify(), "FAIL", "STATE_CHANGED")

    def test_required_administration_traversal_error_fails_closed(self):
        self.f.commit()
        with patch("ekzd.committed.os.walk", side_effect=PermissionError("blocked")):
            self.assert_code(self.f.verify(), "UNAVAILABLE", "REPOSITORY_UNSUPPORTED")

    def test_head_and_info_redirection_rejected(self):
        candidate, tree = self.f.commit()
        head = self.f.repo / ".git/HEAD"
        moved = self.f.repo / ".git/HEAD-saved"
        head.rename(moved)
        head.symlink_to(moved)
        self.assert_code(self.f.verify(candidate=candidate, tree=tree), "UNAVAILABLE", "REPOSITORY_UNSUPPORTED")
        head.unlink()
        moved.rename(head)
        info = self.f.repo / ".git/info"
        moved_info = self.f.repo / ".git/info-saved"
        info.rename(moved_info)
        info.symlink_to(moved_info, target_is_directory=True)
        self.assert_code(self.f.verify(candidate=candidate, tree=tree), "UNAVAILABLE", "REPOSITORY_UNSUPPORTED")

    def test_corrupt_commit_and_tree_objects(self):
        for kind in ("commit", "tree"):
            with self.subTest(kind=kind):
                fixture = Fixture(Path(self.temp.name) / kind)
                candidate, tree = fixture.commit()
                oid = candidate if kind == "commit" else tree
                loose = fixture.repo / ".git/objects" / oid[:2] / oid[2:]
                loose.chmod(0o644)
                loose.write_bytes(zlib.compress(f"{kind} 6\0broken".encode()))
                self.assert_code(fixture.verify(candidate=candidate, tree=tree), "UNAVAILABLE", "OBJECT_CORRUPT")

    def test_native_reader_framing_identity_and_subprocess_failure(self):
        native = NativeGit(self.f.repo)
        oid = self.f.git("rev-parse", "HEAD:allowed/a.txt")
        other_payload = b"distinct valid native blob"
        self.f.write("allowed/other.txt", other_payload.decode())
        other_oid = self.f.git("hash-object", "-w", "allowed/other.txt")
        self.assertNotEqual(other_oid, oid)
        self.assertEqual(self.f.git("hash-object", "allowed/other.txt"), other_oid)
        for response, code in ((b"garbled\n", "OBJECT_READ_INCOMPLETE"),
                               (other_oid.encode() + b" blob " + str(len(other_payload)).encode() + b"\n"
                                + other_payload + b"\n", "OBJECT_READ_INCOMPLETE"),
                               (oid.encode() + b" blob 4\nnope\n", "OBJECT_CORRUPT"),
                               (oid.encode() + b" blob 4\nno", "OBJECT_READ_INCOMPLETE")):
            with self.subTest(code=code, response=response):
                reader = ObjectReader(native)
                reader.proc.kill()
                reader.proc.wait()
                reader.proc.stdin.close()
                reader.proc.stdout.close()
                reader.proc.stderr.close()
                import io
                reader.proc.stdin = io.BytesIO()
                reader.proc.stdout = io.BytesIO(response)
                with self.assertRaises(EvidenceError) as raised:
                    reader.read(oid, "blob")
                self.assertEqual(raised.exception.code, code)
                reader.abort()
        reader = ObjectReader(native)
        reader.proc.kill()
        reader.proc.wait()
        with self.assertRaises(EvidenceError) as raised:
            reader.close()
        self.assertEqual(raised.exception.code, "OBJECT_READ_INCOMPLETE")

    def test_malformed_commit_and_tree_structure(self):
        native = NativeGit(self.f.repo)
        tree = self.f.git("rev-parse", "HEAD^{tree}").encode()
        bad_commits = (b"tree " + tree + b"\nparent bad\nauthor A\ncommitter B\n\nbody",
                       b"tree " + tree + b"\n continuation\nauthor A\ncommitter B\n\nbody",
                       b"tree " + tree + b"\nauthor A\nauthor B\ncommitter C\n\nbody")
        for payload in bad_commits:
            with self.assertRaises(EvidenceError):
                _commit(payload, native)
        blob = bytes.fromhex(self.f.git("rev-parse", "HEAD:allowed/a.txt"))
        for payload in (b"100644 a\0" + blob + b"100644 a\0" + blob,
                        b"100644 a\0" + blob[:-1], b"160000 link\0" + blob):
            with self.assertRaises(EvidenceError):
                _tree_entries(payload, native)

    def test_historical_file_directory_transition(self):
        original = self.f.repo / "allowed/a.txt"
        original.unlink()
        original.mkdir()
        (original / "child.txt").write_text("child")
        self.f.git("add", "-A")
        self.f.git("commit", "-qm", "file to directory")
        receipt = self.f.verify()
        self.assertTrue(receipt["ready"], receipt["checks"])
        self.assertEqual(receipt["scope"]["historical_path_count"], 2)
        shutil.rmtree(original)
        original.write_text("file again")
        self.f.git("add", "-A")
        self.f.git("commit", "-qm", "directory to file")
        self.assertTrue(self.f.verify()["ready"])

    def test_cli_json_and_invalid_invocation(self):
        candidate, tree = self.f.commit()
        env = {**os.environ, "PYTHONPATH": str(Path(__file__).parents[1] / "src")}
        args = [sys.executable, "-m", "ekzd.cli", "verify-commit", "--repo", str(self.f.repo),
                "--contract", str(self.f.contract_path), "--contract-id", contract_id(self.f.contract),
                "--commit", candidate, "--tree", tree, "--json"]
        result = subprocess.run(args, cwd="/", env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(json.loads(result.stdout)["ready"])
        self.assertEqual(len(result.stdout.splitlines()), 1)
        failed = subprocess.run([*args[:-1], "--contract-id", "0" * 64, "--json"],
                                cwd="/", env=env, capture_output=True, text=True)
        self.assertEqual(failed.returncode, 1)
        self.assertEqual(json.loads(failed.stdout)["overall_status"], "FAIL")
        self.assertEqual(len(failed.stdout.splitlines()), 1)
        bad = subprocess.run(args[:-2], cwd="/", env=env, capture_output=True, text=True)
        self.assertEqual(bad.returncode, 2)

    def test_cli_from_outside_repository_to_bare(self):
        candidate, tree = self.f.commit()
        bare = Path(self.temp.name) / "standalone.git"
        subprocess.run(["git", "clone", "-q", "--bare", str(self.f.repo), str(bare)], check=True)
        env = {**os.environ, "PYTHONPATH": str(Path(__file__).parents[1] / "src")}
        result = subprocess.run([sys.executable, "-m", "ekzd.cli", "verify-commit",
                                 "--repo", str(bare), "--contract", str(self.f.contract_path),
                                 "--contract-id", contract_id(self.f.contract),
                                 "--commit", candidate, "--tree", tree, "--json"],
                                cwd="/", env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(json.loads(result.stdout)["ready"])

    def test_failed_retry_and_standalone_receipt_do_not_accept_session(self):
        candidate, tree = self.f.commit()
        self.assertTrue(self.f.verify(candidate=candidate, tree=tree)["ready"])
        self.assert_code(self.f.verify(candidate=candidate, tree=tree, expected_id="0" * 64),
                         "FAIL", "CONTRACT_ID_MISMATCH")
        with self.assertRaises(HarnessError):
            finish_session(self.f.repo, accept=True)

    def test_standalone_receipt_cannot_replace_active_session_evidence(self):
        self.f.write(".gitignore", ".ekzd/local/\n")
        self.f.git("add", "-A")
        self.f.git("commit", "-qm", "ignore local state")
        draft = self.f.repo / ".ekzd/local/draft.toml"
        draft.parent.mkdir(parents=True, exist_ok=True)
        draft.write_text('schema_version = 3\nobjective = "Test"\nbranch = "feat/task"\n'
                         'include = ["allowed/"]\nexclude = []\nsources = ["allowed/a.txt"]\n'
                         'acceptance = ["Tests pass"]\nguidance = []\n')
        state = start_session(self.f.repo, draft)
        self.f.contract = state["contract"]
        self.f.save_contract()
        self.f.git("switch", "-qc", "feat/task")
        candidate, tree = self.f.commit()
        standalone = self.f.verify(candidate=candidate, tree=tree, ref="refs/heads/feat/task")
        self.assertTrue(standalone["ready"])
        state["verification"] = standalone
        write_state(self.f.repo, state)
        with self.assertRaises(HarnessError):
            finish_session(self.f.repo, accept=True)


if __name__ == "__main__":
    unittest.main()
