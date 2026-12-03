from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from execution_coordinator.checkout_observation import (
    CheckoutObservationError, observe_checkout_head,
)


class CheckoutObservationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="checkout-observation-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / "checkout"
        self.root.mkdir()
        self.env = {key: value for key, value in os.environ.items()
                    if not key.upper().startswith("GIT_")}
        self.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        self.git("init", "--quiet", "--object-format=sha1")
        (self.root / "tracked").write_text("initial\n", encoding="utf-8")
        self.git("add", "tracked")
        self.git("commit", "--quiet", "-m", "initial")
        self.head = self.git("rev-parse", "HEAD")
        self.git("remote", "add", "origin", "https://github.com/owner/repo.git")

    def git(self, *args):
        return subprocess.run(
            ["git", "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
             *args], cwd=self.root, env=self.env, check=True, capture_output=True,
            text=True, timeout=20,
        ).stdout.strip()

    def observe(self, **kwargs):
        return observe_checkout_head(kwargs.get("checkout", self.root),
                                     kwargs.get("repository", "owner/repo"),
                                     kwargs.get("expected_head", self.head))

    def test_exact_origin_and_clean_head(self):
        for url in ("https://github.com/owner/repo.git",
                    "git@github.com:owner/repo.git",
                    "ssh://git@github.com/owner/repo"):
            self.git("remote", "set-url", "origin", url)
            with self.subTest(url=url):
                self.assertEqual(self.head, self.observe())

    def test_wrong_origin_and_multiple_urls(self):
        for url in ("https://github.com/owner/other.git",
                    "https://github.com.example.invalid/owner/repo.git",
                    "https://user@github.com/owner/repo.git"):
            self.git("remote", "set-url", "origin", url)
            with self.subTest(url=url), self.assertRaises(CheckoutObservationError):
                self.observe()
        self.git("remote", "set-url", "origin", "https://github.com/owner/repo.git")
        self.git("config", "--add", "remote.origin.url", "https://github.com/owner/repo.git")
        with self.assertRaises(CheckoutObservationError):
            self.observe()

    def test_effective_origin_rewrite_is_rejected(self):
        self.git("config", "url.https://example.invalid/.insteadOf", "https://github.com/")
        with self.assertRaisesRegex(CheckoutObservationError, "effective origin"):
            self.observe()

    def test_wrong_head_root_or_unavailable(self):
        for kwargs in ({"expected_head": "0"*40},
                       {"expected_head": "HEAD"},
                       {"repository": "owner/.."},
                       {"checkout": self.root / "missing"},
                       {"checkout": Path(".")}):
            with self.subTest(kwargs=kwargs), self.assertRaises(CheckoutObservationError):
                self.observe(**kwargs)
        child = self.root / "nested"
        child.mkdir()
        with self.assertRaises(CheckoutObservationError):
            self.observe(checkout=child)

    def test_dirty_tracked_staged_untracked(self):
        (self.root / "tracked").write_text("changed\n", encoding="utf-8")
        with self.assertRaisesRegex(CheckoutObservationError, "not clean"):
            self.observe()
        self.git("add", "tracked")
        with self.assertRaisesRegex(CheckoutObservationError, "not clean"):
            self.observe()
        self.git("reset", "--hard", "HEAD")
        (self.root / "untracked").write_text("new\n", encoding="utf-8")
        with self.assertRaisesRegex(CheckoutObservationError, "not clean"):
            self.observe()

    def test_hidden_index_entries_rejected(self):
        for flag in ("--assume-unchanged", "--skip-worktree"):
            self.git("update-index", flag, "tracked")
            with self.subTest(flag=flag), self.assertRaisesRegex(
                    CheckoutObservationError, "index hides"):
                self.observe()
            self.git("update-index", flag.replace("--", "--no-", 1), "tracked")
        self.assertEqual(self.head, self.observe())

    def test_submodule_dirty_is_rejected(self):
        sub = self.root / "sub"
        sub.mkdir()
        def subgit(*args):
            return subprocess.run(
                ["git", "-c", "user.name=fixture", "-c",
                 "user.email=fixture@example.invalid", *args],
                cwd=sub, env=self.env, check=True, capture_output=True,
                text=True, timeout=20,
            )
        subgit("init", "--quiet", "--object-format=sha1")
        (sub / "file").write_text("initial", encoding="utf-8")
        subgit("add", "file")
        subgit("commit", "--quiet", "-m", "submodule")
        self.git("add", "sub")
        self.git("commit", "--quiet", "-m", "gitlink")
        self.head = self.git("rev-parse", "HEAD")
        self.assertEqual(self.head, self.observe())
        (sub / "file").write_text("changed", encoding="utf-8")
        with self.assertRaisesRegex(CheckoutObservationError, "not clean"):
            self.observe()

    def test_status_does_not_modify_index(self):
        index = self.root / ".git" / "index"
        before = index.read_bytes()
        self.assertEqual(self.head, self.observe())
        self.assertEqual(before, index.read_bytes())

    def test_ambient_git_overrides_do_not_redirect(self):
        with patch.dict(os.environ, {"GIT_DIR": str(self.root / "missing"),
                                     "GIT_WORK_TREE": str(self.root / "missing"),
                                     "GIT_INDEX_FILE": str(self.root / "missing"),
                                     "GIT_CONFIG_COUNT": "1",
                                     "GIT_CONFIG_KEY_0": "remote.origin.url",
                                     "GIT_CONFIG_VALUE_0": "https://invalid.invalid"}):
            self.assertEqual(self.head, self.observe())


class CheckoutObservationLifecycleTests(unittest.TestCase):
    def test_adapter_accepts_existing_clean_lifecycle(self):
        from test_exact_lifecycle import ExactLifecycleTests
        fixture = ExactLifecycleTests(methodName="test_normal_returns_one_bound_request_without_dispatch")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        root, git, first, _ = fixture._real_git_checkout()
        git("remote", "add", "origin", "https://github.com/owner/repo.git")
        session, request = fixture.execute(read_checkout_head=lambda:
            observe_checkout_head(root / "checkout", "owner/repo", first))
        self.assertEqual(first, request.bootstrap.base_sha)
        self.assertEqual(session.generation, request.authority.generation)

    def test_adapter_refuses_dirty_after_ack(self):
        from execution_coordinator.model import GENERATION_BOUND_CLAIM
        from execution_coordinator.query import get_state
        from test_exact_lifecycle import ExactLifecycleTests
        fixture = ExactLifecycleTests(methodName="test_normal_returns_one_bound_request_without_dispatch")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        root, git, first, _ = fixture._real_git_checkout()
        checkout = root / "checkout"
        git("remote", "add", "origin", "https://github.com/owner/repo.git")
        original = fixture.gateway.mutate

        def mutate(**kwargs):
            result = original(**kwargs)
            if kwargs["operation"] == "acknowledge":
                (checkout / "untracked").write_text("changed", encoding="utf-8")
            return result

        fixture.gateway.mutate = mutate
        with self.assertRaisesRegex(CheckoutObservationError, "not clean"):
            fixture.execute(read_checkout_head=lambda:
                            observe_checkout_head(checkout, "owner/repo", first))
        self.assertEqual([GENERATION_BOUND_CLAIM, "acknowledge", "release"],
                         fixture.gateway.calls)
        self.assertEqual({}, get_state(fixture.store).claims)
