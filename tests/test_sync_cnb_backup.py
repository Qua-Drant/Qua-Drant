#!/usr/bin/env python3
"""Offline tests for scripts/sync_cnb_backup.py and its workflow.

The real git client talks to a local folder standing in for GitHub and to a local HTTP server
standing in for CNB (git's own http-backend behind a token check). Nothing leaves the machine.
"""

from __future__ import annotations

import base64
import contextlib
import http.server
import importlib.util
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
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
SECRET_FORMS = (TOKEN, sync.basic_credential(TOKEN), base64.b64encode(TOKEN.encode()).decode(),
                urllib.parse.quote(TOKEN, safe=""))
GITHUB = "https://github.com/Qua-Drant/Qua-Drant.git"
CNB = "https://cnb.cool/qua_drant/Qua-Drant.git"
MAIN, TAGS = "+refs/heads/main:refs/heads/main", "+refs/tags/*:refs/tags/*"
CNB_PATH = "/qua_drant/Qua-Drant.git"


ASSETS = "https://cnb.cool/qua_drant/Qua-Drant/-/git/raw/main/assets/"
README = """Text about `<picture>` and ./assets/hero-dark.svg stays.
<a href="./README.zh-CN.md"><picture><source media="(prefers-color-scheme: dark)" srcset="./assets/hero-dark.svg">\
<source media="(prefers-color-scheme: light)" srcset="./assets/hero-light.svg"><img src="./assets/hero-light.svg"></picture></a>
"""


def git(*arguments: str, cwd: Path, **variables: str) -> str:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="t", GIT_COMMITTER_NAME="t",
               GIT_AUTHOR_EMAIL="t@example.test", GIT_COMMITTER_EMAIL="t@example.test", **variables)
    return subprocess.run(["git", *arguments], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout


HTTP_BACKEND = shutil.which("git-http-backend", path=git("--exec-path", cwd=ROOT_DIR).strip())


class CnbHandler(http.server.BaseHTTPRequestHandler):
    """Anyone may read; pushing needs the token. `server.answer` replaces every response."""

    def handle_request(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        path, _, query = self.path.partition("?")
        given = self.headers.get("Authorization")
        self.server.requests.append((self.command, self.path, given))
        if self.server.answer:
            status, headers = self.server.answer
            return self.reply(status, headers, f"seen: {given} {' '.join(SECRET_FORMS)}\n".encode())
        allowed = given == f"Basic {sync.basic_credential(TOKEN)}"
        if "receive-pack" in self.path and not allowed:
            return self.reply(401, {"WWW-Authenticate": "Basic", "Content-Type": "text/plain"}, b"who are you\n")
        env = {**os.environ, "GIT_PROJECT_ROOT": str(self.server.root), "GIT_HTTP_EXPORT_ALL": "1", "PATH_INFO": path,
               "QUERY_STRING": query, "REQUEST_METHOD": self.command, "CONTENT_LENGTH": str(len(body)),
               "CONTENT_TYPE": self.headers.get("Content-Type", ""), "REMOTE_ADDR": "127.0.0.1",
               "HTTP_CONTENT_ENCODING": self.headers.get("Content-Encoding", ""),
               "GIT_PROTOCOL": self.headers.get("Git-Protocol", ""), **({"REMOTE_USER": "cnb"} if allowed else {})}
        output = subprocess.run([HTTP_BACKEND], env=env, input=body, capture_output=True, check=False).stdout
        head, _, payload = output.partition(b"\r\n\r\n")
        headers = dict(line.split(": ", 1) for line in head.decode().splitlines() if ": " in line)
        self.reply(int(headers.pop("Status", "200").split()[0]), headers, payload)

    do_GET = do_POST = handle_request

    def reply(self, status: int, headers: dict, payload: bytes) -> None:
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *arguments: object) -> None:
        pass


class SyncCase(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / "github"
        self.source.mkdir()
        git("init", "--quiet", "-b", "main", cwd=self.source)
        git("commit", "--quiet", "--allow-empty", "-m", "one", cwd=self.source)
        self.target = self.root / "cnb" / CNB_PATH.strip("/")
        self.target.mkdir(parents=True)
        git("init", "--quiet", "--bare", "-b", "unborn", ".", cwd=self.target)
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), CnbHandler)
        self.server.root, self.server.requests, self.server.answer = self.root / "cnb", [], None
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.address = f"http://127.0.0.1:{self.server.server_address[1]}"
        for patch in (mock.patch.object(sync, "SOURCE_URL", str(self.source)),
                      mock.patch.object(sync, "TARGET_URL", self.address + CNB_PATH),
                      mock.patch.dict(os.environ, {"NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"})):
            patch.start()
            self.addCleanup(patch.stop)

    def add_other_refs(self) -> None:
        """Two tags, one of them off main, plus the refs that must stay behind."""
        git("tag", "-a", "v1", "-m", "v1", cwd=self.source)
        git("checkout", "--quiet", "-b", "a-feature", cwd=self.source)
        git("commit", "--quiet", "--allow-empty", "-m", "two", cwd=self.source)
        git("tag", "v2-off-main", cwd=self.source)
        git("update-ref", "refs/pull/1/head", "HEAD", cwd=self.source)
        git("checkout", "--quiet", "main", cwd=self.source)

    def commit_homepage(self, readme: str = README, day: int = 2) -> str:
        """A commit on GitHub's main with fixed content and dates, so its SHA is fixed as well."""
        (self.source / "assets").mkdir(exist_ok=True)
        for name, text in (("README.md", readme), ("README.zh-CN.md", "\u4e2d\u6587\n" + README), ("other.md", README),
                           ("assets/hero-dark.svg", "<svg/>"), ("assets/hero-light.svg", "<svg />")):
            (self.source / name).write_bytes(text.encode("utf-8"))
        git("add", ".", cwd=self.source)
        git("commit", "--quiet", "--allow-empty", "-m", "homepage", cwd=self.source,
            GIT_AUTHOR_DATE=f"2026-01-0{day}T03:04:05+0800", GIT_COMMITTER_DATE=f"2026-01-0{day}T06:07:08-0330")
        return git("rev-parse", "HEAD", cwd=self.source).strip()

    def refs(self, folder: Path) -> dict:
        return sync.parse_refs(git("for-each-ref", "--format=%(objectname) %(refname)", cwd=folder).encode())

    def pushes(self) -> list:
        return [request for request in self.server.requests if request[0] == "POST" and "receive-pack" in request[1]]

    def run_main(self, token: str = TOKEN) -> tuple:
        output = io.StringIO()
        with mock.patch.dict(os.environ, {"CNB_SYNC_TOKEN": token, "GITHUB_ACTIONS": "true"}):
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                code = sync.main([])
        return code, output.getvalue()


