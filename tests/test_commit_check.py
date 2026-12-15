"""Closed receipt and contract parsing checks for committed mode."""
from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ekzd.commit_check import _finalize, verify_commit
from ekzd.committed import EvidenceError, ObjectReader
from ekzd.contract import canonical_bytes, contract_id
from test_committed import Fixture


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.fixture = Fixture(Path(self.temp.name))
        self.fixture.commit()
        self.good = self.fixture.verify()
        self.assertTrue(self.good["ready"], self.good["checks"])

    def test_invalid_consumer_receipts_never_pass(self):
        changes = (
            lambda r: r["checks"].pop(),
            lambda r: r["checks"].append(copy.deepcopy(r["checks"][0])),
            lambda r: r["checks"][0].update(status="NOT_REQUESTED"),
            lambda r: r["checks"][0].update(status="NOT_RUN"),
            lambda r: r.update(schema_version=2),
            lambda r: r["runtime"].update(actual=None),
            lambda r: r["git"].update(baseline_tree=None),
            lambda r: r["git"].update(commit_count=None),
            lambda r: r["git"].update(commit_count=51),
            lambda r: r["git"].update(commit_count=True),
            lambda r: r["git"].pop("repository_profile"),
            lambda r: r["git"].update(evidence_boundary="other"),
            lambda r: r["git"].pop("ancestry_commit_count"),
            lambda r: r["git"].update(relevant_commit_count="2"),
            lambda r: r["git"].update(relevant_commit_count=999),
            lambda r: r["git"].update(validated_object_count=0),
            lambda r: r["git"].update(final_binding_complete=False),
            lambda r: r["scope"].update(historical_path_count=None),
            lambda r: r["scope"].pop("evaluation_complete"),
            lambda r: r["scope"]["violations"].append({"raw_base64": "YQ=="}),
            lambda r: r["ref"].update(status="PASS"),
        )
        for change in changes:
            with self.subTest(change=change):
                receipt = copy.deepcopy(self.good)
                change(receipt)
                self.assertFalse(_finalize(receipt)["ready"])

    def test_complete_receipt_fields_and_failure_progress(self):
        git = self.good["git"]
        self.assertEqual(git["repository_profile"], "self-contained-files-v1")
        self.assertEqual(git["evidence_boundary"], "ancestry-relevant-closure-v1")
        self.assertGreaterEqual(git["ancestry_commit_count"], git["relevant_commit_count"])
        self.assertGreaterEqual(git["validated_object_count"], git["ancestry_commit_count"])
        self.assertTrue(self.good["scope"]["evaluation_complete"])
        self.assertNotIn("evaluation_complete", git)
        self.fixture.commit("forbidden.txt", "historical violation")
        failed = self.fixture.verify()
        self.assertEqual(failed["overall_status"], "FAIL")
        self.assertTrue(failed["scope"]["evaluation_complete"])
        self.assertTrue(failed["scope"]["violations"])

    def test_completed_receipt_status_cannot_be_recomputed_into_pass(self):
        for change in (
            lambda r: r.update(overall_status="UNAVAILABLE"),
            lambda r: r.update(overall_status="FAIL"),
            lambda r: r.update(ready=False),
            lambda r: r["assurance"].update(committed_structural_authority="UNAVAILABLE"),
            lambda r: r.update(completed_at=None),
        ):
            with self.subTest(change=change):
                receipt = copy.deepcopy(self.good)
                change(receipt)
                completed = _finalize(receipt)
                self.assertEqual(completed["overall_status"], "UNAVAILABLE")
                self.assertFalse(completed["ready"])
        receipt = copy.deepcopy(self.good)
        receipt["checks"][0].update(status="FAIL", code="CONTRACT_ID_MISMATCH")
        receipt["assurance"]["committed_structural_authority"] = "FAIL"
        self.assertEqual(_finalize(receipt)["overall_status"], "FAIL")

    def test_contract_duplicate_and_noncanonical_rejected(self):
        raw = self.fixture.contract_path.read_bytes()
        self.fixture.contract_path.write_bytes(raw.replace(b'"baseline":', b'"baseline":"duplicate","baseline":', 1))
        result = self.fixture.verify()
        self.assertEqual(result["overall_status"], "UNAVAILABLE")
        self.assertEqual(result["checks"][0]["code"], "CONTRACT_SCHEMA_UNSUPPORTED")
        self.fixture.contract_path.write_bytes(json.dumps(self.fixture.contract).encode())
        result = self.fixture.verify()
        self.assertEqual(result["overall_status"], "UNAVAILABLE")
        self.assertEqual(result["checks"][0]["code"], "CONTRACT_SCHEMA_UNSUPPORTED")

    def test_recoverable_failure_is_complete_receipt(self):
        result = self.fixture.verify(expected_id="f" * 64)
        self.assertEqual(result["overall_status"], "FAIL")
        self.assertFalse(result["ready"])
        self.assertEqual(len(result["checks"]), 16)
        self.assertEqual(result["checks"][1]["code"], "CONTRACT_ID_MISMATCH")
        self.assertEqual(result["checks"][2]["status"], "NOT_RUN")

    def test_confirmed_violation_and_unavailable_evidence_are_both_retained(self):
        receipt = copy.deepcopy(self.good)
        receipt["checks"][0].update(status="FAIL", code="CONTRACT_ID_MISMATCH")
        receipt["checks"][1].update(status="UNAVAILABLE", code="OBJECT_MISSING")
        result = _finalize(receipt)
        self.assertEqual(result["overall_status"], "FAIL")
        self.assertFalse(result["ready"])
        self.assertEqual(result["checks"][0]["status"], "FAIL")
        self.assertEqual(result["checks"][1]["status"], "UNAVAILABLE")

    def test_required_git_capability_unavailable_fails_closed(self):
        with patch("ekzd.commit_check.NativeGit", side_effect=EvidenceError("GIT_CAPABILITY_UNAVAILABLE", "missing")):
            result = self.fixture.verify()
        self.assertEqual(result["overall_status"], "UNAVAILABLE")
        self.assertFalse(result["ready"])
        self.assertIn("GIT_CAPABILITY_UNAVAILABLE", [c["code"] for c in result["checks"]])

    def test_incomplete_native_response_never_passes(self):
        with patch.object(ObjectReader, "read", side_effect=EvidenceError("OBJECT_READ_INCOMPLETE", "short response")):
            result = self.fixture.verify()
        self.assertEqual(result["overall_status"], "UNAVAILABLE")
        self.assertFalse(result["ready"])


if __name__ == "__main__":
    unittest.main()
