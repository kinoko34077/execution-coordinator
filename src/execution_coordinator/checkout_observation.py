"""Read a caller-owned Git checkout; no checkout creation or execution authority."""
from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess


class CheckoutObservationError(ValueError):
    """The requested checkout could not be positively matched."""


def observe_checkout_head(checkout: Path, repository: str, expected_head: str) -> str:
    """Return the expected SHA only for a matching, Git-clean checkout.

    The caller must already control and authorize the local checkout. This is
    a bounded, non-atomic observation of local Git configuration and state,
    not remote authentication, a sandbox, or a resource-side execution fence.
    Ignored files are outside Git's ordinary clean-worktree observation.
    Suitable as the existing exact lifecycle's read_checkout_head callback.
    """
    if (
        not isinstance(checkout, Path)
        or not checkout.is_absolute()
        or type(repository) is not str
        or re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository) is None
        or any(part in (".", "..") for part in repository.split("/"))
        or type(expected_head) is not str
        or re.fullmatch(r"[0-9a-f]{40}", expected_head) is None
    ):
        raise CheckoutObservationError("invalid checkout observation target")
    try:
        root = checkout.resolve(strict=True)
        if not root.is_dir() or any(c in str(root) for c in ("\n", "\r")):
            raise CheckoutObservationError("invalid checkout directory")
    except (OSError, RuntimeError):
        raise CheckoutObservationError("checkout directory unavailable") from None

    # Do not allow the parent process to redirect the repository, index,
    # config, or working tree. Only a trusted local checkout is in scope.
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_CEILING_DIRECTORIES=str(root.parent),
               GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")

    def git(*args: str) -> bytes:
        try:
            result = subprocess.run(
                ["git", "--no-optional-locks", "--no-replace-objects",
                 "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false",
                 *args],
                cwd=root, env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                check=True, timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            # Do not include config values, paths, or command output in errors.
            raise CheckoutObservationError("Git checkout observation failed") from None
        return result.stdout

    try:
        observed_root = Path(os.fsdecode(git("rev-parse", "--show-toplevel")
                                         .rstrip(b"\r\n"))).resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        raise CheckoutObservationError("Git checkout root unavailable") from None
    if observed_root != root:
        raise CheckoutObservationError("checkout root mismatch")

    accepted = {
        (prefix + repository + suffix).encode("ascii")
        for prefix in ("https://github.com/", "git@github.com:", "ssh://git@github.com/")
        for suffix in ("", ".git")
    }
    raw = git("config", "--local", "--null", "--get-all", "remote.origin.url")
    if raw not in {url + b"\0" for url in accepted}:
        raise CheckoutObservationError("configured origin mismatch or ambiguity")
    # Compare effective fetch URL too: local URL rewriting must not silently
    # redirect the checkout to a different repository.
    effective = git("remote", "get-url", "--all", "origin")
    if effective not in {url + ending for url in accepted for ending in (b"\n", b"\r\n")}:
        raise CheckoutObservationError("effective origin mismatch or ambiguity")

    def head() -> bytes:
        return git("rev-parse", "--verify", "HEAD^{commit}").rstrip(b"\r\n")

    expected = expected_head.encode("ascii")
    if head() != expected:
        raise CheckoutObservationError("checkout HEAD mismatch")
    # A clean status is not reliable when index entries opt out of normal
    # change detection. Sparse or assume-unchanged checkouts are not admitted.
    entries = git("ls-files", "-v", "-z").split(b"\0")
    if any(entry[:1] == b"S" or entry[:1].islower() for entry in entries if entry):
        raise CheckoutObservationError("checkout index hides tracked changes")
    if git("status", "--porcelain=v1", "-z", "--untracked-files=normal",
           "--ignore-submodules=none"):
        raise CheckoutObservationError("checkout is not clean")
    if head() != expected:
        raise CheckoutObservationError("checkout HEAD changed during observation")
    return expected_head