class SyncTests(SyncCase):
    def test_pushes_main_and_tags_and_nothing_else(self) -> None:
        self.add_other_refs()
        code, output = self.run_main()
        self.assertEqual((code, output.count("\n")), (0, 1), output)
        self.assertRegex(output, r"^in sync: main at ([0-9a-f]{12}) \(GitHub \1\), 2 tag\(s\)$")
        source = self.refs(self.source)
        self.assertEqual(sorted(source), ["refs/heads/a-feature", "refs/heads/main", "refs/pull/1/head",
                                          "refs/tags/v1", "refs/tags/v2-off-main"])
        self.assertEqual(self.refs(self.target), {
            name: source[name] for name in ("refs/heads/main", "refs/tags/v1", "refs/tags/v2-off-main")})
        self.assertEqual({urllib.parse.urlsplit(path).path.removeprefix(CNB_PATH) for _, path, _ in self.server.requests},
                         {"/info/refs", "/git-receive-pack", "/git-upload-pack"})

    def test_works_without_any_tag(self) -> None:
        code, output = self.run_main()
        self.assertEqual(code, 0, output)
        self.assertEqual(self.refs(self.target), self.refs(self.source))

    def test_repeat_changes_nothing_and_rewritten_history_is_followed(self) -> None:
        self.add_other_refs()
        self.assertEqual(self.run_main()[0], 0)
        self.assertEqual(len(self.pushes()), 1)
        self.assertEqual(self.run_main()[0], 0)
        self.assertEqual(len(self.pushes()), 1)
        git("update-ref", "refs/heads/only-on-cnb", "refs/heads/main", cwd=self.target)
        git("commit", "--quiet", "--amend", "--allow-empty", "-m", "rewritten", cwd=self.source)
        git("tag", "-f", "v2-off-main", "main", cwd=self.source)
        git("tag", "-d", "v1", cwd=self.source)
        self.assertEqual(self.run_main()[0], 0)
        source, target = self.refs(self.source), self.refs(self.target)
        for name in ("refs/heads/main", "refs/tags/v2-off-main"):
            self.assertEqual(target[name], source[name])
        self.assertLessEqual({"refs/heads/only-on-cnb", "refs/tags/v1"}, set(target))  # kept, never deleted

    def test_mismatch_after_the_push_is_an_error(self) -> None:
        real = sync.run_git

        def interfering(folder: Path, *arguments: str, **options: str) -> str:
            result = real(folder, *arguments, **options)
            if arguments[0] == "push":
                git("update-ref", "-d", "refs/heads/main", cwd=self.target)
            return result

        with mock.patch.object(sync, "run_git", interfering):
            code, output = self.run_main()
        self.assertEqual(code, 1)
        self.assertIn("::error::SyncError: 1 ref(s) differ on CNB after the push, first: refs/heads/main", output)

    def test_missing_main_is_an_error_and_nothing_is_pushed(self) -> None:
        git("branch", "-m", "main", "renamed", cwd=self.source)
        self.assertEqual(self.run_main()[0], 1)
        self.assertEqual(self.server.requests, [])


