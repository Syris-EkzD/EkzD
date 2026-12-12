"""Standalone verification of one exact committed candidate."""
from __future__ import annotations

import base64
import hashlib
import json
import re
import sys
import tomllib
from pathlib import Path

from .committed import EvidenceError, NativeGit, ObjectReader
from .contract import BUILTIN_PROTECTED, canonical_bytes, contract_id, parse_project, validate_contract
from .core import HarnessError, _matches_scope, utc_now
from .identity import BuildIdentityUnavailable, runtime_identity


CHECKS = ("contract-schema", "contract-identity", "runtime-identity", "runtime-prerequisites",
          "repository-evidence", "object-completeness", "baseline-identity", "candidate-identity",
          "baseline-policy", "baseline-sources", "baseline-ancestry", "commit-ceiling",
          "historical-scope", "committed-tree", "branch-ref", "state-binding")


def _pairs(items: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("Duplicate contract key")
        result[key] = value
    return result


def _load_contract(path: Path) -> tuple[dict, bytes]:
    raw = path.read_bytes()
    value = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs)
    validate_contract(value)
    if raw != canonical_bytes(value):
        raise ValueError("Frozen contract is not canonical JSON")
    return value, raw


def _commit(payload: bytes, native: NativeGit) -> tuple[str, tuple[str, ...]]:
    try:
        headers, _ = payload.split(b"\n\n", 1)
        lines = headers.split(b"\n")
        tree_line = lines.pop(0)
        if not tree_line.startswith(b"tree "):
            raise ValueError("tree header must be first")
        tree = tree_line[5:].decode("ascii")
        if not native.exact_oid(tree):
            raise ValueError("invalid tree identity")
        parents: list[str] = []
        while lines and lines[0].startswith(b"parent "):
            parent = lines.pop(0)[7:].decode("ascii")
            if not native.exact_oid(parent) or parent in parents:
                raise ValueError("invalid parent")
            parents.append(parent)
        counts = {b"author": 0, b"committer": 0}
        prior = False
        for line in lines:
            if line.startswith(b" "):
                if not prior:
                    raise ValueError("orphan continuation")
                continue
            match = re.fullmatch(rb"([A-Za-z0-9-]+) (.+)", line)
            if not match or match.group(1) in (b"tree", b"parent"):
                raise ValueError("malformed header")
            if match.group(1) in counts:
                counts[match.group(1)] += 1
            prior = True
        if counts != {b"author": 1, b"committer": 1}:
            raise ValueError("required metadata absent")
        return tree, tuple(parents)
    except (ValueError, UnicodeError) as exc:
        raise EvidenceError("OBJECT_STRUCTURE_INVALID", "Required commit structure is invalid.") from exc


def _tree_entries(payload: bytes, native: NativeGit) -> list[tuple[bytes, str, str]]:
    entries = []
    width = native.oid_len // 2
    position = 0
    previous: bytes | None = None
    names: set[bytes] = set()
    try:
        while position < len(payload):
            space = payload.index(b" ", position)
            nul = payload.index(b"\0", space + 1)
            mode, name = payload[position:space], payload[space + 1:nul]
            end = nul + 1 + width
            if end > len(payload):
                raise ValueError("truncated oid")
            if mode not in (b"100644", b"100755", b"120000", b"40000"):
                raise ValueError("unsupported mode")
            if not name or b"/" in name or name in (b".", b"..") or name.lower() == b".git":
                raise ValueError("invalid path component")
            sort_key = name + (b"/" if mode == b"40000" else b"")
            if name in names or (previous is not None and sort_key <= previous):
                raise ValueError("duplicate or unordered tree entry")
            names.add(name)
            previous = sort_key
            oid = payload[nul + 1:end].hex()
            if not native.exact_oid(oid):
                raise ValueError("invalid object reference")
            entries.append((name, mode.decode("ascii"), oid))
            position = end
        return entries
    except (ValueError, UnicodeError) as exc:
        raise EvidenceError("OBJECT_STRUCTURE_INVALID", "Required tree structure is invalid.") from exc


