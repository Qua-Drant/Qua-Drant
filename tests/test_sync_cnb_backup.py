#!/usr/bin/env python3
"""Offline tests for scripts/sync_cnb_backup.py and its workflow. No network access."""

from __future__ import annotations

import contextlib
import email.message
import hashlib
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
import zipfile
from pathlib import Path
from unittest import mock


ROOT_DIR = Path(__file__).resolve().parent.parent
SCRIPT_PATH = ROOT_DIR / "scripts" / "sync_cnb_backup.py"
WORKFLOW_PATH = ROOT_DIR / ".github" / "workflows" / "sync-cnb-backup.yml"
SPEC = importlib.util.spec_from_file_location("sync_cnb_backup", SCRIPT_PATH)
sync = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = sync
SPEC.loader.exec_module(sync)

TOKEN = "tEsT+token/0123456789=abcdef"
SECRET_FORMS = (TOKEN, sync.basic_credential(TOKEN), urllib.parse.quote(TOKEN, safe=""))
API = "https://api.cnb.cool/qua_drant"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def run_git(*arguments: str, cwd: Path) -> str:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="t", GIT_COMMITTER_NAME="t",
               GIT_AUTHOR_EMAIL="t@example.test", GIT_COMMITTER_EMAIL="t@example.test")
    return subprocess.run(["git", *arguments], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout


class FakeResponse(io.BytesIO):
    status = 200


class FakeCnb:
    """Stands in for urllib openers: CNB release API, object storage and GitHub, all in memory."""

    def __init__(self) -> None:
        self.calls = []  # (method, url, Authorization header)
        self.releases = {}
        self.tickets = {}
        self.refuse_exe = None  # (stage, status)
        self.fail = {}  # (method, url) -> status
        self.confirm_base = f"{API}/strandline/-/releases/700/asset-upload-confirmation"
        self.github_releases = []
        self.files = {}

    def add_github_release(self, tag: str, files: dict, **extra: object) -> None:
        assets = []
        for name, data in files.items():
            url = f"https://github.com/Qua-Drant/strandline/releases/download/{tag}/{name}"
            self.files[url] = data
            assets.append({"name": name, "size": len(data), "digest": "sha256:" + sha(data), "state": "uploaded",
                           "browser_download_url": url})
        self.github_releases.append({"tag_name": tag, "name": tag, "body": "notes\r\nmore", "draft": False,
                                     "prerelease": False, "published_at": "2026-01-01", "assets": assets, **extra})

    def writes(self) -> list:
        return [call for call in self.calls if call[0] != "GET"]

    def open(self, request: object, timeout: float = 0) -> FakeResponse:
        method, url = request.get_method(), request.full_url
        self.calls.append((method, url, request.get_header("Authorization")))
        if (method, url) in self.fail:
            self.error(url, self.fail[(method, url)])
        body = request.data.read() if hasattr(request.data, "read") else request.data
        if url.startswith("https://api.github.com/"):
            if url.endswith("/releases/latest"):
                stable = [r for r in self.github_releases if not r["prerelease"] and not r["draft"]]
                return self.reply(stable[-1]) if stable else self.error(url, 404)
            return self.reply(self.github_releases)
        if url in self.files:
            return FakeResponse(self.files[url])
        if url.startswith("https://storage.example.test/"):
            ticket = self.tickets[url.rsplit("/", 1)[-1]]
            self.maybe_refuse("put", ticket["name"], url)
            ticket["content"] = body
            return FakeResponse(b"")
        return self.release_api(method, url, json.loads(body) if body else None)

    def release_api(self, method: str, url: str, data: object) -> FakeResponse:
        path = url.removeprefix(API + "/strandline/-/releases").strip("/").split("/")
        if path == [""] and method == "POST":
            self.releases[data["tag_name"]] = {"id": str(700 + len(self.releases)), "assets": [], **data}
            return self.reply({})
        if path[0] == "tags":
            return self.reply(self.releases[path[1]]) if path[1] in self.releases else self.error(url, 404)
        release = next(item for item in self.releases.values() if item["id"] == path[0])
        if method == "PATCH":
            release.update(data)
            return self.reply({})
        if path[1] == "asset-upload-url":
            self.maybe_refuse("ticket", data["asset_name"], url)
            key = f"t{len(self.tickets)}"
            self.tickets[key] = {"name": data["asset_name"]}
            return self.reply({"upload_url": f"https://storage.example.test/{key}",
                               "verify_url": f"{self.confirm_base}/{key}/x"})
        ticket = self.tickets[path[2]]
        self.maybe_refuse("confirm", ticket["name"], url)
        release["assets"] = [a for a in release["assets"] if a["name"] != ticket["name"]]
        release["assets"].append({"name": ticket["name"], "size": len(ticket["content"]), "hash_algo": "sha256",
                                  "hash_value": sha(ticket["content"]), "content": ticket["content"]})
        return FakeResponse(b"")

    def maybe_refuse(self, stage: str, name: str, url: str) -> None:
        if self.refuse_exe and self.refuse_exe[0] == stage and name.endswith(".exe"):
            self.error(url, self.refuse_exe[1])

    @staticmethod
    def reply(data: object) -> FakeResponse:
        return FakeResponse(json.dumps(data, default=lambda _: None).encode("utf-8"))

    @staticmethod
    def error(url: str, status: int) -> None:
        raise urllib.error.HTTPError(url, status, "x", email.message.Message(), io.BytesIO(b"refused"))


class CnbCase(unittest.TestCase):
    def setUp(self) -> None:
        self.cnb = FakeCnb()
        self.client = sync.CnbClient(TOKEN, opener=self.cnb)
        self.github = sync.GitHubReader("gh-token", opener=self.cnb, download_opener=self.cnb)
        patch = mock.patch.object(sync.time, "sleep", lambda _: None)
        patch.start()
        self.addCleanup(patch.stop)

    def run_releases(self, *tags: str, **options: int) -> list:
        refs = {f"refs/tags/{tag}": "x" for tag in tags or ("v1",)}
        return sync.ReleaseSync(self.client, self.github, "strandline", lambda _: None, **options).run(refs)


class GuardTests(CnbCase):
    def test_planned_urls_are_allowed(self) -> None:
        guard = sync.Guard()
        for method, url in (
            ("GET", f"{API}/Tideline/-/releases/tags/1.0.0"),
            ("POST", f"{API}/GAMOF/-/releases/1/asset-upload-confirmation/t//qua_drant/a%2Bb.zip"),
            ("POST", "https://cnb.cool/qua_drant/P2Txt.git"),
        ):
            guard.check(method, url)

    def test_everything_else_is_refused_before_the_network(self) -> None:
        for method, url in (
            ("DELETE", f"{API}/gpool"), ("delete", f"{API}/gpool"), ("OPTIONS", f"{API}/gpool"),
            ("GET", "https://api.cnb.cool/user"), ("GET", "https://api.cnb.cool/other/gpool"),
            ("GET", "https://api.cnb.cool/qua_drantx/gpool"), ("PUT", API), ("POST", f"{API}/-/repos"),
            ("GET", f"{API}/unlisted"), ("GET", f"{API}//gpool"), ("GET", f"{API}/gpool/../../other/x"),
            ("GET", f"{API}/%2e%2e/other/x"), ("GET", f"{API}/%252e%252e/other"), ("GET", f"{API}/gpool\n"),
            ("GET", f"{API}/gpool\\x"), ("GET", "http://api.cnb.cool/qua_drant/gpool"),
            ("GET", "https://cnb.cool.example.test/qua_drant/gpool"),
            ("GET", "https://cnb.cool@example.test/qua_drant/gpool"),
            ("GET", f"{API}/gpool/-/releases/tags/v1%3f%2f..%2f..%2fother"), ("GET", f"{API}/gpool/x?a=/../../other"),
            ("GET", f"{API}/gpool/%0a"), ("GET", f"{API}/gpool/%5c..%5cother"), ("GET", f"{API}/gpool/%2525252525252e"),
        ):
            with self.subTest(method=method, url=url), self.assertRaises(sync.GuardError):
                self.client.request(method, url)
        self.assertEqual(self.cnb.calls, [])

    def test_redirects_are_never_followed_with_the_token(self) -> None:
        self.assertIsNone(sync._NoRedirect().redirect_request(None, None, 302, "", {}, "https://example.test"))
        handlers = {type(handler) for handler in sync.CnbClient(TOKEN)._opener.handlers}
        self.assertIn(sync._NoRedirect, handlers)

    def test_repository_list(self) -> None:
        self.assertEqual(len(sync.REPOS), 11)
        self.assertEqual([name for name, branch in sync.REPOS.items() if branch != "main"], ["P2Txt"])
        self.assertEqual(sync.REPOS["P2Txt"], "master")


class TokenTests(CnbCase):
    def test_token_validation_and_redaction(self) -> None:
        self.assertEqual(sync.validate_token(f" {TOKEN}\n"), TOKEN)
        for text in ("", "short", "with space inside", "line\nbreak-token"):
            with self.subTest(text=text), self.assertRaises(sync.BackupError):
                sync.validate_token(text)
        redactor = sync.Redactor()
        redactor.add(TOKEN)
        for form in SECRET_FORMS:
            self.assertEqual(redactor.scrub(f"a {form} b"), "a *** b")
        self.assertNotIn("abcdefghijklmnopqrst", redactor.scrub("Authorization: Basic abcdefghijklmnopqrst"))

    def test_missing_token_exits_zero_without_any_request(self) -> None:
        for value in ({}, {"CNB_SYNC_TOKEN": "  "}):
            output = io.StringIO()
            with mock.patch.dict(os.environ, value), mock.patch.object(sync, "sync_all") as run:
                if not value:
                    os.environ.pop("CNB_SYNC_TOKEN", None)
                with contextlib.redirect_stdout(output):
                    self.assertEqual(sync.main([]), 0)
            run.assert_not_called()
            self.assertIn("not configured", output.getvalue())

    def test_git_receives_the_token_only_through_the_environment(self) -> None:
        seen = []

        def fake_run(command: list, **options: object) -> subprocess.CompletedProcess:
            seen.append((command, options["env"]))
            code = 1 if "config" in command else 0
            return subprocess.CompletedProcess(command, code, b"", b"")

        with mock.patch.object(sync.subprocess, "run", fake_run), mock.patch.dict(os.environ, {
            "CNB_SYNC_TOKEN": TOKEN, "GITHUB_TOKEN": "gh", "GIT_TRACE_CURL": "1", "GIT_SSL_NO_VERIFY": "1",
            "GIT_CONFIG_PARAMETERS": "'http.proxy=x'",
        }):
            git = sync.Git(TOKEN)
            git.source_refs("gpool")
            git.target_refs("gpool")
            git.push(Path("x.git"), "gpool", [sync.HEADS_REFSPEC, sync.TAGS_REFSPEC])
        for command, env in seen:
            self.assertFalse([form for form in SECRET_FORMS if form in " ".join(command)])
            self.assertFalse({"CNB_SYNC_TOKEN", "GITHUB_TOKEN", "GIT_TRACE_CURL", "GIT_SSL_NO_VERIFY",
                              "GIT_CONFIG_PARAMETERS"} & set(env))
        authenticated = [(command, env) for command, env in seen if "GIT_CONFIG_COUNT" in env]
        self.assertEqual(len(authenticated), 2)
        for command, env in authenticated:
            self.assertIn("https://cnb.cool/qua_drant/gpool.git", command)
            self.assertEqual(env["GIT_CONFIG_KEY_0"], "http.https://cnb.cool/.extraheader")
            self.assertEqual(env["GIT_CONFIG_VALUE_0"], "Authorization: Basic " + sync.basic_credential(TOKEN))

    def test_git_errors_are_redacted_and_secrets_in_arguments_are_refused(self) -> None:
        failure = subprocess.CompletedProcess([], 128, b"", ("remote: " + " ".join(SECRET_FORMS)).encode())
        with mock.patch.object(sync.subprocess, "run", return_value=failure) as run:
            with self.assertRaises(sync.BackupError) as caught:
                sync.Git(TOKEN)._run(["ls-remote", "x"])
            for form in SECRET_FORMS:
                self.assertNotIn(form, str(caught.exception))
                run.reset_mock()
                with self.assertRaises(sync.GuardError):
                    sync.Git(TOKEN)._run(["ls-remote", f"https://cnb:{form}@cnb.cool/"])
                run.assert_not_called()


class GitSyncTests(unittest.TestCase):
    """Runs the real git client against local repositories."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for name, value in (("source_url", lambda _, repo: str(self.root / f"github-{repo}")),
                            ("target_url", lambda _, repo: str(self.root / f"cnb-{repo}.git"))):
            patch = mock.patch.object(sync.Git, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def prepare(self, repo: str) -> Path:
        source = self.root / f"github-{repo}"
        source.mkdir()
        run_git("init", "--quiet", "-b", sync.REPOS[repo], cwd=source)
        run_git("commit", "--quiet", "--allow-empty", "-m", "one", cwd=source)
        run_git("tag", "-a", "v1", "-m", "v1", cwd=source)
        run_git("branch", "a-feature", cwd=source)
        run_git("update-ref", "refs/pull/1/head", "HEAD", cwd=source)
        run_git("init", "--quiet", "--bare", str(self.root / f"cnb-{repo}.git"), cwd=self.root)
        return source

    def target_refs(self, repo: str) -> dict:
        target = self.root / f"cnb-{repo}.git"
        return sync.parse_refs(run_git("for-each-ref", "--format=%(objectname) %(refname)", cwd=target))

    def test_only_branches_and_tags_are_pushed(self) -> None:
        for repo in ("gpool", "P2Txt"):
            with self.subTest(repo=repo):
                self.prepare(repo)
                pushes = []
                real_push = sync.Git.push
                with mock.patch.object(sync.Git, "push", lambda git, bare, name, refspecs: (
                        pushes.append(refspecs), real_push(git, bare, name, refspecs))):
                    result = sync.sync_git(sync.Git(None), repo)
                branch = f"refs/heads/{sync.REPOS[repo]}"
                self.assertEqual(sorted(self.target_refs(repo)), sorted(["refs/heads/a-feature", branch, "refs/tags/v1"]))
                self.assertEqual((result["heads"], result["tags"], result["pull_refs_on_cnb"]), (2, 1, []))
                self.assertEqual(pushes, [[f"+{branch}:{branch}"], [sync.HEADS_REFSPEC, sync.TAGS_REFSPEC]])

    def test_repeat_is_a_no_op_and_rewritten_history_is_followed(self) -> None:
        source = self.prepare("gpool")
        self.assertTrue(sync.sync_git(sync.Git(None), "gpool")["pushed"])
        with mock.patch.object(sync.Git, "clone") as clone:
            self.assertFalse(sync.sync_git(sync.Git(None), "gpool")["pushed"])
        clone.assert_not_called()
        run_git("commit", "--quiet", "--amend", "--allow-empty", "-m", "rewritten", cwd=source)
        run_git("branch", "-D", "a-feature", cwd=source)
        result = sync.sync_git(sync.Git(None), "gpool")
        self.assertTrue(result["pushed"])
        self.assertEqual(result["only_on_cnb"], ["refs/heads/a-feature"])  # kept, never deleted
        self.assertEqual(self.target_refs("gpool")["refs/heads/main"], run_git("rev-parse", "HEAD", cwd=source).strip())

    def test_other_refspecs_are_refused(self) -> None:
        for refspec in ("+refs/*:refs/*", "+refs/pull/*:refs/pull/*", ":refs/heads/main", "--mirror"):
            with self.subTest(refspec=refspec), self.assertRaises(sync.GuardError):
                sync.Git(None).push(self.root, "gpool", [refspec])


class ReleaseTests(CnbCase):
    exe = b"MZ\x90\x00" + bytes(range(256)) * 20

    def test_new_release_is_copied_once(self) -> None:
        self.cnb.add_github_release("v1", {"App.exe": self.exe, "SHA256SUMS.txt": b"sums"})
        self.run_releases()
        release = self.cnb.releases["v1"]
        self.assertEqual({a["name"]: a["content"] for a in release["assets"]},
                         {"App.exe": self.exe, "SHA256SUMS.txt": b"sums"})
        self.assertEqual((release["body"], release["make_latest"]), ("notes\r\nmore", "true"))
        storage = [call for call in self.cnb.calls if "storage.example.test" in call[1]]
        self.assertEqual({(call[0], call[2]) for call in storage}, {("PUT", None)})
        hosts = {urllib.parse.urlsplit(call[1]).netloc for call in self.cnb.calls if call[2] == f"Bearer {TOKEN}"}
        self.assertEqual(hosts, {"api.cnb.cool"})
        self.cnb.calls.clear()
        self.run_releases()
        self.assertEqual(self.cnb.writes(), [])
        self.assertFalse([call for call in self.cnb.calls if "/releases/download/" in call[1]])

    def test_refused_exe_is_wrapped_without_changing_a_byte(self) -> None:
        for stage in ("ticket", "put", "confirm"):
            for status in (400, 403):
                with self.subTest(stage=stage, status=status):
                    self.setUp()
                    self.cnb.refuse_exe = (stage, status)
                    self.cnb.add_github_release("v1", {"App.exe": self.exe, "SHA256SUMS.txt": b"sums"})
                    self.run_releases()
                    release = self.cnb.releases["v1"]
                    files = {a["name"]: a["content"] for a in release["assets"]}
                    self.assertEqual(sorted(files), ["App.exe.zip", "SHA256SUMS.txt"])
                    with zipfile.ZipFile(io.BytesIO(files["App.exe.zip"])) as archive:
                        self.assertEqual(archive.read("App.exe"), self.exe)
                    self.assertEqual(files["SHA256SUMS.txt"], b"sums")
                    self.assertIn(f"| `App.exe` | `{sha(self.exe)}` | `App.exe.zip` | `{sha(files['App.exe.zip'])}` |",
                                  release["body"])
                    self.assertTrue(release["body"].endswith("notes\r\nmore"))
                    self.cnb.calls.clear()
                    self.run_releases()
                    self.assertEqual(self.cnb.writes(), [])

    def test_other_refusals_are_reported_not_wrapped(self) -> None:
        for status in (401, 404, 500):
            with self.subTest(status=status):
                self.setUp()
                self.cnb.refuse_exe = ("ticket", status)
                self.cnb.add_github_release("v1", {"App.exe": self.exe})
                with self.assertRaises(sync.HttpStatusError):
                    self.run_releases()
                self.assertEqual(self.cnb.releases["v1"]["assets"], [])

    def test_missing_release_permission_is_distinguished_from_an_invalid_token(self) -> None:
        self.cnb.add_github_release("v1", {})
        for method, url in (("GET", f"{API}/strandline/-/releases/tags/v1"), ("POST", f"{API}/strandline/-/releases")):
            for status, error in (
                (403, sync.PermissionMissing), (401, sync.HttpStatusError), (500, sync.HttpStatusError),
            ):
                self.cnb.fail = {(method, url): status}
                with self.subTest(method=method, status=status), self.assertRaises(error) as caught:
                    self.run_releases()
                self.assertEqual(caught.exception.status, status)

    def test_rebuilt_exe_of_the_same_size_is_uploaded_again(self) -> None:
        self.cnb.refuse_exe = ("put", 403)
        self.cnb.add_github_release("v1", {"App.exe": self.exe})
        self.run_releases()
        rebuilt = self.exe[:-1] + b"?"
        self.cnb.github_releases.clear()
        self.cnb.add_github_release("v1", {"App.exe": rebuilt})
        self.run_releases()
        release = self.cnb.releases["v1"]
        packed = release["assets"][0]["content"]
        with zipfile.ZipFile(io.BytesIO(packed)) as archive:
            self.assertEqual(archive.read("App.exe"), rebuilt)
        self.assertIn(f"| `App.exe` | `{sha(rebuilt)}` | `App.exe.zip` | `{sha(packed)}` |", release["body"])
        self.assertNotIn(sha(self.exe), release["body"])

    def test_only_large_attachments_use_the_disk(self) -> None:
        self.cnb.refuse_exe = ("put", 403)
        self.cnb.add_github_release("v1", {"App.exe": self.exe, "big.bin": b"b" * 9000})
        self.assertEqual(sync.MEMORY_LIMIT, 32 * 1024 * 1024)
        contents = []
        for limit, folders in ((sync.MEMORY_LIMIT, 0), (len(self.exe), 1), (0, 2)):
            self.cnb.releases.clear()
            with self.subTest(limit=limit), mock.patch.object(
                    sync, "temporary_folder", side_effect=sync.temporary_folder) as folder:
                self.run_releases(memory_limit=limit)
                self.assertEqual(folder.call_count, folders)
            contents.append({a["name"]: a["content"] for a in self.cnb.releases["v1"]["assets"]})
        self.assertEqual(contents[0], contents[1])
        self.assertEqual(contents[0], contents[2])

    def test_drafts_are_skipped_and_missing_tags_are_an_error(self) -> None:
        self.cnb.add_github_release("v1", {}, draft=True)
        self.assertEqual(self.run_releases(), [])
        self.cnb.add_github_release("v2", {})
        with self.assertRaisesRegex(sync.BackupError, "the tag is not on CNB"):
            self.run_releases("v1")
        self.assertEqual(self.cnb.releases, {})

    def test_damaged_download_is_never_uploaded(self) -> None:
        self.cnb.add_github_release("v1", {"a.txt": b"right"})
        self.cnb.files = {url: b"wrong" for url in self.cnb.files}
        with self.assertRaisesRegex(sync.BackupError, "differs from GitHub"):
            self.run_releases()
        self.assertEqual(self.cnb.tickets, {})

    def test_file_removed_by_other_software_is_a_clear_error(self) -> None:
        self.cnb.add_github_release("v1", {"App.exe": self.exe})
        real_download, folders = self.github.download, []

        def download(repo: str, asset: dict, folder: Path) -> sync.Attachment:
            attachment = real_download(repo, asset, folder)
            attachment.data.unlink()
            folders.append(folder)
            return attachment

        with mock.patch.object(self.github, "download", download):
            with self.assertRaisesRegex(sync.BackupError, "removed or locked"):
                self.run_releases(memory_limit=0)
        self.assertFalse(folders[0].exists())
        self.assertEqual(self.cnb.tickets, {})
        self.run_releases()  # a later run completes the release
        self.assertEqual([a["name"] for a in self.cnb.releases["v1"]["assets"]], ["App.exe"])

    def test_confirm_address_outside_the_organization_is_refused(self) -> None:
        self.cnb.add_github_release("v1", {"a.txt": b"x"})
        for base in ("https://api.cnb.cool/other/strandline/-/releases/700/asset-upload-confirmation",
                     f"{API}/gpool/-/releases/700/asset-upload-confirmation", f"{API}/strandline/-/releases/700"):
            with self.subTest(base=base):
                self.cnb.calls.clear()
                self.cnb.confirm_base = base
                with self.assertRaises(sync.GuardError):
                    self.run_releases()
                self.assertTrue(self.cnb.calls[-1][1].endswith("/asset-upload-url"))

    def test_download_redirects_stay_on_github(self) -> None:
        handler = sync._GitHubDownloadRedirect()
        for url in ("https://example.test/x", "http://release-assets.githubusercontent.com/x",
                    "https://githubusercontent.com.example.test/x"):
            with self.subTest(url=url), self.assertRaises(sync.GuardError):
                handler.redirect_request(None, None, 302, "", {}, url)


class RunTests(CnbCase):
    def run_all(self, sync_git: object) -> tuple:
        output = io.StringIO()
        with mock.patch.object(sync, "sync_git", sync_git), contextlib.redirect_stdout(output):
            with mock.patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}):
                code = sync.sync_all(["gpool", "strandline"], TOKEN, self.github, client=self.client)
        return code, output.getvalue()

    result = {"pushed": False, "heads": 1, "tags": 1, "refs": {"refs/tags/v1": "x"}}

    def test_one_failure_is_reported_and_the_rest_continues(self) -> None:
        seen = []

        def sync_git(_: object, repo: str) -> dict:
            seen.append(repo)
            if repo == "gpool":
                raise sync.BackupError(f"failed with {TOKEN}")
            return self.result

        code, output = self.run_all(sync_git)
        self.assertEqual((code, seen), (1, ["gpool", "strandline"]))
        self.assertIn("::error::gpool: BackupError: failed with ***", output)
        self.assertNotIn(TOKEN, output)

    def test_missing_release_permission_only_warns(self) -> None:
        self.cnb.add_github_release("v1", {})
        base = "https://api.cnb.cool/qua_drant/{}/-/releases/tags/v1"
        self.cnb.fail = {("GET", base.format(repo)): 403 for repo in ("gpool", "strandline")}
        code, output = self.run_all(lambda *_: self.result)
        self.assertEqual(code, 0)
        self.assertEqual(output.count("::warning::releases skipped"), 2)

    def test_invalid_token_turns_the_run_red(self) -> None:
        self.cnb.add_github_release("v1", {})
        self.cnb.fail = {("GET", "https://api.cnb.cool/qua_drant/strandline/-/releases/tags/v1"): 401}
        code, output = self.run_all(lambda *_: self.result)
        self.assertEqual(code, 1)
        self.assertIn("::error::strandline: HttpStatusError: HTTP 401", output)


class WorkflowTests(unittest.TestCase):
    text = WORKFLOW_PATH.read_text(encoding="utf-8")

    def test_triggers_permissions_and_secret_use(self) -> None:
        self.assertIn("- cron: '45 3 * * *'", self.text)
        self.assertIn("workflow_dispatch:", self.text)
        self.assertNotRegex(self.text, r"(?m)^\s*(push|pull_request|pull_request_target):")
        self.assertEqual(re.findall(r"(?m)^permissions:\n((?:  .*\n)+)", self.text), ["  contents: read\n"])
        self.assertEqual(set(re.findall(r"secrets\.(\w+)", self.text)), {"CNB_SYNC_TOKEN", "GITHUB_TOKEN"})
        self.assertIn("persist-credentials: false", self.text)

    def test_actions_are_pinned_and_expressions_stay_out_of_shell(self) -> None:
        for action in re.findall(r"uses: (\S+)", self.text):
            self.assertRegex(action, r"@[0-9a-f]{40}$")
        for script in re.findall(r"run: (?:\|\n((?: {10}.*\n)+)|(.*))", self.text):
            self.assertNotIn("${{", "".join(script))

    def test_repository_choices_match_the_script(self) -> None:
        options = re.search(r"options:\n((?: {10}- .*\n)+)", self.text).group(1)
        self.assertEqual(re.findall(r"- (.*)", options), ["all", *sync.REPOS])

    def test_everything_after_the_check_needs_the_secret(self) -> None:
        steps = self.text.split("      - name: ")[1:]
        self.assertNotIn("if:", steps[0])
        for step in steps[1:]:
            self.assertIn("if: steps.config.outputs.ready == 'true'", step)


if __name__ == "__main__":
    unittest.main()