class AdaptTests(SyncCase):
    """CNB gets the GitHub commit plus one commit that only changes image addresses in the READMEs."""

    # Fixed on purpose: a different SHA for the same input would mean a new push every day.
    ADAPTED = "07592b255be5b23defbf37f7c0b417920d5e0cfd"

    def setUp(self) -> None:
        super().setUp()
        git("checkout", "--quiet", "--orphan", "fresh", cwd=self.source)
        git("branch", "-D", "--quiet", "main", cwd=self.source)
        git("branch", "-m", "main", cwd=self.source)

    def show(self, name: str) -> bytes:
        return subprocess.run(["git", "--git-dir", str(self.target), "cat-file", "-p", name], check=True,
                              capture_output=True).stdout

    def test_extra_commit_is_reproducible_and_changes_nothing_else(self) -> None:
        upstream = self.commit_homepage()
        git("tag", "v1", cwd=self.source)
        code, output = self.run_main()
        self.assertEqual(code, 0, output)
        self.assertIn(f"main at {self.ADAPTED[:12]} (GitHub {upstream[:12]}), 1 tag(s)", output)
        self.assertEqual(self.refs(self.target), {"refs/heads/main": self.ADAPTED, "refs/tags/v1": upstream})
        self.assertEqual(self.refs(self.source)["refs/heads/main"], upstream)
        header, _, message = self.show("main").decode().partition("\n\n")
        identity = "Qua-Drant <151658217+Qua-Drant@users.noreply.github.com>"
        self.assertEqual(header.splitlines()[1:], [
            f"parent {upstream}", f"author {identity} 1767294245 +0800", f"committer {identity} 1767346628 -0330"])
        self.assertEqual(message.encode(), sync.ADAPTED_MESSAGE)
        self.assertEqual(git("diff", "--name-only", upstream, "main", cwd=self.target).split(), ["README.md", "README.zh-CN.md"])
        for name in ("README.md", "README.zh-CN.md"):
            before, after = self.show(f"{upstream}:{name}").decode(), self.show(f"main:{name}").decode()
            self.assertEqual(after.count(f'srcset="{ASSETS}hero-'), 2)
            self.assertEqual(after.replace(f'srcset="{ASSETS}', 'srcset="./assets/'), before)

        self.assertEqual(self.run_main()[0], 0)  # from scratch in a new folder, so built again
        self.assertEqual((len(self.pushes()), self.refs(self.target)["refs/heads/main"]), (1, self.ADAPTED))

    def test_next_upstream_commit_replaces_the_adapted_one(self) -> None:
        self.commit_homepage()
        self.assertEqual(self.run_main()[0], 0)
        upstream = self.commit_homepage(day=3)
        self.assertEqual(self.run_main()[0], 0)
        self.assertEqual(git("rev-parse", "main^", cwd=self.target).strip(), upstream)
        self.assertEqual(git("rev-list", "--count", "main", cwd=self.target).strip(), "3")  # two from GitHub, one adapted

    def test_nothing_to_adapt_means_no_extra_commit(self) -> None:
        for readme in ("plain\n", README.replace("./assets/", ASSETS)):
            self.commit_homepage(readme)
            (self.source / "README.zh-CN.md").unlink()
            git("commit", "--quiet", "--all", "--amend", "-m", "one language", cwd=self.source)
            upstream = git("rev-parse", "HEAD", cwd=self.source).strip()
            self.assertEqual(self.run_main()[0], 0)
            self.assertEqual(self.refs(self.target)["refs/heads/main"], upstream)

    def test_only_sources_directly_inside_a_picture_are_rewritten(self) -> None:
        kept = (b'`<picture>` in text <img src="./assets/a.svg"> <a href="./README.md">x</a> srcset="./assets/a.svg"\r\n\xff\n'
                b'<picture><source srcset="https://example.test/a.svg"></picture>')
        self.assertEqual(sync.adapt_readme(kept, {b"a.svg"}), kept)
        for before in (b'<picture>\n  <source media="x" srcset="./assets/a.svg" />',
                       b'<PICTURE class="x"><SOURCE SRCSET="./assets/a.svg">'):
            self.assertEqual(sync.adapt_readme(kept + before, {b"a.svg"}),
                             kept + before.replace(b"./assets/", ASSETS.encode()))

    def test_addresses_that_would_stay_broken_are_refused(self) -> None:
        for address in ('"./assets/missing.svg"', '"./assets/A.svg"', '"./assets/../README.md"', '"./assets/sub/a.svg"',
                        '"assets/a.svg"', '"./assets/a.svg 2x"', "'./assets/a.svg'", "./assets/a.svg", '""',
                        '"http://example.test/a.svg"', '"//example.test/a.svg"'):
            with self.subTest(address=address), self.assertRaisesRegex(ValueError, "^README image"):
                sync.adapt_readme(f"<picture><source srcset={address}></picture>".encode(), {b"a.svg"})
        for start in ("", "<picture><b></b>"):  # not directly inside a picture
            with self.subTest(start=start), self.assertRaisesRegex(ValueError, "^README image"):
                sync.adapt_readme(f'{start}<source srcset="./assets/a.svg">'.encode(), {b"a.svg"})

    def test_a_refused_address_stops_the_sync_before_the_push(self) -> None:
        self.commit_homepage()
        self.assertEqual(self.run_main()[0], 0)
        self.server.requests.clear()
        self.commit_homepage(README + '<picture><source srcset="./assets/missing.svg"></picture>')
        code, output = self.run_main()
        self.assertEqual((code, output), (1, "::error::ValueError: README image is not in assets/: missing.svg\n"))
        self.assertEqual((self.server.requests, self.refs(self.target)["refs/heads/main"]), ([], self.ADAPTED))

    def test_a_link_in_assets_is_not_an_image(self) -> None:
        self.commit_homepage(README + '<picture><source srcset="./assets/link.svg"></picture>')
        blob = git("rev-parse", "HEAD:README.md", cwd=self.source).strip()
        git("update-index", "--add", "--cacheinfo", f"120000,{blob},assets/link.svg", cwd=self.source)
        git("commit", "--quiet", "-m", "link", cwd=self.source)
        code, output = self.run_main()
        self.assertEqual((code, self.server.requests), (1, []))
        self.assertIn("README image is not in assets/: link.svg", output)