def _path(raw: bytes) -> dict:
    return {"raw_base64": base64.b64encode(raw).decode("ascii"),
            "display": raw.decode("utf-8", "backslashreplace")}


def _set(receipt: dict, name: str, status: str, code: str, message: str) -> None:
    check = next(item for item in receipt["checks"] if item["name"] == name)
    check.update(status=status, code=code, message=message)


def _receipt(contract_id_expected: str, candidate: str, tree: str, ref: str | None) -> dict:
    return {
        "receipt_type": "ekzd.committed-verification", "schema_version": 1,
        "mode": "committed-candidate", "overall_status": "UNAVAILABLE", "ready": False,
        "started_at": utc_now(), "completed_at": None,
        "contract": {"expected_id": contract_id_expected, "actual_id": None,
                     "provenance": "caller-supplied-expected-id", "declared_branch": None,
                     "max_commits": None, "schema_version": None},
        "runtime": {"expected": None, "actual": None},
        "git": {"version": None, "object_format": None,
                "repository_profile": "self-contained-files-v1",
                "evidence_boundary": "ancestry-relevant-closure-v1",
                "ancestry_commit_count": None, "relevant_commit_count": None,
                "baseline_commit": None,
                "baseline_tree": None, "expected_commit": candidate, "candidate_commit": None,
                "expected_tree": tree, "candidate_tree": None, "commit_count": None,
                "validated_object_count": 0, "evidence_complete": False,
                "final_binding_complete": False},
        "ref": {"requested": ref, "status": "NOT_RUN" if ref else "NOT_REQUESTED",
                "observed_start": None, "observed_end": None, "remote_freshness": "NOT_ASSESSED"},
        "checks": [{"name": name, "status": "NOT_REQUESTED" if name == "branch-ref" and ref is None else "NOT_RUN",
                    "required": name != "branch-ref" or ref is not None,
                    "code": "REF_NOT_REQUESTED" if name == "branch-ref" and ref is None else "CHECK_NOT_RUN",
                    "message": "No ref requested." if name == "branch-ref" and ref is None else "Earlier condition prevented this check."}
                   for name in CHECKS],
        "scope": {"historical_path_count": None, "violations": [], "evaluation_complete": False},
        "assurance": {"committed_structural_authority": "UNAVAILABLE",
                      "worktree_cleanliness": "NOT_ASSESSED", "authenticated_human_approval": "NOT_ASSESSED",
                      "external_ci": "NOT_ASSESSED", "semantic_acceptance": "NOT_ASSESSED"},
        "session_mutated": False, "acceptance_recorded": False,
    }


