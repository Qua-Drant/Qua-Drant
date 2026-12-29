#!/usr/bin/env python3
"""One-way GitHub -> CNB sync of this profile repository (Python 3 stdlib + git only).

Usage:
  CNB_SYNC_TOKEN=... python scripts/sync_cnb_backup.py

Fetches `main` and the tags from GitHub, pushes exactly those to CNB, then reads the
refs back from CNB and compares them.

Safety rules:
  * Both addresses and both refspecs are constants. No option or variable changes them.
  * Other branches and refs/pull/* are never fetched, so they cannot be pushed.
    Nothing is deleted on CNB.
  * The token only needs `repo-code:rw`. It is read from the environment, reaches git only
    through GIT_CONFIG_* variables and only for the one CNB repository, and never appears
    in a command line, a file or the output. Redirects are not followed.

The CNB repository must already exist.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import os
import re
import subprocess
import sys
import tempfile
import urllib.parse
from pathlib import Path
from typing import Dict, Optional, Sequence


SOURCE_URL = "https://github.com/Qua-Drant/Qua-Drant.git"
TARGET_URL = "https://cnb.cool/qua_drant/Qua-Drant.git"
REFSPECS = ("+refs/heads/main:refs/heads/main", "+refs/tags/*:refs/tags/*")

GIT_OPTIONS = ("-c", "credential.helper=", "-c", "http.followRedirects=false", "-c", "http.sslVerify=true")
GIT_TIMEOUT = 300
# Not passed on to git: secrets, and settings that could redirect, log or weaken a transfer.
DROPPED_VARIABLES = re.compile(r"GIT_.*|SSH_ASKPASS|CNB_.*|GITHUB_TOKEN|GH_TOKEN", re.IGNORECASE)


class SyncError(Exception):
    """The refs on CNB could not be updated or do not match GitHub."""


def basic_credential(token: str) -> str:
    return base64.b64encode(f"cnb:{token}".encode("utf-8")).decode("ascii")


def scrub(text: str, token: str) -> str:
    """Replaces every known form of the token with ***."""
    forms = {token, urllib.parse.quote(token, safe="")}
    for encoded in (basic_credential(token), base64.b64encode(token.encode("utf-8")).decode("ascii")):
        forms |= {encoded, encoded.rstrip("="), urllib.parse.quote(encoded, safe="")}
    for form in sorted(forms, key=len, reverse=True):
        text = text.replace(form, "***")
    return re.sub(r"(?i)\b(basic|bearer)\s+[A-Za-z0-9+/=._~-]{16,}", r"\1 ***", text)


def run_git(folder: Path, *arguments: str, token: Optional[str] = None) -> str:
    """Runs git on the bare repository in `folder`, ignoring the machine's own git settings."""
    env = {name: value for name, value in os.environ.items() if not DROPPED_VARIABLES.fullmatch(name)}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    if token:
        env["GIT_CONFIG_COUNT"] = "1"
        env["GIT_CONFIG_KEY_0"] = f"http.{TARGET_URL}.extraHeader"
        env["GIT_CONFIG_VALUE_0"] = f"Authorization: Basic {basic_credential(token)}"
    try:
        result = subprocess.run(
            ["git", *GIT_OPTIONS, "--git-dir", str(folder), *arguments], env=env, stdin=subprocess.DEVNULL,
            capture_output=True, timeout=GIT_TIMEOUT, check=False,
        )
    except subprocess.TimeoutExpired:
        raise SyncError(f"git {arguments[0]} timed out after {GIT_TIMEOUT} s") from None
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip()
        hint = " (check that CNB_SYNC_TOKEN is still valid and has repo-code:rw)" if token else ""
        raise SyncError(f"git {arguments[0]} failed with exit code {result.returncode}{hint}: {detail}")
    return result.stdout.decode("utf-8", "replace")


def parse_refs(text: str) -> Dict[str, str]:
    """`<sha> <ref>` lines as {ref: sha}, without peeled tags."""
    pairs = (line.split(maxsplit=1) for line in text.splitlines())
    return {name: sha for sha, name in pairs if not name.endswith("^{}")}


def sync_homepage(folder: Path, token: str) -> Dict[str, str]:
    """Returns the refs that are now identical on both sides."""
    run_git(folder, "init", "--quiet", "--bare", "--template=")
    run_git(folder, "fetch", "--quiet", "--no-tags", SOURCE_URL, *REFSPECS)
    source = parse_refs(run_git(folder, "for-each-ref", "--format=%(objectname) %(refname)"))
    # Pushed even when nothing changed, so an expired token is noticed on the next run.
    run_git(folder, "push", "--quiet", "--no-verify", TARGET_URL, *REFSPECS, token=token)
    target = parse_refs(run_git(folder, "ls-remote", TARGET_URL, token=token))
    wrong = sorted(name for name, sha in source.items() if target.get(name) != sha)
    if wrong:
        raise SyncError(f"{len(wrong)} ref(s) differ on CNB after the push, first: {wrong[0]}")
    return source


def annotate(level: str, message: str) -> None:
    """Prints a GitHub Actions annotation (plain text elsewhere)."""
    text = " ".join(message.split())
    print(f"::{level}::{text}" if os.environ.get("GITHUB_ACTIONS") == "true" else f"{level.upper()}: {text}", flush=True)


def main(argv: Optional[Sequence[str]] = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(AttributeError):
            stream.reconfigure(encoding="utf-8", errors="replace")
    argparse.ArgumentParser(description="One-way GitHub -> CNB sync of the profile repository.").parse_args(argv)
    token = os.environ.pop("CNB_SYNC_TOKEN", "").strip()
    if not token:
        annotate("notice", "CNB_SYNC_TOKEN is not configured, nothing to do.")
        return 0
    if not re.fullmatch(r"[\x21-\x7e]{8,512}", token):
        annotate("error", "CNB_SYNC_TOKEN has an unexpected format (spaces, line breaks or length)")
        return 1
    try:
        with tempfile.TemporaryDirectory(prefix="cnb-sync-") as folder:
            refs = sync_homepage(Path(folder), token)
    except Exception as error:  # whatever went wrong, redact it and end red
        annotate("error", scrub(f"{type(error).__name__}: {error}", token))
        return 1
    print(f"in sync: main at {refs['refs/heads/main'][:12]}, {len(refs) - 1} tag(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
