"""Effect-free retained initial-attempt capture and existing recovery reader."""
from dataclasses import replace
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, Mock

from execution_coordinator import initial_review
from execution_coordinator.actions_gateway import (ClaimLifecycleObservation, ClaimRecoveryObservation, MutationOutcomeUnknown)
from execution_coordinator.initial_claim_recovery import (
    InitialManualClaimAttempt, load_initial_manual_attempt,
    retain_initial_manual_attempt, observe_initial_manual_claim_recovery,
)
from execution_coordinator.model import GENERATION_BOUND_CLAIM
from execution_coordinator.initial_review import canonical_hash
from tests.test_initial_review_binding import fixture, _fixture_digest, REPO, HEAD, REF
from test_actions_gateway import _FakeActions, _gateway


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def original():
    with patch.object(initial_review,"control_manual_sha256",side_effect=_fixture_digest):
        _, envelope, portfolio = fixture()
    binding = envelope["initial_review_binding"]
    source={"control_ref":"kinoko34077/devflow#107", "control_body_sha256":"a"*64,
            "control_updated_at":"2026-12-27T18:20:00Z",
            "candidate_fingerprint":portfolio["candidate_fingerprint"],"consumer_attempt":"consume-a",
            "initial_review_binding_sha256":canonical_hash(binding),"initial_review_binding":binding}
    payload={"task":envelope["task"],"role":"implementer","worker_id":"claude:s1",
             "conflict_keys":["repo:"+REPO],"base_sha":HEAD,"branch":None,"expected_previous_generation":0}
    return InitialManualClaimAttempt(canonical(source),canonical(payload),"consume-a:claim","consume-a:ack")


class InitialClaimRecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary=tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory=Path(temporary.name)
        self.attempt=original()

    def test_exclusive_durable_roundtrip_and_duplicate_hold(self):
        with patch("execution_coordinator.initial_claim_recovery.os.fsync",wraps=os.fsync) as sync:
            digest=retain_initial_manual_attempt(self.directory,self.attempt)
            self.assertEqual(sync.call_count,2)
        self.assertEqual(load_initial_manual_attempt(self.directory,"consume-a"),(self.attempt,digest))
        self.assertEqual(len(list(self.directory.iterdir())),1)
        file=next(self.directory.iterdir())
        self.assertEqual(file.stat().st_mode & 0o777,0o600)
        before=file.read_bytes()
        with self.assertRaises(FileExistsError):
            retain_initial_manual_attempt(self.directory,self.attempt)
        self.assertEqual(file.read_bytes(),before)
        self.assertEqual(len(list(self.directory.iterdir())),1)

    def test_restrictive_umask_preserves_exact_private_file_mode(self):
        for mask in (0o277,0o377):
            with self.subTest(mask=oct(mask)), tempfile.TemporaryDirectory() as d:
                directory=Path(d)
                previous=os.umask(mask)
                try:
                    digest=retain_initial_manual_attempt(directory,self.attempt)
                finally:
                    os.umask(previous)
                self.assertEqual(load_initial_manual_attempt(directory,"consume-a"),(self.attempt,digest))
                self.assertEqual(next(directory.iterdir()).stat().st_mode & 0o777,0o600)

    def test_recovery_rejects_wrong_generation_run_and_authority(self):
        digest=retain_initial_manual_attempt(self.directory,self.attempt)
        lifecycle=ClaimLifecycleObservation(1,"RUNNING",None,"MATCHED_RETAINED_RECORD","NOT_OBSERVED")
        expected=ClaimRecoveryObservation("clm_x",1,101,False,lifecycle)
        reader=Mock()
        reader.observe_generation_bound_claim.return_value=expected
        self.assertEqual(observe_initial_manual_claim_recovery(
            self.directory,"consume-a",expected_digest=digest,reader=reader,run_id=101),expected)
        for kind in ("generation","run","authority","lifecycle_authority"):
            with self.subTest(kind=kind):
                row=replace(expected,lifecycle=replace(lifecycle))
                if kind=="generation": row=replace(row,record_generation=2)
                if kind=="run": row=replace(row,observed_run_id=102)
                if kind=="authority": object.__setattr__(row,"non_authorizing",False)
                if kind=="lifecycle_authority": object.__setattr__(row.lifecycle,"non_authorizing",False)
                reader.observe_generation_bound_claim.return_value=row
                with self.assertRaises(ValueError):
                    observe_initial_manual_claim_recovery(self.directory,"consume-a",
                        expected_digest=digest,reader=reader,run_id=101)

    def test_missing_corrupt_and_wrong_identity_hold(self):
        reader=Mock()
        with self.assertRaises(FileNotFoundError):
            load_initial_manual_attempt(self.directory,"consume-a")
        digest=retain_initial_manual_attempt(self.directory,self.attempt)
        file=next(self.directory.iterdir())
        with self.assertRaises(ValueError):
            observe_initial_manual_claim_recovery(self.directory,"consume-a",expected_digest="sha256:"+"0"*64,reader=reader)
        row=json.loads(file.read_bytes())
        row["claim_key"]="other:claim"
        file.write_text(canonical(row)+"\n")
        with self.assertRaises(ValueError):
            observe_initial_manual_claim_recovery(self.directory,"consume-a",expected_digest=digest,reader=reader)
        reader.assert_not_called()
        reader.observe_generation_bound_claim.assert_not_called()

    def test_noncanonical_and_conflicting_source_never_published(self):
        for change in ("receipt","head","attempt","publisher_same","claim_key","duplicate","payload"):
            with self.subTest(change=change):
                source=json.loads(self.attempt.source_binding_json)
                payload=json.loads(self.attempt.payload_json)
                attempt=self.attempt
                if change=="receipt":
                    source["initial_review_binding"]["review_ref"]="https://github.com/kinoko34077/devflow/issues/208#issuecomment-100"
                    source["initial_review_binding_sha256"]=canonical_hash(source["initial_review_binding"])
                if change=="publisher_same":
                    source["initial_review_binding"]["publisher_execution_attempt_id"]=source["consumer_attempt"]
                    source["initial_review_binding_sha256"]=canonical_hash(source["initial_review_binding"])
                if change=="head": payload["base_sha"]="b"*40
                if change=="attempt": source["consumer_attempt"]="other"
                if change=="payload": payload["conflict_keys"]=[]
                attempt=replace(attempt,source_binding_json=canonical(source),payload_json=canonical(payload))
                if change=="claim_key": attempt=replace(attempt,claim_key="other:claim")
                if change=="duplicate": attempt=replace(attempt,payload_json=attempt.payload_json[:-1]+',"task":"bad"}')
                with self.assertRaises(ValueError):
                    retain_initial_manual_attempt(self.directory,attempt)
                self.assertEqual(list(self.directory.iterdir()),[])

    def test_private_existing_dir_and_nofollow_file(self):
        missing=self.directory/"missing"
        with self.assertRaises(FileNotFoundError):
            retain_initial_manual_attempt(missing,self.attempt)
        self.assertFalse(missing.exists())
        self.directory.chmod(0o755)
        with self.assertRaises(ValueError):
            retain_initial_manual_attempt(self.directory,self.attempt)
        self.directory.chmod(0o700)
        child=self.directory/"real"; child.mkdir(mode=0o700)
        alias=self.directory/"alias"; alias.symlink_to(child,target_is_directory=True)
        with self.assertRaises(OSError):
            retain_initial_manual_attempt(alias,self.attempt)
        digest=retain_initial_manual_attempt(child,self.attempt)
        file=next(child.iterdir()); target=self.directory/"target"; file.rename(target); file.symlink_to(target)
        with self.assertRaises(OSError):
            load_initial_manual_attempt(child,"consume-a")
        with self.assertRaises(FileExistsError):
            retain_initial_manual_attempt(child,self.attempt)
        self.assertTrue(file.is_symlink())

    def test_fsync_or_readback_failure_does_not_return_capture(self):
        with patch("execution_coordinator.initial_claim_recovery.os.fsync",side_effect=[None,OSError("directory fsync failed")]):
            with self.assertRaises(OSError):
                retain_initial_manual_attempt(self.directory,self.attempt)
        with self.assertRaises(FileExistsError):
            retain_initial_manual_attempt(self.directory,self.attempt)
        # A failed call may have left an immutable record. No automatic retry.
        with tempfile.TemporaryDirectory() as d:
            with patch("execution_coordinator.initial_claim_recovery._read_at",side_effect=ValueError("lost readback")):
                with self.assertRaises(ValueError):
                    retain_initial_manual_attempt(Path(d),self.attempt)

    def test_existing_gateway_read_only_original_and_unknown(self):
        digest=retain_initial_manual_attempt(self.directory,self.attempt)
        fake=_FakeActions(pending_polls=0)
        gateway=_gateway(fake)
        with self.assertRaises(MutationOutcomeUnknown):
            observe_initial_manual_claim_recovery(self.directory,"consume-a",expected_digest=digest,reader=gateway)
        self.assertFalse(any(method=="POST" for method,*_ in fake.requests))
        payload=json.loads(self.attempt.payload_json)
        original_result=gateway.mutate(operation=GENERATION_BOUND_CLAIM,payload=payload,idempotency_key=self.attempt.claim_key)
        gateway.mutate(operation="acknowledge",payload={"claim_id":original_result.claim_id,"generation":original_result.generation},
                       idempotency_key=self.attempt.acknowledge_key)
        fake.requests.clear()
        retained=observe_initial_manual_claim_recovery(self.directory,"consume-a",expected_digest=digest,reader=gateway)
        self.assertTrue(retained.non_authorizing)
        self.assertTrue(retained.lifecycle.non_authorizing)
        self.assertEqual(retained.record_generation,1)
        self.assertEqual(retained.lifecycle.acknowledge_record_status,"MATCHED_RETAINED_RECORD")
        self.assertEqual(retained.lifecycle.release_record_status,"NOT_OBSERVED")
        self.assertFalse(any(method=="POST" for method,*_ in fake.requests))