def _finalize(receipt: dict, *, internal: bool = False) -> dict:
    """Build an internal result or reject contradictory completed evidence."""
    reported_status = receipt.get("overall_status")
    reported_ready = receipt.get("ready")
    reported_assurance = (receipt.get("assurance") or {}).get("committed_structural_authority") if isinstance(receipt.get("assurance"), dict) else None
    reported_completion = receipt.get("completed_at")
    try:
        statuses = {item["name"]: item["status"] for item in receipt["checks"]}
    except (KeyError, TypeError, ValueError):
        statuses = {}
    ref_data = receipt.get("ref") if isinstance(receipt.get("ref"), dict) else {}
    git = receipt.get("git") if isinstance(receipt.get("git"), dict) else {}
    contract = receipt.get("contract") if isinstance(receipt.get("contract"), dict) else {}
    runtime = receipt.get("runtime") if isinstance(receipt.get("runtime"), dict) else {}
    scope = receipt.get("scope") if isinstance(receipt.get("scope"), dict) else {}
    assurance = receipt.get("assurance") if isinstance(receipt.get("assurance"), dict) else {}
    checks = receipt.get("checks") if isinstance(receipt.get("checks"), list) else []
    mandatory = [name for name in CHECKS if name != "branch-ref" or ref_data.get("requested") is not None]
    valid = (receipt.get("receipt_type") == "ekzd.committed-verification"
             and receipt.get("schema_version") == 1 and receipt.get("mode") == "committed-candidate"
             and len(checks) == len(CHECKS) and set(statuses) == set(CHECKS)
             and all(isinstance(item, dict) and item.get("required") is (item.get("name") != "branch-ref" or ref_data.get("requested") is not None)
                     and item.get("status") in ("PASS", "FAIL", "UNAVAILABLE", "NOT_RUN", "NOT_REQUESTED")
                     and isinstance(item.get("code"), str) and bool(item.get("code"))
                     and isinstance(item.get("message"), str) and bool(item.get("message"))
                     and (item.get("status") != "PASS" or item.get("code") == "OK")
                     for item in checks)
             and all(statuses[name] != "NOT_REQUESTED" for name in mandatory)
             and (statuses["branch-ref"] == "NOT_REQUESTED") == (ref_data.get("requested") is None)
             and ref_data.get("status") == statuses["branch-ref"]
             and ref_data.get("remote_freshness") == "NOT_ASSESSED"
             and receipt.get("session_mutated") is False and receipt.get("acceptance_recorded") is False
             and all(assurance.get(key) == "NOT_ASSESSED" for key in
                     ("worktree_cleanliness", "authenticated_human_approval", "external_ci", "semantic_acceptance")))
    width = 40 if git.get("object_format") == "sha1" else 64 if git.get("object_format") == "sha256" else 0
    exact_oid = lambda value: (isinstance(value, str) and width > 0
                               and re.fullmatch(r"[0-9a-f]{%d}" % width, value) is not None
                               and set(value) != {"0"})
    actual_runtime = runtime.get("actual")
    expected_id = contract.get("expected_id")
    complete = (valid and contract.get("schema_version") == 3 and contract.get("max_commits") == 50
                and isinstance(contract.get("declared_branch"), str) and bool(contract.get("declared_branch"))
                and isinstance(expected_id, str) and re.fullmatch(r"[0-9a-f]{64}", expected_id) is not None
                and contract.get("actual_id") == expected_id
                and isinstance(runtime.get("expected"), dict) and isinstance(actual_runtime, dict)
                and runtime.get("expected") == actual_runtime
                and isinstance(actual_runtime.get("version"), str) and bool(actual_runtime.get("version"))
                and isinstance(actual_runtime.get("build_sha256"), str)
                and re.fullmatch(r"[0-9a-f]{64}", actual_runtime.get("build_sha256")) is not None
                and isinstance(git.get("version"), str) and bool(git.get("version"))
                and git.get("repository_profile") == "self-contained-files-v1"
                and git.get("evidence_boundary") == "ancestry-relevant-closure-v1"
                and all(exact_oid(git.get(key)) for key in ("baseline_commit", "baseline_tree", "expected_commit",
                                                       "candidate_commit", "expected_tree", "candidate_tree"))
                and git.get("candidate_commit") == git.get("expected_commit")
                and git.get("candidate_tree") == git.get("expected_tree")
                and all(type(git.get(key)) is int for key in ("commit_count", "ancestry_commit_count", "relevant_commit_count", "validated_object_count"))
                and 0 <= git.get("commit_count") <= 50
                and 1 <= git.get("relevant_commit_count") <= git.get("ancestry_commit_count") <= git.get("validated_object_count")
                and git.get("commit_count") <= git.get("relevant_commit_count")
                and type(scope.get("historical_path_count")) is int and scope.get("historical_path_count") >= 0
                and isinstance(scope.get("violations"), list) and not scope.get("violations")
                and git.get("evidence_complete") is True and git.get("final_binding_complete") is True
                and scope.get("evaluation_complete") is True
                and (ref_data.get("requested") is None or
                     (ref_data.get("requested") == "refs/heads/" + contract.get("declared_branch")
                      and ref_data.get("observed_start") == git.get("candidate_commit")
                      and ref_data.get("observed_end") == git.get("candidate_commit"))))
    failure = any(status == "FAIL" for status in statuses.values())
    calculated_status = ("FAIL" if failure else "PASS" if complete and all(statuses[name] == "PASS" for name in mandatory)
                         else "UNAVAILABLE")
    calculated_ready = calculated_status == "PASS"
    if not internal and not (isinstance(reported_completion, str) and bool(reported_completion)
                             and reported_status == calculated_status
                             and reported_ready is calculated_ready
                             and reported_assurance == calculated_status):
        calculated_status = "FAIL" if failure else "UNAVAILABLE"
        calculated_ready = False
    receipt["overall_status"] = calculated_status
    receipt["ready"] = calculated_ready
    assurance["committed_structural_authority"] = calculated_status
    receipt["assurance"] = assurance
    if internal:
        receipt["completed_at"] = utc_now()
    return receipt