class FailureTests(SyncCase):
    def assert_red(self, code: int, output: str) -> None:
        self.assertEqual((code, output.count("::error::"), output.count("\n")), (1, 1, 1), output)
        self.assertEqual([form for form in SECRET_FORMS if form in output], [])
        self.assertNotIn("Traceback", output)

    def test_rejected_tokens_turn_the_run_red_even_without_changes(self) -> None:
        for already_in_sync in (False, True):
            if already_in_sync:
                self.server.answer = None
                self.assertEqual(self.run_main()[0], 0)
            for status in (401, 403):
                with self.subTest(status=status, already_in_sync=already_in_sync):
                    self.server.answer = (status, {"Content-Type": "text/plain", "WWW-Authenticate": "Basic"})
                    code, output = self.run_main()
                    self.assert_red(code, output)
                    self.assertIn("git push failed", output)
                    self.assertIn("repo-code:rw", output)
            self.server.answer = None
            self.assert_red(*self.run_main("another-token-0123456789"))

    def test_other_responses_turn_the_run_red(self) -> None:
        for status, headers in ((404, {}), (500, {}), (200, {"Content-Type": "text/html"})):
            with self.subTest(status=status):
                self.server.answer = (status, headers)
                self.assert_red(*self.run_main())
        self.assertEqual(self.refs(self.target), {})

    def test_redirects_are_not_followed(self) -> None:
        self.server.answer = (302, {"Location": f"{self.address}/other/place.git/info/refs?service=git-receive-pack"})
        self.assert_red(*self.run_main())
        self.assertEqual([path for _, path, _ in self.server.requests if not path.startswith(CNB_PATH + "/")], [])

    def test_timeouts_and_crashes_are_reported_without_secrets(self) -> None:
        for error, text in ((subprocess.TimeoutExpired("git", 1), "timed out"), (OSError(" ".join(SECRET_FORMS)), "***")):
            with self.subTest(error=type(error)), mock.patch.object(sync.subprocess, "run", side_effect=error):
                code, output = self.run_main()
            self.assert_red(code, output)
            self.assertIn(text, output)