def verify_commit(repo: Path, contract_path: Path, expected_id: str, candidate: str,
                  expected_tree: str, ref: str | None = None) -> dict:
    receipt = _receipt(expected_id, candidate, expected_tree, ref)
    stage = "contract-schema"
    reader: ObjectReader | None = None
    try:
        try:
            contract, contract_raw = _load_contract(contract_path)
        except (OSError, UnicodeError, ValueError, HarnessError) as exc:
            raise EvidenceError("CONTRACT_SCHEMA_UNSUPPORTED", "Frozen contract is unavailable or invalid.") from exc
        _set(receipt, stage, "PASS", "OK", "Canonical frozen contract validated.")
        receipt["contract"].update(schema_version=contract["contract_version"],
                                   declared_branch=contract["branch"], max_commits=contract["max_commits"])
        receipt["git"]["baseline_commit"] = contract["baseline"]
        stage = "contract-identity"
        actual_id = contract_id(contract)
        receipt["contract"]["actual_id"] = actual_id
        if not re.fullmatch(r"[0-9a-f]{64}", expected_id) or actual_id != expected_id:
            raise EvidenceError("CONTRACT_ID_MISMATCH", "Frozen contract identity differs from caller authority.", "FAIL")
        _set(receipt, stage, "PASS", "OK", "Frozen contract identity matches.")
        stage = "runtime-identity"
        receipt["runtime"]["expected"] = contract["ekzd"]
        try:
            identity = runtime_identity()
        except BuildIdentityUnavailable as exc:
            raise EvidenceError("RUNTIME_MISMATCH", "Executing runtime identity is unavailable.") from exc
        receipt["runtime"]["actual"] = identity
        if identity != contract["ekzd"]:
            raise EvidenceError("RUNTIME_MISMATCH", "Executing runtime differs from frozen runtime.", "FAIL")
        _set(receipt, stage, "PASS", "OK", "Executing runtime identity matches.")
        stage = "runtime-prerequisites"
        if sys.platform != "linux" or sys.version_info < (3, 11):
            raise EvidenceError("GIT_CAPABILITY_UNAVAILABLE", "Committed verification requires Linux and Python 3.11+.")
        native = NativeGit(repo)
        receipt["git"].update(version=native.version, object_format=native.format)
        _set(receipt, stage, "PASS", "OK", "Runtime prerequisites are available.")
        stage = "repository-evidence"
        if not all(native.exact_oid(x) for x in (contract["baseline"], candidate, expected_tree)):
            raise EvidenceError("INVALID_IDENTITY", "Supplied Git identity is not exact native format.", "FAIL")
        branch = contract["branch"]
        full_ref = "refs/heads/" + branch
        if not branch or branch.startswith("-") or branch == "HEAD" or branch.startswith("@{-") or "@{" in branch:
            raise EvidenceError("REF_NAME_MISMATCH", "Declared implementation branch is not literal.", "FAIL")
        code, _ = native.run("check-ref-format", full_ref, allow=(0, 1))
        if code:
            raise EvidenceError("REF_NAME_MISMATCH", "Declared implementation branch is invalid.", "FAIL")
        if ref is not None and ref != full_ref:
            stage = "branch-ref"
            raise EvidenceError("REF_NAME_MISMATCH", "Requested ref differs from declared branch.", "FAIL")
        initial_ref_issue: EvidenceError | None = None
        if ref is not None:
            stage = "branch-ref"
            try:
                direct = native.direct_ref(ref)
                receipt["ref"]["observed_start"] = direct
                if direct != candidate:
                    raise EvidenceError("REF_MISMATCH", "Requested ref points to another commit.", "FAIL")
                receipt["ref"]["status"] = "PASS"
                _set(receipt, stage, "PASS", "OK", "Exact direct local ref points to candidate.")
            except EvidenceError as exc:
                initial_ref_issue = exc
                receipt["ref"]["status"] = exc.status
                _set(receipt, stage, exc.status, exc.code, str(exc))
        stage = "repository-evidence"
        _set(receipt, stage, "PASS", "OK", "Repository storage and configuration are supported.")
        reader = ObjectReader(native)
        stage = "baseline-identity"
        base_data = reader.read(contract["baseline"], "commit", identity=True)
        base_tree, _ = _commit(base_data, native)
        receipt["git"]["baseline_tree"] = base_tree
        _set(receipt, stage, "PASS", "OK", "Exact baseline commit identified.")
        stage = "candidate-identity"
        cand_data = reader.read(candidate, "commit", identity=True)
        cand_tree, _ = _commit(cand_data, native)
        receipt["git"]["candidate_commit"] = candidate
        receipt["git"]["candidate_tree"] = cand_tree
        if cand_tree != expected_tree:
            raise EvidenceError("TREE_MISMATCH", "Candidate tree differs from expected tree.", "FAIL")
        _set(receipt, stage, "PASS", "OK", "Exact candidate and tree identified.")

        stage = "object-completeness"
        commits: dict[str, tuple[str, tuple[str, ...]]] = {}
        def visit(start: str) -> set[str]:
            reached: set[str] = set()
            visiting: set[str] = set()
            stack = [(start, False)]
            while stack:
                oid, exit_node = stack.pop()
                if exit_node:
                    visiting.remove(oid)
                    reached.add(oid)
                    continue
                if oid in visiting:
                    raise EvidenceError("OBJECT_STRUCTURE_INVALID", "Cyclic commit ancestry is unsupported.")
                if oid in reached:
                    continue
                visiting.add(oid)
                if oid not in commits:
                    commits[oid] = _commit(reader.read(oid, "commit"), native)
                stack.append((oid, True))
                stack.extend((parent, False) for parent in reversed(commits[oid][1]))
            return reached
        ancestry_b = visit(contract["baseline"])
        ancestry_c = visit(candidate)
        introduced = ancestry_c - ancestry_b
        relevant = {contract["baseline"], candidate} | introduced | {
            parent for oid in introduced for parent in commits[oid][1]}
        receipt["git"].update(ancestry_commit_count=len(ancestry_b | ancestry_c),
                              relevant_commit_count=len(relevant), commit_count=len(introduced))
        inventories: dict[str, dict[bytes, tuple[str, str]]] = {}
        parsed_trees: dict[str, list[tuple[bytes, str, str]]] = {}
        def inventory(root_oid: str) -> dict[bytes, tuple[str, str]]:
            if root_oid in inventories:
                return inventories[root_oid]
            leaves: dict[bytes, tuple[str, str]] = {}
            def walk(tree_oid: str, prefix: bytes, root: bool = False) -> None:
                if tree_oid not in parsed_trees:
                    parsed_trees[tree_oid] = _tree_entries(reader.read(tree_oid, "tree"), native)
                entries = parsed_trees[tree_oid]
                if not root and not entries:
                    raise EvidenceError("OBJECT_STRUCTURE_INVALID", "Non-root empty tree is unsupported.")
                for name, mode, oid in entries:
                    path = prefix + name
                    if mode == "40000":
                        walk(oid, path + b"/")
                    else:
                        reader.read(oid, "blob", retain=False)
                        leaves[path] = (mode, oid)
            walk(root_oid, b"", True)
            inventories[root_oid] = leaves
            return leaves
        for oid in relevant:
            inventory(commits[oid][0])
        receipt["git"]["validated_object_count"] = len(reader.required)
        receipt["git"]["evidence_complete"] = True
        _set(receipt, stage, "PASS", "OK", "Required ancestry and relevant tree/blob closure validated.")

        stage = "baseline-policy"
        baseline_leaves = inventory(base_tree)
        policy_entry = baseline_leaves.get(b".ekzd/project.toml")
        if not policy_entry or policy_entry[0] not in ("100644", "100755"):
            raise EvidenceError("POLICY_COMPOSITION_MISMATCH", "Baseline policy is not a regular committed file.", "FAIL")
        try:
            policy = parse_project(tomllib.loads(reader.read(policy_entry[1], "blob").decode("utf-8")))
        except (HarnessError, UnicodeError, tomllib.TOMLDecodeError) as exc:
            raise EvidenceError("POLICY_INVALID", "Baseline project policy is unsupported.") from exc
        if policy["name"] != contract["project"]["name"]:
            raise EvidenceError("POLICY_COMPOSITION_MISMATCH", "Project name differs from baseline policy.", "FAIL")
        if contract_id(policy) != contract["project"]["config_sha256"]:
            raise EvidenceError("POLICY_DIGEST_MISMATCH", "Project policy digest differs.", "FAIL")
        scope = contract["scope"]
        if (scope["protected"] != sorted(set(policy["protected"] + BUILTIN_PROTECTED))
            or not set(policy["exclude"]).issubset(scope["exclude"])
            or contract["guidance"][:len(policy["guidance"])] != policy["guidance"]):
            raise EvidenceError("POLICY_COMPOSITION_MISMATCH", "Frozen contract omits mandatory baseline policy.", "FAIL")
        _set(receipt, stage, "PASS", "OK", "Baseline policy and frozen composition match.")
        stage = "baseline-sources"
        for source in contract["sources"]:
            path = source.encode("utf-8")
            if path not in baseline_leaves or baseline_leaves[path][0] not in ("100644", "100755"):
                raise EvidenceError("BASELINE_SOURCE_INVALID", "Frozen source is not a regular baseline file.", "FAIL")
        _set(receipt, stage, "PASS", "OK", "Frozen sources are regular baseline files.")
        stage = "baseline-ancestry"
        if contract["baseline"] not in ancestry_c:
            raise EvidenceError("BASELINE_DIVERGED", "Baseline is not an ancestor of candidate.", "FAIL")
        _set(receipt, stage, "PASS", "OK", "Baseline is in validated candidate ancestry.")
        stage = "commit-ceiling"
        if len(introduced) > contract["max_commits"]:
            raise EvidenceError("COMMIT_CEILING_EXCEEDED", "Introduced history exceeds frozen ceiling.", "FAIL")
        _set(receipt, stage, "PASS", "OK", "Introduced commit count is within ceiling.")
        stage = "committed-tree"
        if any(path == b".ekzd/local" or path.startswith(b".ekzd/local/") for path in inventory(cand_tree)):
            raise EvidenceError("TRACKED_LOCAL_STATE", "Candidate tracks local session state.", "FAIL")
        _set(receipt, stage, "PASS", "OK", "Candidate tree has no tracked local state.")
        stage = "historical-scope"
        paths: set[bytes] = set()
        def delta(left: dict[bytes, tuple[str, str]], right: dict[bytes, tuple[str, str]]) -> None:
            paths.update(path for path in left.keys() | right.keys() if left.get(path) != right.get(path))
        for oid in introduced:
            child = inventory(commits[oid][0])
            if commits[oid][1]:
                for parent in commits[oid][1]:
                    delta(inventory(commits[parent][0]), child)
            else:
                delta({}, child)
        delta(baseline_leaves, inventory(cand_tree))
        receipt["scope"]["historical_path_count"] = len(paths)
        for raw_path in sorted(paths):
            path = raw_path.decode("utf-8", "surrogateescape")
            reasons = []
            if not any(_matches_scope(path, pattern) for pattern in scope["include"]):
                reasons.append("outside-include")
            for key in ("exclude", "protected"):
                if any(_matches_scope(path, pattern) for pattern in scope[key]):
                    reasons.append("matches-" + key)
            if reasons:
                receipt["scope"]["violations"].append({**_path(raw_path), "reasons": reasons})
        receipt["scope"]["evaluation_complete"] = True
        if receipt["scope"]["violations"]:
            raise EvidenceError("SCOPE_VIOLATION", "Historical paths violate frozen scope.", "FAIL")
        _set(receipt, stage, "PASS", "OK", "Complete historical and final path scope satisfies contract.")

        if initial_ref_issue is not None:
            # Structural evidence is still evaluated so an independent missing
            # object is retained alongside a conclusive ref violation.
            reader.close()
            reader = None
            return _finalize(receipt, internal=True)

        stage = "state-binding"
        # C01: terminate the initial native reader before the final storage preflight.
        required = dict(reader.required)
        reader.close()
        reader = None
        def material_observation() -> None:
            try:
                if contract_path.read_bytes() != contract_raw or contract_id(contract) != expected_id:
                    raise EvidenceError("STATE_CHANGED", "Frozen authority changed during verification.", "FAIL")
                if runtime_identity() != identity:
                    raise EvidenceError("STATE_CHANGED", "Executing runtime changed during verification.", "FAIL")
                if native.preflight() != native.profile:
                    raise EvidenceError("STATE_CHANGED", "Repository storage or configuration changed.", "FAIL")
                if (native.admin / "config").read_bytes() != native.initial_config:
                    raise EvidenceError("STATE_CHANGED", "Repository configuration changed.", "FAIL")
            except EvidenceError as exc:
                if exc.code in ("REPOSITORY_UNSUPPORTED", "REPOSITORY_CONFIG_UNSUPPORTED"):
                    raise EvidenceError("STATE_CHANGED", "Repository administration changed during verification.", "FAIL") from exc
                raise
            if ref is not None:
                try:
                    observed = native.direct_ref(ref)
                except EvidenceError as exc:
                    status = "FAIL" if exc.code in ("REF_MISSING", "REF_UNSUPPORTED") else "UNAVAILABLE"
                    receipt["ref"]["status"] = status
                    _set(receipt, "branch-ref", status, "STATE_CHANGED" if status == "FAIL" else exc.code,
                         "Requested ref changed during verification." if status == "FAIL" else str(exc))
                    raise EvidenceError("STATE_CHANGED" if status == "FAIL" else exc.code,
                                        "Requested ref changed during verification." if status == "FAIL" else str(exc), status) from exc
                receipt["ref"]["observed_end"] = observed
                if observed != candidate:
                    receipt["ref"]["status"] = "FAIL"
                    _set(receipt, "branch-ref", "FAIL", "STATE_CHANGED", "Requested ref target changed.")
                    raise EvidenceError("STATE_CHANGED", "Requested ref target changed.", "FAIL")
        material_observation()
        fresh = ObjectReader(native)
        reader = fresh
        for oid, kind in required.items():
            fresh.read(oid, kind, retain=False)
        fresh.close()
        reader = None
        if fresh.required != required:
            raise EvidenceError("OBJECT_READ_INCOMPLETE", "Final required-object inventory differs.")
        material_observation()
        receipt["git"]["final_binding_complete"] = True
        _set(receipt, stage, "PASS", "OK", "Fresh Git reader revalidated all required objects and bindings.")
    except EvidenceError as exc:
        _set(receipt, stage, exc.status, exc.code, str(exc))
        if stage == "branch-ref":
            receipt["ref"]["status"] = exc.status
    except (OSError, ValueError, BuildIdentityUnavailable) as exc:
        _set(receipt, stage, "UNAVAILABLE", "OBJECT_READ_INCOMPLETE", "Required evidence could not be observed.")
    finally:
        if reader is not None:
            reader.abort()
    return _finalize(receipt, internal=True)