class CommandTests(unittest.TestCase):
    """The complete list of what git is asked to do, with the real addresses."""

    def test_exact_commands_and_where_the_token_goes(self) -> None:
        seen = []
        upstream, readme, blob, tree, adapted = (letter * 40 for letter in "abcde")
        refs = f"{adapted} refs/heads/main\n"
        answers = [
            (["init", "--quiet", "--bare", "--template="], ""),
            (["fetch", "--quiet", "--no-tags", GITHUB, MAIN, TAGS], ""),
            (["rev-parse", "refs/heads/main"], upstream + "\n"),
            (["ls-tree", "-z", upstream], f"100644 blob {readme}\tREADME.md\0"),
            (["ls-tree", "-z", upstream, "assets/"], f"100644 blob {readme}\tassets/hero-dark.svg\0"
             f"100644 blob {readme}\tassets/hero-light.svg\0"),
            (["cat-file", "blob", readme], README),
            (["hash-object", "-w", "--stdin"], blob + "\n"),
            (["cat-file", "commit", upstream], f"tree {tree}\nauthor t <t> 1 +0000\ncommitter t <t> 2 +0000\n\nx\n"),
            (["mktree", "-z"], tree + "\n"),
            (["hash-object", "-w", "-t", "commit", "--stdin"], adapted + "\n"),
            (["update-ref", "refs/heads/main", adapted, upstream], ""),
            (["for-each-ref", "--format=%(objectname) %(refname)"], refs),
            (["push", "--quiet", "--no-verify", CNB, MAIN, TAGS], ""),
            (["ls-remote", CNB], refs),
        ]

        def fake_run(command: list, **options: object) -> subprocess.CompletedProcess:
            seen.append((command, options["env"]))
            return subprocess.CompletedProcess(command, 0, answers[len(seen) - 1][1].encode(), b"")

        hostile = {"CNB_SYNC_TOKEN": TOKEN, "CNB_TOKEN": "x", "GITHUB_TOKEN": "x", "GH_TOKEN": "x", "GIT_TRACE_CURL": "1",
                   "GIT_SSL_NO_VERIFY": "1", "GIT_CONFIG_PARAMETERS": "'http.proxy=x'", "GIT_DIR": "x", "SSH_ASKPASS": "x"}
        with mock.patch.dict(os.environ, hostile), mock.patch.object(sync.subprocess, "run", fake_run):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(sync.main([]), 0)
            self.assertNotIn("CNB_SYNC_TOKEN", os.environ)
        safe = ["git", "-c", "credential.helper=", "-c", "http.followRedirects=false", "-c", "http.sslVerify=true", "--git-dir"]
        self.assertEqual([command[:len(safe)] for command, _ in seen], [safe] * len(answers))
        self.assertEqual([command[len(safe) + 1:] for command, _ in seen], [command for command, _ in answers])
        for command, env in seen:
            self.assertFalse([form for form in SECRET_FORMS if form in " ".join(command)])
            self.assertEqual(set(hostile) & set(env), set())
            self.assertEqual((env["GIT_CONFIG_NOSYSTEM"], env["GIT_CONFIG_GLOBAL"]), ("1", os.devnull))
            holders = {name for name, value in env.items() if any(form in value for form in SECRET_FORMS)}
            self.assertEqual(holders, {"GIT_CONFIG_VALUE_0"} if CNB in command else set())
            if CNB in command:
                self.assertEqual((env["GIT_CONFIG_COUNT"], env["GIT_CONFIG_KEY_0"], env["GIT_CONFIG_VALUE_0"]),
                                 ("1", f"http.{CNB}.extraHeader", "Authorization: Basic " + sync.basic_credential(TOKEN)))

    def test_nothing_can_be_chosen_from_outside(self) -> None:
        for arguments in (["--repo", "Qua-Drant"], ["--mirror"], ["https://example.test/x.git"]):
            with self.subTest(arguments=arguments), mock.patch.object(sync.subprocess, "run") as run:
                with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as stopped:
                    sync.main(arguments)
                self.assertEqual(stopped.exception.code, 2)
                run.assert_not_called()
        source = SCRIPT_PATH.read_text(encoding="utf-8")
        read = re.findall(r"""environ(?:\.\w+\(|\[)["'](\w+)|getenv\(["'](\w+)""", source)
        self.assertEqual({name for pair in read for name in pair if name}, {"CNB_SYNC_TOKEN", "GITHUB_ACTIONS"})

    def test_missing_or_malformed_token_never_starts_git(self) -> None:
        for value, code, text in ((None, 0, "::notice::"), ("  ", 0, "::notice::"), ("short", 1, "::error::"),
                                  ("with space inside", 1, "::error::"), ("line\nbreak-token", 1, "::error::")):
            output = io.StringIO()
            with self.subTest(value=value), mock.patch.object(sync.subprocess, "run") as run:
                with mock.patch.dict(os.environ, {"GITHUB_ACTIONS": "true", "CNB_SYNC_TOKEN": value or ""}):
                    if value is None:
                        del os.environ["CNB_SYNC_TOKEN"]
                    with contextlib.redirect_stdout(output):
                        self.assertEqual(sync.main([]), code)
                run.assert_not_called()
                self.assertIn(text, output.getvalue())
                self.assertNotIn(value or "\0", output.getvalue())

    def test_every_form_of_the_token_is_redacted(self) -> None:
        for form in SECRET_FORMS:
            self.assertEqual(sync.scrub(f"a {form} b", TOKEN), "a *** b")
        self.assertNotIn("abcdefghijklmnopqrst", sync.scrub("Authorization: Basic abcdefghijklmnopqrst", TOKEN))


class WorkflowTests(unittest.TestCase):
    text = WORKFLOW_PATH.read_text(encoding="utf-8")

    def test_triggers_permissions_and_secret_use(self) -> None:
        self.assertIn("on:\n  schedule:\n    - cron: '45 3 * * *'\n  workflow_dispatch:\n\npermissions:\n  contents: read\n\n",
                      self.text)
        self.assertEqual(self.text.count("permissions:"), 1)
        self.assertEqual(set(re.findall(r"secrets\.(\w+)", self.text)), {"CNB_SYNC_TOKEN"})
        self.assertIn("persist-credentials: false", self.text)
        self.assertNotIn("continue-on-error", self.text)

    def test_actions_are_pinned_and_expressions_stay_out_of_shell(self) -> None:
        self.assertRegex(self.text, r"uses: \S+")
        for action in re.findall(r"uses: (\S+)", self.text):
            self.assertRegex(action, r"@[0-9a-f]{40}$")
        for script in re.findall(r"run: (?:\|\n((?: {10}.*\n)+)|(.*))", self.text):
            self.assertNotIn("${{", "".join(script))

    def test_everything_after_the_check_needs_the_secret(self) -> None:
        steps = self.text.split("      - name: ")[1:]
        self.assertNotIn("if:", steps[0])
        for step in steps[1:]:
            self.assertIn("if: steps.config.outputs.ready == 'true'", step)
        self.assertTrue(steps[-1].endswith("run: python3 scripts/sync_cnb_backup.py\n"))


if __name__ == "__main__":
    unittest.main()
